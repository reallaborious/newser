"""Newser sender: posts items and alerts to the delivery chat and marks sources read."""

import difflib
import functools
import html
import json
import logging
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from telethon import errors
from telethon.tl import types

__version__ = "0.1.1"

log = logging.getLogger(__name__)

TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024
ALBUM_SIZE = 10
MAX_ATTEMPTS = 3
ALBUMS = {"photo": "visual", "video": "visual", "file": "file", "audio": "audio"}
NO_CAPTION = {"sticker", "video_note"}
FIXED_MIME = {"voice": "audio/ogg", "video_note": "video/mp4"}
DEFAULT_MIME = {"video": "video/mp4", "gif": "video/mp4", "audio": "audio/mpeg",
                "sticker": "image/webp"}
SENTENCE_BREAK = re.compile(r"(?<=[.!?…])\s+|(?<=[。！？])|\n+")

# A text is a list of lines; a line is a list of (plain text, url or None).


# --- database ----------------------------------------------------------------

def _all(app, sql, *args):
    return app.db.all(sql, args)


def _one(app, sql, *args):
    rows = _all(app, sql, *args)
    return rows[0] if rows else None


def _write(app, sql, *args):
    app.db.execute(sql, args)


def _messages(app, item_id):
    """Messages of the item, oldest first."""
    return _all(app, "SELECT * FROM messages WHERE item_id = ? "
                     "ORDER BY posted_at, chat_id, msg_id", item_id)


def _media(app, item_id):
    """All media rows of the item, in message order."""
    return _all(app, """
        SELECT d.*, m.expires_at FROM media d JOIN messages m ON m.id = d.message_id
        WHERE m.item_id = ?
        ORDER BY m.posted_at, m.chat_id, m.msg_id, d.msg_id, d.id""", item_id)


def _add_post_ids(app, item_id, ids):
    """Append to items.post_ids. The caller holds the transaction."""
    row = _one(app, "SELECT post_ids FROM items WHERE id = ?", item_id)
    post_ids = json.loads(row["post_ids"]) + ids
    app.db.execute("UPDATE items SET post_ids = ? WHERE id = ?", (json.dumps(post_ids), item_id))
    return post_ids


def _delivery_chat(app):
    return app.cfg.telegram.delivery_chat


def _expired(row, now):
    if not row["expires_at"]:
        return False
    moment = datetime.fromisoformat(row["expires_at"])
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)) <= now


# --- media state -------------------------------------------------------------

def _delete_file(app, path):
    """Delete a local copy unless another row still has to send it."""
    if path and not _one(app, "SELECT 1 FROM media WHERE path = ? AND state IN ('new', 'ready')",
                         path):
        Path(path).unlink(missing_ok=True)


def _close(app, rows, state):
    """Set media rows to a final state and delete their local copies."""
    for row in rows:
        _write(app, "UPDATE media SET state = ? WHERE id = ?", state, row["id"])
        _delete_file(app, row["path"])


def _discard(app, rows):
    """Mark media that will never be posted."""
    _close(app, [r for r in rows if r["state"] in ("new", "ready")], "ignored")


def _failed(app, rows):
    for row in rows:
        _write(app, "UPDATE media SET attempts = attempts + 1 WHERE id = ?", row["id"])
        if row["attempts"] + 1 >= MAX_ATTEMPTS:
            _close(app, [row], "skipped")


def _dedupe(app, item_id, rows):
    """(rows to send, {file_id: duplicate rows}); files already posted are marked posted."""
    posted = {r["file_id"] for r in _media(app, item_id) if r["state"] == "posted"}
    send, twins = [], {}
    for row in rows:
        if row["file_id"] in posted:
            _close(app, [row], "posted")
        elif row["file_id"] in twins:
            twins[row["file_id"]].append(row)
        else:
            twins[row["file_id"]] = []
            send.append(row)
    return send, twins


# --- text --------------------------------------------------------------------

def _plain(text):
    return [[(line, None)] for line in text.strip().splitlines()]


