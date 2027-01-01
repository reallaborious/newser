# title: reader.py
# version: 0.1.1
"""Reads sources through the owner's Telegram account. Specification: reader.md."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, errors, functions, types, utils
from telethon.tl.custom.file import File

from .config import ConfigError

log = logging.getLogger(__name__)

FETCH_LIMIT = 200
CONTEXT_CHARS = 500
MAX_ATTEMPTS = 3
_FLOOD = (errors.FloodWaitError, errors.FloodPremiumWaitError)


class SourceRejected(ValueError):
    """The source cannot be read."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


# --- sources ---------------------------------------------------------------

def _parse_source(source: str) -> int | str:
    """Returns a numeric chat id or a lower-case username."""
    if re.fullmatch(r"-?\d+", source):
        return int(source)
    username, is_invite = utils.parse_username(source)
    if is_invite or not username:
        raise SourceRejected("not @username, https://t.me/<name> or a numeric chat id")
    return username


def _usernames(entity) -> list[str]:
    names = [getattr(entity, "username", None)]
    names += [u.username for u in getattr(entity, "usernames", None) or [] if u.active]
    return [name for name in names if name]


def _link(chat_id: int, chat, msg_id: int) -> str | None:
    real_id, peer_type = utils.resolve_id(chat_id)
    if peer_type is not types.PeerChannel:
        return None  # basic group
    names = _usernames(chat)
    return f"https://t.me/{names[0] if names else f'c/{real_id}'}/{msg_id}"


# --- message content -------------------------------------------------------

def _one_line(value) -> str:
    """Collapses whitespace. Accepts str or TextWithEntities."""
    return " ".join(str(getattr(value, "text", value) or "").split())


def _point(geo) -> str:
    return f"{geo.lat:.6f}, {geo.long:.6f}" if isinstance(geo, types.GeoPoint) else ""


def _extra_line(media) -> str:
    """One line for content without a file. Vote counts and live positions are
    left out: they change constantly and would raise edit alerts."""
    if isinstance(media, types.MessageMediaPoll):
        options = "; ".join(_one_line(a.text) for a in media.poll.answers)
        return f"Poll: {_one_line(media.poll.question)} (options: {options})"
    if isinstance(media, types.MessageMediaVenue):
        parts = (_one_line(media.title), _one_line(media.address), _point(media.geo))
        return "Venue: " + ", ".join(p for p in parts if p)
    if isinstance(media, types.MessageMediaGeoLive):
        return "Live location"
    if isinstance(media, types.MessageMediaGeo):
        return f"Location: {_point(media.geo)}"
    if isinstance(media, types.MessageMediaContact):
        name = _one_line(f"{media.first_name} {media.last_name}")
        return f"Contact: {name} {media.phone_number}"
    if isinstance(media, types.MessageMediaDice):
        return f"Dice: {media.emoticon} {media.value}"
    return ""


def _text(msg) -> str:
    return "\n".join(filter(None, (msg.raw_text, _extra_line(msg.media))))


def _combined(msgs) -> str:
    """Text of a message or album; msgs must be ordered by id."""
    return "\n".join(filter(None, map(_text, msgs)))


def _file(msg):
    """(kind, Photo or Document) if the message carries a file, else None.
    A link preview is MessageMediaWebPage, so it never counts."""
    media = msg.media
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        return "photo", media.photo
    if not (isinstance(media, types.MessageMediaDocument)
            and isinstance(media.document, types.Document)):
        return None
    attrs = {type(a): a for a in media.document.attributes}
    video = attrs.get(types.DocumentAttributeVideo)
    audio = attrs.get(types.DocumentAttributeAudio)
    if types.DocumentAttributeSticker in attrs:
        kind = "sticker"
    elif types.DocumentAttributeAnimated in attrs:
        kind = "gif"
    elif video and video.round_message:
        kind = "video_note"
    elif audio and audio.voice:
        kind = "voice"
    elif video:
        kind = "video"
    elif audio:
        kind = "audio"
    else:
        kind = "file"
    return kind, media.document


def _meta(file) -> str:
    info = File(file)
    return json.dumps({"size": info.size, "file_name": info.name, "duration": info.duration,
                       "width": info.width, "height": info.height})


