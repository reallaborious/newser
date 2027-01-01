# version: 0.1.1
"""Fakes and factories for the tests. Nothing here contacts Telegram or an LLM.

Telegram objects are real Telethon types, so media properties (msg.sticker, msg.gif,
msg.photo, ...), msg.file and utils.get_peer_id behave as in production.

Clients:  FakeTelegramClient (owner account, for reader.py), FakeBot (app.bot),
          FakeReader (app.reader), FakeLLM (app.llm), FakeOpenAI (for llm.py).
Telegram: channel, basic_group, user, photo, document, webpage, poll.
Rows:     add_source, add_item, add_message, add_media, add_change.
App:      make_app, add_channel, write_config.

Every client fake records its calls: fake.calls, fake.called("method") and
fake.fail("method", error, times).

The Telegram client fakes raise TypeError for arguments the real TelegramClient does not
take, and FakeBot enforces the text and caption limits.
"""

from __future__ import annotations

import copy
import inspect
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import openai
import yaml
from openai.types.chat import ChatCompletion
from telethon import TelegramClient, errors, functions, types, utils

from newser import config
from newser.daemon import App
from newser.db import Database, to_iso, utcnow
from newser.reader import SourceRejected

try:  # openai 3 is built on httpx2, earlier versions on httpx
    import httpx2 as openai_http
except ImportError:
    import httpx as openai_http

DELIVERY_CHAT = -1001000000000


def _now() -> datetime:
    return utcnow().replace(microsecond=0)  # Telegram dates have whole seconds


# --- Telegram objects -------------------------------------------------------------------------


def channel(channel_id, title="Channel", *, username=None, megagroup=False, left=False,
            noforwards=False, forum=False) -> types.Channel:
    """A channel, or a supergroup with megagroup=True. left=True: the owner is not a member."""
    return types.Channel(
        id=channel_id, title=title, photo=types.ChatPhotoEmpty(), date=_now(), access_hash=1,
        username=username, broadcast=not megagroup, megagroup=megagroup, left=left,
        noforwards=noforwards, forum=forum,
    )


def basic_group(chat_id, title="Group", *, noforwards=False) -> types.Chat:
    return types.Chat(
        id=chat_id, title=title, photo=types.ChatPhotoEmpty(), participants_count=3, date=_now(),
        version=1, noforwards=noforwards,
    )


def user(user_id, first_name="User", last_name=None, *, username=None) -> types.User:
    return types.User(
        id=user_id, access_hash=1, first_name=first_name, last_name=last_name, username=username
    )


def photo(file_id, *, size=1000, width=800, height=600, ttl_seconds=None) -> types.MessageMediaPhoto:
    data = types.Photo(
        id=file_id, access_hash=1, file_reference=b"", date=_now(), dc_id=1,
        sizes=[types.PhotoSize("x", width, height, size)],
    )
    return types.MessageMediaPhoto(photo=data, ttl_seconds=ttl_seconds)


def document(file_id, kind="file", *, size=1000, name=None, duration=10,
             ttl_seconds=None) -> types.MessageMediaDocument:
    """Media of kind video, file, audio, voice, video_note, gif or sticker, with the attributes
    Telegram sends for that kind."""
    filename = types.DocumentAttributeFilename
    video = types.DocumentAttributeVideo
    kinds = {
        "file": lambda: ("application/pdf", [filename(name or "document.pdf")]),
        "video": lambda: ("video/mp4", [video(duration, 640, 480), filename(name or "video.mp4")]),
        "video_note": lambda: ("video/mp4", [video(duration, 384, 384, round_message=True)]),
        "voice": lambda: ("audio/ogg", [types.DocumentAttributeAudio(duration, voice=True)]),
        "audio": lambda: ("audio/mpeg", [
            types.DocumentAttributeAudio(duration, title="Title", performer="Performer"),
            filename(name or "audio.mp3"),
        ]),
        "gif": lambda: ("video/mp4", [
            video(duration, 320, 240, nosound=True), types.DocumentAttributeAnimated(),
            filename(name or "animation.mp4"),
        ]),
        "sticker": lambda: ("image/webp", [
            types.DocumentAttributeImageSize(512, 512),
            types.DocumentAttributeSticker(alt="🙂", stickerset=types.InputStickerSetEmpty()),
            filename(name or "sticker.webp"),
        ]),
    }
    mime_type, attributes = kinds[kind]()
    data = types.Document(
        id=file_id, access_hash=1, file_reference=b"", date=_now(), mime_type=mime_type,
        size=size, dc_id=1, attributes=attributes,
    )
    return types.MessageMediaDocument(document=data, ttl_seconds=ttl_seconds)


