---
title: edits.py
version: 0.1.0
---

# edits.py

Read `newser.md` first. The only module that processes edits and deletions: it decides which get an alert, and whether an edit needs a new fact check. `reader.py` detects them and `sender.py` posts the alerts.

`run(app, chat_id)`

## Input

- `changes` of one source with status `new`.
- The changed message, its item, and the source's `fact_check` and `no_media`.
- `edit_rules` and `recheck_rules` from `rules.select`. Each rule says which edits to act on or to ignore.

## Output

- `changes.status`: `kept` or `ignored`; `changes.description`.
- `changes.verdict`, `note`, `note_links` when checked again.
- Cleared `summary`, `verdict`, `note`, `note_links` of an `open` item.
- `media.state = ignored` for media added by an ignored edit, if the item is `sent`.

## Processing

1. The message is `dropped`: `ignored`. The message is not yet `sorted`: leave the change for the next run.
2. Edit of a message in an `open` item: clear the item's `summary`, `verdict`, `note` and `note_links`, so delivery uses the current text.
3. Deletion: `kept`.
4. Edit with texts equal after collapsing whitespace and no media change: `ignored`, no LLM call.
5. Any other edit: one call, model key `edits`, with the old text, new text, numbers of media files added and removed, and both rule lists. Answer `{"post": bool, "recheck": bool, "description": str}`. `description` says in at most 25 words what changed.
6. `post` true: `kept`. `post` false: `ignored`; if the item is `sent`, also set the added `media` rows to `ignored` and delete their local files.
7. If the change is kept, `recheck` is true, the item is `sent`, the source has `fact_check: true` and the new text is not empty: call `factchecker.check` on the new text and store the result in the change. An `open` item needs no check here, because delivery checks its current text.

With `no_media: true`, media changes do not count.

## Requirements

1. On `LLMError` the change stays `new`.
2. Alerts are never summarized.

## Acceptance checks (with a fake LLM)

- An edit that only adds spaces: `ignored`, 0 LLM calls.
- "3 injured" edited to "3 dead" in a `sent` item with `fact_check: true`: `kept`, one fact check.
- The same with `fact_check: false`: `kept`, no fact check.
- A typo fix: `ignored`.
- A deletion: `kept`, 0 LLM calls.
- An edit in an `open` item: `summary` and `verdict` are cleared, no fact check here.
- A channel with `edit_rules`: the default `edit_rules` are not in the prompt.
