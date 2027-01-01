# version: 0.1.1
import asyncio
from datetime import timedelta

import pytest
from telethon import errors

from fakes import (
    DELIVERY_CHAT,
    add_change,
    add_channel,
    add_item,
    add_media,
    add_message,
    write_config,
)
from newser import daemon as daemon_module
from newser import config, edits, factchecker, filtering, reader, sender, sorter, summarizer
from newser.__main__ import main
from newser.daemon import Daemon
from newser.db import to_iso, utcnow
from newser.llm import LLMError

A, B = -1001000000001, -1001000000002


async def settle():
    """Let the tasks run until they wait for a timer."""
    for _ in range(50):
        await asyncio.sleep(0)


def recorder(log, name, errors_by_key=None):
    async def call(app, key=None):
        log.append((name, key))
        if errors_by_key and key in errors_by_key:
            raise errors_by_key[key]

    return call


def test_ready_items(app):
    add_channel(app, A)
    add_channel(app, B, is_group=True)
    posted = utcnow().replace(microsecond=0)
    group_item = add_item(app.db, group_chat_id=B, created_at=posted)
    add_message(app.db, B, 1, "x", item_id=group_item, posted_at=posted)
    item = add_item(app.db, created_at=posted - timedelta(hours=1))
    add_message(app.db, A, 1, "x", item_id=item, posted_at=posted)
    ready = Daemon(app).ready_items

    def fetched(after):
        app.db.update("sources", A, last_fetch_at=to_iso(posted + after))

    assert ready() == [group_item]  # never fetched since
    fetched(timedelta(minutes=1))
    assert ready() == [group_item]
    fetched(timedelta(minutes=2))  # media_group_gap
    assert ready() == [item, group_item]  # oldest first
    fetched(timedelta())
    del app.channels[A]  # a removed source does not delay its items
    assert ready() == [item, group_item]


async def test_delivery_cycle(app, monkeypatch):
    add_channel(app, B, is_group=True)
    now = utcnow()
    msg_ids = iter(range(1, 100))

    def item(age, **message):
        status = "sent" if "post_msg_id" in message else "open"
        item_id = add_item(app.db, group_chat_id=B, status=status,
                           created_at=now - timedelta(minutes=age))
        return item_id, add_message(app.db, B, next(msg_ids), "x", item_id=item_id, **message)

    second, _ = item(1)
    first, _ = item(2)
    _, changed = item(3, post_msg_id=5)
    late_media, with_file = item(4, post_msg_id=6)
    late_message, _ = item(5, post_msg_id=None)
    item(6, post_msg_id=None, expires_at=now - timedelta(minutes=1))  # never posted
    change = add_change(app.db, changed, status="kept")
    add_change(app.db, changed, status="ignored")
    add_media(app.db, with_file)  # ready, not posted

    log = []
    monkeypatch.setattr(factchecker, "run", recorder(log, "check"))
    monkeypatch.setattr(summarizer, "run", recorder(log, "summarize", {first: LLMError("down")}))
    monkeypatch.setattr(sender, "deliver", recorder(log, "deliver"))
    monkeypatch.setattr(sender, "deliver_alert", recorder(log, "alert"))
    monkeypatch.setattr(sender, "deliver_late", recorder(log, "late"))
    await Daemon(app).delivery_cycle()
    assert log == [
        ("check", first), ("summarize", first),
        ("check", second), ("summarize", second), ("deliver", second),
        ("alert", change),
        ("late", late_message), ("late", late_media),
    ]


async def test_channel_files(app, monkeypatch):
    for module in (filtering, sorter, edits):
        monkeypatch.setattr(module, "run", recorder([], "run"))
    app.reader.chats = {"@news": A, "@news_again": A}
    directory = app.cfg.channels_dir
    (directory / "a.yaml").write_text('source: "@news"\n')
    (directory / "b.yaml").write_text('source: "@news_again"\n')
    (directory / "c.yaml").write_text(f"source: {DELIVERY_CHAT}\n")
    daemon = Daemon(app)
    daemon.load_topics()

    daemon.scan()
    await settle()
    assert {chat: c.path.name for chat, c in app.channels.items()} == {A: "a.yaml"}
    assert app.reader.called("fetch") == [{"chat_id": A}]

    (directory / "a.yaml").write_text("source: [\n")  # invalid: the last valid version stays
    daemon.scan()
    await settle()
    assert app.channels[A].source == "@news"

    (directory / "a.yaml").unlink()  # the duplicate takes over
    daemon.scan()
    await settle()
    assert app.channels[A].path.name == "b.yaml"

    (directory / "b.yaml").unlink()
    daemon.scan()
    assert app.channels == {}
    await settle()


