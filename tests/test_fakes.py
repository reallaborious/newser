# version: 0.1.1
"""The fakes behave like Telethon where the module tests depend on it."""

import pytest
from telethon import errors, functions, types, utils

from fakes import (
    DELIVERY_CHAT,
    FakeTelegramClient,
    basic_group,
    channel,
    document,
    photo,
    poll,
    user,
    webpage,
)

# The test order of reader.md, rule 13.
KIND_PROPERTIES = (
    ("sticker", "sticker"), ("gif", "gif"), ("video_note", "video_note"), ("voice", "voice"),
    ("video", "video"), ("audio", "audio"), ("photo", "photo"), ("file", "document"),
)


def kind_of(message):
    return next(kind for kind, name in KIND_PROPERTIES if getattr(message, name))


@pytest.fixture
def client():
    return FakeTelegramClient()


@pytest.mark.parametrize(
    "kind", ["video", "file", "audio", "voice", "video_note", "gif", "sticker", "photo"]
)
def test_telethon_recognizes_each_media_kind(client, kind):
    chat = client.add_entity(channel(5))
    media = photo(1) if kind == "photo" else document(1, kind)
    message = client.post(chat, media=media)
    assert kind_of(message) == kind
    assert (message.photo or message.document).id == 1
    assert message.file.size == 1000


def test_link_preview_has_a_photo_but_is_not_media(client):
    chat = client.add_entity(channel(5))
    message = client.post(chat, "see", media=webpage(photo_id=9))
    assert message.photo.id == 9
    assert isinstance(message.media, types.MessageMediaWebPage)


def test_poll_and_service_message(client):
    chat = client.add_entity(channel(5))
    message = client.post(chat, media=poll("Q?", "a", "b"))
    assert message.poll.poll.question.text == "Q?"
    assert isinstance(client.post_service(chat), types.MessageService)


async def test_history_reads_like_telegram(client):
    chat = client.add_entity(channel(5, username="news"))
    for text in ("a", "b", "c"):
        client.post(chat, text)
    assert [m.id for m in await client.get_messages(chat, limit=1)] == [3]
    newer = client.iter_messages(chat, min_id=1, reverse=True, limit=200)
    assert [m.id async for m in newer] == [2, 3]
    client.delete(chat, 2)
    client.edit(chat, 1, text="A")
    first, second = await client.get_messages(chat, ids=[1, 2])
    assert first.raw_text == "A" and second is None
    assert utils.get_peer_id(await client.get_entity("https://t.me/news")) == chat
    with pytest.raises(ValueError):
        await client.get_entity(str(chat))  # reader.py must pass numeric ids as int


async def test_group_author_and_reply(client):
    client.add_entity(user(7, "Ana", "Ilić"))
    for group in (channel(6, megagroup=True), basic_group(8)):
        chat = client.add_entity(group)
        client.post(chat, "question", sender_id=7)
        answer = client.post(chat, "answer", sender_id=7, reply_to=1)
        assert utils.get_display_name(await answer.get_sender()) == "Ana Ilić"
        assert (await answer.get_reply_message()).raw_text == "question"


async def test_read_position_and_download(client, tmp_path):
    chat = client.add_entity(channel(5))
    message = client.post(chat, media=document(1, "file", name="a.pdf"))
    await client.send_read_acknowledge(chat, max_id=1)
    peer = await client.get_input_entity(chat)
    request = functions.messages.GetPeerDialogsRequest(peers=[types.InputDialogPeer(peer)])
    assert (await client(request)).dialogs[0].read_inbox_max_id == 1
    assert await message.download_media(file=str(tmp_path)) == str(tmp_path / "a.pdf")


async def test_client_rejects_what_telethon_or_telegram_rejects(app, tmp_path):
    path = tmp_path / "a.jpg"
    path.write_bytes(b"x")
    with pytest.raises(TypeError):
        await app.reader.client.send_message(DELIVERY_CHAT, "x", reply_to_message_id=1)
    with pytest.raises(errors.MessageTooLongError):
        await app.reader.client.send_message(DELIVERY_CHAT, "x" * 4097, parse_mode="html")
    with pytest.raises(errors.MediaCaptionTooLongError):
        await app.reader.client.send_file(DELIVERY_CHAT, path, caption="x" * 1025, parse_mode="html")
    with pytest.raises(ValueError, match="ignores attributes"):
        attributes = [types.DocumentAttributeFilename("a")]
        await app.reader.client.send_file(DELIVERY_CHAT, [path, path], attributes=attributes)
    assert app.reader.client.sent == []
    # HTML tags do not count towards the limits.
    await app.reader.client.send_file(DELIVERY_CHAT, path, caption=f"<b>{'x' * 1024}</b>", parse_mode="html")
    assert len(app.reader.client.sent) == 1


async def test_login_prompt_needs_interactive(client):
    client.authorized = False
    with pytest.raises(RuntimeError):
        await client.start()
    client.interactive = True
    await client.start()
    assert await client.is_user_authorized()


async def test_client_records_posts_and_failures(app, tmp_path):
    files = [tmp_path / "a.jpg", tmp_path / "b.jpg"]
    for path in files:
        path.write_bytes(b"x")
    messages = await app.reader.client.send_file(DELIVERY_CHAT, files, caption="c")
    assert [m.id for m in messages] == app.reader.client.sent[0].ids == [1, 2]
    app.reader.client.fail("send_message", ConnectionError())
    with pytest.raises(ConnectionError):
        await app.reader.client.send_message(DELIVERY_CHAT, "x", reply_to=1)
    assert (await app.reader.client.send_message(DELIVERY_CHAT, "x", reply_to=1)).id == 3
    assert [sent.reply_to for sent in app.reader.client.sent] == [None, 1]
    assert len(app.reader.client.called("send_message")) == 2
