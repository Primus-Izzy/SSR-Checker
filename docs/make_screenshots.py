"""Regenerate docs/screenshots/ from the local fixture site.

    python docs/make_screenshots.py

Starts the fixture site and the app on temporary ports and data directory,
analyses the fixture pages and photographs the interface at 2x pixel density.
"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests" / "fixtures")]

from fixture_site import start_fixture_server  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from ssr_checker.config import load_settings  # noqa: E402
from ssr_checker.web import create_app  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
PAGES = ["/ssr", "/hybrid", "/js-meta", "/csr", "/delayed-render", "/does-not-exist"]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    site = start_fixture_server()
    os.environ["SSR_DATA_DIR"] = tempfile.mkdtemp(prefix="ssr-shots-")
    os.environ.setdefault("SSR_HOST_DELAY", "0.5")  # the lowest the app accepts
    # The fixture site runs on 127.0.0.1: use the documented local-testing override.
    os.environ["SSR_UNSAFE_ALLOW_LOOPBACK"] = "1"
    app = create_app(load_settings())
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    with sync_playwright() as p:
        kwargs = {"args": ["--no-sandbox"]}
        if os.environ.get("SSR_CHROMIUM_PATH"):
            kwargs["executable_path"] = os.environ["SSR_CHROMIUM_PATH"]
        browser = p.chromium.launch(**kwargs)
        desktop = browser.new_context(viewport={"width": 1280, "height": 800}, device_scale_factor=2)
        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True)

        page = desktop.new_page()
        page.goto(base + "/")
        page.locator("#advanced summary").click()
        page.screenshot(path=str(OUT / "home-desktop.png"))

        page.fill("#urls", "\n".join(site.base_url + path for path in PAGES))
        page.click("#submit")
        page.wait_for_selector("#job-status:text('completed')", timeout=120_000)
        job_url = page.url

        page.screenshot(path=str(OUT / "results-simple-desktop.png"), full_page=True)
        page.locator("input[name=mode][value=advanced]").check()
        page.evaluate("document.querySelectorAll('img').forEach(i => i.loading = 'eager')")
        page.wait_for_function("Array.from(document.images).every(i => i.complete)")
        time.sleep(1)
        page.evaluate("window.scrollTo(0, 0)")
        page.screenshot(path=str(OUT / "results-advanced-desktop.png"), full_page=True)

        mobile = phone.new_page()
        mobile.goto(job_url)
        mobile.wait_for_selector("#results > tbody > tr")
        mobile.screenshot(path=str(OUT / "results-phone.png"), full_page=True)
        mobile.goto(base + "/")
        mobile.screenshot(path=str(OUT / "home-phone.png"))
        browser.close()
    server.shutdown()
    print("Wrote", *sorted(p.name for p in OUT.iterdir()))


if __name__ == "__main__":
    main()