def _extension(file) -> str:
    """Only the extension of the sender-chosen file name is used, and only if it
    is alphanumeric, so the name cannot change the download path."""
    info = File(file)
    extension = Path(info.name or "").suffix or info.ext
    return extension if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", extension) else ""


# --- replies and authors (group chats) -------------------------------------

def _reply_id(msg, chat_id: int) -> int | None:
    """Id of the replied-to message, if it is in the same chat."""
    header = msg.reply_to
    if not isinstance(header, types.MessageReplyHeader):
        return None
    if header.reply_to_peer_id and utils.get_peer_id(header.reply_to_peer_id) != chat_id:
        return None
    return header.reply_to_msg_id


def _context(group, chat_id: int, texts: dict) -> str | None:
    for msg in group:
        if isinstance(msg.reply_to, types.MessageReplyHeader):
            text = texts.get(_reply_id(msg, chat_id)) or msg.reply_to.quote_text or ""
            return text[:CONTEXT_CHARS] or None
    return None


async def _author(msg) -> str | None:
    sender = msg.sender or await msg.get_sender()
    return utils.get_display_name(sender) or msg.post_author or None


class Reader:
    def __init__(self, app, client=None):
        self.app = app
        self.data_dir = app.cfg.data_dir
        self.client = client if client is not None else self._new_client()
        self._flood_until: dict[int | str, float] = {}

    def _new_client(self) -> TelegramClient:
        # The session file gives full access to the account: owner-only.
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        session = self.data_dir / "user.session"
        try:
            with os.fdopen(os.open(session, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
                                   | os.O_NONBLOCK, 0o600), "wb") as file:
                status = os.fstat(file.fileno())
                if not stat.S_ISREG(status.st_mode) or status.st_uid != os.geteuid():
                    raise ConfigError("user.session must be a regular file owned by the current user")
                os.fchmod(file.fileno(), 0o600)
        except OSError:
            raise ConfigError("cannot securely open user.session") from None
        telegram = self.app.cfg.telegram
        return TelegramClient(
            str(session), telegram.api_id, telegram.api_hash,
            connection_retries=None,     # keep reconnecting after a network outage
            receive_updates=False,       # no event handlers in version 1
            raise_last_call_error=True)  # else server errors become ValueError ("rejected")

    # --- connection --------------------------------------------------------

    async def start(self):
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise ConfigError("not logged in: run `python -m newser login`")
        await self._check_account()
        await self.client.get_dialogs()  # caches entities, so numeric ids resolve

    async def _check_account(self):
        user = await self.client.get_me()
        if user is None or user.bot:
            raise ConfigError("user.session must be authenticated as a Telegram user")

    async def stop(self):
        await self.client.disconnect()

    async def login(self):
        def phone() -> str:
            number = input("Phone number of your account (international format): ").strip()
            if ":" in number:  # Telethon would sign in as a bot
                raise ValueError("enter the owner's phone number, not a bot token")
            return number

        await self.client.start(phone=phone)
        await self._check_account()

    # --- sources -----------------------------------------------------------

    async def resolve(self, source: str) -> int:
        source = str(source).strip()
        self._check_flood(source)
        try:
            entity = await self._entity(_parse_source(source))
            chat_id = utils.get_peer_id(entity)
            if reason := self._rejection(entity, chat_id):
                raise SourceRejected(reason)
            await self._upsert_source(chat_id, entity)
        except _FLOOD as error:
            self._flood(source, error)
            raise
        except (ValueError, errors.ChannelPrivateError, errors.UsernameInvalidError) as error:
            log.warning("source %s rejected: %s", source, error)
            raise SourceRejected(f"{source}: {error}") from error
        return chat_id

    async def _entity(self, ref: int | str):
        if isinstance(ref, str):
            # get_input_entity uses the session cache first. That avoids
            # ResolveUsername, which Telegram rate-limits severely.
            entity = await self.client.get_entity(await self.client.get_input_entity(ref))
            if ref in (name.lower() for name in _usernames(entity)):
                return entity
            return await self.client.get_entity(ref)  # the username has moved
        try:
            return await self.client.get_entity(ref)
        except ValueError:
            await self.client.get_dialogs()  # joined after start()
            return await self.client.get_entity(ref)

    def _rejection(self, entity, chat_id: int) -> str | None:
        if isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
            return "the owner is not a member"
        if not isinstance(entity, (types.Chat, types.Channel)):
            return "not a channel or group chat"
        if getattr(entity, "deactivated", False):
            return "upgraded to a supergroup; use the supergroup's id"
        if entity.left:
            return "the owner is not a member"
        if getattr(entity, "forum", False):
            return "forum supergroups are not supported"
        if str(chat_id) == str(self.app.cfg.telegram.delivery_chat):
            return "it is the delivery chat"
        return None

    async def _upsert_source(self, chat_id: int, entity):
        db = self.app.db
        last_id = 0
        if not db.execute("SELECT 1 FROM sources WHERE chat_id = ?", (chat_id,)).fetchone():
            latest = await self.client.get_messages(entity, limit=1)  # skip the backlog
            last_id = latest[0].id if latest else 0
        is_group = isinstance(entity, types.Chat) or not entity.broadcast
        with db.transaction():
            db.execute("INSERT OR IGNORE INTO sources (chat_id, title, is_group, last_fetched_id) "
                       "VALUES (?, ?, ?, ?)", (chat_id, entity.title, is_group, last_id))
            db.execute("UPDATE sources SET title = ?, is_group = ? WHERE chat_id = ?",
                       (entity.title, is_group, chat_id))

    # --- fetch -------------------------------------------------------------

    async def fetch(self, chat_id: int) -> int:
        if self._blocked(chat_id):
            return 0
        source = self.app.db.execute(
            "SELECT is_group, last_fetched_id FROM sources WHERE chat_id = ?", (chat_id,)).fetchone()
        if source is None:
            raise ValueError(f"unknown source {chat_id}: call resolve() first")
        is_group, last_id = source
        cfg = self.app.source_cfg(chat_id)
        started = _now()
        stored = 0
        try:
            try:
                stored += await self._recheck(chat_id, cfg)
            except _FLOOD:
                raise
            except (errors.RPCError, OSError) as error:  # never read as a deletion
                log.warning("re-read of chat %s failed: %s", chat_id, error)
            stored += await self._fetch_new(
                chat_id, bool(is_group), last_id, cfg.no_media, started)
        except _FLOOD as error:
            self._flood(chat_id, error)
        return stored

    async def _recheck(self, chat_id: int, cfg) -> int:
        db = self.app.db
        window = cfg.recheck_window
        rows = db.execute(
            "SELECT id, msg_ids, text, expires_at FROM messages WHERE chat_id = ? "
            "AND status != 'dropped' AND deleted_at IS NULL AND posted_at >= ? ORDER BY msg_id",
            (chat_id, _iso(_now() - window))).fetchall()
        if not rows:
            return 0
        ids = [i for row in rows for i in json.loads(row[1])]
        result = await self.client.get_messages(chat_id, ids=ids)
        # Matched by id, not by position: Telegram may omit entries.
        present = {m.id: m for m in result if m is not None}
        changes = 0
        with db.transaction():
            for message_id, msg_ids, old_text, expires_at in rows:
                msg_ids = json.loads(msg_ids)
                msgs = [present[i] for i in msg_ids if i in present]
                changes += self._compare(
                    message_id, msg_ids, msgs, old_text, expires_at, cfg.no_media)
        return changes

    def _compare(self, message_id, msg_ids, msgs, old_text, expires_at, no_media) -> int:
        """Stores the difference between a row and what is on Telegram now."""
        db = self.app.db
        now = _now()
        expired = expires_at is not None and datetime.fromisoformat(expires_at) <= now
        if not msgs:
            db.execute("UPDATE messages SET deleted_at = ? WHERE id = ?", (_iso(now), message_id))
            if expired:
                return 0
            db.execute("INSERT INTO changes (message_id, kind, old_text, detected_at) "
                       "VALUES (?, 'delete', ?, ?)", (message_id, old_text, _iso(now)))
            return 1
        if expired and len(msgs) < len(msg_ids):
            return 0  # an album in the middle of auto-deletion
        stored = db.execute("SELECT id, file_id FROM media WHERE message_id = ? AND removed = 0",
                            (message_id,)).fetchall()
        stored_ids = {file_id for _, file_id in stored}
        current = [(msg, found[1].id) for msg in msgs if (found := _file(msg))]
        current_ids = {file_id for _, file_id in current}
        new_text = _combined(msgs)
        if new_text == old_text and current_ids == stored_ids:
            return 0
        removed = [media_id for media_id, file_id in stored if file_id not in current_ids]
        added = [self._add_media(message_id, msg, no_media)
                 for msg, file_id in current if file_id not in stored_ids]
        for media_id in removed:
            db.execute("UPDATE media SET removed = 1 WHERE id = ?", (media_id,))
        db.execute("UPDATE messages SET text = ? WHERE id = ?", (new_text, message_id))
        db.execute(
            "INSERT INTO changes (message_id, kind, old_text, new_text, added, removed, detected_at) "
            "VALUES (?, 'edit', ?, ?, ?, ?, ?)",
            (message_id, old_text, new_text, json.dumps(added), json.dumps(removed), _iso(now)))
        return 1

    async def _fetch_new(self, chat_id, is_group, last_id, no_media, started) -> int:
        received = [m async for m in self.client.iter_messages(
            chat_id, min_id=last_id, reverse=True, limit=FETCH_LIMIT)]
        complete = len(received) < FETCH_LIMIT
        batch = [m for m in received if m.id > last_id]
        if batch and not complete and batch[-1].grouped_id:
            cut = min(m.id for m in batch if m.grouped_id == batch[-1].grouped_id)
            batch = [m for m in batch if m.id < cut]  # whole album goes to the next fetch
        if batch:
            last_id = batch[-1].id

        albums: dict = {}
        for msg in batch:
            if msg.action is None and not msg.out:  # no service messages, none of the owner's
                albums.setdefault(msg.grouped_id or f"single {msg.id}", []).append(msg)
        groups = list(albums.values())

        rows = []
        if groups:
            chat = groups[0][0].chat or await self.client.get_entity(chat_id)
            texts = await self._reply_texts(chat_id, groups) if is_group else {}
            for group in groups:
                author = context = None
                if is_group:
                    author = await _author(group[0])
                    context = _context(group, chat_id, texts)
                rows.append((group, author, context, _link(chat_id, chat, group[0].id)))

        db = self.app.db
        with db.transaction():
            for row in rows:
                self._insert(chat_id, *row, no_media)
            db.execute("UPDATE sources SET last_fetched_id = ?, "
                       "last_fetch_at = coalesce(?, last_fetch_at) WHERE chat_id = ?",
                       (last_id, _iso(started) if complete else None, chat_id))
        return len(rows)

    async def _reply_texts(self, chat_id: int, groups) -> dict[int, str]:
        texts = {m.id: _combined(group) for group in groups for m in group}
        wanted = {i for group in groups for m in group
                  if (i := _reply_id(m, chat_id)) and i not in texts}
        if wanted:  # one request for all, not one per reply
            for msg in await self.client.get_messages(chat_id, ids=sorted(wanted)):
                if msg is not None:
                    texts[msg.id] = _text(msg)
        return texts

    def _insert(self, chat_id, group, author, context, link, no_media):
        first, ids = group[0], [m.id for m in group]
        expires = None
        if first.ttl_period:
            expires = _iso(first.date + timedelta(seconds=first.ttl_period))
        message_id = self.app.db.execute(
            "INSERT INTO messages (chat_id, msg_id, last_msg_id, msg_ids, posted_at, expires_at, "
            "author, text, context, link) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, ids[0], ids[-1], json.dumps(ids), _iso(first.date), expires,
             author, _combined(group), context, link)).lastrowid
        for msg in group:
            self._add_media(message_id, msg, no_media)

    def _add_media(self, message_id: int, msg, no_media: bool) -> int | None:
        if not (found := _file(msg)):
            return None
        kind, file = found
        return self.app.db.execute(
            "INSERT INTO media (message_id, msg_id, file_id, kind, meta, state) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, msg.id, file.id, kind, _meta(file),
             "ignored" if no_media else "new")).lastrowid

    # --- downloads ---------------------------------------------------------

    async def download_pending(self, chat_id: int):
        if self._blocked(chat_id):
            return
        rows = self.app.db.execute(
            "SELECT media.id, media.msg_id, media.file_id, "
            "media.removed OR messages.deleted_at IS NOT NULL "
            "FROM media JOIN messages ON messages.id = media.message_id "
            "WHERE messages.chat_id = ? AND messages.status IN ('kept', 'sorted') "
            "AND media.state = 'new' ORDER BY media.id", (chat_id,)).fetchall()
        no_media = self.app.source_cfg(chat_id).no_media
        wanted = []
        for media_id, msg_id, file_id, gone in rows:
            if no_media:  # switched on after the fetch
                self._set_state(media_id, "ignored")
            elif gone:
                self._set_state(media_id, "skipped")
            else:
                wanted.append((media_id, msg_id, file_id))
        if not wanted:
            return
        try:
            chat = await self.client.get_entity(chat_id)
            result = await self.client.get_messages(chat_id, ids=[w[1] for w in wanted])
            present = {m.id: m for m in result if m is not None}
            for media_id, msg_id, file_id in wanted:
                await self._download(chat_id, chat, present.get(msg_id), media_id, file_id)
        except _FLOOD as error:
            self._flood(chat_id, error)

    def _set_state(self, media_id: int, state: str):
        self.app.db.execute("UPDATE media SET state = ? WHERE id = ?", (state, media_id))

    async def _download(self, chat_id, chat, msg, media_id, file_id):
        found = _file(msg) if msg else None
        if (not found or found[1].id != file_id             # deleted or replaced
                or chat.noforwards or msg.noforwards        # protected content
                or getattr(msg.media, "ttl_seconds", None)  # view-once
                or (File(found[1]).size or 0) > self.app.cfg.max_media_mb * 1024 * 1024):
            self._set_state(media_id, "skipped")
            return

        root = self.data_dir / "media"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)  # keeps everything below private
        folder = root / str(chat_id)
        folder.mkdir(mode=0o700, exist_ok=True)
        target = folder / f"{msg.id}_{file_id}{_extension(found[1])}"
        part = folder / f"{target.name}.part"
        db = self.app.db
        try:
            if await self.client.download_media(msg, file=str(part)) is None:
                raise OSError("Telegram returned no file")
            part.replace(target)
        except _FLOOD:
            raise  # not a failed attempt
        except Exception:
            log.warning("download of media %s failed", media_id, exc_info=True)
            db.execute("UPDATE media SET attempts = attempts + 1, state = CASE "
                       "WHEN attempts + 1 >= ? THEN 'skipped' ELSE state END WHERE id = ?",
                       (MAX_ATTEMPTS, media_id))
        else:
            db.execute("UPDATE media SET state = 'ready', path = ? WHERE id = ?",
                       (str(target), media_id))
        finally:
            part.unlink(missing_ok=True)

    # --- read marks --------------------------------------------------------

    async def read_position(self, chat_id: int) -> int:
        self._check_flood(chat_id)
        try:
            peer = await self.client.get_input_entity(chat_id)
            result = await self.client(functions.messages.GetPeerDialogsRequest(
                peers=[types.InputDialogPeer(peer)]))
        except _FLOOD as error:
            self._flood(chat_id, error)
            raise
        return result.dialogs[0].read_inbox_max_id

    async def mark_read(self, chat_id: int, max_id: int):
        if max_id <= 0:  # Telegram reads max_id=0 as "mark the whole chat read"
            return
        self._check_flood(chat_id)
        try:
            await self.client.send_read_acknowledge(chat_id, max_id=max_id)
        except _FLOOD as error:
            self._flood(chat_id, error)
            raise

    # --- flood waits -------------------------------------------------------
    # Telethon sleeps through waits up to flood_sleep_threshold itself and
    # raises for longer ones.

    def _blocked(self, key: int | str) -> int:
        """Seconds left of a flood wait for a source, or 0."""
        return max(0, math.ceil(self._flood_until.get(key, 0) - time.monotonic()))

    def _flood(self, key: int | str, error):
        self._flood_until[key] = time.monotonic() + error.seconds
        log.warning("flood wait of %s s for %s; no requests for it until then", error.seconds, key)

    def _check_flood(self, key: int | str):
        """For callers that must not mistake a skipped request for success."""
        if seconds := self._blocked(key):
            raise errors.FloodWaitError(None, capture=seconds)
