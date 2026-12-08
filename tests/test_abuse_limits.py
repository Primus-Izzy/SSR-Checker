"""Abuse limits: rate limit, caps on URLs, jobs and page loads, per-host delay, uploads, clean-up.

Job tests use a fake browser (JobStore's browser_factory seam), so they need no Chromium.
"""

import asyncio
import dataclasses
import io
import json
import threading
import time
import zipfile
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest

from ssr_checker.browser import Capture
from ssr_checker.config import ConfigError, load_settings
from ssr_checker.inputs import InputError, read_urls
from ssr_checker.jobs import STORAGE_FULL_WARNING, JobLimitError, JobStore
from ssr_checker.limits import PageSlots, RateLimiter, client_key
from ssr_checker.web import create_app


def png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buffer, format="PNG")
    return buffer.getvalue()


class FakeBrowser:
    """Stands in for Browser: no Chromium, timing under the test's control."""

    def __init__(self, slots=None, gate=None, delay=0.0):
        self.slots, self.gate, self.delay = slots, gate, delay

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def capture(self, url, js_enabled, timeout=30, viewport="desktop", settle_quiet_ms=1000,
                      settle_limit_ms=10000, screenshot=True):
        async with (self.slots.hold() if self.slots else nullcontext()):
            while self.gate is not None and not self.gate.is_set():
                await asyncio.sleep(0.01)
            await asyncio.sleep(self.delay)
        return Capture(requested_url=url, js_enabled=js_enabled, final_url=url, http_status=200,
                       content_type="text/html", text="hello world", title="t",
                       screenshot=png() if screenshot else None)


