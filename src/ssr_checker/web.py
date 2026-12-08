"""The web interface and JSON API.

Web hardening lives here: a Host allow-list (``SSR_ALLOWED_HOSTS``, against DNS
rebinding of the app itself), refusal of cross-site state-changing requests,
security headers with a strict Content-Security-Policy, debug mode forced off,
and strict names for job ids and screenshots. Everything a scanned site
controls reaches the browser as JSON and is rendered with ``textContent``.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory

from . import __version__, exports
from .config import Settings, load_settings
from .inputs import InputError, parse_text, read_urls
from .jobs import FINAL_STATES, JobLimitError, JobStore
from .limits import RateLimiter, client_key
from .targets import clean_url_list

ROOT = Path(__file__).resolve().parent
EXAMPLES_DIR = ROOT.parent.parent / "examples"
EXAMPLE_FILES = ("sample_urls.txt", "sample_urls.csv", "sample_urls.json")
SCREENSHOT_NAME = re.compile(r"[0-9]{4,6}-(server|client|diff)\.png")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'; require-trusted-types-for 'script'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

log = logging.getLogger("ssr_checker")


def _host_name(host: str) -> str:
    """The name part of a Host header: no port, no brackets, lower case."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0].rstrip(".") if host.count(":") == 1 else host.rstrip(".")