def webpage(url="https://example.com/a", *, photo_id=None) -> types.MessageMediaWebPage:
    """A link preview. It is not media, although msg.photo returns its picture."""
    picture = photo(photo_id).photo if photo_id else None
    page = types.WebPage(id=1, url=url, display_url=url, hash=0, photo=picture)
    return types.MessageMediaWebPage(webpage=page)


def poll(question, *options) -> types.MessageMediaPoll:
    answers = [
        types.PollAnswer(types.TextWithEntities(text, []), bytes([number]))
        for number, text in enumerate(options)
    ]
    data = types.Poll(id=1, question=types.TextWithEntities(question, []), answers=answers, hash=0)
    return types.MessageMediaPoll(poll=data, results=types.PollResults())


# --- client fakes -----------------------------------------------------------------------------


def _check_arguments(method: str, *args, **kwargs) -> None:
    """TypeError for arguments that the real TelegramClient method does not take."""
    inspect.signature(getattr(TelegramClient, method)).bind(None, *args, **kwargs)


def _shown_text(text: str, parse_mode) -> str:
    """What Telegram shows after Telethon applies parse_mode. Telethon's default is Markdown."""
    mode = utils.sanitize_parse_mode("md" if parse_mode == () else parse_mode)
    return mode.parse(text)[0] if mode else text


class _Recorder:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self._failures: dict[str, list[BaseException]] = defaultdict(list)

    def fail(self, method: str, error: BaseException, times: int = 1) -> None:
        """Make the next `times` calls of `method` raise `error`."""
        self._failures[method] += [error] * times

    def called(self, method: str) -> list[dict]:
        """The arguments of each call of `method`."""
        return [arguments for name, arguments in self.calls if name == method]

    def _call(self, method: str, /, **arguments) -> None:
        self.calls.append((method, arguments))
        if self._failures[method]:
            raise self._failures[method].pop(0)


class _FakeClient(_Recorder):
    def __init__(self, *entities):
        super().__init__()
        self.entities: dict[int, object] = {}  # marked id -> User, Chat or Channel
        for entity in entities:
            self.add_entity(entity)

    def add_entity(self, entity) -> int:
        """Make a user or chat known. Returns its marked id (the chat_id)."""
        chat_id = utils.get_peer_id(entity)
        self.entities[chat_id] = entity
        return chat_id

    def _entity(self, peer):
        """Look up like Telethon: a str is a username or link, never a numeric id."""
        if isinstance(peer, str):
            name = peer.rstrip("/").rsplit("/", 1)[-1].lstrip("@").lower()
            for entity in self.entities.values():
                if (getattr(entity, "username", None) or "").lower() == name:
                    return entity
            raise ValueError(f'Cannot find any entity corresponding to "{peer}"')
        chat_id = utils.get_peer_id(peer)
        if chat_id not in self.entities:
            raise ValueError(f"Could not find the input entity for {peer!r}")
        return self.entities[chat_id]

    async def connect(self):
        self._call("connect")

    async def disconnect(self):
        self._call("disconnect")

    async def get_entity(self, peer):
        self._call("get_entity", peer=peer)
        return self._entity(peer)

    async def get_input_entity(self, peer):
        self._call("get_input_entity", peer=peer)
        return utils.get_input_peer(self._entity(peer))


