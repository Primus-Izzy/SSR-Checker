"""Shared fixtures: the local fixture site, a browser check and a Flask app on a temp dir."""

import os
import shutil
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

from fixture_site import start_fixture_server  # noqa: E402


def chromium_available() -> bool:
    explicit = os.environ.get("SSR_CHROMIUM_PATH")
    if explicit:
        return Path(explicit).exists()
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


HAS_CHROMIUM = chromium_available()
needs_browser = pytest.mark.skipif(not HAS_CHROMIUM, reason="Chromium for Playwright is not installed")


def pytest_configure(config):
    config.addinivalue_line("markers", "browser: needs a Chromium browser")


def pytest_collection_modifyitems(items):
    for item in items:
        if "browser" in item.keywords and not HAS_CHROMIUM:
            item.add_marker(pytest.mark.skip(reason="Chromium for Playwright is not installed"))


@pytest.fixture(scope="session")
def site():
    server = start_fixture_server()
    yield server
    server.shutdown()


@pytest.fixture(scope="session")
def local_policy():
    """The fixture site listens on 127.0.0.1, so tests that load it turn on the documented
    local-testing override (loopback only). The production policy is TargetPolicy()."""
    from ssr_checker.targets import TargetPolicy

    return TargetPolicy(allow_loopback=True)


# Names that exist only in the resolver seam of `seam_policy`. Chromium cannot resolve them,
# so a page on one of them can only load through the guard proxy. 0.0.0.0 reaches the local
# fixture site on Linux, so a request the guard wrongly let through would show up there.
SEAM_HOSTS = {
    "fixture.ssr-test.example": ["127.0.0.1"],
    "zero.ssr-test.example": ["0.0.0.0"],
    "mixed.ssr-test.example": ["127.0.0.1", "10.0.0.1"],
}


@pytest.fixture(scope="session")
def seam_policy():
    """The local-testing override plus a resolver seam for the names in SEAM_HOSTS."""
    from ssr_checker.targets import TargetPolicy

    return TargetPolicy(allow_loopback=True, resolver=lambda host, port: SEAM_HOSTS.get(host, []))


def analyze(policy, url, shots_dir, **options):
    """Run one analysis (both loads) with a fresh Browser using ``policy``."""
    import asyncio

    from ssr_checker.analyzer import analyze_url
    from ssr_checker.browser import Browser

    async def run():
        async with Browser(os.environ.get("SSR_CHROMIUM_PATH", ""), host_delay=0, policy=policy) as browser:
            return await analyze_url(browser, url, shots_dir, "t", timeout=options.pop("timeout", 15), **options)

    return asyncio.run(run())


@pytest.fixture
def settings(tmp_path):
    from ssr_checker.config import Settings

    return Settings(
        env="development", secret_key="test-secret", data_dir=tmp_path / "data",
        max_urls_per_job=20, max_concurrency=3, max_running_jobs=1, host_delay=0.05,
        max_upload_mb=1, chromium_path=os.environ.get("SSR_CHROMIUM_PATH", ""),
        unsafe_allow_loopback=True,  # the fixture site is on 127.0.0.1; see local_policy
    )


@pytest.fixture
def strict_settings(settings):
    """The same settings with the production address policy (no loopback override)."""
    import dataclasses

    return dataclasses.replace(settings, unsafe_allow_loopback=False)


@pytest.fixture
def app(settings):
    from ssr_checker.web import create_app

    return create_app(settings)


@pytest.fixture
def client(app):
    return app.test_client()


def wait_for_job(client, job_id, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").get_json()
        if job["finished"]:
            return job
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")
