# Site Fetch Middleware v0.4 – one middleware, many site types

## Site types and how to configure them (middleware/sites.json)
| Type | Symptom | Config | Example site |
|---|---|---|---|
| A | Data is in the URL's response | `mode: http` (+ `extract`) | `books`, `slow-server` |
| B | Page shows data later via JavaScript | `mode: browser` + `waitFor` | `quotes-delayed` |
| C | Query only fills the search box; data loads after clicking Search | `actions` (fill / select / click / press / waitFor) | `quotes-search-form`, `uitap-click-to-load` |
| D | Page calls an internal API in the background | `capture: {urlContains}` → returns that API's JSON; then switch to calling the API directly with `mode: http` | `quotes-internal-api` → `quotes-api` |

### Actions (type C)
```json
"params":  { "term": { "in": "action", "required": true } },
"actions": [
  { "fill": "#searchBox", "value": "{term}" },
  { "click": "#searchButton", "waitForResponse": "/api/search" },
  { "waitFor": "table#results tbody tr" }
],
"extract": { "table": "table#results" }
```
Steps: `fill`, `click` (optional `waitForResponse`), `press` (+`key`), `select` (value or label), `check`,
`waitFor`, `waitForResponse`, `waitForNetworkIdle`, `sleep` (ms). `{param}` placeholders work in any value/selector.
`extract.table` turns any HTML table into rows using its header row.

### Finding selectors and APIs on a client site (F12)
- **Selector:** right-click the search box / button → Inspect → right-click the element → Copy → Copy selector.
  Prefer `#id` or `[name=...]` over long generated selectors.
- **Internal API (type D):** F12 → Network → Fetch/XHR → click Search → the request that returns the rows.
  Put part of its URL in `capture.urlContains`. The response shows `dataSource` (URL, method, request body) –
  use that to add a direct `mode: http` site (fastest, no browser).

## Endpoints
```
GET  /sites
GET  /sites/{site}/query?params=author%3DAlbert%20Einstein%26tag%3Dworld   (or named: ?author=...&tag=...)
POST /sites/{site}/query   {"params":{...}}
POST /sites/{site}/jobs    {"params":{...}}  -> jobId ;  GET /jobs/{jobId}
```
Key: header `X-Api-Key` (in /docs use the **Authorize** button). Empty `MIDDLEWARE_API_KEY` disables the check (local only).

## Tests after deploy
| site | params | Expect |
|---|---|---|
| books | page=2 | items, instant |
| slow-server | seconds=8 | ~8s |
| uitap-click-to-load | (none) | ~15-20s, items[0].message = "Data loaded with AJAX get request." |
| quotes-search-form | author=Albert Einstein&tag=world | quotes in items (or text) |
| quotes-internal-api | (none) | `data` = JSON from /api/quotes, `dataSource` shows the API URL |
| quotes-delayed | delay=60000 | ~60-80s, quotes in items |
If `status: action_failed`, the `error` field names the step and selector that failed.

## Deploy (Render free)
Push folder to GitHub → render.com → New → Blueprint → repo. Environment → copy `MIDDLEWARE_API_KEY`.
Warm up `/health` before tests (free tier sleeps after 15 min).

## Connector
Import `connector/apiDefinition.swagger.json`, Host = your Render URL, API key header `X-Api-Key`.
`ListSites` + `QuerySite` work for every site; `GetDelayedQuotes`, `SearchQuotes`, `GetBooks` are dedicated examples.
