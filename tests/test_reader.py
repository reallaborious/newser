# title: test_reader.py
# version: 0.1.1
"""Acceptance checks of reader.md, with a fake Telethon client."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon import errors, types, utils

from newser.db import Database
from newser.reader import Reader

def channel(**kwargs):
    fields = dict(id=1234, title="News", photo=types.ChatPhotoEmpty(), date=None,
                  broadcast=True, username="news", left=False, noforwards=False)
    return types.Channel(**{**fields, **kwargs})


def photo(file_id):
    size = types.PhotoSize("x", 800, 600, 1000)
    return types.MessageMediaPhoto(photo=types.Photo(
        id=file_id, access_hash=0, file_reference=b"", date=None, sizes=[size], dc_id=1))


def message(msg_id, text="", **kwargs):
    fields = dict(id=msg_id, raw_text=text, date=datetime.now(timezone.utc), media=None,
                  action=None, out=False, grouped_id=None, ttl_period=None, reply_to=None,
                  noforwards=False, sender=None, chat=None, post_author=None)
    return SimpleNamespace(**{**fields, **kwargs})


class FakeClient:
    def __init__(self, entity):
        self.entity, self.history = entity, {}
        self.error = None
        self.read_acks, self.downloads = [], []

    def add(self, *messages):
        self.history.update({m.id: m for m in messages})

    async def get_input_entity(self, ref):
        return ref

    async def get_entity(self, ref):
        return self.entity

    async def get_messages(self, chat, ids=None, limit=None):
        if self.error:
            raise self.error
        if ids is None:
            return [self.history[i] for i in sorted(self.history, reverse=True)][:limit]
        return [self.history.get(i) for i in ids]

    async def iter_messages(self, chat, min_id, reverse, limit):
        for msg_id in sorted(i for i in self.history if i > min_id)[:limit]:
            yield self.history[msg_id]

    async def download_media(self, msg, file):
        self.downloads.append(msg.id)
        Path(file).write_bytes(b"data")
        return file

    async def send_read_acknowledge(self, chat, max_id):
        self.read_acks.append(max_id)


class Env:
    def __init__(self, tmp_path, entity=None, **settings):
        self.entity = entity or channel()
        self.db = Database(":memory:")
        self.settings = {"no_media": False, "recheck_window": timedelta(hours=48), **settings}
        cfg = SimpleNamespace(data_dir=tmp_path, max_media_mb=2000,
                              telegram=SimpleNamespace(delivery_chat=-1009999999999))
        app = SimpleNamespace(cfg=cfg, db=self.db,
                              source_cfg=lambda chat_id: SimpleNamespace(**self.settings))
        self.client = FakeClient(self.entity)
        self.reader = Reader(app, client=self.client)
        self.chat_id = utils.get_peer_id(self.entity)

    def resolve(self):
        return asyncio.run(self.reader.resolve("@news"))

    def fetch(self):
        return asyncio.run(self.reader.fetch(self.chat_id))

    def download(self):
        self.db.execute("UPDATE messages SET status = 'kept' WHERE status = 'new'")
        asyncio.run(self.reader.download_pending(self.chat_id))

    def rows(self, sql):
        return [tuple(row) for row in self.db.execute(sql).fetchall()]


def ready(tmp_path, *messages, **kwargs):
    """A resolved source with `messages` posted after it was added."""
    env = Env(tmp_path, **kwargs)
    env.resolve()
    env.client.add(*messages)
    env.fetch()
    return env


def test_first_fetch_of_new_source_stores_nothing(tmp_path):
    env = Env(tmp_path)
    env.client.add(message(5, "backlog"))
    env.resolve()
    assert env.fetch() == 0
    assert env.rows("SELECT * FROM messages") == []
    assert env.rows("SELECT last_fetched_id, is_group FROM sources") == [(5, 0)]


def test_album_is_one_message(tmp_path):
    env = ready(tmp_path, *[message(i, "caption" if i == 2 else "", grouped_id=7, media=photo(i))
                            for i in (1, 2, 3)])
    assert env.rows("SELECT msg_id, last_msg_id, text, link FROM messages") == [
        (1, 3, "caption", "https://t.me/news/1")]
    assert len(env.rows("SELECT * FROM media")) == 3


def test_edit_is_one_change(tmp_path):
    env = ready(tmp_path, message(1, "old", media=photo(10)))
    env.client.history[1].raw_text = "new"
    env.client.history[1].media = photo(11)
    assert env.fetch() == 1
    assert env.rows("SELECT kind, old_text, new_text, added, removed FROM changes") == [
        ("edit", "old", "new", "[2]", "[1]")]
    assert env.rows("SELECT file_id, removed FROM media") == [(10, 1), (11, 0)]
    assert env.fetch() == 0


def test_deletion_is_one_change_and_failure_is_none(tmp_path):
    env = ready(tmp_path, message(1, "text"))
    env.client.error = ConnectionError("down")
    assert env.fetch() == 0
    assert env.rows("SELECT * FROM changes") == []
    env.client.error = None
    del env.client.history[1]
    assert env.fetch() == 1
    assert env.fetch() == 0
    assert env.rows("SELECT kind, old_text, new_text FROM changes") == [("delete", "text", None)]


def test_expired_message_gives_no_change(tmp_path):
    posted = datetime.now(timezone.utc) - timedelta(hours=2)
    env = ready(tmp_path, message(1, "text", date=posted, ttl_period=3600))
    del env.client.history[1]
    assert env.fetch() == 0
    assert env.rows("SELECT * FROM changes") == []
    assert env.rows("SELECT deleted_at IS NOT NULL FROM messages") == [(1,)]


def test_unchanged_fetch_stores_nothing_and_never_reads(tmp_path):
    env = ready(tmp_path, message(1, "text"))
    before = env.db.connection.total_changes
    assert env.fetch() == 0
    assert env.db.connection.total_changes - before == 1  # the sources row only (last_fetch_at)
    assert env.client.read_acks == []


def test_no_media_downloads_nothing(tmp_path):
    env = ready(tmp_path, message(1, "text", media=photo(10)), no_media=True)
    env.download()
    assert env.client.downloads == []
    assert env.rows("SELECT state FROM media") == [("ignored",)]


def test_download_and_protected_content(tmp_path):
    env = ready(tmp_path, message(1, media=photo(10)), message(2, media=photo(20), noforwards=True))
    env.download()
    assert env.rows("SELECT state FROM media") == [("ready",), ("skipped",)]
    path = Path(env.rows("SELECT path FROM media")[0][0])
    assert path == tmp_path / "media" / str(env.chat_id) / "1_10.jpg"
    assert path.read_bytes() == b"data"
    assert (tmp_path / "media").stat().st_mode & 0o777 == 0o700
    assert env.client.downloads == [1]


def test_three_failed_downloads_skip(tmp_path):
    env = ready(tmp_path, message(1, media=photo(10)))

    async def fail(msg, file):
        Path(file).write_bytes(b"half")
        raise OSError("broken")

    env.client.download_media = fail
    for _ in range(3):
        env.download()
    assert env.rows("SELECT state, attempts FROM media") == [("skipped", 3)]
    assert list((tmp_path / "media").rglob("*.part")) == []


def test_album_cut_by_the_limit_waits_for_the_next_fetch(tmp_path):
    messages = [message(i, "x") for i in range(1, 199)]
    messages += [message(i, "", grouped_id=7, media=photo(i)) for i in (199, 200, 201)]
    env = ready(tmp_path, *messages)
    assert env.rows("SELECT last_fetched_id, last_fetch_at FROM sources") == [(198, None)]
    assert env.fetch() == 1
    assert env.rows("SELECT msg_ids FROM messages WHERE msg_id = 199") == [("[199, 200, 201]",)]
    assert env.rows("SELECT last_fetch_at IS NOT NULL FROM sources") == [(1,)]


def test_group_author_context_and_skipped_messages(tmp_path):
    group = channel(broadcast=False, megagroup=True, username=None)
    ann = types.User(id=5, first_name="Ann", last_name="Lee")
    env = ready(tmp_path,
                message(1, "question", sender=ann),
                message(2, "mine", out=True),
                message(3, "", action=object()),
                message(4, "answer", sender=ann, reply_to=types.MessageReplyHeader(reply_to_msg_id=1)),
                entity=group)
    assert env.rows("SELECT msg_id, author, context, link FROM messages") == [
        (1, "Ann Lee", None, "https://t.me/c/1234/1"),
        (4, "Ann Lee", "question", "https://t.me/c/1234/4")]


def test_source_not_joined_is_rejected(tmp_path):
    env = Env(tmp_path, entity=channel(left=True))
    try:
        env.resolve()
        raise AssertionError("accepted")
    except ValueError:
        pass
    assert env.rows("SELECT * FROM sources") == []


def test_flood_wait_stops_requests(tmp_path):
    env = ready(tmp_path, message(1, "text"))
    env.client.error = errors.FloodWaitError(None, capture=600)
    assert env.fetch() == 0
    env.client.error = AssertionError("request during a flood wait")
    assert env.fetch() == 0
    try:
        asyncio.run(env.reader.mark_read(env.chat_id, 1))
        raise AssertionError("no error")
    except errors.FloodWaitError:
        pass
    assert env.client.read_acks == []


def test_mark_read_ignores_zero(tmp_path):
    env = ready(tmp_path)
    asyncio.run(env.reader.mark_read(env.chat_id, 0))
    asyncio.run(env.reader.mark_read(env.chat_id, 3))
    assert env.client.read_acks == [3]
