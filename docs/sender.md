---
title: sender.py
version: 0.1.2
---

# sender.py

Read `newser.md` first. Posts items and alerts to the delivery chat, and marks source messages as read after the owner has read the posts.

```python
deliver(app, item_id)
deliver_alert(app, change_id)
deliver_late(app, item_id)
sync_read(app)
expire(app)
caption_room(app, item_id) -> int
```

## Input

- Rows in `items`, `messages`, `media`, `changes`.
- `telegram.delivery_chat`, the bot client (`app.bot`), `reader.read_position`.

## Output

- Posts in `delivery_chat`.
- `items.status`, `items.post_ids`, `messages.post_msg_id`, `media.state`, `changes.status`.
- `sources.read_marked_id`; read marks in source chats.

## Delivery chat

It must be a supergroup with Topics (forum mode) off, with the bot and the owner as members. The bot is an administrator with the right to delete messages, which `expire` needs. Only in a supergroup do the bot and the owner see the same message ids. Check this at start and stop with an error otherwise. A new Telegram group is a basic group; setting "Chat history for new members" to "Visible" converts it to a supergroup.

## Text

HTML parse mode; all source text is escaped. Lengths count visible characters. Split plain text at line breaks before adding HTML: at most 4096 per text message and 1024 per caption.

Item post:

```
#topic
⚠️ Fake: <note> <evidence links>       (verdict is fake)
Not confirmed.                         (verdict is unverified and a source has report_unverified)

<text>

Media not attached.                    (a media row of the item is skipped)
<source links>
```

`<text>`:

- `summary`, if set;
- otherwise, channel item: the text of its longest message;
- otherwise, group item: `Author: text` lines of the messages with text, oldest first.

A media-only item has no `<text>`. Source links use the source title as link text; title only if there is no link or the message is deleted.

`caption_room` is 1024 minus the length of the item post without `<text>`.

Alert, sent as a reply to the first post of the item, without any summary:

```
✏️ Edited: <description>   (or "🗑 Deleted")
⚠️ Fake: <note> <evidence links>       (same two warning lines as above, from the change)
Was: <removed sentences>               (deletion: the old text instead of Was and Now)
Now: <added sentences>
<source link or title>
```

Sentences are compared with `difflib.SequenceMatcher`. If more than half of them differ, show the full old and new texts.

## Media

An item post carries all media of all its messages, from all sources. Post and media are one message where Telegram allows it.

- Item files: `media` rows in state `ready` with `removed = 0`, in message order. A `file_id` already posted for the item is marked `posted` without sending.
- Alert files: the files added or removed by the change that have not been posted.
- Albums: photos and videos together (up to 10), files together (up to 10), audio together (up to 10). Voice messages, video notes, GIFs and stickers are sent one by one.
- Each file arrives as the same kind as in the source: voice as voice message, video note as round video, sticker as sticker, GIF as animation, file as document. Use the name, duration, width and height in `meta`.
- The text is the caption of the first album if it has at most 1024 characters and the first file takes a caption (stickers and video notes do not). Otherwise send the text first, then the media as replies.
- After a successful send: state `posted`, delete the local file. A failed send leaves the row `ready` and increments `attempts`; after 3 attempts set `skipped`.

Messages whose `expires_at` has passed are never posted.

## deliver

1. Post each item once. If all its messages have expired, set them to `dropped`, clear their `item_id` and delete the item.
2. After the first successful call: set status `sent`, store `post_ids`, and set `post_msg_id` of every message of the item to the last id of the post.
3. If the first call fails, the item stays `open`.

## deliver_alert

Reply with the alert and its files. On success set the change to `sent` and append the ids to `items.post_ids`. If `post_ids` is empty, send without a reply.

## deliver_late

For a `sent` item that has `ready` media or messages without `post_msg_id` (duplicates that arrived after the post, failed media):

1. Do nothing if the item has a change in state `new` or `kept`, or if media of those messages is still `new`.
2. Send the unposted files with `removed = 0` as replies, with the source links as caption, and append the ids to `items.post_ids`. If `post_ids` is empty, send without a reply.
3. Set each missing `post_msg_id` to the id of the last reply, or to the highest `post_msg_id` of the item if nothing was sent.

## sync_read

1. `pos = reader.read_position(delivery_chat)`. Only the owner's reading counts.
2. A message is **resolved** if it is `dropped`, deleted, expired, or has `post_msg_id <= pos`.
3. For each source:
   - `first` = lowest `msg_id` of an unresolved message;
   - `target` = highest `last_msg_id` of a resolved message below `first` (of all resolved messages if none is unresolved);
   - if `target > read_marked_id`, call `reader.mark_read(chat_id, target)` and store `target`.
4. Never call `mark_read` for `delivery_chat`.

## expire

For a `sent` item whose messages all have `expires_at` in the past: delete its `post_ids` from `delivery_chat`, clear `post_ids`, and delete its local files.

## Acceptance checks (with fake clients)

- Message 1 (post unread) and message 2 (dropped): nothing is marked.
- The owner reads the post for message 1: the source is marked up to 2.
- Another member reads the post and the owner does not: nothing is marked.
- A summarized item from 3 sources with 4 photos and 1 video: one album with the summary as caption.
- An item with a photo and a document: two messages, the second a reply.
- The same `file_id` from two sources is sent once.
- A deletion or edit after posting, or before it: an alert replying to the item post.
- The posts of an item whose messages have all expired are removed.
