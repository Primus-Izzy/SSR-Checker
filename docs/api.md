# API

All endpoints are unauthenticated JSON unless noted. Errors are `{"error": "message"}` with a 4xx or 5xx status:

| Status | When |
| --- | --- |
| 400 | invalid input, no usable URLs, too many URLs, or a `Host` that is not in `SSR_ALLOWED_HOSTS` |
| 403 | a state-changing request sent by another web site (browser `Sec-Fetch-Site` or `Origin`); API clients that send neither header are not affected |
| 404 | unknown job, screenshot or path; `GET /api/jobs` while `SSR_LIST_JOBS` is off |
| 409 | cancelling a job that is not running; a PDF of a job without results |
| 413 | upload or pasted list over `SSR_MAX_UPLOAD_MB` |
| 429 | over the job creation rate limit (`SSR_RATE_LIMIT`); `Retry-After` says when to try again |
| 503 | too many jobs running or waiting, the results storage is full, or another PDF is being made; with `Retry-After` |

| Method and path | Purpose |
| --- | --- |
| `POST /api/jobs` | Start a job. JSON body `{"urls": [...] or "one per line", "options": {...}}`, or multipart form with `file`, `urls`, `url_column`, `timeout`, `concurrency`, `viewport`, `settle_ms`. Returns 202 with the job, a `rejected` list of unusable inputs (the first 50, with the reason) and `rejected_count`. Every request counts against the rate limit. |
| `GET /api/jobs` | The 50 most recent jobs, only when `SSR_LIST_JOBS=1` (a job id is the only key to its results). |
| `GET /api/jobs/<id>` | Job status: `queued`, `running`, `completed`, `cancelled`, `failed` or `interrupted`; `done`, `total`, `current`, `finished`. |
| `GET /api/jobs/<id>/results` | `{job, summary, results}`; results appear as they finish. |
| `POST /api/jobs/<id>/cancel` | Stop starting new URLs (pages in progress finish). 409 if the job is not running. |
| `GET /api/jobs/<id>/export.json` / `.csv` / `.pdf` | Downloads. The PDF needs at least one result. |
| `GET /jobs/<id>/shots/<name>` | Screenshot PNG named in a result. |
| `GET /health` | `{"status": "ok"}` |

Options: `timeout` 5-120 seconds, `concurrency` 1 to `SSR_MAX_CONCURRENCY`, `viewport` `desktop` or `mobile`, `settle_ms` 0-5000. Other options are ignored; the delay between loads of one host is a server setting.

URLs whose host is a literal internal address or a reserved name are rejected when the job is created. Names are resolved when each page is loaded: a URL that resolves to an internal address, or redirects to one, fails with the reason (`"error": "Blocked: ..."` or `"The page redirected to ..., which is blocked: ..."`), and requests the page itself made to such addresses are listed in `warnings` ("A request to ... was blocked: ...").

## Result

```json
{
  "url": "https://example.com/", "final_url": "https://example.com/", "status": "ok",
  "http_status": 200, "verdict": "partially server-rendered", "score": 91.2,
  "is_ssr_enabled": true,
  "content_match": 85.4, "metadata_match": 100.0, "structured_data_match": 100.0, "link_match": 100.0,
  "breakdown": {"content": {"value": 85.4, "weight": 0.6, "points": 51.24}, "...": {}},
  "metadata_differences": [{"field": "title", "server": "A", "client": "B", "description": "..."}],
  "missing_words": ["recommended"],
  "warnings": ["..."], "redirects": [],
  "server": {"words": 117, "dom_nodes": 28, "load_ms": 310, "title": "...", "...": "..."},
  "client": {"words": 137, "dom_nodes": 30, "load_ms": 1997, "settled": "quiet", "...": "..."},
  "screenshots": {"server": "0001-server.png", "client": "0001-client.png", "diff": "0001-diff.png"}
}
```

`status` is `ok`, `http_error` (the server answered 4xx/5xx; no score) or `failed` (`error` says why; no score).

Finished jobs are deleted after `SSR_JOB_RETENTION_HOURS` (7 days by default) and when storage runs short; download what you want to keep.