def _units(text):
    """Length as Telegram counts it: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _length(lines):
    """Visible length, including line breaks."""
    return sum(_units(t) for line in lines for t, _ in line) + max(len(lines) - 1, 0)


def _wrap(line, limit):
    """Split an over-long line at spaces, or inside a word if necessary."""
    if _length([line]) <= limit:
        yield line
        return
    part, used = [], 0
    for text, url in line:
        for word in re.findall(r"\s+|\S+", text):
            for piece in [word] if _units(word) <= limit else word:
                if used + _units(piece) > limit:
                    yield part
                    part, used = [], 0
                part.append((piece, url))
                used += _units(piece)
    yield part


def _split(lines, limit):
    """Chunks of at most `limit` visible characters, broken at line breaks."""
    chunks = [[]]
    for line in lines:
        for part in _wrap(line, limit):
            if chunks[-1] and _length([*chunks[-1], part]) > limit:
                chunks.append([])
            chunks[-1].append(part)
    return [c for c in chunks if any(t.strip() for line in c for t, _ in line)]


def _render(lines):
    def segment(text, url):
        escaped = html.escape(text, quote=False)
        return f'<a href="{html.escape(url)}">{escaped}</a>' if url else escaped

    return "\n".join("".join(segment(*s) for s in line) for line in lines).strip()


def _host(url):
    """Host of an http(s) URL, else None. Other URLs are never linked."""
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError, AttributeError):
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return parts.hostname.removeprefix("www.")


def _source(app, message):
    """(title, link); title only if there is no link or the message is deleted."""
    row = _one(app, "SELECT title FROM sources WHERE chat_id = ?", message["chat_id"])
    linked = message["deleted_at"] is None and _host(message["link"])
    return " ".join(row["title"].split()), message["link"] if linked else None


def _source_line(app, messages):
    """One entry per source: its first linkable message, else the title alone."""
    found = {}
    for message in messages:
        if message["chat_id"] not in found or not found[message["chat_id"]][1]:
            found[message["chat_id"]] = _source(app, message)
    line = []
    for source in found.values():
        line += [(" · ", None), source]
    return line[1:]


def _warnings(app, verdict, note, note_links, chat_ids):
    if verdict == "fake":
        line = [("⚠️ Fake: " + " ".join((note or "").split()), None)]
        for url in json.loads(note_links or "[]"):
            if host := _host(url):
                line += [(" ", None), (host, url)]
        return [line]
    if verdict == "unverified" and any(
            app.source_cfg(c).report_unverified for c in set(chat_ids)):
        return [[("Not confirmed.", None)]]
    return []


def _item_text(item, messages):
    if item["summary"]:
        return item["summary"]
    texts = [m for m in messages if m["text"].strip()]
    if not texts:
        return ""
    if item["group_chat_id"] is None:
        return max(texts, key=lambda m: len(m["text"]))["text"]
    return "\n".join(f"{m['author']}: {m['text']}" if m["author"] else m["text"] for m in texts)


def _item_frame(app, item, messages, media):
    """(header, footer) of an item post: everything except <text>."""
    header = [[("#" + item["topic"], None)]]
    header += _warnings(app, item["verdict"], item["note"], item["note_links"],
                        [m["chat_id"] for m in messages])
    footer = []
    if any(f["state"] == "skipped" and not f["removed"] for f in media):
        footer.append([("Media not attached.", None)])
    footer.append(_source_line(app, messages))
    return header, footer


def _sentences(text):
    return [s for s in (" ".join(p.split()) for p in SENTENCE_BREAK.split(text)) if s]


def _diff(old, new):
    """(removed, added); the full texts if more than half of the sentences differ."""
    a, b = _sentences(old), _sentences(new)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if matcher.ratio() < 0.5:
        return old.strip(), new.strip()
    changed = [op for op in matcher.get_opcodes() if op[0] != "equal"]
    removed = " ".join(s for _, i, j, _, _ in changed for s in a[i:j])
    added = " ".join(s for _, _, _, i, j in changed for s in b[i:j])
    return removed, added


def _alert(app, change, message, chat_ids):
    deleted = change["kind"] == "delete"
    description = " ".join((change["description"] or "").split())
    head = "🗑 Deleted" if deleted else "✏️ Edited" + (f": {description}" if description else "")
    lines = [[(head, None)]]
    lines += _warnings(app, change["verdict"], change["note"], change["note_links"], chat_ids)
    if deleted:
        lines += _plain(change["old_text"])
    else:
        was, now = _diff(change["old_text"], change["new_text"] or "")
        lines += _plain(f"Was: {was}") if was else []
        lines += _plain(f"Now: {now}") if now else []
    lines.append([_source(app, message)])
    return lines


# --- sending -----------------------------------------------------------------

async def _input_media(app, row):
    """Upload a local copy and describe it as the same kind as in the source."""
    kind, meta, path = row["kind"], json.loads(row["meta"]), Path(row["path"])
    name = meta.get("file_name") or path.name
    if kind == "photo":
        if not name.lower().endswith((".jpg", ".jpeg", ".png")):
            name += ".jpg"
        return types.InputMediaUploadedPhoto(
            await app.bot.upload_file(str(path), file_name=name))

    mime = (FIXED_MIME.get(kind) or mimetypes.guess_type(name)[0]
            or mimetypes.guess_type(path.name)[0]
            or DEFAULT_MIME.get(kind, "application/octet-stream"))
    duration = meta.get("duration") or 0
    width, height = int(meta.get("width") or 0), int(meta.get("height") or 0)
    video_sticker = kind == "sticker" and mime == "video/webm"

    attributes = [types.DocumentAttributeFilename(name)]
    if kind in ("video", "video_note", "gif") or video_sticker:
        attributes.append(types.DocumentAttributeVideo(
            duration, width, height, round_message=kind == "video_note" or None,
            supports_streaming=kind == "video" or None))
    if kind == "gif":
        attributes.append(types.DocumentAttributeAnimated())
    elif kind in ("audio", "voice"):
        attributes.append(types.DocumentAttributeAudio(int(duration), voice=kind == "voice" or None))
    elif kind == "sticker":
        attributes.append(types.DocumentAttributeSticker("", types.InputStickerSetEmpty()))
        if width and height and not video_sticker:
            attributes.append(types.DocumentAttributeImageSize(width, height))

    return types.InputMediaUploadedDocument(
        await app.bot.upload_file(str(path), file_name=name), mime, attributes,
        force_file=kind == "file" or None,
        nosound_video=kind in ("video", "video_note") or None)


def _albums(files):
    """Group (row, media) pairs into send calls, ordered by each group's first file."""
    units, current = [], {}
    for pair in files:
        group = ALBUMS.get(pair[0]["kind"])
        unit = current.get(group)
        if unit is None or len(unit) == ALBUM_SIZE:
            unit = []
            units.append(unit)
            if group:
                current[group] = unit
        unit.append(pair)
    return units


