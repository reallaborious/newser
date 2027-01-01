# version: 0.1.0
"""The "Acceptance checks" lists of the module specifications."""

import json
from datetime import timedelta

import pytest

from fakes import (
    DELIVERY_CHAT,
    add_change,
    add_channel,
    add_item,
    add_media,
    add_message,
)
from newser import edits, factchecker, filtering, sender, sorter, summarizer
from newser.db import utcnow
from newser.llm import LLMError

A, B, C = -1001000000001, -1001000000002, -1001000000003


def column(app, table, name):
    return [row[name] for row in app.db.all(f"SELECT {name} FROM {table} ORDER BY id")]


def filter_model(call):
    """Matches a drop list of advertisements or sports, and the bypass rule "Raffle"."""
    text = json.loads(call.user)["text"]
    drop_rules = call.system.split("bypass:")[0]
    ad = "Advertisements" in drop_rules and "SALE" in text
    sport = "sports" in drop_rules and "football" in text
    return {"drop_match": ad or sport, "bypass_match": "raffle" in text.lower()}


# --- filtering.md ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("settings", "texts", "expected", "model"), [
    ({"drop": [], "bypass": ["Raffle"]}, ["Raffle SALE", "SALE", "Budget passed"],
     ["kept", "dropped", "kept"], "filter_smart"),
    ({}, ["SALE", "Budget passed"], ["dropped", "kept"], "filter_basic"),
    ({"drop": ["sports"]}, ["SALE", "football"], ["kept", "dropped"], "filter_smart"),
])
async def test_filtering_rules(app, settings, texts, expected, model):
    add_channel(app, A, **settings)
    for number, text in enumerate(texts, 1):
        add_message(app.db, A, number, text, status="new")
    app.llm.answers = [filter_model] * len(texts)
    await filtering.run(app, A)
    assert column(app, "messages", "status") == expected
    assert {call.model_key for call in app.llm.calls} == {model}


@pytest.mark.parametrize(("settings", "status"), [
    ({}, "kept"), ({"no_media": True}, "dropped"), ({"media_bypass": []}, "dropped"),
])
async def test_filtering_media_only(app, settings, status):
    add_channel(app, A, **settings)
    message = add_message(app.db, A, 1, status="new")
    add_media(app.db, message, state="new")
    await filtering.run(app, A)
    assert column(app, "messages", "status") == [status]
    assert app.llm.calls == []


async def test_filtering_llm_error_leaves_the_message_new(app):
    add_channel(app, A)
    add_message(app.db, A, 1, "one", status="new")
    add_message(app.db, A, 2, "two", status="new")
    app.llm.answers = [LLMError("down"), {"drop_match": False}]
    await filtering.run(app, A)
    assert column(app, "messages", "status") == ["new", "kept"]


# --- sorter.md ------------------------------------------------------------------------------------


async def test_sorter_merges_two_channels_and_delivered_repeats(app):
    add_channel(app, A)
    add_channel(app, B)
    add_message(app.db, A, 1, "Quake in X", status="kept")
    add_message(app.db, B, 1, "X hit by quake", status="kept")
    app.llm.answers = [{"topic": "tech"}, lambda c: {"item_id": json.loads(c.user)["candidates"][0]["id"]}]
    await sorter.run(app, A)
    await sorter.run(app, B)
    (item,) = set(column(app, "messages", "item_id"))

    app.db.update("items", item, status="sent")
    add_message(app.db, A, 2, "Quake in X again", status="kept")
    add_message(app.db, B, 2, "Quake in X: 5 dead", status="kept")

    def repeat(call):
        assert json.loads(call.user)["candidates"][0]["delivered"] is True
        return {"item_id": item}

    app.llm.answers = [repeat, {"item_id": None}, {"topic": "tech"}]
    await sorter.run(app, A)
    await sorter.run(app, B)
    ids = column(app, "messages", "item_id")
    assert ids[2] == item and ids[3] != item


async def test_sorter_unknown_topic_twice_is_other(app):
    add_channel(app, A)
    add_message(app.db, A, 1, "x", status="kept")
    app.llm.answers = [{"topic": "nope"}, {"topic": "nope"}]
    await sorter.run(app, A)
    assert column(app, "items", "topic") == ["other"]


