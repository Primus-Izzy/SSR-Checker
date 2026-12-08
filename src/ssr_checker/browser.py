"""Load a page in headless Chromium, once without and once with JavaScript.

One :class:`Browser` wraps a Playwright Chromium process. ``capture`` opens a
fresh browser context (no shared cookies or cache), loads the URL and returns
what was seen. The JavaScript-disabled capture is what a crawler that does not
execute scripts sees; the JavaScript-enabled one is what a visitor sees after
the page settled.

Pages are hostile input. Chromium reaches the network only through the guard
proxy (``guard_proxy.py``), which applies the address policy when a connection
is opened, and the switches in :data:`CHROMIUM_ARGS` keep WebRTC, QUIC and
Chromium's own resolver from going around it.
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import USER_AGENT
from .guard_proxy import GUARD_HEADER, GuardProxy, host_and_port
from .limits import PageSlots
from .targets import DEFAULT_POLICY, CheckedTarget, TargetNotAllowed, TargetPolicy

VIEWPORTS = {"desktop": (1280, 800), "mobile": (390, 844)}
MAX_SCREENSHOT_HEIGHT = 4000  # px; taller pages are cut, so a hostile page cannot make a huge image
MAX_SCREENSHOT_WIDTH = 2560
MAX_BLOCKED_RECORDED = 50  # per capture; a hostile page can make thousands of requests

# Chromium sends localhost and link-local addresses (169.254.0.0/16, fe80::/10) around any
# proxy unless the bypass list subtracts its implicit rules. Passed explicitly, so that it does
# not depend on Playwright's default (PLAYWRIGHT_DISABLE_FORCED_CHROMIUM_PROXIED_LOOPBACK).
PROXY_BYPASS = "<-loopback>"

CHROMIUM_ARGS = (
    "--no-sandbox",  # needed in most containers; see SECURITY.md
    "--disable-dev-shm-usage",
    # WebRTC would send STUN/TURN over UDP straight to any address, around the proxy. Full
    # Chromium reads the first switch, the headless shell the second; both keep it on proxied TCP.
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
    # Chromium never needs to resolve a name: every connection goes to the guard proxy on
    # 127.0.0.1. Anything that tried to connect around it would find no address.
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
)

_EXTRACT_JS = """
() => {
  const abs = (u) => { try { return new URL(u, document.baseURI).href; } catch (e) { return ''; } };
  const meta = {};
  for (const m of document.querySelectorAll('meta')) {
    const key = (m.getAttribute('name') || m.getAttribute('property') || '').toLowerCase();
    const value = m.getAttribute('content');
    if (key && value && !(key in meta)) meta[key] = value;
  }
  const canonicalEl = document.querySelector('link[rel~="canonical"]');
  const body = document.body;
  return {
    text: body ? body.innerText : '',
    title: document.title || '',
    meta: meta,
    canonical: canonicalEl ? abs(canonicalEl.getAttribute('href')) : null,
    json_ld: Array.from(document.querySelectorAll('script[type="application/ld+json"]')).map(s => s.textContent),
    links: Array.from(document.querySelectorAll('a[href]')).map(a => abs(a.getAttribute('href'))).filter(Boolean),
    scripts: Array.from(document.querySelectorAll('script[src]')).map(s => abs(s.getAttribute('src'))),
    dom_nodes: document.getElementsByTagName('*').length,
    images: document.images.length,
    h1: Array.from(document.querySelectorAll('h1')).map(h => h.innerText.trim()).filter(Boolean),
  };
}
"""

_PAGE_SIZE_JS = """
() => {
  const d = document.documentElement, b = document.body;
  return [Math.max(d ? d.scrollWidth : 0, b ? b.scrollWidth : 0),
          Math.max(d ? d.scrollHeight : 0, b ? b.scrollHeight : 0)];
}
"""

# Resolves once the DOM has not mutated for `quiet` ms, or after `limit` ms.
_SETTLE_JS = """
([quiet, limit]) => new Promise((resolve) => {
  let timer = null;
  const done = (reason) => { observer.disconnect(); clearTimeout(timer); clearTimeout(cap); resolve(reason); };
  const arm = () => { clearTimeout(timer); timer = setTimeout(() => done('quiet'), quiet); };
  const observer = new MutationObserver(arm);
  observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  const cap = setTimeout(() => done('limit'), limit);
  arm();
})
"""


class HostThrottle:
    """Keeps a minimum delay between two page loads of the same host.

    Thread safe, so jobs running in different threads share it.
    """

    def __init__(self, delay: float = 1.0):
        self.delay = max(0.0, delay)
        self._next_free: Dict[str, float] = {}
        self._lock = threading.Lock()

    def reserve(self, host: str) -> float:
        """Reserve the next slot for ``host`` and return how long to wait for it."""
        if self.delay <= 0:
            return 0.0
        now = time.monotonic()
        with self._lock:
            slot = max(now, self._next_free.get(host, 0.0))
            self._next_free[host] = slot + self.delay
        return slot - now

    async def wait(self, host: str) -> None:
        wait = self.reserve(host)
        if wait > 0:
            await asyncio.sleep(wait)


@dataclass
class Capture:
    """What one load of a URL produced."""

    requested_url: str
    js_enabled: bool
    final_url: str = ""
    http_status: Optional[int] = None
    content_type: str = ""
    redirects: List[str] = field(default_factory=list)  # URLs that redirected, in order
    load_ms: int = 0
    text: str = ""
    title: str = ""
    meta: Dict[str, str] = field(default_factory=dict)
    canonical: Optional[str] = None
    json_ld: List[str] = field(default_factory=list)
    links: List[str] = field(default_factory=list)
    scripts: List[str] = field(default_factory=list)
    dom_nodes: int = 0
    images: int = 0
    h1: List[str] = field(default_factory=list)
    settled: Optional[str] = None  # "quiet" or "limit" (JavaScript capture only)
    screenshot: Optional[bytes] = None
    blocked_requests: List[str] = field(default_factory=list)  # in the order they were blocked
    blocked_reasons: Dict[str, str] = field(default_factory=dict)  # request -> why it was blocked
    blocked_count: int = 0  # including the ones beyond MAX_BLOCKED_RECORDED

    def record_blocked(self, target: str, reason: str) -> None:
        if target in self.blocked_reasons:
            return
        self.blocked_count += 1
        if len(self.blocked_requests) < MAX_BLOCKED_RECORDED:
            self.blocked_requests.append(target)
            self.blocked_reasons[target] = reason

    def as_comparison_input(self) -> Dict:
        return {
            "text": self.text,
            "title": self.title,
            "meta": self.meta,
            "canonical": self.canonical,
            "json_ld": self.json_ld,
            "links": self.links,
        }


class CaptureError(Exception):
    """The page could not be loaded."""


class Browser:
    """An open Chromium process. Use ``async with Browser(...) as browser``.

    ``policy`` decides which addresses pages may reach (see ``targets.py``);
    the default is the production policy. ``page_slots`` caps the page loads
    running at once across browsers. Every connection the browser opens
    goes through a :class:`GuardProxy` that applies it: one for the whole
    browser, launched with it, and one per capture, so that what a capture's
    page tried to reach is reported with that capture.
    """

    def __init__(self, chromium_path: str = "", host_delay: float = 1.0,
                 throttle: Optional[HostThrottle] = None, policy: Optional[TargetPolicy] = None,
                 page_slots: Optional[PageSlots] = None):
        self.chromium_path = chromium_path
        self.throttle = throttle if throttle is not None else HostThrottle(host_delay)
        self.policy = policy or DEFAULT_POLICY
        self.page_slots = page_slots  # shared by all jobs: caps page loads at the same time
        self._playwright = None
        self._browser = None
        self._proxy: Optional[GuardProxy] = None

    async def __aenter__(self) -> "Browser":
        from playwright.async_api import async_playwright

        # Guards whatever does not belong to a capture's context (Chromium's own requests).
        self._proxy = await GuardProxy(self.policy).start()
        launch_args = {"headless": True, "args": list(CHROMIUM_ARGS),
                       "proxy": {"server": self._proxy.server_url, "bypass": PROXY_BYPASS}}
        if self.chromium_path:
            launch_args["executable_path"] = self.chromium_path
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(**launch_args)
        except Exception:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            if self._browser:
                await self._browser.close()
            if self._playwright:
                await self._playwright.stop()
        finally:
            if self._proxy:
                await self._proxy.close()

    async def capture(self, url: str, js_enabled: bool, timeout: float = 30.0,
                      viewport: str = "desktop", settle_quiet_ms: int = 1000,
                      settle_limit_ms: int = 10000, screenshot: bool = True) -> Capture:
        """Load ``url`` and return a :class:`Capture`; raises :class:`CaptureError` on failure."""
        try:
            target = await self.policy.check_async(url)
        except TargetNotAllowed as exc:
            raise CaptureError(str(exc)) from exc

        width, height = VIEWPORTS.get(viewport, VIEWPORTS["desktop"])
        result = Capture(requested_url=url, js_enabled=js_enabled)
        proxy = await GuardProxy(self.policy).start()
        try:
            context = await self._browser.new_context(
                java_script_enabled=js_enabled,
                user_agent=USER_AGENT,
                viewport={"width": width, "height": height},
                device_scale_factor=1,
                ignore_https_errors=False,
                service_workers="block",
                accept_downloads=False,
                proxy={"server": proxy.server_url, "bypass": PROXY_BYPASS},
            )
            try:
                return await self._load(context, proxy, target, result, js_enabled, timeout,
                                        settle_quiet_ms, settle_limit_ms, screenshot)
            finally:
                await context.close()
        finally:
            # Redirect hops, WebSockets and anything else the route handler does not see.
            for event in proxy.blocked():
                result.record_blocked(event.target, event.reason)
            await proxy.close()

    async def _load(self, context, proxy: GuardProxy, target: CheckedTarget, result: Capture,
                    js_enabled: bool, timeout: float, settle_quiet_ms: int, settle_limit_ms: int,
                    screenshot: bool) -> Capture:
        url = target.url
        context.set_default_timeout(timeout * 1000)

        async def guard(route):
            request_url = route.request.url
            if request_url.startswith(("data:", "blob:", "about:")):
                await route.continue_()
                return
            try:
                await self.policy.check_async(request_url)
            except TargetNotAllowed as exc:
                if exc.kind == "unresolvable":
                    await route.abort("namenotresolved")  # an ordinary dead link, not an attack
                    return
                result.record_blocked(request_url, str(exc))
                await route.abort("blockedbyclient")
                return
            await route.continue_()

        await context.route("**/*", guard)
        page = await context.new_page()
        failed_navigations: List[str] = []

        def on_request_failed(request) -> None:
            try:
                if request.is_navigation_request() and request.frame == page.main_frame:
                    failed_navigations.append(request.url)
            except Exception:
                pass

        page.on("requestfailed", on_request_failed)

        await self.throttle.wait(target.host)
        async with (self.page_slots.hold() if self.page_slots else nullcontext()):
            return await self._read(page, proxy, url, result, failed_navigations, js_enabled, timeout,
                                    settle_quiet_ms, settle_limit_ms, screenshot)

    async def _read(self, page, proxy: GuardProxy, url: str, result: Capture, failed_navigations: List[str],
                    js_enabled: bool, timeout: float, settle_quiet_ms: int, settle_limit_ms: int,
                    screenshot: bool) -> Capture:
        started = time.monotonic()
        try:
            response = await page.goto(url, wait_until="load", timeout=timeout * 1000)
        except Exception as exc:
            raise CaptureError(_explain_failed_navigation(exc, url, failed_navigations, result, proxy,
                                                          timeout)) from exc
        if response is None:
            raise CaptureError("The browser did not receive a response.")
        if response.headers.get(GUARD_HEADER.lower()) == proxy.token:
            raise CaptureError(_explain_guard_answer(response.url, url, proxy))

        result.http_status = response.status
        result.content_type = (response.headers.get("content-type") or "").split(";")[0].strip()
        hop = response.request
        chain: List[str] = []
        while hop.redirected_from is not None:
            hop = hop.redirected_from
            chain.append(hop.url)
        result.redirects = list(reversed(chain))

        if js_enabled:
            try:
                await page.wait_for_load_state("networkidle", timeout=min(timeout, 5) * 1000)
            except Exception:
                pass  # long polling or analytics beacons: fall through to the DOM settle
            try:
                result.settled = await page.evaluate(_SETTLE_JS, [settle_quiet_ms, settle_limit_ms])
            except Exception:
                result.settled = None
        result.load_ms = int((time.monotonic() - started) * 1000)
        result.final_url = page.url

        if "html" not in result.content_type and result.content_type:
            raise CaptureError(f"The URL returned {result.content_type}, not an HTML page.")

        data = await page.evaluate(_EXTRACT_JS)
        result.text = data["text"]
        result.title = data["title"]
        result.meta = data["meta"]
        result.canonical = data["canonical"]
        result.json_ld = data["json_ld"]
        result.links = data["links"]
        result.scripts = data["scripts"]
        result.dom_nodes = data["dom_nodes"]
        result.images = data["images"]
        result.h1 = data["h1"]

        if screenshot:
            try:
                width, height = await page.evaluate(_PAGE_SIZE_JS)
                clip = {"x": 0, "y": 0, "width": max(1, min(width, MAX_SCREENSHOT_WIDTH)),
                        "height": max(1, min(height, MAX_SCREENSHOT_HEIGHT))}
                result.screenshot = await page.screenshot(full_page=True, clip=clip, type="png")
            except Exception:
                result.screenshot = None
        return result


def _blocked_navigation(requested: str, at: str, reason: str) -> str:
    if at == requested:
        return f"Blocked: {reason}"
    return f"The page redirected to {at}, which is blocked: {reason}"


def _explain_failed_navigation(exc: Exception, requested: str, failed_navigations: List[str], result: Capture,
                               proxy: GuardProxy, timeout: float) -> str:
    """Say why a navigation failed, preferring what the route handler or the guard proxy saw."""
    failed = failed_navigations[-1] if failed_navigations else requested
    reason = result.blocked_reasons.get(failed)
    if reason is None:
        event = proxy.problem_for(*host_and_port(failed))
        if event is None:
            return _describe_navigation_error(exc, timeout)
        if event.action == "failed":
            return event.reason
        reason = event.reason
    return _blocked_navigation(requested, failed, reason)


def _explain_guard_answer(response_url: str, requested: str, proxy: GuardProxy) -> str:
    """The page is the guard proxy's own answer (plain http): a refusal or a connection error."""
    event = proxy.problem_for(*host_and_port(response_url))
    if event is None:
        return "The address guard refused the connection."
    if event.action == "failed":
        return event.reason
    return _blocked_navigation(requested, response_url, event.reason)