class FakeTelegramClient(_FakeClient):
    """Stand-in for the owner account's TelegramClient, for tests of reader.py.

    Build chats with add_entity, post, edit and delete. read_max holds the owner's read
    position per chat. authorized=False simulates a missing login; start() then raises
    unless interactive=True, because it would prompt.
    """

    flood_sleep_threshold = 60
    download_content = b"content"

    def __init__(self, *entities, me_id=1):
        self.me_id = me_id
        self.authorized = True
        self.interactive = False
        self.read_max: dict[int, int] = {}
        self._history: dict[int, dict[int, tuple]] = defaultdict(dict)  # -> (class, fields)
        self._last_id: dict[int, int] = defaultdict(int)
        self._self_id = me_id  # _self_id and _mb_entity_cache are used by Message._finish_init
        self._mb_entity_cache = {}
        super().__init__(*entities)

    # test side

    def post(self, chat_id, text="", *, media=None, grouped_id=None, sender_id=None,
             reply_to=None, msg_id=None, date=None, ttl_period=None, noforwards=False, out=False):
        """Add a message and return it. Ids increase by 1 in each chat."""
        entity = self.entities[chat_id]
        return self._add(
            chat_id, types.Message, msg_id, date=date or _now(), message=text, media=media,
            grouped_id=grouped_id, ttl_period=ttl_period, noforwards=noforwards, out=out,
            from_id=types.PeerUser(sender_id) if sender_id else None,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None,
            post=bool(getattr(entity, "broadcast", False)),
        )

    def post_service(self, chat_id, action=None, *, msg_id=None):
        return self._add(
            chat_id, types.MessageService, msg_id, date=_now(),
            action=action or types.MessageActionPinMessage(),
        )

    def edit(self, chat_id, msg_id, *, text=None, media=False):
        """Change text or media. media=None removes the media; omit it to keep it."""
        fields = self._history[chat_id][msg_id][1]
        if text is not None:
            fields["message"] = text
        if media is not False:
            fields["media"] = media
        fields["edit_date"] = _now()

    def delete(self, chat_id, *msg_ids):
        for msg_id in msg_ids:
            del self._history[chat_id][msg_id]

    def _add(self, chat_id, kind, msg_id, **fields):
        msg_id = msg_id or self._last_id[chat_id] + 1
        self._last_id[chat_id] = max(self._last_id[chat_id], msg_id)
        fields.update(id=msg_id, peer_id=utils.get_peer(chat_id))
        self._history[chat_id][msg_id] = (kind, fields)
        return self._message(chat_id, msg_id)

    def _message(self, chat_id, msg_id):
        """A new object for each request, as from Telegram. None if there is no such message."""
        if msg_id not in self._history[chat_id]:
            return None
        kind, fields = self._history[chat_id][msg_id]
        message = kind(**fields)
        message._finish_init(self, self.entities, None)
        return message

    def _by_id(self, chat_id, wanted):
        reply = isinstance(wanted, types.InputMessageReplyTo)
        msg_id = wanted.id if reply else wanted
        if chat_id is None:  # Telethon gives no chat for replies in basic groups
            chat_id = next(
                (c for c, e in self.entities.items()
                 if isinstance(e, types.Chat) and msg_id in self._history[c]),
                None,
            )
        message = self._message(chat_id, msg_id)
        if not reply or message is None or message.reply_to is None:
            return None if reply else message
        return self._message(chat_id, message.reply_to.reply_to_msg_id)

    def _select(self, chat_id, limit, min_id, max_id, reverse):
        ids = sorted(
            (i for i in self._history[chat_id] if i > min_id and (not max_id or i < max_id)),
            reverse=not reverse,
        )
        return [self._message(chat_id, i) for i in ids[:limit]]

    def _chat_id(self, entity) -> int:
        return utils.get_peer_id(self._entity(entity))

    # TelegramClient side

    async def is_user_authorized(self):
        self._call("is_user_authorized")
        return self.authorized

    async def start(self, *args, **kwargs):
        _check_arguments("start", *args, **kwargs)
        self._call("start")
        if not self.authorized:
            if not self.interactive:
                raise RuntimeError("start() would prompt for a phone number")
            self.authorized = True
        return self

    async def get_me(self):
        self._call("get_me")
        return types.User(id=self.me_id, is_self=True, access_hash=1, first_name="Owner")

    async def get_dialogs(self, *args, **kwargs):
        _check_arguments("iter_dialogs", *args, **kwargs)
        self._call("get_dialogs")
        return [
            SimpleNamespace(id=chat_id, entity=entity, name=utils.get_display_name(entity))
            for chat_id, entity in self.entities.items()
            if not isinstance(entity, types.User) and not getattr(entity, "left", False)
        ]

    async def get_permissions(self, entity, user=None):
        self._call("get_permissions", entity=entity, user=user)
        if getattr(self._entity(entity), "left", False):
            raise errors.UserNotParticipantError(None)
        return SimpleNamespace(is_admin=False, is_banned=False, has_left=False)

    async def get_messages(self, entity, limit=None, *, ids=None, min_id=0, max_id=0,
                           reverse=False):
        self._call("get_messages", entity=entity, limit=limit, ids=ids, min_id=min_id,
                   max_id=max_id, reverse=reverse)
        chat_id = None if entity is None else self._chat_id(entity)
        if ids is not None:
            if utils.is_list_like(ids):
                return [self._by_id(chat_id, i) for i in ids]
            return self._by_id(chat_id, ids)
        if limit is None and not (min_id and max_id):
            limit = 1  # Telethon's default
        return self._select(chat_id, limit, min_id, max_id, reverse)

    async def iter_messages(self, entity, limit=None, *, min_id=0, max_id=0, reverse=False):
        self._call("iter_messages", entity=entity, limit=limit, min_id=min_id, max_id=max_id,
                   reverse=reverse)
        for message in self._select(self._chat_id(entity), limit, min_id, max_id, reverse):
            yield message

    async def download_media(self, message, file=None, **kwargs):
        _check_arguments("download_media", message, file, **kwargs)
        self._call("download_media", message=message, file=file)
        if file is bytes:
            return self.download_content
        if file is None:
            raise ValueError("pass file= in tests")
        path = Path(file)
        if path.is_dir():
            info = getattr(message, "file", None)
            path /= (info and info.name) or f"{getattr(message, 'id', 0)}{(info and info.ext) or ''}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.download_content)
        return str(path)

    async def send_read_acknowledge(self, entity, message=None, *, max_id=None, **kwargs):
        _check_arguments("send_read_acknowledge", entity, message, max_id=max_id, **kwargs)
        chat_id = self._chat_id(entity)
        self._call("send_read_acknowledge", chat_id=chat_id, max_id=max_id)
        if max_id:
            self.read_max[chat_id] = max(max_id, self.read_max.get(chat_id, 0))
        return True

    async def __call__(self, request):
        """Only messages.GetPeerDialogsRequest is answered."""
        self._call("__call__", request=request)
        if not isinstance(request, functions.messages.GetPeerDialogsRequest):
            raise NotImplementedError(f"FakeTelegramClient: {type(request).__name__}")
        dialogs = []
        for wanted in request.peers:
            chat_id = utils.get_peer_id(wanted.peer)
            dialogs.append(types.Dialog(
                peer=utils.get_peer(chat_id), top_message=max(self._history[chat_id], default=0),
                read_inbox_max_id=self.read_max.get(chat_id, 0), read_outbox_max_id=0,
                unread_count=0, unread_mentions_count=0, unread_reactions_count=0,
                unread_poll_votes_count=0, notify_settings=types.PeerNotifySettings(),
            ))
        state = types.updates.State(pts=0, qts=0, date=_now(), seq=0, unread_count=0)
        return types.messages.PeerDialogs(
            dialogs=dialogs, messages=[], chats=[], users=[], state=state
        )


