"""Security of the web app: address policy at job creation, host names, cross-site requests,
headers, downloads, path traversal, escaping, the secret key and debug mode."""

import asyncio
import csv
import dataclasses
import io
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import flask
import pytest

from conftest import wait_for_job
from ssr_checker import exports
from ssr_checker.browser import Browser, CaptureError
from ssr_checker.config import load_settings
from ssr_checker.targets import TargetPolicy
from ssr_checker.web import SECURITY_HEADERS, create_app

ROOT = Path(__file__).resolve().parent.parent


def tiny_png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def finished_job(app, job_id="abc123def4567890", results=None):
    store = app.config["JOB_STORE"]
    folder = store.root / job_id
    (folder / "shots").mkdir(parents=True)
    (folder / "shots" / "0001-server.png").write_bytes(tiny_png())
    (folder / "results.json").write_text(json.dumps(results or []))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (folder / "job.json").write_text(json.dumps({
        "id": job_id, "status": "completed", "created_at": now, "started_at": now, "finished_at": now,
        "options": {}, "total": 1, "done": 1, "current": [], "error": None}))
    return job_id


# -- the address policy at job creation ----------------------------------------------------------

def test_private_targets_are_refused_when_a_job_is_created(strict_settings):
    client = create_app(strict_settings).test_client()
    response = client.post("/api/jobs", json={"urls": [
        "http://127.0.0.1:8765/", "http://169.254.169.254/latest/meta-data/", "0x7f.1",
        "http://10.0.0.1/", "http://metadata.google.internal/", "http://[::ffff:10.0.0.1]/",
    ]})
    assert response.status_code == 400
    error = response.get_json()["error"]
    assert error.startswith("No usable URLs were provided.")
    assert "127.0.0.1 is a loopback address" in error and "cloud metadata service" in error
    assert "0x7f.1 (127.0.0.1 is a loopback address" in error


@pytest.mark.browser
def test_default_policy_refuses_the_loopback_fixture_site_before_loading(site):
    """Without the local-testing override the fixture site (127.0.0.1) is not loaded at all."""

    async def run():
        async with Browser(os.environ.get("SSR_CHROMIUM_PATH", ""), host_delay=0) as browser:
            assert browser.policy == TargetPolicy()
            with pytest.raises(CaptureError, match="loopback address"):
                await browser.capture(site.base_url + "/ssr", js_enabled=False, timeout=10)

    site.requests.clear()
    asyncio.run(run())
    assert site.requests == []


# -- host names (DNS rebinding of the app itself) ------------------------------------------------

def test_unknown_host_names_are_refused(client):
    for path in ("/", "/about", "/api/jobs/abc", "/static/app.css"):
        response = client.get(path, headers={"Host": "attacker.example:5000"})
        assert response.status_code == 400 and "SSR_ALLOWED_HOSTS" in response.get_json()["error"]
    assert client.post("/api/jobs", json={"urls": ["a.example"]}, headers={"Host": "attacker.example"}).status_code == 400
    assert client.get("/health", headers={"Host": "10.1.2.3:5000"}).status_code == 200  # for load balancers
    for host in ("localhost", "localhost:5000", "127.0.0.1:5000", "[::1]:5000", "LOCALHOST"):
        assert client.get("/", headers={"Host": host}).status_code == 200, host


def test_allowed_hosts_setting(settings, monkeypatch, tmp_path):
    client = create_app(dataclasses.replace(settings, allowed_hosts=("checker.example.com",))).test_client()
    assert client.get("/", headers={"Host": "checker.example.com"}).status_code == 200
    assert client.get("/", headers={"Host": "localhost"}).status_code == 400
    anything = create_app(dataclasses.replace(settings, allowed_hosts=("*",))).test_client()
    assert anything.get("/", headers={"Host": "whatever.example"}).status_code == 200
    monkeypatch.setenv("SSR_DATA_DIR", str(tmp_path))
    assert load_settings().allowed_hosts == ("localhost", "127.0.0.1", "::1")
    monkeypatch.setenv("SSR_ALLOWED_HOSTS", "Checker.Example.com., [2001:db8::1]")
    assert load_settings().allowed_hosts == ("checker.example.com", "2001:db8::1")


# -- cross-site requests (CSRF) ------------------------------------------------------------------

