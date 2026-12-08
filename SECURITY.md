# Security

## Reporting a vulnerability

Please report security problems privately through GitHub's "Report a vulnerability" feature on this repository rather than in a public issue.

## The risk

SSR Checker loads URLs that its users supply in a real browser, runs the pages' JavaScript and stores what it saw. A tool like that can be abused to reach the network it runs in (internal services, the cloud metadata service), to send traffic to third-party sites, and to fill the machine it runs on. This page states what the code protects against and what you must still do yourself.

**Short version:** run it on your own machine (the default), or behind authentication on a dedicated machine or container that cannot reach your internal networks. The app has no user accounts.

## What is protected

### Requests to internal addresses (SSRF)

Every connection the browser opens is checked by one policy, `check_target` in [`src/ssr_checker/targets.py`](src/ssr_checker/targets.py). It is applied when a job is created (without DNS), before every page load, in the browser's request handler, and, as the authority, in a small forward proxy (`src/ssr_checker/guard_proxy.py`) through which Chromium sends all of its traffic: top-level loads, every redirect hop, subresources, WebSockets, workers and Chromium's own background requests.

A host is refused when it has no address, or when **any** of its A or AAAA records is:

- loopback (127.0.0.0/8, ::1), unspecified or "this network" (0.0.0.0/8, ::; 0.0.0.0 reaches the local machine on most systems);
- private: RFC 1918 (10/8, 172.16/12, 192.168/16) and unique local IPv6 (fc00::/7);
- link-local (169.254/16, fe80::/10) and deprecated site-local (fec0::/10);
- carrier-grade NAT (100.64.0.0/10), benchmarking (198.18/15), IETF protocol assignments (192.0.0/24, 2001::/23 with Teredo), 6to4 (192.88.99/24, 2002::/16), discard, NAT64 local use, segment routing;
- multicast (224/4, ff00::/8), reserved (240/4, broadcast; IPv6 outside 2000::/3);
- documentation (192.0.2/24, 198.51.100/24, 203.0.113/24, 2001:db8::/32, 3fff::/20);
- a cloud metadata address: 169.254.169.254 (AWS, Google Cloud, Azure, OpenStack and others), 169.254.170.2 (ECS), 169.254.170.23 and fd00:ec2::23 (EKS Pod Identity), fd00:ec2::254 (AWS IPv6), 100.100.100.200 (Alibaba), 168.63.129.16 (Azure WireServer, a public address);
- an IPv4-mapped (::ffff:a.b.c.d), IPv4-compatible (::a.b.c.d) or NAT64 (64:ff9b::/96) form of any of these;
- in a network you list in `SSR_BLOCKED_NETWORKS`.

Numeric hosts are read the way browsers read them, so `2130706433`, `0x7f.1`, `0177.0.0.1`, `127.1` and full-width digits are all 127.0.0.1. Names under `localhost`, `local` (mDNS), `internal` (including `metadata.google.internal`) and `home.arpa`, and names without a dot (which resolve through the local search domains) are refused without a lookup. URLs that Python and browsers parse differently (a backslash before the query, a user name or password) are refused.

**DNS rebinding is closed.** Chromium never resolves a name: it is started with host resolver rules that leave it nothing to resolve but the proxy on 127.0.0.1. The proxy resolves each host itself, checks every address, and connects to an address it has just checked, without a second lookup, so a name cannot answer with a public address for the check and a private one for the load. Plain-http requests go one per connection, so each one, including every redirect hop, is checked.

**Side channels are closed.** Chromium sends localhost and link-local addresses around a proxy by default; the app subtracts that rule. WebRTC would send STUN/TURN over UDP straight to any address; it is limited to proxied TCP (the switch differs between full Chromium and the headless shell, so both are passed). QUIC is off, downloads are refused and service workers are blocked. Tests in `tests/test_guard_proxy.py` and `tests/test_security_guard.py` show with a real browser that loopback, link-local and 0.0.0.0 targets, redirect hops, subresources and WebSockets all go through the guard, and that WebRTC and WebTransport send no UDP around it.

What a page tried to reach and was refused is listed in its result ("A request to ... was blocked: reason"); a blocked top-level load or redirect fails with the reason. The proxy also logs each refusal at WARNING level.

### Abuse of the web app