def _describe_navigation_error(exc: Exception, timeout: float) -> str:
    message = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
    if "Timeout" in message:
        return f"The page did not finish loading within {timeout:g} seconds."
    if "ERR_NAME_NOT_RESOLVED" in message:
        return "The host name could not be resolved."
    if "ERR_CONNECTION_REFUSED" in message:
        return "The connection was refused."
    if "ERR_CERT" in message:
        return "The TLS certificate is not valid."
    if "ERR_UNSAFE_PORT" in message:
        return "The browser refuses to connect to this port."
    if "ERR_ADDRESS_UNREACHABLE" in message or "ERR_CONNECTION_TIMED_OUT" in message:
        return "The host could not be reached."
    if "ERR_TOO_MANY_REDIRECTS" in message:
        return "The page redirects too many times."
    if "ERR_TUNNEL_CONNECTION_FAILED" in message:
        return "The connection could not be opened."
    if "ERR_PROXY_CONNECTION_FAILED" in message:
        return "The browser could not reach its address guard."
    if "ERR_BLOCKED_BY_CLIENT" in message:
        return "The address guard blocked the page."
    if "ERR_EMPTY_RESPONSE" in message:
        return "The server closed the connection without answering."
    return message.replace("Page.goto: ", "").replace("net::", "")