async def test_failed_source_task_is_restarted(app, monkeypatch):
    for module in (filtering, sorter, edits):
        monkeypatch.setattr(module, "run", recorder([], "run"))
    (app.cfg.channels_dir / "a.yaml").write_text(f"source: {A}\n")
    daemon = Daemon(app)

    def fail(file):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(daemon, "_interval", fail)
    daemon.scan()
    await settle()
    (file,) = daemon.files.values()
    assert file.task.done()
    monkeypatch.setattr(daemon, "_interval", lambda file: timedelta(minutes=10))
    daemon.scan()
    await settle()
    assert not file.task.done()
    assert len(app.reader.called("fetch")) == 2
    file.task.cancel()


def test_invalid_topics_keep_the_last_valid_version(app):
    daemon = Daemon(app)
    daemon.load_topics()
    app.cfg.topics_file.write_text("tech = []\n")
    daemon.scan()
    assert list(app.topics) == ["tech"]
    app.cfg.topics_file.write_text('science = ["Research"]\n')
    daemon.scan()
    assert list(app.topics) == ["science"]


async def test_reload(app):
    daemon = Daemon(app)
    directory = app.cfg.path.parent
    write_config(directory, deliver_interval="1m",
                 telegram={"api_id": 2, "api_hash": "h", "delivery_chat": -5})
    await daemon.reload_config()
    assert app.cfg.deliver_interval == timedelta(minutes=1)
    assert app.cfg.telegram.delivery_chat == DELIVERY_CHAT  # needs a restart
    app.cfg.path.write_text("telegram: [\n")
    await daemon.reload_config()
    assert app.cfg.deliver_interval == timedelta(minutes=1)


async def test_run_and_stop(app, monkeypatch):
    log = []

    async def check_delivery_chat(app):
        log.append(("delivery chat", None))

    monkeypatch.setattr(sender, "check_delivery_chat", check_delivery_chat)
    monkeypatch.setattr(sender, "expire", recorder(log, "expire"))
    for module in (filtering, sorter, edits):
        monkeypatch.setattr(module, "run", recorder(log, module.__name__))
    (app.cfg.channels_dir / "a.yaml").write_text(f"source: {A}\n")

    daemon = Daemon(app)
    task = asyncio.create_task(daemon.run())
    await settle()
    daemon.stopping.set()
    await asyncio.wait_for(task, 5)
    assert [name for name, _ in log] == [
        "delivery chat", "newser.filtering", "newser.sorter", "newser.edits", "expire",
    ]
    assert [name for name, _ in app.reader.calls] == ["start", "resolve", "fetch", "download_pending"]
    assert not app.reader.client.called("start")


async def test_stop_while_waiting_for_the_network(app):
    app.reader.fail("start", ConnectionError(), times=10)
    daemon = Daemon(app)
    task = asyncio.create_task(daemon.run())
    await settle()
    daemon.stopping.set()
    await asyncio.wait_for(task, 1)
    assert not app.reader.client.calls


@pytest.mark.parametrize("command", ["run", "login"])
def test_cli_cannot_open_a_session_held_by_another_instance(tmp_path, command, capsys):
    path = write_config(tmp_path)
    data_dir = config.load(path).data_dir
    with daemon_module._session_lock(data_dir):
        assert main(["--config", str(path), command]) == 1
        assert "already in use" in capsys.readouterr().err
        assert not (data_dir / "user.session").exists()


async def test_bot_session_is_rejected_before_loading_dialogs(app):
    client = app.reader.client
    client.is_bot = True
    owner = reader.Reader(app, client=client)
    with pytest.raises(config.ConfigError, match="authenticated as a Telegram user"):
        await owner.start()
    assert not client.called("get_dialogs")


async def test_delivery_permissions_belong_to_the_owner(app):
    await sender.check_delivery_chat(app)
    app.reader.client.delivery_admin.clear()
    with pytest.raises(config.ConfigError, match="owner account must be an administrator"):
        await sender.check_delivery_chat(app)


async def test_retry_waits_for_the_network(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    failures = [ConnectionError(), OSError(), errors.FloodWaitError(request=None, capture=30)]

    async def step():
        if failures:
            raise failures.pop(0)

    await daemon_module._retry("test", step)
    assert waits == [5, 10, 30]

    for error in (RuntimeError("not logged in"), PermissionError("user.session")):
        failures.append(error)
        with pytest.raises(type(error)):
            await daemon_module._retry("test", step)
