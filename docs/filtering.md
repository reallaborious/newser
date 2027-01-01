---
title: filtering.py
version: 0.1.2
---

# filtering.py

Read `newser.md` first. Decides once per new message whether to keep or drop it. Edits and deletions belong to `edits.py`.

`run(app, chat_id)`

## Input

- `messages` with status `new`: `text`, `context`, and the kinds of their media.
- `drop` and `bypass` from `rules.select`; `media_bypass` and `no_media` of the source.

## Output

- `messages.status`: `kept` or `dropped`.

## Media-only messages (empty `text`)

No LLM call. `dropped` if `no_media` is true. Otherwise `kept` if at least one of its media kinds is in `media_bypass`, else `dropped`.

## Messages with text

One LLM call with both rule lists, answer `{"drop_match": bool, "bypass_match": bool}`. The message is kept if `bypass_match` is true or `drop_match` is false.

Model key: `filter_basic` if the channel file sets neither `drop` nor `bypass`, otherwise `filter_smart`.

| Channel `drop` | Channel `bypass` | Result |
|---|---|---|
| empty | empty | default `drop` rules apply (advertisements) |
| set | empty | only the channel's `drop` rules apply; an advertisement is dropped only if one covers it |
| empty | set | default `drop` rules apply; `bypass` matches are kept |
| set | set | the channel's `drop` rules apply; `bypass` matches are kept |

The default `bypass` list is empty. Media follows the decision on its message.

## Requirements

1. The model only reports matches; Python code applies the decision.
2. An empty rule list gives `false`.
3. Pass `context`, so short replies in group chats can be judged.
4. Read only status `new`. Changed rules do not re-filter old messages.
5. On `LLMError` the message stays `new`; continue with the next one.

## Acceptance checks (with a fake LLM)

- `drop: []`, `bypass: ["Raffle"]`: a raffle advertisement is kept, another advertisement is dropped, an ordinary news post is kept.
- Both empty: an advertisement is dropped, an ordinary news post is kept.
- `drop: ["sports"]`: an advertisement unrelated to sports is kept.
- A photo without text is kept with default settings, and dropped with `no_media: true` or `media_bypass: []`.