async def test_sorter_media_before_text(app):
    add_channel(app, A)
    start = utcnow() - timedelta(minutes=10)
    for number in (1, 2):
        add_message(app.db, A, number, status="kept", posted_at=start + timedelta(minutes=number))
    await sorter.run(app, A)
    assert len(column(app, "items", "id")) == 1 and app.llm.calls == []

    add_message(app.db, A, 3, "text", status="kept", posted_at=start + timedelta(minutes=3))
    app.llm.answers = [{"topic": "tech"}]  # the media-only item is no merge candidate
    await sorter.run(app, A)
    assert column(app, "items", "topic") == ["tech"]
    assert len(set(column(app, "messages", "item_id"))) == 1


# --- edits.md -------------------------------------------------------------------------------------


def edit_setup(app, old, new, *, item_status="sent", kind="edit", **settings):
    add_channel(app, A, **settings)
    item = add_item(app.db, status=item_status, summary="s", verdict="confirmed")
    message = add_message(app.db, A, 1, new or old, item_id=item)
    add_change(app.db, message, kind, old_text=old, new_text=new)
    return item


@pytest.mark.parametrize(("old", "new", "kind", "status"), [
    ("a b", "a   b ", "edit", "ignored"), ("a", None, "delete", "kept"),
])
async def test_edits_without_a_model_call(app, old, new, kind, status):
    edit_setup(app, old, new, kind=kind)
    await edits.run(app, A)
    assert column(app, "changes", "status") == [status]
    assert app.llm.calls == []


@pytest.mark.parametrize("fact_check", [True, False])
async def test_edits_changed_fact(app, fact_check):
    edit_setup(app, "3 injured", "3 dead", fact_check=fact_check)
    app.llm.answers = [{"post": True, "recheck": True, "description": "Now dead."}]
    if fact_check:
        app.llm.answers.append({"verdict": "confirmed", "note": "n", "links": []})
    await edits.run(app, A)
    assert column(app, "changes", "status") == ["kept"]
    assert column(app, "changes", "verdict") == ["confirmed" if fact_check else None]
    assert [c.method for c in app.llm.calls].count("run_agent") == int(fact_check)


async def test_edits_typo_is_ignored_and_open_item_is_cleared(app):
    item = edit_setup(app, "teh", "the", item_status="open")
    app.llm.answers = [{"post": False, "recheck": False, "description": "Typo."}]
    await edits.run(app, A)
    assert column(app, "changes", "status") == ["ignored"]
    row = app.db.one("SELECT summary, verdict FROM items WHERE id = ?", (item,))
    assert (row["summary"], row["verdict"]) == (None, None)


async def test_edits_channel_rules_replace_the_defaults(app):
    edit_setup(app, "a", "b", edit_rules=["Only prices"])
    app.llm.answers = [{"post": False, "recheck": False, "description": ""}]
    await edits.run(app, A)
    system = app.llm.calls[0].system
    assert "Only prices" in system and "Post edits that change facts" not in system


# --- factchecker.md -------------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "fact_check"), [("claim", False), ("", True)])
async def test_factchecker_skips_without_a_model_call(app, text, fact_check):
    add_channel(app, A, fact_check=fact_check)
    item = add_item(app.db)
    add_message(app.db, A, 1, text, item_id=item)
    await factchecker.run(app, item)
    assert column(app, "items", "verdict") == ["skipped"] and app.llm.calls == []


async def test_factchecker_fake_needs_a_tool_link(app):
    app.llm.answers = [{"verdict": "fake", "note": "No.", "links": ["http://invented.test"]}]
    message = {"title": "t", "author": None, "posted_at": "2026-01-01", "text": "claim"}
    assert await factchecker.check(app, [message]) == ("unverified", "", [])


async def test_factchecker_rejects_local_addresses():
    tools = factchecker.Tools(None, [{"text": "see http://127.0.0.1:8080"}])
    assert (await tools.read_webpage("http://127.0.0.1:8080")).startswith("Rejected: not an http")


