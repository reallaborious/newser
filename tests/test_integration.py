# version: 0.1.0
"""The real daemon and modules together. Only Telegram, the LLM and the two web services are fakes."""

import asyncio
import json
import logging
import re
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from fakes import (
    DELIVERY_CHAT,
    FakeOpenAI,
    FakeTelegramClient,
    channel,
    completion,
    document,
    photo,
    user,
)
from newser import factchecker
from newser.daemon import Daemon
from newser.db import to_iso, utcnow
from newser.llm import LLM
from newser.reader import Reader

TOPICS = 'tech = ["Software, hardware, AI"]\n'


class ModelFake:
    """Answers by model key and input, as a model would, and keeps the inputs."""

    def __init__(self):
        self.merge_to_latest = False
        self.checked = []

    async def ask_json(self, model_key, system, user_text):
        data = json.loads(user_text)
        if model_key.startswith("filter"):
            return {"drop_match": "BUY NOW" in data["text"], "bypass_match": False}
        if model_key == "edits":
            return {"post": True, "recheck": True, "description": "Injured became dead."}
        if "candidates" in data:
            return {"item_id": data["candidates"][0]["id"] if self.merge_to_latest else None}
        return {"topic": "tech"}

    async def ask_text(self, model_key, system, user_text):
        return "Port fire: three people hurt."

    async def run_agent(self, model_key, system, user_text, tools, max_calls):
        self.checked.append(json.loads(user_text))
        return {"verdict": "confirmed", "note": "Reported elsewhere.", "links": []}

    async def close(self):
        pass


class Setup:
    def __init__(self, app):
        self.app = app
        self.client = FakeTelegramClient(channel(1000000000, "Delivery", megagroup=True))
        self.client.delivery_admin.add(DELIVERY_CHAT)
        self.news = self.client.add_entity(channel(11, "News", username="newsroom"))
        self.wire = self.client.add_entity(channel(12, "Wire", username="wirefeed"))
        self.chat = self.client.add_entity(channel(13, "Chat", megagroup=True))
        self.client.add_entity(user(7, "Ana", "Ilić"))
        app.reader = Reader(app, client=self.client)
        app.llm = self.llm = ModelFake()
        for name, settings in (
            ("news", {"source": "@newsroom"}),
            ("wire", {"source": "https://t.me/wirefeed", "summarize": True}),
            ("chat", {"source": self.chat}),
        ):
            (app.cfg.channels_dir / f"{name}.yaml").write_text(yaml.safe_dump(settings))
        self.daemon = Daemon(app)

    async def start(self):
        self.daemon.load_topics()
        await self.daemon._connect()
        self.daemon.scan()
        for _ in range(200):
            await asyncio.sleep(0)
        assert set(self.app.channels) == {self.news, self.wire, self.chat}

    def post(self, chat_id, text="", **kwargs):
        kwargs.setdefault("date", utcnow().replace(microsecond=0) - timedelta(minutes=5))
        return self.client.post(chat_id, text, **kwargs)

    async def fetch(self, *chats):
        for chat_id in chats or (self.news, self.wire, self.chat):
            await self.daemon.fetch_cycle(chat_id)

    def rows(self, sql):
        return [dict(row) for row in self.app.db.all(sql)]

    def stop(self):
        for file in self.daemon.files.values():
            file.task.cancel()


def shown(sent):
    """The visible text of a report."""
    return re.sub(r"<[^>]+>", "", str(sent.text))


@pytest.fixture
def no_warnings(caplog):
    caplog.set_level(logging.WARNING)
    yield
    problems = [r.getMessage() for when in ("setup", "call") for r in caplog.get_records(when)
                if r.levelno >= logging.WARNING]
    assert problems == []


