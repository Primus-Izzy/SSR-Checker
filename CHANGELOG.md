# Changelog

## 1.0.0

Rewrite of the core around Playwright; first release prepared for open source.

### Added
- `src/ssr_checker`: dual load (JavaScript off and on), content, metadata, structured data and link comparison, 0-100 score, screenshots and diff image.
- Web interface: paste or upload TXT, CSV, JSON, XLSX; live progress; filters; simple and advanced views; cancel.
- Exports: PDF, JSON, CSV. JSON API for jobs.
- Honest `SSR-Checker` user agent and a per-host delay between page loads.
- Local fixture site and tests, including browser tests of the UI at 1280 px and 390 px.
- Dockerfile, Docker Compose for local use, GitHub Actions CI.
- Production start-up check for a placeholder `SECRET_KEY`.

### Security
- Address guard: one policy (`check_target`) refuses loopback, private, link-local, carrier-grade NAT, multicast, reserved, documentation and cloud metadata addresses, their IPv4-mapped/compatible/NAT64 forms, numeric host tricks and reserved names, for every A and AAAA record; hosts that do not resolve are refused.
- Every connection the browser makes goes through a connect-time guard proxy that connects only to addresses it has just checked: redirect hops, subresources and WebSockets are checked, and DNS rebinding is closed. Chromium's implicit loopback/link-local proxy bypass, WebRTC UDP, QUIC and its own name resolution are switched off.
- Abuse limits: per-client rate limit on job creation, caps on queued jobs and on page loads across jobs, a minimum per-host delay, upload row and expansion limits, and clean-up of old jobs within a disk budget.
- Web hardening: Content-Security-Policy and other security headers, refusal of cross-site state-changing requests and of unknown `Host` names, job listing off by default, strict job and screenshot names, CSV formula escaping, debug mode forced off.
- `SSR_UNSAFE_ALLOW_LOOPBACK`, a local-testing override for loopback targets, off by default and refused in production.

### Removed
- Selenium/webdriver-manager, stealth and user-agent rotation, Celery, Redis, PostgreSQL/alembic, the authentication, monitoring, caching, resilience and distributed subsystems, the Kubernetes manifests, nginx config and the React frontend. None was wired into the working application; see the commit "Remove the unwired Celery/Postgres/auth stack and the React frontend" for the list and the git history for the code.
- Private scan results, logs, a trace database and placeholder credentials from the working tree (they remain in earlier commits).

### Known gaps
- No authentication; Chromium runs without its sandbox. Deploy it for other people only behind a login and on a network that cannot reach internal services (see SECURITY.md).