async def _call(app, lines, unit, reply_to):
    """One Telegram send: a text message, a file or an album. Returns the new ids."""
    chat = _delivery_chat(app)
    if not unit:
        message = await app.bot.send_message(
            chat, _render(lines), parse_mode="html", link_preview=False, reply_to=reply_to)
        return [message.id]
    files = [media for _, media in unit]
    sent = await app.bot.send_file(
        chat, files if len(files) > 1 else files[0],
        caption=_render(lines), parse_mode="html", reply_to=reply_to)
    return [m.id for m in (sent if isinstance(sent, list) else [sent])]


async def _replying(send, reply_to):
    """send(reply_to); without a reply if that message no longer exists in the chat."""
    try:
        return await send(reply_to)
    except errors.RPCError as error:
        gone = (isinstance(error, errors.MsgIdInvalidError)
                or error.message == "REPLY_MESSAGE_ID_INVALID")
        if reply_to is None or not gone:
            raise
        return await send(None)


async def _publish(app, item_id, lines, files, twins, on_sent, reply_to=None, thread=True):
    """Send `lines` with the media rows `files`; on_sent(ids) records each successful call.

    A failure of the first call is raised. Later failures are logged, so that a post
    that has started is never sent twice. With `thread`, later calls reply to the first.
    """
    uploaded = []
    for row in files:
        try:
            uploaded.append((row, await _input_media(app, row)))
        except Exception:
            log.warning("media %s: upload failed", row["id"], exc_info=True)
            _failed(app, [row])
    if files and not uploaded:
        return  # send nothing until a file uploads or all are skipped

    units = _albums(uploaded)
    captioned = (bool(units) and units[0][0][0]["kind"] not in NO_CAPTION
                 and _length(lines) <= CAPTION_LIMIT)
    calls = [] if captioned else [(chunk, []) for chunk in _split(lines, TEXT_LIMIT)]
    calls += [(lines if captioned and n == 0 else [], unit) for n, unit in enumerate(units)]

    started = False
    for text, unit in calls:
        try:
            ids = await _replying(functools.partial(_call, app, text, unit), reply_to)
        except Exception:
            _failed(app, [row for row, _ in unit])
            if not started:
                raise
            log.exception("item %s: part of a post was not sent", item_id)
            continue
        if thread and not started:
            reply_to = ids[0]
        started = True
        on_sent(ids)
        for row, _ in unit:
            _close(app, [row, *twins[row["file_id"]]], "posted")


