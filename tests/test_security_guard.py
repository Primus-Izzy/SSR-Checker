"""Tests for the URL safety guard: the address policy, redirect hops and subresources."""

from urllib.parse import quote

import pytest

from conftest import analyze
from ssr_checker.targets import TargetNotAllowed, validate_target_url

BLOCKED = [
    "http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://10.0.0.5/",
    "http://192.168.1.1/", "http://172.16.0.1/", "http://169.254.169.254/latest/meta-data/",
    "http://metadata.google.internal/", "http://0.0.0.0/", "http://2130706433/",
]

METADATA_REASON = "169.254.169.254 is the cloud metadata service (AWS, Google Cloud, Azure, OpenStack and others)."


@pytest.mark.parametrize("url", BLOCKED)
def test_private_and_metadata_addresses_are_blocked(url):
    with pytest.raises(TargetNotAllowed) as excinfo:
        validate_target_url(url)
    assert excinfo.value.kind == "blocked"
    # Refused before any DNS lookup: literals, numeric forms and reserved names.
    with pytest.raises(TargetNotAllowed):
        validate_target_url(url, resolve=False)


def paths(site):
    return [path for _, path, _ in site.requests]


@pytest.mark.browser
def test_redirect_to_private_address_is_blocked_on_every_hop(site, tmp_path, local_policy, seam_policy):
    """/redirect-private on the fixture site answers 302 -> http://169.254.169.254/ ."""
    # Playwright's route handler never sees redirect hops; the guard proxy checks each one.
    result = analyze(local_policy, site.base_url + "/redirect-private", tmp_path)
    assert result["status"] == "failed" and result["score"] is None and result["server"] is None
    assert result["error"] == ("The page redirected to http://169.254.169.254/latest/meta-data/, "
                               f"which is blocked: {METADATA_REASON}")

    # Over https the hop is a CONNECT, refused the same way.
    result = analyze(local_policy, site.base_url + "/redirect-to?url=" + quote("https://169.254.169.254/x"), tmp_path)
    assert result["status"] == "failed"
    assert result["error"] == f"The page redirected to https://169.254.169.254/x, which is blocked: {METADATA_REASON}"

    # The second hop of a chain, to a name that resolves to 0.0.0.0 (which would reach this machine).
    port = site.server_address[1]
    last_hop = f"http://zero.ssr-test.example:{port}/secret"
    chain = site.base_url + "/redirect-to?url=" + quote(site.base_url + "/redirect-to?url=" + quote(last_hop, safe=""), safe="")
    site.requests.clear()
    result = analyze(seam_policy, chain, tmp_path)
    assert result["status"] == "failed"
    assert result["error"] == (f"The page redirected to {last_hop}, which is blocked: zero.ssr-test.example resolves "
                               "to 0.0.0.0, which is a 'this network' address (0.0.0.0/8); 0.0.0.0 reaches the local "
                               "machine on most systems.")
    # Both hops on the fixture site were loaded (the second load is skipped after a failure); the last was not.
    assert paths(site).count("/redirect-to") == 2 and "/secret" not in paths(site)


@pytest.mark.browser
def test_subresource_on_private_address_is_blocked(site, tmp_path, local_policy, seam_policy):
    """/private-subresource on the fixture site loads an image from 169.254.169.254."""
    result = analyze(local_policy, site.base_url + "/private-subresource", tmp_path)
    assert result["status"] == "ok" and result["verdict"] == "server-rendered"
    assert f"A request to http://169.254.169.254/latest/meta-data/ was blocked: {METADATA_REASON}" in result["warnings"]

    # A subresource that redirects to a private address: blocked at the hop by the guard proxy,
    # and still reported with this page.
    port = site.server_address[1]
    hidden = f"http://zero.ssr-test.example:{port}/pixel.png"
    src = site.base_url + "/redirect-to?url=" + quote(hidden, safe="")
    site.requests.clear()
    result = analyze(seam_policy, site.base_url + "/subresource?src=" + quote(src, safe=""), tmp_path)
    assert result["status"] == "ok"
    assert any(w.startswith(f"A request to {hidden} was blocked: zero.ssr-test.example resolves to 0.0.0.0")
               for w in result["warnings"]), result["warnings"]
    assert "/redirect-to" in paths(site) and "/pixel.png" not in paths(site)

    # A name with one private address among its records.
    result = analyze(seam_policy, site.base_url + "/subresource?src=" + quote(f"http://mixed.ssr-test.example:{port}/m.png", safe=""), tmp_path)
    assert any("mixed.ssr-test.example resolves to 10.0.0.1, which is a private network address" in w
               for w in result["warnings"]), result["warnings"]
    assert "/m.png" not in paths(site)