All limits are environment settings with safe defaults (see the [README](README.md#configuration)):

- **Rate limit** on job creation per client (`SSR_RATE_LIMIT`, 30/hour; every attempt counts). The client is the socket address; IPv6 clients are grouped by /64. `X-Forwarded-For` is ignored unless `SSR_TRUSTED_PROXY_HOPS` says how many proxies to trust, and then only their entries are used.
- **Caps**: URLs per job (`SSR_MAX_URLS_PER_JOB`), pages in parallel per job (`SSR_MAX_CONCURRENCY`), running jobs (`SSR_MAX_RUNNING_JOBS`), waiting jobs (`SSR_MAX_QUEUED_JOBS`; more get 503), page loads across all jobs (`SSR_MAX_PAGE_LOADS`).
- **Per-host delay** between page loads of the same host (`SSR_HOST_DELAY`, at least 0.5 s; no request can change it).
- **Uploads**: size limit for files and pasted lists (`SSR_MAX_UPLOAD_MB`), a row limit, spreadsheets that expand to more than 50 MB are refused, files are parsed in memory and never stored.
- **Disk**: finished jobs are deleted after `SSR_JOB_RETENTION_HOURS`, beyond `SSR_MAX_STORED_JOBS`, and oldest first while the data is over `SSR_MAX_DATA_MB` (jobs finished in the last hour are spared). If the budget is still used up, screenshots stop and new jobs are refused. Screenshots are cut at 4000 px while they are taken. PDF reports are built one at a time and kept once a job has finished.

### The web interface

- Everything a scanned site controls (titles, text, meta tags, error messages) reaches the browser as JSON and is rendered with `textContent`. Templates are auto-escaped and receive no settings object; Flask's `config` global (which holds `SECRET_KEY`) is removed from templates. The PDF export escapes its markup; CSV cells that would start a spreadsheet formula get a leading apostrophe.
- Security headers on every response: a Content-Security-Policy without inline script or style and with Trusted Types required, `nosniff`, no framing, no referrer, COOP and CORP. Downloads are attachments.
- State-changing requests sent by another web site are refused (`Sec-Fetch-Site`, else `Origin` against `Host`). The app sets no cookies, so there is no session to ride on; the check does not depend on cookies and keeps working if some are added.
- Requests for a host name that is not in `SSR_ALLOWED_HOSTS` (default `localhost`, `127.0.0.1`, `[::1]`) are refused, which stops DNS-rebinding attacks on the app itself from a web page you visit.
- Job ids (16 hex characters of randomness) must match `[A-Za-z0-9-]{1,64}` and screenshot names `NNNN-server|client|diff.png`, so routes cannot reach other files. `GET /api/jobs`, which would list every job id, is off unless `SSR_LIST_JOBS=1`.
- Debug mode is forced off whatever `FLASK_DEBUG` says; the Docker image runs gunicorn. In production (`SSR_ENV=production`) the app refuses to start without a real `SECRET_KEY`. The key signs nothing today; it is required so that a future session cannot be signed with a guessable one.
- No credentials are stored in the repository; `.env` files are ignored.

## What is not protected

- **There is no authentication.** Anyone who can reach the port can start jobs within the limits above, and anyone who has a job's link can see its results and screenshots and cancel it.
- **Chromium runs without its sandbox** (`--no-sandbox`, which most containers need) and runs hostile pages. A browser exploit would run code as the app's user, outside the address guard, with whatever network access the machine has. That is why a server needs a network that cannot reach internal services, not just this app's checks.
- **Services that trust an address, not a request.** A public address that grants access by source IP (an admin panel allow-listed for your server, a provider service reachable only from your network) can be reached. List such networks in `SSR_BLOCKED_NETWORKS`, and run the app where nothing trusts its address.
- **Traffic to public sites.** The per-host delay spaces top-level page loads; the requests a page makes itself (images, scripts, XHR, beacons) are bounded only by Chromium's connection limits, the page timeout (at most 120 s) and the caps above. A hostile page can therefore make the checker send a moderate number of requests to a third party.
- **Resource use of a hostile page.** CPU and memory inside Chromium are bounded by timeouts, not by quotas, and response sizes are not capped. Give the container memory and CPU limits.
- **Limits are per process and in memory.** Rate-limit counters and the job queue reset when the app restarts, and each process has its own (the image runs one). Behind a reverse proxy, set `SSR_TRUSTED_PROXY_HOPS`, or every client shares the proxy's budget.
- **TLS.** The app speaks plain HTTP. Terminate TLS (and add HSTS) in the reverse proxy in front of it.
- **`SSR_UNSAFE_ALLOW_LOOPBACK`** (off by default, refused with `SSR_ENV=production`) lets scanned pages reach 127.0.0.0/8, ::1 and `localhost`: this app and every other service listening on the machine's loopback interface. It exists to analyse sites on your own machine and for the test suite. It never opens private, link-local or metadata addresses, or 0.0.0.0.
- **`flask run --debug`** would still install Werkzeug's interactive debugger around the app. Use it only for development on a machine nobody else can reach; the image never does.

## Deploying it for other people

See [Deployment](README.md#deployment) in the README. In short: authentication in front of it, TLS, `SSR_ENV=production` with a real `SECRET_KEY`, `SSR_ALLOWED_HOSTS` and `SSR_TRUSTED_PROXY_HOPS` set, limits reviewed, and a dedicated machine or container whose network cannot reach your internal networks or the cloud metadata service. There is no hosted-deployment configuration in this repository.