# --- public interface --------------------------------------------------------

async def check_delivery_chat(app):
    """Raise if delivery_chat cannot work."""
    chat_id = _delivery_chat(app)
    chat = await app.bot.get_entity(chat_id)
    if not (isinstance(chat, types.Channel) and chat.megagroup):
        raise RuntimeError(
            "delivery_chat must be a supergroup. Set 'Chat history for new members' to "
            "'Visible' to convert a basic group, then use the new chat id.")
    if chat.forum:
        raise RuntimeError("delivery_chat must have Topics switched off")
    rights = await app.bot.get_permissions(chat, "me")
    if not (rights.is_admin and rights.delete_messages):
        raise RuntimeError("the bot must be an administrator of delivery_chat "
                           "with the right to delete messages")
    await app.reader.read_position(chat_id)  # raises if the owner has no access


def caption_room(app, item_id):
    """1024 minus the visible length of the item post without <text>."""
    now = datetime.now(timezone.utc)
    item = _one(app, "SELECT * FROM items WHERE id = ?", item_id)
    messages = [m for m in _messages(app, item_id) if not _expired(m, now)]
    media = [f for f in _media(app, item_id) if not _expired(f, now)]
    header, footer = _item_frame(app, item, messages, media)
    return CAPTION_LIMIT - _length([*header, [], [], [], *footer])


async def deliver(app, item_id):
    """Post an open item once."""
    item = _one(app, "SELECT * FROM items WHERE id = ? AND status = 'open'", item_id)
    if item is None:
        return
    now = datetime.now(timezone.utc)
    media = _media(app, item_id)
    messages = [m for m in _messages(app, item_id) if not _expired(m, now)]
    if not messages:
        _discard(app, media)
        with app.db.transaction():
            app.db.execute("UPDATE messages SET status = 'dropped', item_id = NULL "
                           "WHERE item_id = ?", (item_id,))
            app.db.execute("DELETE FROM items WHERE id = ?", (item_id,))
        return

    _discard(app, [f for f in media if _expired(f, now)])
    media = [f for f in media if not _expired(f, now)]
    header, footer = _item_frame(app, item, messages, media)
    text = _plain(_item_text(item, messages))
    lines = [*header, *([[], *text] if text else []), [], *footer]
    files, twins = _dedupe(app, item_id, [
        f for f in media if f["state"] == "ready" and not f["removed"]])

    def record(ids):
        with app.db.transaction():
            post_ids = _add_post_ids(app, item_id, ids)
            app.db.execute("UPDATE items SET status = 'sent' WHERE id = ?", (item_id,))
            app.db.execute("UPDATE messages SET post_msg_id = ? WHERE item_id = ?",
                           (post_ids[-1], item_id))

    await _publish(app, item_id, lines, files, twins, record)


async def deliver_alert(app, change_id):
    """Reply to the item post with the alert for a kept change and its files."""
    change = _one(app, "SELECT * FROM changes WHERE id = ? AND status = 'kept'", change_id)
    if change is None:
        return
    message = _one(app, "SELECT * FROM messages WHERE id = ?", change["message_id"])
    item = _one(app, "SELECT * FROM items WHERE id = ? AND status = 'sent'", message["item_id"])
    if item is None:
        return
    now = datetime.now(timezone.utc)
    if _expired(message, now):  # expired content is never posted
        _write(app, "UPDATE changes SET status = 'ignored' WHERE id = ?", change_id)
        return

    item_id = item["id"]
    chat_ids = [m["chat_id"] for m in _messages(app, item_id) if not _expired(m, now)]
    changed = set(json.loads(change["added"])) | set(json.loads(change["removed"]))
    files, twins = _dedupe(app, item_id, [
        f for f in _media(app, item_id)
        if f["id"] in changed and f["state"] == "ready" and not _expired(f, now)])
    post_ids = json.loads(item["post_ids"])

    def record(ids):
        with app.db.transaction():
            _add_post_ids(app, item_id, ids)
            app.db.execute("UPDATE changes SET status = 'sent' WHERE id = ?", (change_id,))

    await _publish(app, item_id, _alert(app, change, message, chat_ids), files, twins, record,
                   reply_to=post_ids[0] if post_ids else None)