async def test_post_edit_delete_late_duplicate_and_expiry(app, no_warnings):
    setup = Setup(app)
    await setup.start()
    client = setup.client
    assert app.reader.client is client

    # Two channels report one event; an advertisement is dropped.
    setup.post(setup.news, "Fire in the port, 3 injured.", media=photo(10))
    await setup.fetch(setup.news)
    setup.llm.merge_to_latest = True
    setup.post(setup.wire, "Port fire: 3 injured.", media=photo(11))
    setup.post(setup.wire, "BUY NOW cheap phones")
    await setup.fetch(setup.wire)
    await setup.daemon.delivery_cycle()

    (post,) = client.sent
    assert post.method == "send_file" and len(post.files) == 2
    for media in post.files:
        assert bytes(media)  # Telethon can serialize the request
    text = shown(post)
    assert text.startswith("#tech\n\nPort fire: three people hurt.\n")
    assert "Wire · News" in text and "BUY NOW" not in text  # equal times: by chat id
    assert setup.rows("SELECT state FROM media") == [{"state": "posted"}] * 2
    assert list((app.cfg.data_dir / "media").rglob("*.jpg")) == []

    # An outbound report never acknowledges the source messages.
    await setup.daemon.expiry_cycle()
    assert client.read_max.get(setup.news, 0) == 0
    client.read_max[DELIVERY_CHAT] = post.ids[-1]
    await setup.daemon.expiry_cycle()
    assert not client.called("send_read_acknowledge")

    # An edit is checked again and alerted as a reply.
    client.edit(setup.news, 1, text="Fire in the port, 3 dead.")
    await setup.fetch(setup.news)
    assert setup.llm.checked[-1]["messages"][0]["source"] == "News"
    assert setup.llm.checked[-1]["messages"][0]["text"] == "Fire in the port, 3 dead."
    assert setup.rows("SELECT verdict FROM changes") == [{"verdict": "confirmed"}]
    await setup.daemon.delivery_cycle()
    assert shown(client.sent[-1]).startswith("✏️ Edited: Injured became dead.")
    assert client.sent[-1].reply_to == post.ids[0]

    client.delete(setup.wire, 1)
    await setup.fetch(setup.wire)
    await setup.daemon.delivery_cycle()
    assert shown(client.sent[-1]).startswith("🗑 Deleted\nPort fire: 3 injured.")

    # A duplicate after delivery adds its file to the sent item.
    setup.post(setup.news, "Port fire, 3 injured.", media=document(20, "file", name="report.pdf"))
    await setup.fetch(setup.news)
    await setup.daemon.delivery_cycle()
    late = client.sent[-1]
    assert late.method == "send_file" and late.reply_to == post.ids[0]
    assert shown(late) == "News" and bytes(late.files[0])

    # All messages expired: the posts are removed.
    app.db.execute("UPDATE messages SET expires_at = ?", (to_iso(utcnow() - timedelta(minutes=1)),))
    await setup.daemon.expiry_cycle()
    posted = [i for sent in client.sent for i in sent.ids]
    assert client.deleted == [(DELIVERY_CHAT, posted)]
    setup.stop()


async def test_group_chat_item_and_media_kinds(app, no_warnings):
    setup = Setup(app)
    await setup.start()
    setup.post(setup.chat, "A new release is out.", sender_id=7)
    setup.post(setup.chat, "It fixes the login bug.", sender_id=7, reply_to=1,
               media=photo(30))  # group_defaults: no_media
    kinds = ["voice", "video_note", "sticker", "gif", "audio", "video"]
    for number, kind in enumerate(kinds):
        setup.post(setup.news, media=document(40 + number, kind))
    await setup.fetch()
    await setup.daemon.delivery_cycle()

    texts = [shown(sent) for sent in app.reader.client.sent]
    group = next(t for t in texts if "release" in t)
    assert "Ana Ilić: A new release is out.\nAna Ilić: It fixes the login bug." in group
    files = [media for sent in app.reader.client.sent for media in sent.files]
    assert len(files) == len(kinds)
    for media in files:
        assert bytes(media)
    assert {row["state"] for row in setup.rows("SELECT state FROM media")} == {"posted", "ignored"}
    assert [p for p in Path(app.cfg.data_dir / "media").rglob("*") if p.is_file()] == []
    setup.stop()


class Services(BaseHTTPRequestHandler):
    """SearXNG (GET /search) and Browserless (POST /content) on one local port."""

    requests = []

    def _reply(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.requests.append(self.path)
        result = {"title": "Agency", "url": "http://agency.test/a", "content": "3 injured"}
        self._reply(json.dumps({"results": [result]}).encode(), "application/json")

    def do_POST(self):
        self.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._reply(b"<p>Police: 3 injured.</p><script>x()</script>", "text/html; charset=utf-8")

    def log_message(self, *args):
        pass


async def test_fact_check_through_llm_and_web_services(app, monkeypatch, no_warnings):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Services)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    app.cfg = type(app.cfg)(**{**vars(app.cfg), "factcheck": type(app.cfg.factcheck)(
        searxng_url=base, browserless_url=base, browserless_token="", max_tool_calls=6)})

    async def public(url):
        return True  # agency.test does not resolve

    monkeypatch.setattr(factchecker, "_is_public_url", public)
    answer = {"verdict": "confirmed", "note": "An agency reports it.",
              "links": ["http://agency.test/a", "http://invented.test/"]}
    client = FakeOpenAI(
        completion(tool_calls=[("web_search", {"query": "port fire"})]),
        completion(tool_calls=[("read_webpage", {"url": "http://agency.test/a"})]),
        completion(json.dumps(answer)),
    )
    app.llm = LLM(app.cfg.llm, client)
    try:
        message = {"title": "News", "author": None, "posted_at": "2026-12-25", "text": "3 injured"}
        result = await factchecker.check(app, [message])
    finally:
        server.shutdown()
        server.server_close()
    assert result == ("confirmed", "An agency reports it.", ["http://agency.test/a"])
    assert Services.requests[0] == "/search?q=port+fire&format=json"
    assert Services.requests[1]["url"] == "http://agency.test/a"
    tool_results = [m["content"] for m in client.requests[-1]["messages"] if m["role"] == "tool"]
    assert tool_results[1] == "Police: 3 injured."
