---
title: sorter.py
version: 0.1.2
---

# sorter.py

Read `newser.md` first. Puts each kept message into an item: an existing item reporting the same news, or a new item with one topic.

`run(app, chat_id)`

## Input

- `messages` of one source with status `kept`, in `msg_id` order.
- `app.topics` (from `topics.toml`), `merge_window`, `merge_candidates`, `media_group_gap`.

## Output

- `messages.item_id` set, status `sorted`.
- New rows in `items`: `topic`, `group_chat_id`, status `open`.

## Media-only messages (empty `text`)

No LLM call, and never a merge candidate.

1. Let P be the previous message of the same chat and author. If the message was posted within `media_group_gap` after P and P's item is `open`, attach it to that item.
2. Otherwise create an item with topic `other` (group chats: with `group_chat_id`).

## Messages with text, channel sources

1. Candidates: the newest `merge_candidates` channel items (`group_chat_id IS NULL`) with at least one message with text, created within `merge_window`, any topic. For each give the id, `delivered` (status `sent`) and the first 300 characters of its longest message.
2. Merge call, model key `sorter`, answer `{"item_id": int or null}`:
   - match only if the candidate reports the same event as the message;
   - for a delivered candidate, match only if the message adds no new facts.
3. Match: attach the message. The item keeps its topic.
4. No match, or an id that is not a candidate: make the topic call, then create an item.

## Messages with text, group chat sources

1. Make the topic call with `context` and up to 5 previous messages of the chat as background. Only the new message is classified.
2. Attach to the `open` item with the same `group_chat_id` and topic; otherwise create one. Group items are never merged across sources.

## Grouping media posted before its text

After attaching a message with text: take the previous message of the same chat and author. If it was posted within `media_group_gap` before, and its `open` item holds only media-only messages, move all of them to the current item and delete the empty item.

## Topic call

- Model key `sorter`.
- The system prompt lists every topic with its rules and contains: "Choose a topic only if its description covers the entire message. If no description covers all of it, answer other."
- Answer `{"topic": "<key>"}`: exactly one topic.
- A key that is neither in `topics.toml` nor `other`: retry once, then use `other`.

## Requirements

1. A changed `topics.toml` does not re-sort old messages.
2. On `LLMError` the message stays `kept`.
3. Process messages one at a time, so a duplicate later in the same batch finds the item.
4. Attaching a message to an `open` item clears the item's `summary`, `verdict`, `note` and `note_links`.

## Acceptance checks (with a fake LLM)

- Two channels post the same event: one item with 2 messages.
- The model answers an unknown topic twice: `other`.
- A repeat of a delivered item without new facts: attached to it.
- A follow-up with new facts after delivery: new item.
- Two photos without text, 1 minute apart, same source: one item, 0 LLM calls.
- A photo, then a text 1 minute later by the same author: one item with the text's topic.