@dataclass
class Sent:
    """One successful send_message or send_file call of FakeBot."""

    method: str
    chat_id: int
    text: object  # message text, or the caption argument ("" if none)
    files: list  # [] for send_message
    reply_to: int | None
    ids: list[int]  # message ids of the post
    options: dict  # the other keyword arguments: parse_mode, voice_note, force_document, ...


class FakeBot(_FakeClient):
    """Stand-in for the bot TelegramClient (app.bot).

    sent and deleted record what happened in chats. permissions is what get_permissions
    returns. Set on_request to answer raw requests.
    """

    def __init__(self, *entities):
        super().__init__(*entities)
        self.sent: list[Sent] = []
        self.deleted: list[tuple[int, list[int]]] = []
        self.permissions = SimpleNamespace(
            is_admin=True, delete_messages=True, is_creator=False, is_banned=False, has_left=False
        )
        self.on_request = None
        self._ids = count(1)

    def _record(self, method, entity, text, files, reply_to, options, number):
        chat_id = utils.get_peer_id(entity)
        ids = [next(self._ids) for _ in range(number)]
        reply_to = getattr(reply_to, "id", reply_to)
        self.sent.append(Sent(method, chat_id, text, files, reply_to, ids, options))
        return [
            types.Message(id=i, peer_id=utils.get_peer(chat_id), date=_now(), message="")
            for i in ids
        ]

    async def start(self, *args, **kwargs):
        _check_arguments("start", *args, **kwargs)
        self._call("start", **kwargs)
        return self

    async def get_me(self):
        self._call("get_me")
        return types.User(id=2, is_self=True, bot=True, access_hash=1, first_name="Bot")

    async def get_permissions(self, entity, user=None):
        self._call("get_permissions", entity=entity, user=user)
        return self.permissions

    async def send_message(self, entity, message="", *, reply_to=None, **options):
        _check_arguments("send_message", entity, message, reply_to=reply_to, **options)
        self._call("send_message", entity=entity, message=message, reply_to=reply_to, **options)
        shown = _shown_text(message, options.get("parse_mode", ()))
        if not shown and not options.get("file"):
            raise ValueError("The message cannot be empty unless a file is provided")
        if len(shown) > 4096:
            raise errors.MessageTooLongError(None)
        return self._record("send_message", entity, message, [], reply_to, options, 1)[0]

    async def send_file(self, entity, file, *, caption=None, reply_to=None, **options):
        _check_arguments("send_file", entity, file, caption=caption, reply_to=reply_to, **options)
        self._call("send_file", entity=entity, file=file, caption=caption, reply_to=reply_to,
                   **options)
        album = utils.is_list_like(file)
        files = list(file) if album else [file]
        ignored = [n for n in ("attributes", "voice_note", "video_note") if options.get(n)]
        if album and ignored:
            raise ValueError(
                f"Telethon ignores {', '.join(ignored)} for a list of files; pass each file as "
                "InputMediaUploadedDocument with its attributes"
            )
        for text in caption if utils.is_list_like(caption) else [caption or ""]:
            if len(_shown_text(text or "", options.get("parse_mode", ()))) > 1024:
                raise errors.MediaCaptionTooLongError(None)
        for path in files:
            if isinstance(path, (str, Path)) and not Path(path).is_file():
                raise FileNotFoundError(path)
        messages = self._record(
            "send_file", entity, caption or "", files, reply_to, options, len(files)
        )
        return messages if album else messages[0]

    async def upload_file(self, file, **options):
        _check_arguments("upload_file", file, **options)
        self._call("upload_file", file=file, **options)
        return types.InputFile(id=next(self._ids), parts=1, name=Path(str(file)).name,
                               md5_checksum="")

    async def delete_messages(self, entity, message_ids, **options):
        _check_arguments("delete_messages", entity, message_ids, **options)
        self._call("delete_messages", entity=entity, message_ids=message_ids)
        ids = message_ids if utils.is_list_like(message_ids) else [message_ids]
        self.deleted.append((utils.get_peer_id(entity), [getattr(i, "id", i) for i in ids]))

    async def __call__(self, request):
        self._call("__call__", request=request)
        if self.on_request is None:
            raise NotImplementedError(f"FakeBot: set on_request for {type(request).__name__}")
        return self.on_request(request)


