---
title: reader.py
version: 0.1.2
---

# reader.py

Read `newser.md` first. This is the only module that uses the owner's account.

## Input

- `telegram.api_id`, `telegram.api_hash`, session `data_dir/user.session`.
- `source`, `recheck_window` and `no_media` from `app.source_cfg`.
- Rows in `sources`, `messages`, `media`.

## Output

- Rows in `sources`, `messages` (status `new`), `media` and `changes` (status `new`).
- Files in `data_dir/media/`.
- Read marks in source chats, when `sender.py` asks.

## Interface

```python
class Reader:
    async def start(self)                     # error if not logged in
    async def login(self)                     # interactive, CLI only
    async def resolve(self, source: str) -> int          # chat_id; upserts `sources`
    async def fetch(self, chat_id: int) -> int           # new messages plus changes stored
    async def download_pending(self, chat_id: int)       # media of kept and sorted messages
    async def read_position(self, chat_id: int) -> int   # owner's highest read message id
    async def mark_read(self, chat_id: int, max_id: int)
```

## Sources

1. At start call `get_dialogs()` once, so numeric ids of private chats resolve.
2. `source` is `@username`, `https://t.me/<name>` or a numeric chat id. `chat_id` is `telethon.utils.get_peer_id(entity)`.
3. The daemon never joins chats. Reject, with a log message, a source the owner is not a member of.
4. A new source: set `last_fetched_id` to the newest message id and store no messages.

## fetch: first re-read stored messages

5. Take the chat's messages posted within `recheck_window` that are not `dropped` and not deleted. Request them with `get_messages(chat_id, ids=...)` using all their `msg_ids`. A `None` result means that id was deleted.
6. All ids of a message deleted: set `deleted_at`. Insert a `delete` change unless `expires_at` has passed.
7. Otherwise, if the text or the set of `file_id`s differs from the stored one: insert an `edit` change (`old_text`, `new_text`, `added`, `removed`), update `text`, add `media` rows for new files and set `removed = 1` on missing ones. Keep `msg_id` and `last_msg_id` unchanged.
8. A failed request is never treated as a deletion.

## fetch: then read new messages

9. Use `iter_messages(chat_id, min_id=last_fetched_id, reverse=True, limit=200)`. Insert rows and update `last_fetched_id` in one transaction.
10. Messages with the same `grouped_id` make one row; `text` joins their non-empty captions. If 200 messages were returned and the last one belongs to an album, leave that whole album for the next fetch.
11. Skip service messages and the owner's own messages.
12. `text` is `msg.raw_text`. Polls, locations, venues, contacts and dice are written as one line of text. A poll line has the question and options, not vote counts.
13. One `media` row per photo or document. Test the kind in this order: sticker, gif, video_note, voice, video, audio, photo, file. A link preview is not media, although `msg.photo` returns its picture, so check the type of `msg.media`. If the source has `no_media: true`, the row gets state `ignored`; this also applies to media added by an edit.
14. `expires_at` comes from the message's `ttl_period`.
15. Group chats: `author` is the sender's display name; `context` is the replied-to text, at most 500 characters.
16. `link`: public `https://t.me/<username>/<id>`; private channel or supergroup `https://t.me/c/<chat_id without -100>/<id>`; basic group `NULL`.
17. `fetch` never marks anything as read. When it has reached the newest message, set `sources.last_fetch_at` to the time the fetch started.

## download_pending

18. For `media` rows in state `new` whose message is `kept` or `sorted`:
    - set `skipped` if the chat or message has `noforwards`, the media is view-once (`ttl_seconds`), the file exceeds `max_media_mb`, or the message or file was deleted;
    - otherwise download to `data_dir/media/<chat_id>/` and set `ready`;
    - after 3 failed attempts set `skipped`.

## Other

19. `read_position` calls `messages.GetPeerDialogsRequest(peers=[InputDialogPeer(input_peer)])` and returns `dialogs[0].read_inbox_max_id`.
20. `mark_read` calls `send_read_acknowledge(chat_id, max_id=max_id)`.
21. On a `FloodWaitError` longer than `flood_sleep_threshold`, send no requests for that source until the wait ends.

## Acceptance checks (with a fake Telethon client)

- The first fetch of a new source stores 0 rows.
- An album of 3 photos with one caption gives 1 message and 3 `media` rows.
- Changed text on the second fetch gives 1 `edit` change.
- A deleted message gives 1 `delete` change; a failed request gives none.
- An expired auto-delete message gives no change.
- A second fetch with no new or changed messages stores nothing.
- `fetch` makes no read-acknowledge call.
- With `no_media: true`, nothing is downloaded.