def wait_until(predicate, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


def finished(store, job_id):
    return (store.get(job_id) or {}).get("status") in ("completed", "failed", "cancelled")


# -- rate limit ---------------------------------------------------------------------------------

def test_rate_limiter_sliding_window():
    now = [1000.0]
    limiter = RateLimiter(3, 60, clock=lambda: now[0])
    assert [limiter.hit("a") for _ in range(3)] == [None, None, None]
    assert limiter.hit("a") == pytest.approx(60)
    assert limiter.hit("b") is None  # per client
    now[0] += 30
    assert limiter.hit("a") == pytest.approx(30)
    now[0] += 30.5
    assert limiter.hit("a") is None
    assert RateLimiter(0, 60).hit("a") is None  # 0 turns it off


def test_rate_limiter_forgets_the_oldest_clients():
    limiter = RateLimiter(1, 60, max_keys=2)
    for key in ("a", "b", "c"):
        assert limiter.hit(key) is None
    assert limiter.hit("a") is None  # "a" was forgotten
    assert limiter.hit("c") is not None


def test_client_key_groups_ipv6_by_64():
    assert client_key("203.0.113.9") == "203.0.113.9"
    assert client_key("2001:db8:1:2:aaaa::1") == client_key("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert client_key("2001:db8:1:3::1") != client_key("2001:db8:1:2::1")
    assert client_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert client_key(None) == "unknown" and client_key("garbage") == "garbage"


def test_job_creation_is_rate_limited_per_client(settings):
    client = create_app(dataclasses.replace(settings, rate_limit=2, rate_window=600)).test_client()
    statuses = [client.post("/api/jobs", json={"urls": []}).status_code for _ in range(2)]
    assert statuses == [400, 400]  # failed attempts count too
    limited = client.post("/api/jobs", json={"urls": []})
    assert limited.status_code == 429 and "Too many jobs" in limited.get_json()["error"]
    assert 590 <= int(limited.headers["Retry-After"]) <= 600
    # X-Forwarded-For is ignored unless trusted: the socket address is the client.
    forged = client.post("/api/jobs", json={"urls": []}, headers={"X-Forwarded-For": "198.51.100.1"})
    assert forged.status_code == 429
    other = client.post("/api/jobs", json={"urls": []}, environ_base={"REMOTE_ADDR": "192.0.2.10"})
    assert other.status_code == 400


def test_forwarded_for_is_used_only_for_the_trusted_hops(settings):
    client = create_app(dataclasses.replace(settings, rate_limit=1, trusted_proxy_hops=1)).test_client()

    def post(forwarded):
        return client.post("/api/jobs", json={"urls": []}, headers={"X-Forwarded-For": forwarded}).status_code

    assert post("198.51.100.1") == 400
    assert post("198.51.100.1") == 429
    assert post("198.51.100.2") == 400
    # A client cannot pick its identity by prepending entries: the proxy's own entry is used.
    assert post("192.0.2.77, 198.51.100.1") == 429


# -- caps on URLs, uploads and request bodies --------------------------------------------------

def test_url_and_row_caps(client):
    too_many = client.post("/api/jobs", json={"urls": [f"https://h{i}.example/" for i in range(25)]})
    assert too_many.status_code == 400 and "at most 20" in too_many.get_json()["error"]
    rows = "url\n" + "\n".join(f"https://h{i}.example/" for i in range(5000))
    upload = client.post("/api/jobs", data={"file": (io.BytesIO(rows.encode()), "big.csv")},
                         content_type="multipart/form-data")
    assert upload.status_code == 400 and "more than 1000 lines" in upload.get_json()["error"]
    listed = client.post("/api/jobs", json={"urls": ["x"] * 1001})
    assert listed.status_code == 400 and "more than 1000" in listed.get_json()["error"]


def test_request_size_limits(client):
    pasted = client.post("/api/jobs", data={"urls": "https://example.com/\n" * 60_000})  # > 1 MB of form text
    assert pasted.status_code == 413
    body = client.post("/api/jobs", data=b"{" + b" " * 2_000_000 + b"}", content_type="application/json")
    assert body.status_code == 413


def test_malformed_json_bodies_are_rejected_cleanly(client):
    for payload in ({"urls": 5}, [1, 2], {"urls": ["a.example"], "options": [1]}, {"urls": [{"url": "x"}]},
                    {"urls": ["a.example"], "options": {"timeout": "1e999"}}):
        response = client.post("/api/jobs", json=payload)
        assert response.status_code == 400, (payload, response.data)


def test_xlsx_that_expands_too_far_is_refused():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", b"\0" * (60 * 1024 * 1024))
    assert len(buffer.getvalue()) < 1024 * 1024
    with pytest.raises(InputError, match="expands to more than 50 MB"):
        read_urls("bomb.xlsx", buffer.getvalue())


def test_rows_are_capped_while_reading():
    with pytest.raises(InputError, match="more than 3 lines"):
        read_urls("a.txt", b"a.example\nb.example\nc.example\nd.example\n", max_rows=3)
    assert read_urls("a.csv", b"url\na.example\nb.example\nc.example\n", max_rows=3) == ["a.example", "b.example",
                                                                                         "c.example"]


# -- per-host delay -------------------------------------------------------------------------------

def test_host_delay_has_a_floor_and_no_request_can_change_it(monkeypatch, tmp_path, settings):
    monkeypatch.setenv("SSR_DATA_DIR", str(tmp_path))
    for value in ("0", "0.2", "0.49"):
        monkeypatch.setenv("SSR_HOST_DELAY", value)
        with pytest.raises(ConfigError, match="SSR_HOST_DELAY must be at least 0.5"):
            load_settings()
    monkeypatch.setenv("SSR_HOST_DELAY", "0.5")
    assert load_settings().host_delay == 0.5

    app = create_app(dataclasses.replace(settings, host_delay=1.0))
    store = app.config["JOB_STORE"]
    store._browser_factory = lambda: FakeBrowser()
    created = app.test_client().post("/api/jobs", json={"urls": ["https://a.example/"],
                                                        "options": {"host_delay": 0, "delay": 0}})
    assert created.status_code == 202
    assert set(created.get_json()["options"]) == {"timeout", "concurrency", "viewport", "settle_ms"}
    assert store.throttle.delay == 1.0
    wait_until(lambda: finished(store, created.get_json()["id"]))


def test_other_limit_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("SSR_DATA_DIR", str(tmp_path))
    settings = load_settings()
    assert (settings.rate_limit, settings.rate_window, settings.trusted_proxy_hops) == (30, 3600.0, 0)
    assert (settings.max_queued_jobs, settings.max_page_loads, settings.max_data_mb) == (10, 5, 4096)
    monkeypatch.setenv("SSR_RATE_LIMIT", "5/minute")
    assert (load_settings().rate_limit, load_settings().rate_window) == (5, 60.0)
    monkeypatch.setenv("SSR_RATE_LIMIT", "off")
    assert load_settings().rate_limit == 0
    for name, value in (("SSR_RATE_LIMIT", "lots"), ("SSR_MAX_PAGE_LOADS", "0"), ("SSR_TRUSTED_PROXY_HOPS", "-1"),
                        ("SSR_MAX_DATA_MB", "0")):
        monkeypatch.setenv("SSR_RATE_LIMIT", "30/hour")
        monkeypatch.setenv(name, value)
        with pytest.raises(ConfigError, match=name):
            load_settings()
        monkeypatch.delenv(name)


# -- caps on jobs and page loads -----------------------------------------------------------------

def test_queue_cap_refuses_extra_jobs_with_503(settings):
    app = create_app(dataclasses.replace(settings, max_running_jobs=1, max_queued_jobs=1))
    store = app.config["JOB_STORE"]
    gate = threading.Event()
    store._browser_factory = lambda: FakeBrowser(gate=gate)
    client = app.test_client()
    first = client.post("/api/jobs", json={"urls": ["https://a.example/"]}).get_json()
    second = client.post("/api/jobs", json={"urls": ["https://b.example/"]}).get_json()
    refused = client.post("/api/jobs", json={"urls": ["https://c.example/"]})
    assert refused.status_code == 503 and "Too many jobs" in refused.get_json()["error"]
    assert refused.headers["Retry-After"] == "60"
    gate.set()
    wait_until(lambda: finished(store, first["id"]) and finished(store, second["id"]))
    assert client.post("/api/jobs", json={"urls": ["https://c.example/"]}).status_code == 202


def test_page_loads_are_capped_across_jobs(settings):
    store_settings = dataclasses.replace(settings, max_running_jobs=2, max_page_loads=2, max_concurrency=3)
    holder = {}
    store = JobStore(store_settings, browser_factory=lambda: FakeBrowser(slots=holder["store"].page_slots, delay=0.1))
    holder["store"] = store
    jobs = [store.create([f"https://{n}{i}.example/" for i in range(4)], {"concurrency": 3}) for n in "ab"]
    wait_until(lambda: all(finished(store, job["id"]) for job in jobs), timeout=20)
    assert store.page_slots.peak == 2


def test_real_browser_shares_the_stores_limits(settings):
    store = JobStore(settings)
    browser = store._new_browser()
    assert browser.page_slots is store.page_slots and browser.throttle is store.throttle
    assert browser.policy == store.policy == settings.target_policy()


def test_page_slots_block_until_released():
    slots = PageSlots(1, poll=0.01)
    order = []

    async def load(name):
        async with slots.hold():
            order.append(f"{name}+")
            await asyncio.sleep(0.05)
            order.append(f"{name}-")

    async def run():
        await asyncio.gather(load("a"), load("b"))

    asyncio.run(run())
    assert order in (["a+", "a-", "b+", "b-"], ["b+", "b-", "a+", "a-"]) and slots.peak == 1


# -- clean-up and the storage budget ----------------------------------------------------------------

def make_job(store, job_id, status="completed", age_hours=0.0, payload_bytes=0):
    folder = store.root / job_id
    (folder / "shots").mkdir(parents=True)
    stamp = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat(timespec="seconds")
    (folder / "job.json").write_text(json.dumps({"id": job_id, "status": status, "created_at": stamp,
                                                 "finished_at": stamp if status != "running" else None}))
    (folder / "results.json").write_text("[]")
    if payload_bytes:
        (folder / "shots" / "0001-server.png").write_bytes(b"\0" * payload_bytes)
    return folder


def test_old_finished_jobs_are_deleted(settings):
    store = JobStore(dataclasses.replace(settings, job_retention_hours=24))
    old = make_job(store, "old1", age_hours=30)
    recent = make_job(store, "recent1", age_hours=2)
    queued = make_job(store, "queued1", status="queued", age_hours=50)
    store.cleanup()
    assert not old.exists() and recent.exists() and queued.exists()


def test_only_the_newest_finished_jobs_are_kept(settings):
    store = JobStore(dataclasses.replace(settings, max_stored_jobs=3))
    folders = [make_job(store, f"job{i}", age_hours=10 - i) for i in range(5)]
    store.cleanup()
    assert [f.exists() for f in folders] == [False, False, True, True, True]


def test_storage_budget_deletes_oldest_finished_jobs_and_then_refuses_new_ones(settings):
    store = JobStore(dataclasses.replace(settings, max_data_mb=1))
    old = [make_job(store, f"old{i}", age_hours=5 - i, payload_bytes=300_000) for i in range(2)]
    fresh = make_job(store, "fresh1", age_hours=0, payload_bytes=600_000)
    running = make_job(store, "running1", status="running", payload_bytes=500_000)
    store._usage = sum(f.stat().st_size for folder in old + [fresh, running] for f in folder.rglob("*") if f.is_file())
    store.cleanup()
    # Oldest finished jobs go first; results finished in the last hour and unfinished jobs stay.
    assert [f.exists() for f in old] == [False, False] and fresh.exists() and running.exists()
    assert store.storage_full()
    with pytest.raises(JobLimitError, match="storage for results is full"):
        store.create(["https://a.example/"])


def test_screenshots_stop_when_the_budget_is_spent(settings):
    store = JobStore(dataclasses.replace(settings, max_data_mb=1), browser_factory=lambda: FakeBrowser())
    job = store.create(["https://a.example/"])
    wait_until(lambda: finished(store, job["id"]))
    [result] = store.results(job["id"])
    assert result["screenshots"]["server"] and STORAGE_FULL_WARNING not in result["warnings"]
    assert 0 < store.usage < store.max_bytes  # screenshots and results are counted
    # Nearly full: the job is accepted, then the budget runs out and screenshots stop.
    store._usage = store.max_bytes - 1
    job = store.create(["https://b.example/", "https://c.example/"], {"concurrency": 1})
    wait_until(lambda: finished(store, job["id"]))
    last = store.results(job["id"])[-1]
    assert last["status"] == "ok" and last["screenshots"] == {"server": None, "client": None, "diff": None}
    assert STORAGE_FULL_WARNING in last["warnings"]
    with pytest.raises(JobLimitError):
        store.create(["https://d.example/"])


def test_finished_pdf_is_built_once_and_one_at_a_time(settings):
    app = create_app(settings)
    store = app.config["JOB_STORE"]
    store._browser_factory = lambda: FakeBrowser()
    client = app.test_client()
    job = client.post("/api/jobs", json={"urls": ["https://a.example/"]}).get_json()
    wait_until(lambda: finished(store, job["id"]))
    assert app.config["PDF_LOCK"].acquire(blocking=False)
    busy = client.get(f"/api/jobs/{job['id']}/export.pdf")
    assert busy.status_code == 503 and busy.headers["Retry-After"] == "5"
    app.config["PDF_LOCK"].release()
    first = client.get(f"/api/jobs/{job['id']}/export.pdf")
    assert first.status_code == 200 and first.data.startswith(b"%PDF")
    assert store.report_path(job["id"]).is_file()
    # A rebuilt report would carry a new timestamp: the same bytes mean the file was served.
    time.sleep(1.1)
    assert client.get(f"/api/jobs/{job['id']}/export.pdf").data == first.data
    app.config["PDF_LOCK"].acquire()
    assert client.get(f"/api/jobs/{job['id']}/export.pdf").status_code == 200  # cached: no lock needed
    app.config["PDF_LOCK"].release()
