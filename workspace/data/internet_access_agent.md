# Internet Access Agent — Handoff Guide

## Agent
- **id:** `internet_access_agent` — **name:** Internet Access Agent
- **Tool:** `web_access` (`action='search' | 'fetch'`)
- **Model profile:** `global` (same as other agents)

## What it does
- `search`: live web search (DuckDuckGo, Bing fallback). Returns title, URL and snippet per result.
- `fetch`: fetches a public `http(s)` URL, extracts title + readable text (default 8000 chars, max 20000). Blocks private/local URLs, 15s timeout.

## How other agents should call it
Delegate — do not summarise from memory or invent URLs. Pass the full request:

```
Internet Access Agent: search for "latest Python 3.13 release notes" and fetch the top result.
Internet Access Agent: fetch https://example.com/article and summarise what it actually says.
```

Tool calls (made by this agent, not by callers):
```json
{"action": "search", "query": "latest Python 3.13 release notes", "max_results": 5}
{"action": "fetch", "url": "https://example.com/article", "max_chars": 8000}
```

## Return format
Markdown with: query/URL, source, exact titles + URLs, fetched excerpt/summary grounded only in tool output, truncation note if any, and 2–3 next steps (fetch a result / refine query / related search).

## When to use it
- `default` / `analyst`: any fact, price, documentation or current info not in local files.
- `reporter`: background / verification beyond `search_news` — fetch the source article itself.
- `coder`: current docs, library releases, error messages and API references.
- Media/voice agents: research a prompt, topic or source before generating.

## Limitations (report honestly)
- Public web only: no logins, paywalls, or private/local URLs.
- Sites may return HTTP 403/404 or time out — report the exact error and offer another query/URL.
- Never invent a title, URL, date or quote that the tool did not return.