class FakeReader(_Recorder):
    """Stand-in for reader.Reader (app.reader) in tests of sender.py and daemon.py."""

    def __init__(self, db: Database | None = None):
        super().__init__()
        self.db = db
        self.chats: dict[str, int | Exception] = {}  # source -> chat_id, or what resolve raises
        self.positions: dict[int, int] = {}  # chat_id -> the owner's read position
        self.marked: list[tuple[int, int]] = []  # (chat_id, max_id) of each mark_read

    async def start(self):
        self._call("start")

    async def login(self):
        self._call("login")

    async def stop(self):
        self._call("stop")

    async def resolve(self, source: str) -> int:
        self._call("resolve", source=source)
        chat_id = self.chats.get(source)
        if chat_id is None and source.lstrip("-").isdigit():
            chat_id = int(source)
        if chat_id is None:
            raise SourceRejected(f"unknown source {source}")
        if isinstance(chat_id, Exception):
            raise chat_id
        if self.db and not self.db.one("SELECT 1 FROM sources WHERE chat_id = ?", (chat_id,)):
            add_source(self.db, chat_id, source)
        return chat_id

    async def fetch(self, chat_id: int) -> int:
        self._call("fetch", chat_id=chat_id)
        return 0

    async def download_pending(self, chat_id: int):
        self._call("download_pending", chat_id=chat_id)

    async def read_position(self, chat_id: int) -> int:
        self._call("read_position", chat_id=chat_id)
        return self.positions.get(chat_id, 0)

    async def mark_read(self, chat_id: int, max_id: int):
        self._call("mark_read", chat_id=chat_id, max_id=max_id)
        self.marked.append((chat_id, max_id))


