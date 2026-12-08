# SSR Checker

SSR Checker shows what a server sends and what a browser makes of it. Each URL is loaded twice in headless Chromium, once with JavaScript turned off (what a crawler that does not run scripts sees) and once with JavaScript on (what a visitor sees). It compares the visible text, the SEO metadata, the JSON-LD structured data and the links, takes screenshots of both, and gives a score from 0 to 100.

![Results in advanced mode](docs/screenshots/results-advanced-desktop.png)

## What it does

- Single URLs or bulk lists (paste, or upload TXT, CSV, JSON or XLSX).
- Verdict per page: server-rendered, partially server-rendered or client-rendered.
- Score = 60% content match + 20% metadata + 10% structured data + 10% links ([how each is computed](docs/how-it-works.md)).
- Reports the redirects it followed, JavaScript that rewrites the title or meta tags, and the words that only exist after JavaScript ran.
- Screenshots without and with JavaScript, plus a diff image.
- Exports: PDF report, JSON, CSV.
- Simple and advanced result views, filters, live progress, cancel button.
- Honest user agent (`SSR-Checker/1.0 (+https://github.com/Primus-Izzy/SSR-Checker; ...)`) and a delay between loads of the same host (default 1 s).
- Refuses to load internal addresses: loopback, private and link-local networks, cloud metadata services and the other special ranges, checked again for every redirect, subresource and WebSocket, at connection time ([SECURITY.md](SECURITY.md)).

## Limits

