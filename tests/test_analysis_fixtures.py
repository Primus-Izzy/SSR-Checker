"""End-to-end analysis of every fixture page with a real headless Chromium."""

import asyncio

import pytest

from ssr_checker import USER_AGENT
from ssr_checker.analyzer import analyze_url
from ssr_checker.browser import Browser, HostThrottle

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def analyses(site, tmp_path_factory, local_policy):
    """Analyse each fixture page once; tests assert on the stored results."""
    import os

    import socket

    shots = tmp_path_factory.mktemp("shots")
    with socket.socket() as sock:  # a port nothing listens on
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    paths = {
        "ssr": "/ssr", "csr": "/csr", "hybrid": "/hybrid", "js_meta": "/js-meta",
        "delayed": "/delayed-render", "slow": "/slow?delay=2", "redirect": "/redirect-chain",
        "missing": "/does-not-exist", "error": "/error", "refused": None,
    }

    async def run():
        out = {}
        async with Browser(os.environ.get("SSR_CHROMIUM_PATH", ""), host_delay=0.05, policy=local_policy) as browser:
            for i, (name, path) in enumerate(paths.items()):
                url = site.base_url + path if path else f"http://127.0.0.1:{closed_port}/"
                out[name] = await analyze_url(browser, url, shots, f"{i:02d}", timeout=15)
        return out

    results = asyncio.run(run())
    results["_shots"] = shots
    return results


def test_server_rendered_page_scores_100(analyses):
    r = analyses["ssr"]
    assert r["status"] == "ok" and r["verdict"] == "server-rendered"
    assert r["score"] == 100.0 and r["content_match"] == 100.0
    assert r["server"]["words"] == r["client"]["words"] == 117
    assert r["warnings"] == []
    assert r["is_ssr_enabled"] is True


def test_client_rendered_shell_is_detected(analyses):
    r = analyses["csr"]
    assert r["verdict"] == "client-rendered" and r["is_ssr_enabled"] is False
    assert r["score"] < 5
    assert r["content_match"] < 5
    assert r["server"]["words"] == 9  # only the <noscript> message is visible without JavaScript
    assert r["client"]["words"] == 117
    assert r["server"]["title"] == "App" and r["client"]["title"].startswith("Acme Garden Tools")
    assert "spade" in r["missing_words"]
    fields = {d["field"] for d in r["metadata_differences"]}
    assert {"title", "description"} <= fields
    assert r["structured_data_match"] == 0.0 and r["link_match"] == 0.0


def test_hybrid_page_is_partially_server_rendered(analyses):
    r = analyses["hybrid"]
    assert r["verdict"] == "partially server-rendered"
    assert 80 < r["content_match"] < 90
    assert r["metadata_match"] == r["structured_data_match"] == r["link_match"] == 100.0
    assert 85 < r["score"] < 95
    assert r["client"]["words"] - r["server"]["words"] == 20  # the client-only "Recommended" widget


def test_javascript_rewritten_metadata_is_reported(analyses):
    r = analyses["js_meta"]
    assert r["content_match"] == 100.0 and r["verdict"] == "server-rendered"
    assert r["metadata_match"] < 50
    assert r["score"] < 90  # same body, but crawlers see different metadata
    changed = {d["field"] for d in r["metadata_differences"]}
    assert {"title", "description", "og:title"} <= changed
    assert any("Title set by JavaScript" in w for w in r["warnings"])


def test_delayed_render_waits_for_the_page_to_settle(analyses):
    r = analyses["delayed"]
    assert r["client"]["words"] == 117, "content rendered 1.5 s after load must be captured"
    assert r["server"]["words"] == 1  # "Loading"
    assert r["verdict"] == "client-rendered"
    assert r["client"]["settled"] == "quiet"


def test_slow_page_is_server_rendered_and_timed(analyses):
    r = analyses["slow"]
    assert r["verdict"] == "server-rendered"
    assert r["server"]["load_ms"] >= 2000 and r["client"]["load_ms"] >= 2000


def test_redirects_are_followed_and_reported(analyses, site):
    r = analyses["redirect"]
    assert r["status"] == "ok" and r["final_url"] == site.base_url + "/ssr"
    assert r["redirects"] == [site.base_url + "/redirect-chain", site.base_url + "/redirect"]
    assert any("Redirected" in w for w in r["warnings"])
    assert r["score"] == 100.0


@pytest.mark.parametrize("name, code", [("missing", 404), ("error", 500)])
def test_http_errors_are_not_scored(analyses, name, code):
    r = analyses[name]
    assert r["status"] == "http_error" and r["http_status"] == code
    assert r["score"] is None and r["verdict"] is None
    assert str(code) in r["error"]


def test_unreachable_host_fails_cleanly(analyses):
    r = analyses["refused"]
    assert r["status"] == "failed" and r["score"] is None
    assert "refused" in r["error"].lower()


def test_screenshots_and_diff_are_written(analyses):
    from PIL import Image

    shots = analyses["_shots"]
    r = analyses["csr"]
    for key in ("server", "client", "diff"):
        path = shots / r["screenshots"][key]
        with Image.open(path) as image:
            assert image.width == 1280 and image.height >= 100
    # The diff of identical pages contains no red; the CSR diff does.
    same = Image.open(shots / analyses["ssr"]["screenshots"]["diff"]).convert("RGB")
    different = Image.open(shots / r["screenshots"]["diff"]).convert("RGB")
    red = lambda im: next((n for n, colour in im.getcolors(1 << 24) if colour == (220, 38, 38)), 0)
    assert red(same) == 0 and red(different) > 500  # pixels, not percent


def test_honest_user_agent_and_politeness_delay(site, tmp_path, local_policy):
    import os
    import time

    async def run():
        async with Browser(os.environ.get("SSR_CHROMIUM_PATH", ""), host_delay=0.6, policy=local_policy) as browser:
            start = time.monotonic()
            await analyze_url(browser, site.base_url + "/ssr", tmp_path, "ua", timeout=15)
            return time.monotonic() - start

    site.requests.clear()
    elapsed = asyncio.run(run())
    agents = {ua for _, path, ua in site.requests}
    assert agents == {USER_AGENT} and "SSR-Checker" in USER_AGENT and "Headless" not in USER_AGENT
    page_loads = [t for t, path, _ in site.requests if path == "/ssr"]
    assert len(page_loads) == 2 and page_loads[1] - page_loads[0] >= 0.55
    assert elapsed >= 0.6


def test_mobile_viewport(site, tmp_path, local_policy):
    import os
    from PIL import Image

    async def run():
        async with Browser(os.environ.get("SSR_CHROMIUM_PATH", ""), host_delay=0, policy=local_policy) as browser:
            return await analyze_url(browser, site.base_url + "/ssr", tmp_path, "m", viewport="mobile", timeout=15)

    r = asyncio.run(run())
    with Image.open(tmp_path / r["screenshots"]["client"]) as image:
        assert image.width == 390


def test_host_throttle_reserves_slots_per_host():
    t = HostThrottle(0.5)
    assert t.reserve("a") == 0
    assert 0.4 < t.reserve("a") <= 0.5
    assert 0.9 < t.reserve("a") <= 1.0
    assert t.reserve("b") == 0
    assert HostThrottle(0).reserve("a") == 0
