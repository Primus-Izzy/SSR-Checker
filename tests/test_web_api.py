"""The JSON API and exports, against the local fixture site."""

import csv
import io
import json

import pytest

from conftest import wait_for_job


def test_health_and_pages(client):
    assert client.get("/health").get_json()["status"] == "ok"
    assert b"Analyse" in client.get("/").data
    assert client.get("/about").status_code == 200
    assert client.get("/nope").status_code == 404
    assert client.get("/api/nope").get_json() == {"error": "Not found."}
    for name in ("sample_urls.txt", "sample_urls.csv", "sample_urls.json"):
        assert client.get(f"/examples/{name}").status_code == 200
    assert client.get("/examples/../README.md").status_code == 404


def test_create_job_validation(client):
    assert client.post("/api/jobs", json={"urls": []}).status_code == 400
    r = client.post("/api/jobs", json={"urls": ["ftp://x.test", "has space.test"]})
    assert r.status_code == 400 and "Not usable" in r.get_json()["error"]
    too_many = client.post("/api/jobs", json={"urls": [f"https://h{i}.test" for i in range(25)]})
    assert too_many.status_code == 400 and "at most 20" in too_many.get_json()["error"]
    bad_file = client.post("/api/jobs", data={"file": (io.BytesIO(b"x"), "list.exe")}, content_type="multipart/form-data")
    assert bad_file.status_code == 400 and "Unsupported" in bad_file.get_json()["error"]
    big = client.post("/api/jobs", data={"file": (io.BytesIO(b"a" * 2_000_000), "list.txt")}, content_type="multipart/form-data")
    assert big.status_code == 413
    assert client.get("/api/jobs/does-not-exist").status_code == 404
    assert client.get("/api/jobs/../etc/passwd").status_code == 404
    assert client.get("/jobs/nope").status_code == 404


def test_options_are_clamped(app):
    store = app.config["JOB_STORE"]
    opts = store.clean_options({"timeout": "1", "concurrency": "99", "viewport": "tv", "settle_ms": "9999", "bogus": 1})
    assert opts == {"timeout": 5, "concurrency": 3, "viewport": "desktop", "settle_ms": 5000}
    with pytest.raises(ValueError):
        store.clean_options({"timeout": "soon"})


@pytest.mark.browser
def test_job_lifecycle_exports_and_screenshots(client, site):
    urls = [site.base_url + p for p in ("/ssr", "/csr", "/hybrid", "/does-not-exist")]
    created = client.post("/api/jobs", json={"urls": urls + [urls[0]], "options": {"concurrency": 2}})
    assert created.status_code == 202
    body = created.get_json()
    assert body["total"] == 4  # the duplicate is dropped
    job = wait_for_job(client, body["id"])
    assert job["status"] == "completed" and job["done"] == 4

    data = client.get(f"/api/jobs/{body['id']}/results").get_json()
    by_url = {r["url"].replace(site.base_url, ""): r for r in data["results"]}
    assert by_url["/ssr"]["score"] == 100.0
    assert by_url["/csr"]["verdict"] == "client-rendered"
    assert by_url["/hybrid"]["verdict"] == "partially server-rendered"
    assert by_url["/does-not-exist"]["status"] == "http_error"
    assert data["summary"]["analyzed"] == 4 and data["summary"]["scored"] == 3
    assert data["summary"]["average_score"] == pytest.approx((100 + by_url["/csr"]["score"] + by_url["/hybrid"]["score"]) / 3, abs=0.1)

    exported = client.get(f"/api/jobs/{body['id']}/export.json")
    assert "attachment" in exported.headers["Content-Disposition"]
    assert json.loads(exported.data)["summary"] == data["summary"]

    rows = list(csv.DictReader(io.StringIO(client.get(f"/api/jobs/{body['id']}/export.csv").data.decode())))
    assert len(rows) == 4 and {r["verdict"] for r in rows} == {"server-rendered", "client-rendered", "partially server-rendered", ""}

    pdf = client.get(f"/api/jobs/{body['id']}/export.pdf")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF") and len(pdf.data) > 20_000
    assert pdf.headers["Content-Type"] == "application/pdf"

    shot = by_url["/ssr"]["screenshots"]["server"]
    image = client.get(f"/jobs/{body['id']}/shots/{shot}")
    assert image.status_code == 200 and image.data.startswith(b"\x89PNG")
    assert client.get(f"/jobs/{body['id']}/shots/..%2Fjob.json").status_code == 404
    assert client.get(f"/jobs/{body['id']}/shots/job.json").status_code == 404

    # Job ids are the key to results: the server does not list them unless SSR_LIST_JOBS is on.
    assert client.get("/api/jobs").status_code == 404


@pytest.mark.browser
def test_file_upload_job(client, site):
    csv_data = f"name,url\nA,{site.base_url}/ssr\nB,{site.base_url}/csr\n".encode()
    created = client.post("/api/jobs", data={"file": (io.BytesIO(csv_data), "sites.csv"), "timeout": "20"},
                          content_type="multipart/form-data")
    assert created.status_code == 202 and created.get_json()["source"] == "sites.csv"
    job = wait_for_job(client, created.get_json()["id"])
    assert job["status"] == "completed" and job["done"] == 2


@pytest.mark.browser
def test_cancel_stops_remaining_urls(client, site):
    urls = [f"{site.base_url}/slow?delay=2&n={i}" for i in range(6)]
    created = client.post("/api/jobs", json={"urls": urls, "options": {"concurrency": 1}}).get_json()
    import time
    time.sleep(1.5)
    assert client.post(f"/api/jobs/{created['id']}/cancel").status_code == 200
    job = wait_for_job(client, created["id"])
    assert job["status"] == "cancelled" and job["done"] < 6
    assert client.post(f"/api/jobs/{created['id']}/cancel").status_code == 409


def test_pdf_without_results_is_a_conflict(client, app):
    store = app.config["JOB_STORE"]
    job_dir = store.root / "empty1"
    (job_dir / "shots").mkdir(parents=True)
    (job_dir / "results.json").write_text("[]")
    (job_dir / "job.json").write_text(json.dumps({
        "id": "empty1", "status": "completed", "created_at": "2026-01-01T00:00:00+00:00", "started_at": None,
        "finished_at": None, "options": {}, "total": 0, "done": 0, "current": [], "error": None}))
    assert client.get("/api/jobs/empty1/export.pdf").status_code == 409
    assert client.get("/api/jobs/empty1/export.csv").status_code == 200


def test_jobs_left_running_are_marked_interrupted(settings):
    from ssr_checker.jobs import JobStore

    store = JobStore(settings)
    job_dir = store.root / "abc123"
    job_dir.mkdir()
    (job_dir / "job.json").write_text(json.dumps({"id": "abc123", "status": "running", "created_at": "2026-01-01T00:00:00+00:00",
                                                  "finished_at": None, "error": None}))
    again = JobStore(settings)
    reloaded = again.get("abc123")
    assert reloaded["status"] == "interrupted" and reloaded["finished_at"]
