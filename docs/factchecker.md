---
title: factchecker.py
version: 0.1.2
---

# factchecker.py

Read `newser.md` first. Checks the facts of an item once, and of an edited text when `edits.py` asks.

```python
run(app, item_id)
check(app, messages) -> (verdict, note, links)   # messages: source title, author, posted_at, text
```

## Input

- `run`: the item's messages with text, and `fact_check` of its sources.
- `factcheck.*` settings.

## Output

- `verdict`: `fake`, `confirmed`, `unverified`, `error` or `skipped`.
- `note` (at most 40 words) and `links` (URL array).
- `run` stores them in `items`; `check` only returns them.

## Tools given to the model

| Tool | Implementation |
|---|---|
| `web_search(query)` | `GET {searxng_url}/search?q=...&format=json`; returns title, URL and snippet of the first 8 results. SearXNG must list `json` in `search.formats`. |
| `read_webpage(url)` | `POST {browserless_url}/content` with `{"url": url}` (`?token=` if set); removes `script` and `style`, extracts text with BeautifulSoup, returns the first 8000 characters. |

## Requirements

1. `run` works only if `verdict IS NULL`. It stores `skipped` without an LLM call if no source has `fact_check: true` or there is no text.
2. `check` calls `llm.run_agent` with model key `factcheck` and at most `max_tool_calls` tool calls.
3. `read_webpage` accepts only `http` and `https` URLs whose host resolves to public IP addresses. Messages and web pages are untrusted and could otherwise make the agent request local services. This check does not cover redirects followed by browserless.
4. Give the model today's date and each `posted_at`.
5. The model answers `{"verdict": str, "note": str, "links": [url]}`:
   - `fake`: a reliable source contradicts a factual claim. Needs at least one link that a tool returned; otherwise the verdict is `unverified`.
   - `confirmed`: an independent source reports the same facts.
   - `unverified`: everything else, including opinions and messages without factual claims.
6. Remove links that no tool returned.
7. One check per item. Messages attached to a `sent` item do not start a new check.
8. On any failure the verdict is `error`; the post goes out without a note.

## Acceptance checks (with a fake LLM)

- `fact_check: false` on all sources: `skipped`, 0 LLM calls.
- An item with media only: `skipped`, 0 LLM calls.
- `fake` without a link from a tool becomes `unverified`.
- `read_webpage("http://127.0.0.1:8080")` is rejected.