async def deliver_late(app, item_id):
    """Send media that became ready after the post and settle late duplicates."""
    item = _one(app, "SELECT * FROM items WHERE id = ? AND status = 'sent'", item_id)
    if item is None or _one(app, """
            SELECT 1 FROM changes c JOIN messages m ON m.id = c.message_id
            WHERE m.item_id = ? AND c.status IN ('new', 'kept')""", item_id):
        return
    now = datetime.now(timezone.utc)
    _discard(app, [f for f in _media(app, item_id) if _expired(f, now)])
    messages = _messages(app, item_id)
    media = _media(app, item_id)
    pending = [f for f in media if f["state"] == "ready" and not f["removed"]]
    owners = {f["message_id"] for f in pending}
    late = owners | {m["id"] for m in messages if m["post_msg_id"] is None}
    if any(f["state"] == "new" and not f["removed"] and f["message_id"] in late for f in media):
        return

    post_ids = json.loads(item["post_ids"])
    files, twins = _dedupe(app, item_id, pending)
    replies = []

    def record(ids):
        replies.extend(ids)
        with app.db.transaction():
            _add_post_ids(app, item_id, ids)

    if files:
        links = _source_line(app, [m for m in messages if m["id"] in owners])
        try:
            await _publish(app, item_id, [links], files, twins, record,
                           reply_to=post_ids[0] if post_ids else None, thread=False)
        except Exception:
            log.exception("item %s: late media not sent", item_id)

    waiting = {f["message_id"] for f in _media(app, item_id)
               if f["state"] == "ready" and not f["removed"]}
    mark = replies[-1] if replies else max(
        (m["post_msg_id"] for m in messages if m["post_msg_id"] is not None), default=None)
    if mark is None:
        return
    for message in messages:
        if message["post_msg_id"] is None and message["id"] not in waiting:
            _write(app, "UPDATE messages SET post_msg_id = ? WHERE id = ?", mark, message["id"])


async def sync_read(app):
    """Mark source messages read up to the first one whose post the owner has not read."""
    delivery = _delivery_chat(app)
    position = await app.reader.read_position(delivery) or 0
    now = datetime.now(timezone.utc)
    for source in _all(app, "SELECT chat_id, read_marked_id FROM sources WHERE chat_id != ?",
                       delivery):
        chat_id = source["chat_id"]
        unresolved = _all(app, """
            SELECT msg_id, expires_at FROM messages
            WHERE chat_id = ? AND status != 'dropped' AND deleted_at IS NULL
              AND (post_msg_id IS NULL OR post_msg_id > ?)
            ORDER BY msg_id""", chat_id, position)
        first = next((m["msg_id"] for m in unresolved if not _expired(m, now)), None)
        target = _one(app, """
            SELECT MAX(last_msg_id) AS id FROM messages
            WHERE chat_id = ? AND (? IS NULL OR msg_id < ?)""", chat_id, first, first)["id"]
        if target is None or target <= source["read_marked_id"]:
            continue
        try:
            await app.reader.mark_read(chat_id, target)
        except Exception:
            log.exception("source %s: mark_read failed", chat_id)
            continue
        _write(app, "UPDATE sources SET read_marked_id = ? WHERE chat_id = ?", target, chat_id)


async def expire(app):
    """Delete the posts and local files of items whose messages have all expired."""
    now = datetime.now(timezone.utc)
    items = _all(app, """
        SELECT id, post_ids FROM items i WHERE status = 'sent'
        AND NOT EXISTS (SELECT 1 FROM messages WHERE item_id = i.id AND expires_at IS NULL)""")
    for item in items:
        messages = _messages(app, item["id"])
        if not messages or not all(_expired(m, now) for m in messages):
            continue
        post_ids = json.loads(item["post_ids"])
        if post_ids:
            try:
                await app.bot.delete_messages(_delivery_chat(app), post_ids)
            except Exception:
                log.exception("item %s: expired posts not deleted", item["id"])
                continue
            _write(app, "UPDATE items SET post_ids = '[]' WHERE id = ?", item["id"])
        media = _media(app, item["id"])
        _discard(app, media)
        for row in media:
            _delete_file(app, row["path"])