- It analyses one anonymous first visit: no login, no cookie-banner clicks, no interaction. A/B tests and personalised pages can differ between runs.
- The rendered version is read after the DOM has been quiet for 1 s (at most 10 s). Pages that keep changing are flagged.
- Words are split on whitespace and punctuation, so for Chinese, Japanese and similar text the content match is coarse.
- Jobs run inside the web process and are stored as files in `data/`. A restart marks running jobs as interrupted, and finished jobs are deleted after 7 days (configurable). There is no database, queue or user accounts.
- Pages on your own machine (`localhost`) and on private networks are refused, because a public instance must not reach them. To analyse a site running on your machine, start the app with `SSR_UNSAFE_ALLOW_LOOPBACK=1` (local testing only, see [SECURITY.md](SECURITY.md)); sites on your LAN cannot be analysed.
- **No login.** Use it on your own machine, or read [Deployment](#deployment) before anyone else can reach it.

## Quick start with Docker Compose

```bash
docker compose up --build
# open http://localhost:5000
```

The port is published on 127.0.0.1 only, so only your machine can reach it. Results are kept in the `ssr-data` volume.

## Quick start without Docker

Python 3.10 or newer.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
playwright install chromium        # or: export SSR_CHROMIUM_PATH=/path/to/chrome
python run.py                      # http://127.0.0.1:5000
```

Sample input files are in [`examples/`](examples) and linked from the start page.

## Configuration

All settings are optional environment variables (see [`.env.example`](.env.example)).

| Variable | Default | Meaning |
| --- | --- | --- |
| `SSR_ENV` | `development` | `production` refuses to start without a real `SECRET_KEY` |
| `SECRET_KEY` | generated per process | 32+ random characters; signs Flask sessions (the app does not use sessions yet); required with `SSR_ENV=production` |
| `SSR_DATA_DIR` | `./data` | jobs, results, screenshots |
| `SSR_MAX_URLS_PER_JOB` | `500` | URLs allowed in one job |
| `SSR_MAX_CONCURRENCY` | `5` | pages analysed in parallel in one job |
| `SSR_MAX_RUNNING_JOBS` | `1` | jobs running at once; the others wait |
| `SSR_MAX_QUEUED_JOBS` | `10` | jobs waiting to start; more are refused with 503 |
| `SSR_MAX_PAGE_LOADS` | `5` | page loads at the same time across all jobs |
| `SSR_HOST_DELAY` | `1.0` | seconds between two loads of the same host; at least 0.5, and no request can change it |
| `SSR_MAX_UPLOAD_MB` | `5` | upload (and pasted list) size limit |
| `SSR_RATE_LIMIT` | `30/hour` | job creation requests per client, as `N/second`, `N/minute`, `N/hour` or `N/day`; `0` turns it off |
| `SSR_TRUSTED_PROXY_HOPS` | `0` | reverse proxies in front of the app. `0`: the client is the socket address and `X-Forwarded-For` is ignored; `1`: the last `X-Forwarded-For` entry (set by your proxy) is the client |
| `SSR_JOB_RETENTION_HOURS` | `168` | finished jobs and their screenshots are deleted after this many hours; `0` keeps them |
| `SSR_MAX_STORED_JOBS` | `200` | finished jobs kept at most; the oldest are deleted first |
| `SSR_MAX_DATA_MB` | `4096` | disk budget for jobs and screenshots. Over it, the oldest finished jobs are deleted; if that is not enough, screenshots stop and new jobs are refused |
| `SSR_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` | host names the app answers to (it refuses others, which stops DNS-rebinding attacks on the app); add your domain when you serve it under one, `*` turns the check off |
| `SSR_LIST_JOBS` | off | `1` lets `GET /api/jobs` list every job. Leave it off when more than one person uses the app: a job id is the only key to its results |
| `SSR_CHROMIUM_PATH` | Playwright's browser | use an existing Chromium or Chrome |
| `SSR_BLOCKED_NETWORKS` | none | extra networks pages must never reach, comma-separated CIDRs (for example your office's public range) |
| `SSR_UNSAFE_ALLOW_LOOPBACK` | off | local testing only: `1` lets pages reach 127.0.0.0/8, ::1 and `localhost` (nothing else). Refused with `SSR_ENV=production`. See [SECURITY.md](SECURITY.md) |

Per job (start page, "Advanced options", or the API `options`): page timeout (5-120 s), pages in parallel, quiet time before reading the rendered page, desktop (1280 px) or phone (390 px) screen, and the CSV/XLSX column holding the URLs.

## Deployment

### On your own machine (the default)

`docker compose up` and `python run.py` listen on 127.0.0.1 only. The address guard, the rate limit, the caps and the clean-up described in [SECURITY.md](SECURITY.md) are on by default; you do not need to change anything.

### Before anyone else can reach it

SSR Checker has no user accounts, and it makes a real browser load whatever URL it is given. Before you publish the port on a network or the internet, add all of the following:

1. **Authentication in front of it**: a reverse proxy with a login (basic auth, your SSO) or a VPN. Anyone who reaches the app can start jobs, and anyone with a job's link can see its results.
2. **TLS** in that proxy, and these settings:
   - `SSR_ENV=production` and a real `SECRET_KEY` (the app refuses to start without one);
   - `SSR_ALLOWED_HOSTS=checker.example.com`, the name you serve it under;
   - `SSR_TRUSTED_PROXY_HOPS=1` (one proxy in front), so that the rate limit sees each client's address instead of the proxy's. Only set it if every request goes through that proxy.
3. **Limits sized for strangers**: review `SSR_RATE_LIMIT`, `SSR_MAX_URLS_PER_JOB`, `SSR_MAX_QUEUED_JOBS`, `SSR_MAX_PAGE_LOADS`, `SSR_MAX_DATA_MB` and `SSR_JOB_RETENTION_HOURS` (see [Configuration](#configuration)). Leave `SSR_LIST_JOBS` and `SSR_UNSAFE_ALLOW_LOOPBACK` off.
4. **A dedicated machine or container that cannot reach your internal networks**: a separate VM or VPC, or firewall rules that drop its traffic to private ranges and to 169.254.169.254 (on AWS, also require IMDSv2 with a hop limit of 1). The app refuses these addresses itself, but Chromium runs without its sandbox: a browser exploit would bypass the app's checks, not the network's. Give the container memory and CPU limits too.
5. **Updates**: rebuild the image regularly to get Chromium's security fixes.

A reverse proxy in front of the container, for example nginx:

```nginx
location / {
    auth_basic           "SSR Checker";
    auth_basic_user_file /etc/nginx/ssr-checker.htpasswd;
    proxy_pass           http://127.0.0.1:5000;
    proxy_set_header     Host $host;
    proxy_set_header     X-Forwarded-For $proxy_add_x_forwarded_for;
    client_max_body_size 6m;
    proxy_read_timeout   180s;
}
```

This repository contains no hosted-deployment configuration on purpose.

## API

```bash
# start a job
curl -X POST localhost:5000/api/jobs -H 'Content-Type: application/json' \
     -d '{"urls": ["https://example.com"], "options": {"timeout": 30}}'
# upload a file
curl -X POST localhost:5000/api/jobs -F file=@examples/sample_urls.csv -F url_column=url
# poll, then fetch
curl localhost:5000/api/jobs/<id>
curl localhost:5000/api/jobs/<id>/results
curl -OJ localhost:5000/api/jobs/<id>/export.pdf     # also export.json, export.csv
```

Details and the result format: [docs/api.md](docs/api.md).

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest            # unit tests plus browser tests against a local fixture site
python tests/fixtures/fixture_site.py --port 8765   # the fixture site on its own
python docs/make_screenshots.py                     # regenerate docs/screenshots
```

Browser tests are skipped when no Chromium is available. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Screenshots

| Start page | Phone |
| --- | --- |
| ![Start page](docs/screenshots/home-desktop.png) | ![Results on a phone](docs/screenshots/results-phone.png) |

## Licence

MIT, see [LICENSE](LICENSE).
