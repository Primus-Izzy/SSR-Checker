"""The guard proxy: every connection is checked when it is opened, at the address that was checked.

Socket-level tests talk to GuardProxy directly; browser tests show that Chromium
sends everything through it (names it cannot resolve, loopback literals,
WebSockets, redirect hops) and sends no UDP around it.
"""

import asyncio
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import pytest

from conftest import analyze
from ssr_checker.browser import Browser
from ssr_checker.guard_proxy import GUARD_HEADER, GuardProxy
from ssr_checker.targets import TargetPolicy


def exchange(policy, *messages, read_until_close=True):
    """Open a GuardProxy, send each message on its own connection, return (proxy, responses)."""

    async def run():
        responses = []
        async with GuardProxy(policy) as proxy:
            for message in messages:
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
                writer.write(message)
                await writer.drain()
                responses.append(await asyncio.wait_for(reader.read(), 10))
                writer.close()
        return proxy, responses

    return asyncio.run(run())


def seam(answers):
    """Resolver seam answering every name with ``answers``; records the lookups."""
    calls = []

    def resolver(host, port):
        calls.append(host)
        return answers(len(calls)) if callable(answers) else answers

    resolver.calls = calls
    return resolver


def site_paths(site):
    return [path for _, path, _ in site.requests]


# -- socket level -------------------------------------------------------------------------------