def _cross_site(req) -> bool:
    """True for a browser request sent by another site (CSRF). Non-browser clients send
    neither header and are allowed: forging a request needs a victim's browser."""
    site = req.headers.get("Sec-Fetch-Site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = req.headers.get("Origin")
    if origin is None:
        return False
    return origin == "null" or urlsplit(origin).netloc.lower() != req.host.lower()


def create_app(settings: Optional[Settings] = None) -> Flask:
    settings = settings or load_settings()
    if settings.unsafe_allow_loopback:
        log.warning("SSR_UNSAFE_ALLOW_LOOPBACK is on: scanned pages can reach every service on this machine's "
                    "loopback interface, including this app. Use it for local testing only.")
    app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
    # Never debug mode, whatever FLASK_DEBUG says: errors are logged, not shown.
    if os.environ.get("FLASK_DEBUG", "").strip().lower() not in ("", "0", "false", "no"):
        log.warning("FLASK_DEBUG is ignored: SSR Checker never runs in debug mode.")
    app.debug = False
    app.config["PROPAGATE_EXCEPTIONS"] = False
    app.secret_key = settings.secret_key
    app.jinja_env.globals.pop("config", None)  # templates have no business with SECRET_KEY
    app.config["MAX_CONTENT_LENGTH"] = settings.max_upload_mb * 1024 * 1024
    app.config["MAX_FORM_MEMORY_SIZE"] = settings.max_upload_mb * 1024 * 1024  # the pasted URL list
    app.config["SSR_SETTINGS"] = settings
    if settings.trusted_proxy_hops:
        # Only then is X-Forwarded-For used, and only as many entries as there are trusted proxies.
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=settings.trusted_proxy_hops)
    store = JobStore(settings)
    app.config["JOB_STORE"] = store
    limiter = RateLimiter(settings.rate_limit, settings.rate_window)
    app.config["RATE_LIMITER"] = limiter
    row_limit = max(1000, settings.max_urls_per_job * 10)  # rows read from an upload or a pasted list
    pdf_lock = threading.Lock()  # one PDF report is built at a time
    app.config["PDF_LOCK"] = pdf_lock

    def error(message: str, status: int, retry_after: Optional[float] = None) -> Response:
        response = jsonify({"error": message})
        response.status_code = status
        if retry_after is not None:
            response.headers["Retry-After"] = str(max(1, math.ceil(retry_after)))
        return response

    def job_or_404(job_id: str) -> Dict:
        job = store.get(job_id)
        if job is None:
            abort(error("Job not found.", 404))
        return job

    def public(job: Dict) -> Dict:
        data = {k: v for k, v in job.items() if k != "urls"}
        data["finished"] = job["status"] in FINAL_STATES
        return data

    # Templates get these values, never the Settings object (it holds SECRET_KEY).
    limits = {"max_urls_per_job": settings.max_urls_per_job, "max_upload_mb": settings.max_upload_mb,
              "max_concurrency": settings.max_concurrency, "host_delay": settings.host_delay}

    @app.before_request
    def check_request():
        if request.path != "/health" and "*" not in settings.allowed_hosts \
                and _host_name(request.host) not in settings.allowed_hosts:
            return error(f"This server does not answer to the host name '{_host_name(request.host)[:100]}'. "
                         "Its operator can add it to SSR_ALLOWED_HOSTS.", 400)
        if request.method not in SAFE_METHODS and _cross_site(request):
            return error("Requests from other web sites are not accepted.", 403)
        return None

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    # -- pages -------------------------------------------------------------
    @app.get("/")
    def index():
        return render_template("index.html", limits=limits, version=__version__, examples=EXAMPLE_FILES)

    @app.get("/jobs/<job_id>")
    def job_page(job_id: str):
        job_or_404(job_id)
        return render_template("job.html", job_id=job_id, version=__version__)

    @app.get("/about")
    def about():
        return render_template("about.html", version=__version__)

    @app.get("/health")
    def health():
        return jsonify({"status": "ok", "version": __version__})

    @app.get("/examples/<name>")
    def example(name: str):
        if name not in EXAMPLE_FILES:
            abort(404)
        return send_from_directory(EXAMPLES_DIR, name, as_attachment=True)

    # -- API ---------------------------------------------------------------
    @app.post("/api/jobs")
    def create_job():
        # Every attempt counts, so that a client cannot hammer the parser with bad uploads either.
        wait = limiter.hit(client_key(request.remote_addr))
        if wait is not None:
            return error(f"Too many jobs from your address. Try again in {max(1, math.ceil(wait))} seconds.",
                         429, retry_after=wait)
        options: Dict = {}
        raw_urls = []
        source = "api"
        column = None
        try:
            if request.is_json:
                body = request.get_json(silent=True)
                body = body if isinstance(body, dict) else {}
                urls_field = body.get("urls", [])
                if isinstance(urls_field, str):
                    raw_urls = parse_text(urls_field, row_limit)
                elif isinstance(urls_field, list):
                    if len(urls_field) > row_limit:
                        raise InputError(f"The input has more than {row_limit} lines or rows.")
                    raw_urls = [str(u) for u in urls_field if isinstance(u, (str, int, float))]
                else:
                    return error("'urls' must be a list of URLs or a text with one URL per line.", 400)
                options = body.get("options") or {}
                if not isinstance(options, dict):
                    return error("'options' must be an object.", 400)
            else:
                options = {k: request.form.get(k) for k in ("timeout", "concurrency", "viewport", "settle_ms")}
                column = (request.form.get("url_column") or "").strip() or None
                raw_urls = parse_text(request.form.get("urls", ""), row_limit)
                upload = request.files.get("file")
                if upload and upload.filename:
                    source = upload.filename
                    raw_urls += read_urls(upload.filename, upload.read(), column, max_rows=row_limit)
                elif raw_urls:
                    source = "pasted"
        except InputError as exc:
            return error(str(exc), 400)
        urls, rejected = clean_url_list(raw_urls, store.policy, limit=settings.max_urls_per_job)
        if len(urls) > settings.max_urls_per_job:
            return error(f"A job can contain at most {settings.max_urls_per_job} URLs.", 400)
        try:
            job = store.create(urls, options, source)
        except JobLimitError as exc:
            return error(str(exc), 503, retry_after=exc.retry_after)
        except ValueError as exc:
            message = str(exc)
            if rejected:
                message += " Not usable: " + "; ".join(f"{u[:100]} ({why})" for u, why in rejected[:3])
            return error(message, 400)
        body = public(job)
        body["rejected"] = [{"input": u[:300], "reason": why} for u, why in rejected[:50]]
        body["rejected_count"] = len(rejected)
        return jsonify(body), 202

    @app.get("/api/jobs")
    def list_jobs():
        # Job ids are the only key to results, so listing them is opt-in (single-user setups).
        if not settings.list_jobs:
            return error("Listing jobs is turned off on this server (SSR_LIST_JOBS).", 404)
        return jsonify([public(j) for j in store.list()])

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id: str):
        return jsonify(public(job_or_404(job_id)))

    @app.get("/api/jobs/<job_id>/results")
    def get_results(job_id: str):
        job = job_or_404(job_id)
        results = store.results(job_id)
        return jsonify({"job": public(job), "summary": exports.summarize(results), "results": results})

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_job(job_id: str):
        job_or_404(job_id)
        if not store.cancel(job_id):
            return error("The job is not running.", 409)
        return jsonify({"status": "cancelling"})

    def attachment(body, mimetype: str, job_id: str, extension: str) -> Response:
        return Response(body, mimetype=mimetype,
                        headers={"Content-Disposition": f'attachment; filename="ssr-checker-{job_id}.{extension}"'})

    @app.get("/api/jobs/<job_id>/export.json")
    def export_json(job_id: str):
        return attachment(exports.to_json(job_or_404(job_id), store.results(job_id)),
                          "application/json", job_id, "json")

    @app.get("/api/jobs/<job_id>/export.csv")
    def export_csv(job_id: str):
        job_or_404(job_id)
        return attachment(exports.to_csv(store.results(job_id)), "text/csv", job_id, "csv")

    @app.get("/api/jobs/<job_id>/export.pdf")
    def export_pdf(job_id: str):
        job = job_or_404(job_id)
        finished = job["status"] in FINAL_STATES
        cached = store.report_path(job_id)
        if finished and cached.is_file():
            return attachment(cached.read_bytes(), "application/pdf", job_id, "pdf")
        results = store.results(job_id)
        if not results:
            return error("There are no results to put in a report yet.", 409)
        # A report of a large job takes seconds of CPU: build one at a time, keep finished ones.
        if not pdf_lock.acquire(blocking=False):
            return error("Another PDF report is being made. Try again in a moment.", 503, retry_after=5)
        try:
            pdf = exports.to_pdf(job, results, store.shots_dir(job_id))
        finally:
            pdf_lock.release()
        if finished and not store.storage_full():
            store.write_file(cached, pdf)
        return attachment(pdf, "application/pdf", job_id, "pdf")

    @app.get("/jobs/<job_id>/shots/<name>")
    def screenshot(job_id: str, name: str):
        job_or_404(job_id)
        directory = store.shots_dir(job_id)
        if not SCREENSHOT_NAME.fullmatch(name) or not (directory / name).is_file():
            abort(404)
        return send_from_directory(directory, name, mimetype="image/png", max_age=3600)

    @app.errorhandler(413)
    def too_large(_):
        return error(f"The upload is larger than {settings.max_upload_mb} MB.", 413)

    @app.errorhandler(404)
    def not_found(exc):
        if request.path.startswith("/api/"):
            return error("Not found.", 404)
        return render_template("about.html", version=__version__, not_found=True), 404

    return app
