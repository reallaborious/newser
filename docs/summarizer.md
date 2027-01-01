---
title: summarizer.py
version: 0.1.2
---

# summarizer.py

Read `newser.md` first. Writes one text for an item when one of its sources asks for a summary.

`run(app, item_id)`

## Input

- Texts of the item's messages with source titles (authors for group chats), oldest first. Leave out messages without text and messages whose `expires_at` has passed.
- `summarize` of its sources; `summarize_rules` from `rules.select` over the sources with `summarize: true`.
- `summary_max_words`; `sender.caption_room(app, item_id)`.

## Output

- `items.summary`: plain text. Stays `NULL` if no source has `summarize: true` or there is no text.

## Requirements

1. Run only if `summary IS NULL`, at least one source of the item has `summarize: true`, and there is text.
2. Model key `summarize`, system prompt from `rules.prompt`. Fixed instructions: only facts present in the input; one text without repetition; in group chats attribute statements to their authors; no headline, links or topic tag; no mention of fact checks, edits or deletions.
3. Limits, which rules cannot override:
   - `summary_max_words`;
   - if the item has media to attach, `caption_room` characters, so that the summary and the media are one message. Ignore this limit if `caption_room` is below 200.
4. If the answer is over a limit, ask once to shorten it, then cut after the last full sentence within the limits.
5. Let `LLMError` propagate; the item is not delivered in this cycle.

## Acceptance checks (with a fake LLM)

- No source with `summarize: true`: 0 LLM calls.
- An item with media only: 0 LLM calls.
- A channel with `summarize_rules`: the default `summarize_rules` are not in the prompt.
- A 400-word answer with a limit of 150 words is stored with at most 150 words.
- With media attached, the summary is at most `caption_room` characters.