@pytest.mark.parametrize("headers, allowed", [
    ({}, True),  # curl and scripts send neither header
    ({"Sec-Fetch-Site": "same-origin"}, True),
    ({"Sec-Fetch-Site": "none"}, True),
    ({"Origin": "http://localhost"}, True),
    ({"Sec-Fetch-Site": "cross-site"}, False),
    ({"Sec-Fetch-Site": "same-site"}, False),
    ({"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost"}, False),
    ({"Origin": "https://attacker.example"}, False),
    ({"Origin": "http://localhost:6666"}, False),
    ({"Origin": "null"}, False),
])
def test_cross_site_state_changes_are_refused(client, app, headers, allowed):
    job_id = finished_job(app)
    responses = [client.post("/api/jobs", data={"urls": ""}, headers=headers),
                 client.post(f"/api/jobs/{job_id}/cancel", headers=headers)]
    for response in responses:
        if allowed:
            assert response.status_code in (400, 409)  # handled: empty list, job not running
        else:
            assert response.status_code == 403
            assert response.get_json()["error"] == "Requests from other web sites are not accepted."
    assert client.get("/", headers=headers).status_code == 200  # reading is not a state change


# -- headers ---------------------------------------------------------------------------------------

def test_security_headers_on_every_response(client, app):
    job_id = finished_job(app, results=[{"url": "https://a.example/", "status": "failed", "error": "x",
                                         "warnings": [], "screenshots": {}}])
    for path in ("/", "/about", f"/jobs/{job_id}", "/nope", "/api/nope", f"/api/jobs/{job_id}",
                 f"/api/jobs/{job_id}/export.json", f"/api/jobs/{job_id}/export.csv",
                 f"/jobs/{job_id}/shots/0001-server.png", "/static/app.css", "/health"):
        response = client.get(path)
        for name, value in SECURITY_HEADERS.items():
            assert response.headers.get(name) == value, (path, name)
    csp = SECURITY_HEADERS["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp and "frame-ancestors 'none'" in csp


def test_download_headers(client, app):
    job_id = finished_job(app, results=[{"url": "https://a.example/", "status": "failed", "error": "x",
                                         "warnings": [], "screenshots": {}}])
    for extension, mimetype in (("json", "application/json"), ("csv", "text/csv; charset=utf-8"),
                                ("pdf", "application/pdf")):
        response = client.get(f"/api/jobs/{job_id}/export.{extension}")
        assert response.status_code == 200
        assert response.headers["Content-Type"] == mimetype
        assert response.headers["Content-Disposition"] == f'attachment; filename="ssr-checker-{job_id}.{extension}"'
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    shot = client.get(f"/jobs/{job_id}/shots/0001-server.png")
    assert shot.headers["Content-Type"] == "image/png" and shot.headers["X-Content-Type-Options"] == "nosniff"


# -- path traversal --------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "job.json", "results.json", "..%2Fjob.json", "%2e%2e%2fjob.json", "..%5Cjob.json", "0001-server.png.bak",
    "0001-server.PNG", "0001-other.png", "1-server.png", "0001-server.png%00.png", ".png", "..png",
    "%2e%2e", "0001-server.png%2F..%2F..%2Fjob.json",
])
def test_screenshot_names_cannot_escape_the_job(client, app, name):
    job_id = finished_job(app)
    (app.config["JOB_STORE"].root / job_id / "shots" / "0001-server.png.bak").write_bytes(b"secret")
    assert client.get(f"/jobs/{job_id}/shots/{name}").status_code == 404


@pytest.mark.parametrize("job_id", ["..", ".", "...", "%2e%2e", "..%2F..%2Fetc", "abc%2F..%2Fabc", "a" * 65,
                                    "ab cd", "abc%00", "%C3%A9t%C3%A9", "jobs", "-"])
def test_job_ids_cannot_escape_the_data_directory(client, app, job_id):
    finished_job(app)
    for path in (f"/jobs/{job_id}", f"/api/jobs/{job_id}", f"/api/jobs/{job_id}/results",
                 f"/api/jobs/{job_id}/export.json", f"/api/jobs/{job_id}/export.csv",
                 f"/api/jobs/{job_id}/export.pdf", f"/jobs/{job_id}/shots/0001-server.png"):
        assert client.get(path).status_code == 404, path


def test_example_files_are_an_allow_list(client):
    for path in ("/examples/../README.md", "/examples/%2e%2e%2fREADME.md", "/examples/..%2FREADME.md",
                 "/examples/sample_urls.txt%00"):
        assert client.get(path).status_code == 404, path


# -- job list ----------------------------------------------------------------------------------------

def test_job_list_is_off_by_default(app, settings):
    job_id = finished_job(app)
    off = app.test_client().get("/api/jobs")
    assert off.status_code == 404 and "SSR_LIST_JOBS" in off.get_json()["error"]
    listing = create_app(dataclasses.replace(settings, list_jobs=True))
    assert [job["id"] for job in listing.test_client().get("/api/jobs").get_json()] == [job_id]


# -- escaping of what scanned sites control --------------------------------------------------------