def test_connect_to_metadata_is_refused_with_a_guard_answer():
    proxy, [response] = exchange(TargetPolicy(), b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: x\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 403 Forbidden\r\n")
    assert f"{GUARD_HEADER}: {proxy.token}".encode() in response
    assert b"169.254.169.254 is the cloud metadata service" in response
    assert [(e.action, e.target, e.host, e.port) for e in proxy.events] == [
        ("blocked", "169.254.169.254:443", "169.254.169.254", 443)]


def test_requests_to_blocked_addresses_never_reach_them(site):
    port = site.server_address[1]
    policy = TargetPolicy(allow_loopback=True, resolver=seam(["0.0.0.0"]))
    site.requests.clear()
    proxy, responses = exchange(
        policy,
        f"GET http://zero.ssr-test.example:{port}/secret HTTP/1.1\r\nHost: zero.ssr-test.example:{port}\r\n\r\n".encode(),
        f"CONNECT zero.ssr-test.example:{port} HTTP/1.1\r\n\r\n".encode(),
        f"GET http://0.0.0.0:{port}/secret2 HTTP/1.1\r\n\r\n".encode(),
        f"GET http://[::ffff:10.0.0.1]:{port}/secret3 HTTP/1.1\r\n\r\n".encode(),
    )
    assert all(r.startswith(b"HTTP/1.1 403") for r in responses)
    assert b"resolves to 0.0.0.0" in responses[0] and b"IPv4-mapped form of 10.0.0.1" in responses[3]
    assert [e.action for e in proxy.events] == ["blocked"] * 4
    assert site.requests == []  # 0.0.0.0 would have reached the fixture site


def test_one_lookup_per_connection_and_the_checked_address_is_used(site):
    """DNS rebinding: the name answers 127.0.0.1 first and a private address afterwards.
    The proxy connects to the address it checked and never looks the name up a second time."""
    port = site.server_address[1]
    resolver = seam(lambda n: ["127.0.0.1"] if n == 1 else ["10.0.0.9"])
    host = f"rebind.ssr-test.example:{port}"
    site.requests.clear()
    site.headers_seen.clear()
    proxy, (first, second) = exchange(
        TargetPolicy(allow_loopback=True, resolver=resolver),
        f"GET http://{host}/ssr HTTP/1.1\r\nHost: {host}\r\nProxy-Connection: keep-alive\r\nX-Keep: 1\r\n\r\n".encode(),
        f"GET http://{host}/hybrid HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
    )
    assert first.startswith(b"HTTP/1.0 200") or first.startswith(b"HTTP/1.1 200")
    assert b"\r\nConnection: close\r\n" in first and GUARD_HEADER.encode() not in first
    assert b"Acme Garden Tools" in first
    assert b"10.0.0.9, which is a private network address" in second and second.startswith(b"HTTP/1.1 403")
    assert resolver.calls == ["rebind.ssr-test.example", "rebind.ssr-test.example"]  # one per connection
    assert site_paths(site) == ["/ssr"]
    seen = dict(site.headers_seen)["/ssr"]
    assert seen["host"] == host and seen["connection"] == "close" and seen["x-keep"] == "1"
    assert "proxy-connection" not in seen


def test_tunnel_to_an_allowed_host(site):
    port = site.server_address[1]
    request = f"GET /ssr HTTP/1.1\r\nHost: fixture.ssr-test.example:{port}\r\nConnection: close\r\n\r\n".encode()

    async def run():
        async with GuardProxy(TargetPolicy(allow_loopback=True, resolver=seam(["127.0.0.1"]))) as proxy:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(f"CONNECT fixture.ssr-test.example:{port} HTTP/1.1\r\n\r\n".encode())
            established = await reader.readuntil(b"\r\n\r\n")
            writer.write(request)
            body = await asyncio.wait_for(reader.read(), 10)
            writer.close()
            return proxy, established, body

    proxy, established, body = asyncio.run(run())
    assert established == b"HTTP/1.1 200 Connection established\r\n\r\n"
    assert b" 200 " in body.split(b"\r\n", 1)[0] and b"Acme Garden Tools" in body
    assert [(e.action, e.target) for e in proxy.events] == [("allowed", f"fixture.ssr-test.example:{port}")]


def test_proxy_refuses_malformed_and_unsupported_requests(site):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        closed_port = closed.getsockname()[1]
    policy = TargetPolicy(allow_loopback=True, resolver=seam([]))

    async def run():
        async with GuardProxy(policy) as proxy:
            async def send(message):
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
                writer.write(message)
                await writer.drain()
                data = await asyncio.wait_for(reader.read(), 10)
                writer.close()
                return data

            self_request = f"CONNECT 127.0.0.1:{proxy.port} HTTP/1.1\r\n\r\n".encode()
            return proxy, [await send(m) for m in (
                b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",  # origin-form: not a proxy request
                b"garbage\r\n\r\n",
                b"GET http://127.0.0.1/ HTTP/1.1\r\nBad Header: x\r\n\r\n",
                f"POST http://127.0.0.1:{site.server_address[1]}/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n".encode(),
                b"CONNECT example.test HTTP/1.1\r\n\r\n",  # no port
                b"GET http://nowhere.ssr-test.example/ HTTP/1.1\r\n\r\n",
                f"GET http://127.0.0.1:{closed_port}/ HTTP/1.1\r\n\r\n".encode(),
                self_request,
            )]

    proxy, (origin_form, garbage, bad_header, chunked, no_port, unresolvable, refused, loop) = asyncio.run(run())
    for response in (origin_form, garbage, bad_header, no_port):
        assert response.startswith(b"HTTP/1.1 400")
    assert chunked.startswith(b"HTTP/1.1 501")
    assert unresolvable.startswith(b"HTTP/1.1 502") and b"could not be resolved" in unresolvable
    assert refused.startswith(b"HTTP/1.1 502") and b"The connection was refused." in refused
    assert loop.startswith(b"HTTP/1.1 502") and b"could not be reached" in loop
    assert [e.action for e in proxy.events] == ["failed", "failed", "failed"]


# -- with Chromium --------------------------------------------------------------------------------

@pytest.mark.browser
def test_chromium_loads_pages_only_through_the_guard(site, tmp_path, seam_policy):
    """fixture.ssr-test.example exists only in the resolver seam: Chromium cannot resolve it,
    so the page can only arrive through the guard proxy, which resolved and checked it."""
    port = site.server_address[1]
    site.headers_seen.clear()
    result = analyze(seam_policy, f"http://fixture.ssr-test.example:{port}/ssr", tmp_path)
    assert result["status"] == "ok" and result["score"] == 100.0
    # Loopback literals go through the guard too (Chromium would send them direct by default).
    result = analyze(seam_policy, f"http://127.0.0.1:{port}/ssr", tmp_path)
    assert result["status"] == "ok"
    loads = [headers for path, headers in site.headers_seen if path == "/ssr"]
    assert len(loads) == 4 and all(h["connection"] == "close" for h in loads)  # the proxy's header


class _Recorder(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        self.server.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def second_loopback():
    """A server on 127.0.0.2, a loopback address the tests block with SSR_BLOCKED_NETWORKS."""
    try:
        server = ThreadingHTTPServer(("127.0.0.2", 0), _Recorder)
    except OSError:
        pytest.skip("cannot listen on 127.0.0.2 here")
    server.paths = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest.mark.browser
def test_websockets_and_redirect_hops_cannot_go_around_the_guard(site, tmp_path, second_loopback):
    import ipaddress

    policy = TargetPolicy(allow_loopback=True, blocked_networks=(ipaddress.ip_network("127.0.0.2/32"),))
    target = f"127.0.0.2:{second_loopback.server_address[1]}"
    reason = "127.0.0.2 is in a network the operator blocked (127.0.0.2/32)."

    result = analyze(policy, site.base_url + "/websocket?url=" + quote(f"ws://{target}/ws-probe", safe=""), tmp_path)
    assert result["status"] == "ok"
    assert f"A request to {target} was blocked: {reason}" in result["warnings"]

    result = analyze(policy, site.base_url + "/redirect-to?url=" + quote(f"http://{target}/hop", safe=""), tmp_path)
    assert result["error"] == f"The page redirected to http://{target}/hop, which is blocked: {reason}"
    assert second_loopback.paths == []


@pytest.mark.browser
def test_webrtc_and_webtransport_send_no_udp_around_the_guard(site, tmp_path, local_policy):
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(0.2)
    url = f"{site.base_url}/webrtc?port={udp.getsockname()[1]}"

    def drain():
        count = 0
        while True:
            try:
                udp.recvfrom(65535)
                count += 1
            except socket.timeout:
                return count

    # Control: the same page in Chromium without the app's switches does send STUN packets.
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        kwargs = {"args": ["--no-sandbox"]}
        if os.environ.get("SSR_CHROMIUM_PATH"):
            kwargs["executable_path"] = os.environ["SSR_CHROMIUM_PATH"]
        plain = p.chromium.launch(**kwargs)
        page = plain.new_page()
        page.goto(url)
        page.wait_for_selector("#out:text('done')")
        plain.close()
    if drain() == 0:
        pytest.skip("this Chromium sends no direct UDP even without the switches")

    async def run():
        async with Browser(os.environ.get("SSR_CHROMIUM_PATH", ""), host_delay=0, policy=local_policy) as browser:
            return await browser.capture(url, js_enabled=True, timeout=15, settle_quiet_ms=3000)

    capture = asyncio.run(run())
    assert "done" in capture.text
    assert drain() == 0
    udp.close()
