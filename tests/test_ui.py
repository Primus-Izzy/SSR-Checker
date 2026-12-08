"""Drive the web interface in a real browser at desktop and phone width."""

import threading

import pytest
from werkzeug.serving import make_server

pytestmark = pytest.mark.browser

SIZES = {"desktop": {"width": 1280, "height": 900}, "phone": {"width": 390, "height": 844}}


@pytest.fixture
def live(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(scope="module")
def pw_browser():
    import os

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        kwargs = {"args": ["--no-sandbox"]}
        if os.environ.get("SSR_CHROMIUM_PATH"):
            kwargs["executable_path"] = os.environ["SSR_CHROMIUM_PATH"]
        browser = p.chromium.launch(**kwargs)
        yield browser
        browser.close()


@pytest.fixture(params=list(SIZES))
def page(request, pw_browser, live):
    context = pw_browser.new_context(viewport=SIZES[request.param], accept_downloads=True)
    page = context.new_page()
    page.problems = []
    page.on("console", lambda m: page.problems.append(m.text) if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: page.problems.append(str(e)))
    page.base = live
    page.size_name = request.param
    yield page
    context.close()


def no_horizontal_scroll(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_index_renders_without_errors(page):
    page.goto(page.base + "/")
    assert page.locator("h1").inner_text().startswith("Does the server send")
    assert page.locator("#advanced").get_attribute("open") is None
    page.locator("#advanced summary").click()
    assert page.locator("#timeout").is_visible()
    assert no_horizontal_scroll(page)
    assert page.problems == []


def test_empty_submit_shows_an_error(page):
    page.goto(page.base + "/")
    page.click("#submit")
    assert "at least one URL" in page.locator("#form-error").inner_text()
    assert page.url.endswith("/")


def test_invalid_url_shows_the_server_error(page):
    page.goto(page.base + "/")
    page.fill("#urls", "ftp://example.com")
    page.click("#submit")
    page.wait_for_selector("#form-error:not([hidden])")
    assert "Only http and https" in page.locator("#form-error").inner_text()
    assert page.locator("#submit").is_enabled()


def test_analysis_flow_results_filters_and_downloads(page, site):
    page.goto(page.base + "/")
    page.fill("#urls", "\n".join(site.base_url + p for p in ("/ssr", "/csr", "/hybrid", "/does-not-exist")))
    page.click("#submit")
    page.wait_for_url("**/jobs/*")
    page.wait_for_selector("#job-status:text('completed')", timeout=90_000)

    rows = page.locator("#results > tbody > tr:not(.detail)")
    assert rows.count() == 4
    assert page.locator("#progress-text").inner_text().startswith("4 of 4 done")
    summary = page.locator("#summary").inner_text()
    assert "Average score" in summary and "Server-rendered" in summary
    text = page.locator("#results > tbody").inner_text()
    assert "client-rendered" in text and "HTTP 404" in text and "partially server-rendered" in text

    # Simple mode hides the component columns; advanced shows them and the details.
    assert not page.locator("th.adv").first.is_visible()
    page.locator("input[name=mode][value=advanced]").check()
    if page.size_name == "desktop":
        assert page.locator("th.adv").first.is_visible()
    assert page.locator(".detail-body").first.is_visible()
    assert page.locator(".shots img").count() >= 3
    first_image = page.locator(".shots img").first
    first_image.scroll_into_view_if_needed()  # images are loaded lazily
    page.wait_for_function("(img) => img.complete && img.naturalWidth > 0", arg=first_image.element_handle())

    # Filters.
    page.select_option("#filter-verdict", "client-rendered")
    assert page.locator("#results > tbody > tr:not(.detail)").count() == 1
    page.select_option("#filter-verdict", "problem")
    assert "HTTP 404" in page.locator("#results > tbody").inner_text()
    page.select_option("#filter-verdict", "")
    page.fill("#filter-text", "hybrid")
    assert page.locator("#results > tbody > tr:not(.detail)").count() == 1
    page.fill("#filter-text", "zzz-nothing")
    assert page.locator("#no-matches").is_visible()
    page.fill("#filter-text", "")

    # The choice of detail level survives a reload.
    page.reload()
    page.wait_for_selector("#results tbody tr")
    assert page.evaluate("document.body.classList.contains('advanced')")

    with page.expect_download() as pdf:
        page.click("#dl-pdf")
    assert pdf.value.suggested_filename.endswith(".pdf")
    with open(pdf.value.path(), "rb") as handle:
        assert handle.read(5) == b"%PDF-"
    with page.expect_download() as js:
        page.click("#dl-json")
    assert js.value.suggested_filename.endswith(".json")

    assert page.problems == [], page.problems


def test_file_upload_and_progress(page, site, tmp_path):
    listing = tmp_path / "sites.csv"
    listing.write_text(f"url\n{site.base_url}/ssr\n{site.base_url}/slow?delay=2\n")
    page.goto(page.base + "/")
    page.set_input_files("#file", str(listing))
    page.click("#submit")
    page.wait_for_url("**/jobs/*")
    page.wait_for_selector("#job-status:text-matches('running|queued')", timeout=10_000)
    assert page.locator("#cancel").is_visible()
    page.wait_for_selector("#job-status:text('completed')", timeout=90_000)
    assert not page.locator("#cancel").is_visible()
    assert page.locator("#results > tbody > tr:not(.detail)").count() == 2
    assert page.problems == []


def test_cancel_button(page, site):
    page.goto(page.base + "/")
    page.fill("#urls", "\n".join(f"{site.base_url}/slow?delay=2&n={i}" for i in range(5)))
    page.locator("#advanced summary").click()
    page.fill("#concurrency", "1")
    page.click("#submit")
    page.wait_for_url("**/jobs/*")
    page.wait_for_selector("#cancel:not([hidden])")
    page.click("#cancel")
    page.wait_for_selector("#job-status:text('cancelled')", timeout=60_000)


def test_unknown_job_is_a_404_page(page):
    response = page.goto(page.base + "/jobs/doesnotexist")
    assert response.status == 404


def test_hostile_page_content_is_shown_as_text(page, site):
    """Titles, meta tags and text from scanned sites are hostile: they are shown, never run."""
    page.goto(page.base + "/")
    page.fill("#urls", site.base_url + "/hostile")
    page.click("#submit")
    page.wait_for_url("**/jobs/*")
    page.wait_for_selector("#job-status:text('completed')", timeout=90_000)
    page.locator("input[name=mode][value=advanced]").check()
    details = page.locator(".detail-body").first.inner_text()
    assert '<img src=x onerror="window.__xss=6">' in details  # the title JavaScript set, as text
    assert "<script>window.__xss = 1</script>" in details  # the title the server sent
    assert "=cmd|" in details
    assert page.evaluate("window.__xss === undefined")
    assert page.locator("#results img[src='x'], #results svg, #results script").count() == 0
    assert page.problems == [], page.problems  # no CSP violation, no error
