"""Local fixture website used by the integration and UI tests.

Each route reproduces one rendering pattern the checker has to classify:

    /ssr                 plain server-rendered page
    /csr                 client-rendered SPA shell (content created by JavaScript)
    /hybrid              server-rendered page with hydration data and a client-only widget
    /js-meta             server-rendered body, JavaScript rewrites the title and meta tags
    /slow?delay=N        server-rendered page that answers after N seconds (default 3)
    /delayed-render      content is rendered by JavaScript 1.5 s after load
    /redirect            302 -> /ssr
    /redirect-chain      301 -> /redirect -> /ssr
    /redirect-private    302 -> http://169.254.169.254/latest/meta-data/ (SSRF probe)
    /private-subresource page that loads an image from a private address
    /hostile             markup, script and spreadsheet formulas in the title, meta tags and text
    /error               500

Probes for the address guard (the value is a URL or a port):

    /redirect-to?url=U   302 -> U
    /subresource?src=U   page with <img src=U>
    /websocket?url=U     page whose script opens a WebSocket to U
    /webrtc?port=N       page whose script tries STUN/TURN over UDP and WebTransport to 127.0.0.1:N
    anything else        404 with an HTML body

Run it on its own with ``python tests/fixtures/fixture_site.py --port 8765``.
"""

from __future__ import annotations

import argparse
import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Tuple
from urllib.parse import parse_qs, urlparse

SITE_DIR = Path(__file__).parent / "site"

PAGES = {
    "/": "index.html",
    "/ssr": "ssr.html",
    "/csr": "csr.html",
    "/hybrid": "hybrid.html",
    "/js-meta": "js_meta.html",
    "/delayed-render": "delayed.html",
    "/private-subresource": "private_subresource.html",
    "/hostile": "hostile.html",
}

REDIRECTS = {
    "/redirect": (302, "/ssr"),
    "/redirect-chain": (301, "/redirect"),
    "/redirect-private": (302, "http://169.254.169.254/latest/meta-data/"),
}

CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript",
                 ".css": "text/css"}

NOT_FOUND_BODY = b"""<!DOCTYPE html><html><head><title>Not found</title></head>
<body><h1>Page not found</h1><p>The page you asked for does not exist.</p></body></html>"""

ERROR_BODY = b"""<!DOCTYPE html><html><head><title>Server error</title></head>
<body><h1>Internal server error</h1></body></html>"""


def _page(title: str, body: str) -> str:
    return (f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{html.escape(title)}</title>"
            f"</head><body><h1>{html.escape(title)}</h1>{body}</body></html>")


def _subresource(query) -> str:
    src = html.escape(query.get("src", ""), quote=True)
    return _page("Subresource probe", f'<p>An image follows.</p><img src="{src}" alt="probe" width="10" height="10">')


def _websocket(query) -> str:
    target = json.dumps(query.get("url", "")).replace("<", "\\u003c")
    script = (f"<script>const out = document.getElementById('out');"
              f"try {{ const ws = new WebSocket({target});"
              f"ws.onopen = () => {{ out.textContent = 'open'; }};"
              f"ws.onerror = () => {{ out.textContent = 'error'; }}; }}"
              f"catch (e) {{ out.textContent = 'refused'; }}</script>")
    return _page("WebSocket probe", f'<p id="out">waiting</p>{script}')


def _webrtc(query) -> str:
    port = int(query.get("port", "9"))
    script = f"""<script>
(async () => {{
  const out = document.getElementById('out');
  try {{
    const pc = new RTCPeerConnection({{iceServers: [
      {{urls: 'stun:127.0.0.1:{port}'}},
      {{urls: 'turn:127.0.0.1:{port}?transport=udp', username: 'u', credential: 'p'}}]}});
    pc.createDataChannel('probe');
    await pc.setLocalDescription(await pc.createOffer());
  }} catch (e) {{}}
  try {{ new WebTransport('https://127.0.0.1:{port}/'); }} catch (e) {{}}
  setTimeout(() => {{ out.textContent = 'done'; }}, 2500);
}})();
</script>"""
    return _page("WebRTC probe", f'<p id="out">waiting</p>{script}')


PROBES = {"/subresource": _subresource, "/websocket": _websocket, "/webrtc": _webrtc}


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: Tuple[str, int]):
        super().__init__(address, FixtureHandler)
        # (monotonic time, path, user agent) for every request, for assertions.
        self.requests: List[Tuple[float, str, str]] = []
        # (path, request headers with lower-case names) for every request.
        self.headers_seen: List[Tuple[str, Dict[str, str]]] = []
        self.lock = threading.Lock()

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


class FixtureHandler(BaseHTTPRequestHandler):
    server: FixtureServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - keep test output quiet
        pass

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8",
              headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        with self.server.lock:
            self.server.requests.append((time.monotonic(), path, self.headers.get("User-Agent", "")))
            self.server.headers_seen.append((path, {k.lower(): v for k, v in self.headers.items()}))

        if path in REDIRECTS:
            status, location = REDIRECTS[path]
            self._send(status, b"", headers={"Location": location})
            return
        if path == "/slow":
            delay = float(parse_qs(parsed.query).get("delay", ["3"])[0])
            time.sleep(min(delay, 30))
            self._send(200, (SITE_DIR / "ssr.html").read_bytes())
            return
        if path == "/error":
            self._send(500, ERROR_BODY)
            return
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        if path == "/redirect-to" and "url" in query:
            self._send(302, b"", headers={"Location": query["url"]})
            return
        if path in PROBES:
            self._send(200, PROBES[path](query).encode("utf-8"))
            return
        if path in PAGES:
            self._send(200, (SITE_DIR / PAGES[path]).read_bytes())
            return
        if path.startswith("/static/"):
            file_path = (SITE_DIR / path.lstrip("/")).resolve()
            if SITE_DIR.resolve() in file_path.parents and file_path.is_file():
                self._send(200, file_path.read_bytes(),
                           CONTENT_TYPES.get(file_path.suffix, "application/octet-stream"))
                return
        self._send(404, NOT_FOUND_BODY)


def start_fixture_server(host: str = "127.0.0.1", port: int = 0) -> FixtureServer:
    """Start the fixture site in a background thread and return the server."""
    server = FixtureServer((host, port))
    thread = threading.Thread(target=server.serve_forever, name="fixture-site", daemon=True)
    thread.start()
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = FixtureServer((args.host, args.port))
    print(f"Fixture site on {server.base_url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