# --- summarizer.md --------------------------------------------------------------------------------


def summary_item(app, text, **settings):
    add_channel(app, A, **settings)
    item = add_item(app.db)
    return item, add_message(app.db, A, 1, text, item_id=item)


@pytest.mark.parametrize(("text", "summarize"), [("news", False), ("", True)])
async def test_summarizer_without_a_model_call(app, text, summarize):
    item, _ = summary_item(app, text, summarize=summarize)
    await summarizer.run(app, item)
    assert column(app, "items", "summary") == [None] and app.llm.calls == []


async def test_summarizer_channel_rules_and_word_limit(app):
    item, _ = summary_item(app, "news", summarize=True, summarize_rules=["Haiku only"])
    app.llm.answers = ["word " * 400, "word " * 400]
    await summarizer.run(app, item)
    assert len(column(app, "items", "summary")[0].split()) <= 150
    system = app.llm.calls[0].system
    assert "Haiku only" in system and "State the main facts first." not in system


async def test_summarizer_fits_the_caption(app):
    item, message = summary_item(app, "news", summarize=True)
    add_media(app.db, message)
    app.llm.answers = ["x" * 2000, "y" * 2000]
    await summarizer.run(app, item)
    assert len(column(app, "items", "summary")[0]) <= sender.caption_room(app, item)


# --- sender.md ------------------------------------------------------------------------------------


def path(app, name):
    app.cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return app.cfg.data_dir / name


async def test_sender_marks_read_only_what_the_owner_read(app):
    add_channel(app, A)
    item = add_item(app.db)
    add_message(app.db, A, 1, "one", item_id=item)
    add_message(app.db, A, 2, "ad", status="dropped")
    await sender.deliver(app, item)
    post = app.bot.sent[0].ids[-1]
    await sender.sync_read(app)  # nobody, or another member only, has read it
    assert app.reader.marked == []
    app.reader.positions[DELIVERY_CHAT] = post
    await sender.sync_read(app)
    assert app.reader.marked == [(A, 2)]


async def test_sender_one_album_with_the_summary_and_one_copy_per_file(app):
    item = add_item(app.db, summary="Summary.")
    for number, chat in enumerate((A, B, C)):
        add_channel(app, chat)
        message = add_message(app.db, chat, 1, "long text", item_id=item)
        add_media(app.db, message, "photo", path=path(app, f"p{number}.jpg"), file_id=1 + number)
        if chat == A:
            add_media(app.db, message, "photo", path=path(app, "p3.jpg"), file_id=4)
            add_media(app.db, message, "video", path=path(app, "v.mp4"), file_id=5)
        if chat == B:
            add_media(app.db, message, "photo", path=path(app, "same.jpg"), file_id=1)
    await sender.deliver(app, item)
    (post,) = app.bot.sent
    assert len(post.files) == 5 and "Summary." in post.text
    assert set(column(app, "media", "state")) == {"posted"}


async def test_sender_photo_and_document(app):
    add_channel(app, A)
    item = add_item(app.db)
    message = add_message(app.db, A, 1, "text", item_id=item)
    add_media(app.db, message, "photo", path=path(app, "p.jpg"))
    add_media(app.db, message, "file", path=path(app, "d.pdf"))
    await sender.deliver(app, item)
    first, second = app.bot.sent
    assert second.reply_to == first.ids[0]


async def test_sender_alert_replies_and_expired_posts_are_removed(app):
    add_channel(app, A)
    item = add_item(app.db)
    message = add_message(app.db, A, 1, "text", item_id=item)
    change = add_change(app.db, message, "delete", old_text="text", status="kept")  # before posting
    await sender.deliver(app, item)
    await sender.deliver_alert(app, change)
    assert app.bot.sent[1].reply_to == app.bot.sent[0].ids[0]
    app.db.update("messages", message, expires_at="2000-01-01T00:00:00+00:00")
    await sender.expire(app)
    assert app.bot.deleted == [(DELIVERY_CHAT, app.bot.sent[0].ids + app.bot.sent[1].ids)]
