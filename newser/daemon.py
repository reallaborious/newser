# version: 0.1.1
"""The application object, scheduling and config reloading (newser.md)."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

from telethon import errors

from . import config, edits, factchecker, filtering, sender, sorter, summarizer
from .db import Database, from_iso, to_iso, utcnow
from .llm import LLM, LLMError
from .reader import Reader, SourceRejected

log = logging.getLogger(__name__)

SCAN_SECONDS = 5
SHUTDOWN_SECONDS = 60  # time the running cycle gets to finish; systemd kills after 90 s

KEPT_CHANGES = """
SELECT c.id FROM changes c
JOIN messages m ON m.id = c.message_id
JOIN items i ON i.id = m.item_id
WHERE c.status = 'kept' AND i.status = 'sent'
ORDER BY c.detected_at, c.id
"""

# Sent items with a message that is not posted yet or has a downloaded file not yet posted.
# Expired messages are never posted. Parameter: the current time.
UNPOSTED_ITEMS = """
SELECT i.id FROM items i
WHERE i.status = 'sent' AND EXISTS (
  SELECT 1 FROM messages m
  WHERE m.item_id = i.id
    AND (m.expires_at IS NULL OR m.expires_at > ?)
    AND (m.post_msg_id IS NULL OR EXISTS (
      SELECT 1 FROM media d WHERE d.message_id = m.id AND d.state = 'ready' AND d.removed = 0))
)
ORDER BY i.created_at, i.id
"""


class App:
    """What every module receives as `app`."""

    def __init__(self, cfg: config.Config, *, topics=None, db=None, llm=None, reader=None):
        self.cfg = cfg
        self.topics: dict[str, list[str]] = topics or {}
        self.db: Database = db
        self.llm: LLM = llm
        self.reader: Reader = reader
        self.channels: dict[int, config.Channel] = {}  # chat_id -> file of each active source

    def source_cfg(self, chat_id: int) -> config.SourceCfg:
        row = self.db.one("SELECT is_group FROM sources WHERE chat_id = ?", (chat_id,))
        return self.cfg.source_cfg(self.channels.get(chat_id), bool(row and row["is_group"]))


@dataclass
class _File:
    """State of one channels/*.yaml file."""

    path: Path
    stamp: tuple | None = None
    channel: config.Channel | None = None  # last valid version
    chat_id: int | None = None  # set while this file is the active source of that chat
    rejected: bool = False
    task: asyncio.Task | None = None


def _stamp(path: Path) -> tuple | None:
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


class Daemon:
    def __init__(self, app: App):
        self.app = app
        self.lock = asyncio.Lock()  # held for each full cycle of any task
        self.stopping = asyncio.Event()
        self.reload_requested = asyncio.Event()
        self.files: dict[Path, _File] = {}
        self._topics_stamp: tuple | None = None
        self._channels_dir_missing = False

    # --- cycles ---------------------------------------------------------------------------------

    async def fetch_cycle(self, chat_id: int) -> None:
        await self._attempt(f"fetch cycle of chat {chat_id}", self._fetch, chat_id)

    async def _fetch(self, chat_id: int) -> None:
        app = self.app
        await app.reader.fetch(chat_id)
        await filtering.run(app, chat_id)
        await sorter.run(app, chat_id)
        await edits.run(app, chat_id)
        await app.reader.download_pending(chat_id)

    def ready_items(self) -> list[int]:
        """Open items that can be delivered now, oldest first."""
        db, gap = self.app.db, self.app.cfg.media_group_gap
        ready = []
        for item in db.all(
            "SELECT id, group_chat_id FROM items WHERE status = 'open' ORDER BY created_at, id"
        ):
            if item["group_chat_id"] is None:
                messages = db.all(
                    "SELECT m.chat_id, m.posted_at, s.last_fetch_at FROM messages m"
                    " JOIN sources s ON s.chat_id = m.chat_id WHERE m.item_id = ?",
                    (item["id"],),
                )
                # Wait until each active source was fetched media_group_gap after the message.
                if any(
                    m["chat_id"] in self.app.channels
                    and (
                        m["last_fetch_at"] is None
                        or from_iso(m["last_fetch_at"]) < from_iso(m["posted_at"]) + gap
                    )
                    for m in messages
                ):
                    continue
            ready.append(item["id"])
        return ready

    async def delivery_cycle(self) -> None:
        app = self.app
        for item_id in self.ready_items():
            if self.stopping.is_set():
                return
            await self._attempt(f"item {item_id}", self._deliver, item_id)
        for row in app.db.all(KEPT_CHANGES):
            if self.stopping.is_set():
                return
            await self._attempt(f"alert for change {row['id']}", sender.deliver_alert, app, row["id"])
        for row in app.db.all(UNPOSTED_ITEMS, (to_iso(utcnow()),)):
            if self.stopping.is_set():
                return
            await self._attempt(f"late post of item {row['id']}", sender.deliver_late, app, row["id"])

    async def _deliver(self, item_id: int) -> None:
        await factchecker.run(self.app, item_id)
        await summarizer.run(self.app, item_id)
        await sender.deliver(self.app, item_id)

    async def expiry_cycle(self) -> None:
        await self._attempt("expiry", sender.expire, self.app)

    async def _attempt(self, what: str, call: Callable, *args) -> None:
        """Run one step. An exception is logged, not raised."""
        try:
            await call(*args)
        except LLMError as error:
            log.warning("%s skipped in this cycle: %s", what, error)
        except Exception:
            log.exception("%s failed", what)

    # --- config files ---------------------------------------------------------------------------

    def load_topics(self) -> None:
        """Initial load. Raises ConfigError, because there is no earlier valid version."""
        path = self.app.cfg.topics_file
        self._topics_stamp = (path, _stamp(path))
        self.app.topics = config.load_topics(path)

    def scan(self) -> None:
        """Apply changes of topics.toml and the channel files."""
        self._scan_topics()
        self._scan_channels()

    def _scan_topics(self) -> None:
        path = self.app.cfg.topics_file
        stamp = (path, _stamp(path))
        if stamp == self._topics_stamp:
            return
        self._topics_stamp = stamp
        try:
            self.app.topics = config.load_topics(path)
        except config.ConfigError as error:
            log.error("%s; keeping the last valid version", error)
        else:
            log.info("topics loaded")

    def _scan_channels(self) -> None:
        directory = self.app.cfg.channels_dir
        missing = not directory.is_dir()
        if missing and not self._channels_dir_missing:
            log.error("%s: not a directory", directory)
        self._channels_dir_missing = missing
        paths = config.channel_files(directory)
        changed = False
        for path in [p for p in self.files if p not in paths]:
            self._stop_source(self.files.pop(path))
            log.info("%s removed: source stopped", path.name)
            changed = True
        for path in paths:
            stamp = _stamp(path)
            file = self.files.get(path)
            if file is not None and file.stamp == stamp:
                continue
            if file is None:
                file = self.files[path] = _File(path)
            file.stamp = stamp
            changed = True
            try:
                channel = config.load_channel(path)
            except config.ConfigError as error:
                kept = "keeping the last valid version" if file.channel else "source not started"
                log.error("%s; %s", error, kept)
                continue
            if file.channel and (file.rejected or file.channel.source != channel.source):
                self._stop_source(file)
            file.channel = channel
            if file.chat_id is not None:
                self.app.channels[file.chat_id] = channel
        for file in self.files.values():
            if not file.channel:
                continue
            failed = file.task is not None and file.task.done() and not file.rejected
            if failed and not file.task.cancelled():
                log.error("%s: source task failed; restarting it", file.path.name,
                          exc_info=file.task.exception())
            # A rejected file is tried again after any change: its duplicate may be gone.
            if file.task is None or failed or (changed and file.rejected):
                file.rejected = False
                file.task = asyncio.create_task(self._source_loop(file))

    def _stop_source(self, file: _File) -> None:
        """Called only while the lock is held, so no cycle of this source is interrupted."""
        if file.task:
            file.task.cancel()
        if file.chat_id is not None:
            self.app.channels.pop(file.chat_id, None)
        file.task, file.chat_id, file.rejected = None, None, False

    async def reload_config(self) -> None:
        """SIGHUP. telegram.* and data_dir keep their old values until a restart."""
        app, old = self.app, self.app.cfg
        try:
            new = config.load(old.path)
        except config.ConfigError as error:
            log.error("%s; keeping the last valid version", error)
            return
        if new.telegram != old.telegram:
            log.warning("telegram.* changed: restart to apply it")
        if new.data_dir != old.data_dir:
            log.warning("data_dir changed: restart to apply it")
        app.cfg = replace(new, telegram=old.telegram, data_dir=old.data_dir)
        if new.llm != old.llm:
            previous, app.llm = app.llm, LLM(new.llm)
            await previous.close()
        log.info("config reloaded")

    # --- tasks ----------------------------------------------------------------------------------

    async def _resolve(self, file: _File) -> None:
        delivery = self.app.cfg.telegram.delivery_chat
        source = file.channel.source
        try:
            if source == str(delivery):
                raise SourceRejected("delivery_chat cannot be a source")
            chat_id = await self.app.reader.resolve(source)
            if chat_id == delivery:
                raise SourceRejected("delivery_chat cannot be a source")
            for other in self.files.values():
                if other is not file and other.chat_id == chat_id:
                    raise SourceRejected(f"same source as {other.path.name}")
        except SourceRejected as error:
            file.rejected = True
            log.error("%s: source rejected: %s", file.path.name, error)
        except Exception:
            log.exception("%s: cannot resolve the source; retrying after its interval", file.path.name)
        else:
            file.chat_id = chat_id
            self.app.channels[chat_id] = file.channel

    def _interval(self, file: _File) -> timedelta:
        if file.chat_id is not None:
            return self.app.source_cfg(file.chat_id).interval
        return self.app.cfg.source_cfg(file.channel, False).interval

    async def _pause(self, period: Callable[[], timedelta]) -> None:
        """Sleep for period(), read again every second so that a new interval applies at once."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        while (left := start + period().total_seconds() - loop.time()) > 0:
            await asyncio.sleep(min(left, 1))

    async def _source_loop(self, file: _File) -> None:
        while True:
            async with self.lock:
                if self.stopping.is_set():
                    return
                if file.chat_id is None:
                    await self._resolve(file)
                if file.rejected:
                    return
                if file.chat_id is not None:
                    await self.fetch_cycle(file.chat_id)
            await self._pause(lambda: self._interval(file))

    async def _periodic(self, cycle: Callable, period: Callable[[], timedelta]) -> None:
        while True:
            async with self.lock:
                if self.stopping.is_set():
                    return
                await self._attempt(cycle.__name__, cycle)
            await self._pause(period)

    async def _watch(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.reload_requested.wait(), SCAN_SECONDS)
            async with self.lock:
                if self.stopping.is_set():
                    return
                if self.reload_requested.is_set():
                    self.reload_requested.clear()
                    await self._attempt("config reload", self.reload_config)
                try:
                    self.scan()
                except Exception:
                    log.exception("applying file changes failed")

    async def _connect(self) -> None:
        app = self.app
        await _retry("owner account", app.reader.start)
        await _retry("delivery chat", lambda: sender.check_delivery_chat(app))
        if not app.db.bind_delivery_chat(app.cfg.telegram.delivery_chat):
            raise config.ConfigError("delivery_chat changed: use a separate data directory")

    async def _until_stopped(self, step) -> None:
        """Await `step`, cancelling it if stop is requested first."""
        work = asyncio.create_task(step)
        stop = asyncio.create_task(self.stopping.wait())
        await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            work.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await work
            return
        stop.cancel()
        work.result()

    async def run(self) -> None:
        """Run until `stopping` is set."""
        self.load_topics()
        await self._until_stopped(self._connect())
        if self.stopping.is_set():
            return
        cfg = lambda: self.app.cfg  # noqa: E731 - the current config, which a reload replaces
        self.scan()  # creates the source tasks first, so they run before the first delivery
        tasks = [
            asyncio.create_task(self._periodic(self.delivery_cycle, lambda: cfg().deliver_interval)),
            asyncio.create_task(self._periodic(self.expiry_cycle, lambda: cfg().read_check_interval)),
            asyncio.create_task(self._watch()),
        ]
        await self.stopping.wait()
        try:
            await asyncio.wait_for(self.lock.acquire(), SHUTDOWN_SECONDS)
        except TimeoutError:
            log.warning("cancelling a cycle that did not finish in %s s", SHUTDOWN_SECONDS)
        tasks += [file.task for file in self.files.values() if file.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _retry(what: str, step: Callable) -> None:
    """Repeat `step` until the network is available. Other errors are raised."""
    delay = 5
    while True:
        try:
            await step()
            return
        except errors.FloodWaitError as error:
            wait, problem = error.seconds, "flood wait"
        except (PermissionError, FileNotFoundError):
            raise  # a file problem, not the network
        except (OSError, errors.ServerError) as error:
            wait, problem = delay, f"{type(error).__name__}: {error}"
            delay = min(delay * 2, 60)
        log.warning("%s: %s; retrying in %s s", what, problem, wait)
        await asyncio.sleep(wait)


@contextlib.contextmanager
def _session_lock(data_dir: Path):
    """Keep login and run from sharing the same session or database across processes."""
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(data_dir / "user.session.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise config.ConfigError("cannot open the Newser session lock") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise config.ConfigError("the Newser data directory is already in use") from None
        yield
    finally:
        os.close(fd)


async def run(config_path: Path) -> None:
    """`python -m newser run`."""
    cfg = config.load(config_path)
    with _session_lock(cfg.data_dir):
        app = App(cfg)
        async with contextlib.AsyncExitStack() as cleanup:
            app.db = Database(cfg.data_dir / "newser.db")
            cleanup.callback(app.db.close)
            app.llm = LLM(cfg.llm)
            cleanup.push_async_callback(app.llm.close)
            app.reader = Reader(app)
            cleanup.push_async_callback(app.reader.stop)
            daemon = Daemon(app)
            loop = asyncio.get_running_loop()
            for number, handler in (
                (signal.SIGHUP, daemon.reload_requested.set),
                (signal.SIGINT, daemon.stopping.set),
                (signal.SIGTERM, daemon.stopping.set),
            ):
                loop.add_signal_handler(number, handler)
                cleanup.callback(loop.remove_signal_handler, number)
            await daemon.run()


async def login(config_path: Path) -> None:
    """`python -m newser login`."""
    cfg = config.load(config_path)
    with _session_lock(cfg.data_dir):
        reader = Reader(App(cfg))
        try:
            await reader.login()
        finally:
            await reader.stop()