def test_csv_cells_cannot_start_a_formula():
    rows = list(csv.DictReader(io.StringIO(exports.to_csv([{
        "url": "https://a.example/", "final_url": "=HYPERLINK(\"http://evil.example\")", "status": "failed",
        "error": "@SUM(1)", "warnings": ["+1", "-1"], "score": -3,
    }]))))
    assert rows[0]["final_url"] == "'=HYPERLINK(\"http://evil.example\")"
    assert rows[0]["error"] == "'@SUM(1)" and rows[0]["warnings"] == "'+1 | -1"
    assert rows[0]["url"] == "https://a.example/" and rows[0]["score"] == "-3"  # numbers are not text


def test_pdf_escapes_page_text(tmp_path):
    hostile = '<script>alert(1)</script><font color="red">&amp;</font> <para> </b>'
    result = {"url": "https://a.example/<b>", "status": "ok", "verdict": "server-rendered", "score": 90,
              "content_match": 90, "metadata_match": 100,
              "breakdown": {k: {"value": 1, "weight": 1, "points": 1}
                            for k in ("content", "metadata", "structured_data", "links")},
              "server": {"words": 1, "dom_nodes": 1, "title": hostile},
              "client": {"words": 1, "dom_nodes": 1, "title": hostile},
              "missing_words": [hostile], "warnings": [hostile], "screenshots": {}}
    job = {"id": "abc", "created_at": "2026-01-01T00:00:00+00:00"}
    assert exports.to_pdf(job, [result], tmp_path).startswith(b"%PDF")


def test_templates_escape_and_never_see_the_secret(app, client):
    contexts = []

    def record(sender, template, context, **extra):
        contexts.append(context)

    flask.template_rendered.connect(record, app)
    try:
        for path in ("/", "/about", "/nope"):
            assert "test-secret" not in client.get(path).get_data(as_text=True)
    finally:
        flask.template_rendered.disconnect(record, app)
    assert contexts and all("settings" not in context for context in contexts)
    assert all("test-secret" not in repr(value) for context in contexts for value in context.values())
    assert "config" not in app.jinja_env.globals  # Flask's default would expose SECRET_KEY to templates
    assert app.jinja_env.autoescape("index.html") is True


def test_no_template_turns_escaping_off():
    for template in (ROOT / "src" / "ssr_checker" / "templates").glob("*.html"):
        text = template.read_text()
        assert not re.search(r"\|\s*safe|autoescape\s+false|Markup", text), template.name
    for script in (ROOT / "src" / "ssr_checker" / "static").glob("*.js"):
        text = script.read_text()
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(", text), script.name


@pytest.mark.browser
def test_hostile_page_content_stays_data(client, site):
    created = client.post("/api/jobs", json={"urls": [site.base_url + "/hostile"]}).get_json()
    assert wait_for_job(client, created["id"])["status"] == "completed"
    [result] = client.get(f"/api/jobs/{created['id']}/results").get_json()["results"]
    assert result["status"] == "ok"
    assert result["server"]["title"].startswith('<script>window.__xss = 1</script>"><img src=x')
    assert result["client"]["title"] == '<img src=x onerror="window.__xss=6">'
    assert any("=cmd|" in w for w in result["warnings"])
    # The job page is filled from JSON with textContent; the server-side HTML holds none of it.
    assert "__xss" not in client.get(f"/jobs/{created['id']}").get_data(as_text=True)
    assert client.get(f"/api/jobs/{created['id']}/export.pdf").data.startswith(b"%PDF")
    exported = json.loads(client.get(f"/api/jobs/{created['id']}/export.json").data)
    assert exported["results"][0]["client"]["title"] == result["client"]["title"]


# -- secret key and debug mode -------------------------------------------------------------------

def test_debug_mode_is_forced_off(monkeypatch, settings):
    monkeypatch.setenv("FLASK_DEBUG", "1")
    app = create_app(settings)
    assert app.debug is False and app.config["PROPAGATE_EXCEPTIONS"] is False

    @app.get("/boom")
    def boom():
        raise RuntimeError("internal detail")

    response = app.test_client().get("/boom")
    assert response.status_code == 500
    assert b"internal detail" not in response.data and b"Traceback" not in response.data


def test_docker_image_cannot_run_in_debug_mode():
    dockerfile = (ROOT / "Dockerfile").read_text()
    command = dockerfile[dockerfile.index("\nCMD"):]
    assert '"gunicorn"' in command and "--reload" not in command and "debug" not in command.lower()
    for text in (dockerfile, (ROOT / "docker-compose.yml").read_text()):
        assert "FLASK_DEBUG" not in text.replace("FLASK_DEBUG=0", "")
    main = (ROOT / "src" / "ssr_checker" / "__main__.py").read_text()
    assert "debug=False" in main


def test_production_requires_a_real_secret_key(monkeypatch, tmp_path):
    from ssr_checker.config import ConfigError

    monkeypatch.setenv("SSR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SSR_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "change-me")
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        load_settings()
    monkeypatch.setenv("SECRET_KEY", "k" * 48)
    settings = load_settings()
    assert settings.secret_key == "k" * 48 and "k" * 48 not in repr(settings)