# --- LLM fakes --------------------------------------------------------------------------------


@dataclass
class LLMCall:
    method: str  # "ask_json", "ask_text" or "run_agent"
    model_key: str
    system: str
    user: str
    tools: list = field(default_factory=list)
    max_calls: int | None = None


class FakeLLM:
    """Stand-in for llm.LLM (app.llm). Answers are used in call order.

    An answer is the value to return, an exception to raise, or a function of the LLMCall.
    A call without an answer left fails the test.
    """

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[LLMCall] = []

    async def ask_json(self, model_key, system, user):
        return self._answer(LLMCall("ask_json", model_key, system, user))

    async def ask_text(self, model_key, system, user):
        return self._answer(LLMCall("ask_text", model_key, system, user))

    async def run_agent(self, model_key, system, user, tools, max_calls):
        return self._answer(LLMCall("run_agent", model_key, system, user, list(tools), max_calls))

    async def close(self):
        pass

    def _answer(self, call: LLMCall):
        if call.model_key not in config.MODEL_KEYS:
            raise KeyError(call.model_key)
        self.calls.append(call)
        if not self.answers:
            raise AssertionError(f"unexpected {call.method} call with model {call.model_key}")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer(call) if callable(answer) else answer


class FakeOpenAI:
    """Stand-in for openai.AsyncOpenAI in tests of llm.py. Replies are used in call order."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.closed = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **request):
        self.requests.append(copy.deepcopy(request))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def close(self):
        self.closed = True


_tool_call_ids = count(1)


def completion(content=None, *, tool_calls=()) -> ChatCompletion:
    """A chat completion. tool_calls: (name, arguments as dict or JSON string) pairs."""
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = [
            {
                "id": f"call_{next(_tool_call_ids)}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args if isinstance(args, str) else json.dumps(args),
                },
            }
            for name, args in tool_calls
        ]
    choice = {"index": 0, "message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}
    return ChatCompletion.model_validate(
        {"id": "1", "object": "chat.completion", "created": 0, "model": "m", "choices": [choice]}
    )


def _request():
    return openai_http.Request("POST", "http://llm.test/v1/chat/completions")


def api_error(status: int) -> openai.APIStatusError:
    if status == 429:
        kind = openai.RateLimitError
    elif status >= 500:
        kind = openai.InternalServerError
    else:
        kind = openai.APIStatusError
    response = openai_http.Response(status, request=_request())
    return kind(f"HTTP {status}", response=response, body=None)


def connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=_request())


# --- database rows ----------------------------------------------------------------------------

_file_ids = count(1000)


def _insert(db: Database, table: str, values: dict) -> int:
    """Times are stored as ISO text, lists and dicts as JSON."""
    for key, value in values.items():
        if isinstance(value, datetime):
            values[key] = to_iso(value)
        elif isinstance(value, (list, tuple, dict)):
            values[key] = json.dumps(value)
    return db.insert(table, **values)


def add_source(db, chat_id, title="Source", *, is_group=False, last_fetched_id=0,
               last_fetch_at=None, read_marked_id=0) -> int:
    _insert(db, "sources", {
        "chat_id": chat_id, "title": title, "is_group": is_group,
        "last_fetched_id": last_fetched_id, "last_fetch_at": last_fetch_at,
        "read_marked_id": read_marked_id,
    })
    return chat_id


def add_item(db, *, topic="other", group_chat_id=None, created_at=None, **columns) -> int:
    return _insert(db, "items", {
        "topic": topic, "group_chat_id": group_chat_id, "created_at": created_at or utcnow(),
        **columns,
    })


def add_message(db, chat_id, msg_id, text="", *, msg_ids=None, posted_at=None, status="sorted",
                **columns) -> int:
    msg_ids = list(msg_ids or [msg_id])
    return _insert(db, "messages", {
        "chat_id": chat_id, "msg_id": msg_id, "last_msg_id": max(msg_ids), "msg_ids": msg_ids,
        "posted_at": posted_at or utcnow(), "text": text, "status": status, **columns,
    })


def add_media(db, message_id, kind="photo", *, msg_id=None, file_id=None, meta=None,
              state="ready", path=None, **columns) -> int:
    """A `path` that does not exist is created as a small file."""
    if msg_id is None:
        msg_id = db.one("SELECT msg_id FROM messages WHERE id = ?", (message_id,))["msg_id"]
    if path is not None:
        if not Path(path).exists():
            Path(path).write_bytes(b"content")
        path = str(path)
    return _insert(db, "media", {
        "message_id": message_id, "msg_id": msg_id, "file_id": file_id or next(_file_ids),
        "kind": kind, "meta": meta or {}, "state": state, "path": path, **columns,
    })


def add_change(db, message_id, kind="edit", *, old_text="", new_text=None, added=(), removed=(),
               status="new", detected_at=None, **columns) -> int:
    return _insert(db, "changes", {
        "message_id": message_id, "kind": kind, "old_text": old_text, "new_text": new_text,
        "added": list(added), "removed": list(removed), "status": status,
        "detected_at": detected_at or utcnow(), **columns,
    })


# --- application ------------------------------------------------------------------------------


def write_config(directory: Path, *, topics: str | None = None, **settings) -> Path:
    """Write config.yaml, topics.toml and channels/ into `directory`. `settings` are top-level
    keys of config.yaml."""
    data = {
        "data_dir": str(directory / "data"),
        "telegram": {
            "api_id": 1, "api_hash": "hash", "bot_token": "1:token",
            "delivery_chat": DELIVERY_CHAT,
        },
        "llm": {
            "base_url": "http://llm.test/v1", "api_key": "key",
            "models": {key: f"model-{key}" for key in config.MODEL_KEYS},
        },
        **settings,
    }
    (directory / "channels").mkdir(parents=True, exist_ok=True)
    (directory / "topics.toml").write_text(
        topics or 'tech = ["Software, hardware, AI"]\n', encoding="utf-8"
    )
    path = directory / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    path.chmod(0o600)
    return path


def make_app(directory: Path, **settings) -> App:
    """An App with an in-memory database and fakes for Telegram and the LLM."""
    cfg = config.load(write_config(directory, **settings))
    db = Database(":memory:")
    delivery = channel(utils.resolve_id(DELIVERY_CHAT)[0], "Delivery", megagroup=True)
    return App(
        cfg, topics=config.load_topics(cfg.topics_file), db=db, llm=FakeLLM(),
        reader=FakeReader(db), bot=FakeBot(delivery),
    )


def add_channel(app: App, chat_id: int, title="Source", *, is_group=False, **settings) -> int:
    """An active source: a `sources` row and a channel file with `settings`."""
    path = app.cfg.channels_dir / f"{chat_id}.yaml"
    path.write_text(yaml.safe_dump({"source": chat_id, **settings}), encoding="utf-8")
    app.channels[chat_id] = config.load_channel(path)
    add_source(app.db, chat_id, title, is_group=is_group)
    return chat_id
