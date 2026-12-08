"""A small HTTP forward proxy that checks every connection Chromium opens.

Chromium is launched with this proxy, and every capture's browser context gets
its own instance, so the browser never resolves a host name or connects to a
site by itself. For each connection the proxy

1. reads the target: ``CONNECT host:port`` (https, WebSockets) or an absolute
   ``http://`` URL (plain http);
2. runs the address policy with DNS (:meth:`TargetPolicy.check`);
3. connects to one of the addresses that were just checked, without resolving
   the name again.

Step 3 closes the DNS-rebinding gap: there is no second lookup that could
return another address. Plain http requests are sent one per connection
(``Connection: close``), so each one is checked, including every redirect hop.
A ``CONNECT`` tunnel carries one TLS or WebSocket connection to one checked
host and port.

Answers the proxy makes itself (refusals, connection errors) carry the
:data:`GUARD_HEADER` with a random per-instance token, so the capture can tell
them from a real response; a site cannot forge it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
from collections import deque
from dataclasses import dataclass
from typing import Deque, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from .targets import CheckedTarget, TargetNotAllowed, TargetPolicy, normalise_host

log = logging.getLogger("ssr_checker.guard")

GUARD_HEADER = "X-SSR-Checker-Guard"
MAX_HEAD_BYTES = 64 * 1024  # request heads from Chromium
MAX_RESPONSE_HEAD_BYTES = 256 * 1024  # Chromium's own limit for response headers
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")  # an HTTP method or header name
HEAD_TIMEOUT = 30.0
CONNECT_TIMEOUT = 15.0
IDLE_TIMEOUT = 120.0
_STATUS_TEXT = {400: "Bad Request", 403: "Forbidden", 501: "Not Implemented", 502: "Bad Gateway",
                504: "Gateway Timeout"}
# Not forwarded to the site: they describe this hop (RFC 9110, section 7.6.1).
_HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate",
               "te", "trailer", "upgrade", GUARD_HEADER.lower()}


@dataclass(frozen=True)
class ProxyEvent:
    """One connection the proxy allowed, blocked (policy) or could not open (failed)."""

    action: str  # "allowed", "blocked" or "failed"
    target: str  # the URL for plain http, host:port for CONNECT
    host: str
    port: int
    reason: str = ""


class UpstreamError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def host_and_port(url: str) -> Tuple[str, int]:
    """The normalised host and the port of a URL, as the proxy records them."""
    parts = urlsplit(url)
    port = parts.port or {"https": 443, "wss": 443}.get(parts.scheme, 80)
    return _event_host(parts.hostname or ""), port


def _event_host(raw: str) -> str:
    try:
        return normalise_host(raw)[0]
    except TargetNotAllowed:
        return raw.lower()


def _split_authority(authority: str) -> Optional[Tuple[str, int]]:
    """``host:port`` or ``[v6]:port`` from a CONNECT request line."""
    host, sep, port = authority.rpartition(":")
    if not sep or not port.isdigit() or not host:
        return None
    if host.startswith("["):
        if not host.endswith("]"):
            return None
        host = host[1:-1]
    return host, int(port)


class GuardProxy:
    """``async with GuardProxy(policy) as proxy``: listens on 127.0.0.1 at ``proxy.server_url``."""

    def __init__(self, policy: TargetPolicy, *, connect_timeout: float = CONNECT_TIMEOUT,
                 idle_timeout: float = IDLE_TIMEOUT, max_events: int = 500):
        self.policy = policy
        self.connect_timeout = connect_timeout
        self.idle_timeout = idle_timeout
        self.token = secrets.token_hex(16)
        self.events: Deque[ProxyEvent] = deque(maxlen=max_events)
        self.port = 0
        self._server: Optional[asyncio.base_events.Server] = None
        self._tasks: Set[asyncio.Task] = set()

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> "GuardProxy":
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=MAX_HEAD_BYTES)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()
        self._server = None

    async def __aenter__(self) -> "GuardProxy":
        return await self.start()

    async def __aexit__(self, *exc) -> None:
        await self.close()

    def problem_for(self, host: str, port: int) -> Optional[ProxyEvent]:
        """The latest blocked or failed connection to ``host:port``, if any."""
        for event in reversed(self.events):
            if event.host == host and event.port == port and event.action != "allowed":
                return event
        return None

    def blocked(self) -> List[ProxyEvent]:
        return [event for event in self.events if event.action == "blocked"]

    # -- connection handling ---------------------------------------------------------
    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._handle(reader, writer)
        except asyncio.CancelledError:
            pass
        except Exception:  # never let one connection take the proxy down
            log.debug("guard proxy: connection failed", exc_info=True)
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
            return
        lines = head[:-4].decode("latin-1").split("\r\n")
        request_line = lines[0].split(" ")
        if (len(request_line) != 3 or not request_line[2].startswith("HTTP/1.")
                or not _TOKEN.fullmatch(request_line[0])):
            await self._reply(writer, 400, "Bad request.")
            return
        headers: List[Tuple[str, str]] = []
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if not sep or not _TOKEN.fullmatch(name) or "\r" in value or "\n" in value:
                await self._reply(writer, 400, "Bad request header.")
                return
            headers.append((name, value.strip()))
        method, target, _ = request_line
        if method == "CONNECT":
            await self._tunnel(target, reader, writer)
        else:
            await self._forward(method, target, headers, reader, writer)

    async def _check(self, url: str, display: str, host: str, port: int,
                     writer: asyncio.StreamWriter) -> Optional[CheckedTarget]:
        try:
            return await self.policy.check_async(url)
        except TargetNotAllowed as exc:
            if exc.kind == "unresolvable":
                self.events.append(ProxyEvent("failed", display, host, port, str(exc)))
                await self._reply(writer, 502, str(exc))
            else:
                log.warning("blocked a connection to %s: %s", display, exc)
                self.events.append(ProxyEvent("blocked", display, host, port, str(exc)))
                await self._reply(writer, 403, f"Blocked by SSR Checker: {exc}")
            return None

    async def _open(self, target: CheckedTarget) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to one of the checked addresses; never resolves the name again."""
        refused = timed_out = 0
        for address in target.addresses:
            if ipaddress.ip_address(address.split("%", 1)[0]).is_loopback and target.port == self.port:
                continue  # a request to this proxy itself
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, target.port, limit=MAX_RESPONSE_HEAD_BYTES),
                    self.connect_timeout)
            except asyncio.TimeoutError:
                timed_out += 1
            except ConnectionRefusedError:
                refused += 1
            except OSError:
                pass
        if timed_out:
            raise UpstreamError(f"The host did not answer within {self.connect_timeout:g} seconds.", 504)
        if refused:
            raise UpstreamError("The connection was refused.")
        raise UpstreamError("The host could not be reached.")

    async def _tunnel(self, authority: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        split = _split_authority(authority)
        if split is None:
            await self._reply(writer, 400, "CONNECT needs host:port.")
            return
        host, port = _event_host(split[0]), split[1]
        target = await self._check(f"https://{authority}/", authority, host, port, writer)
        if target is None:
            return
        if target.port != port or target.host != host:
            await self._reply(writer, 400, "CONNECT needs host:port.")
            return
        try:
            upstream_reader, upstream_writer = await self._open(target)
        except UpstreamError as exc:
            self.events.append(ProxyEvent("failed", authority, host, port, str(exc)))
            await self._reply(writer, exc.status, str(exc))
            return
        self.events.append(ProxyEvent("allowed", authority, host, port))
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await self._relay(reader, writer, upstream_reader, upstream_writer)
        finally:
            upstream_writer.close()

    async def _forward(self, method: str, url: str, headers: List[Tuple[str, str]],
                       reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        parts = urlsplit(url)
        if parts.scheme.lower() != "http" or not parts.netloc:
            await self._reply(writer, 400, "This proxy only takes absolute http:// URLs and CONNECT.")
            return
        host, port = host_and_port(url)
        target = await self._check(url, url, host, port, writer)
        if target is None:
            return
        lowered = {name.lower(): value for name, value in headers}
        if "transfer-encoding" in lowered:
            await self._reply(writer, 501, "Chunked request bodies are not supported.")
            return
        length = lowered.get("content-length", "0")
        if not length.isdigit():
            await self._reply(writer, 400, "Bad Content-Length.")
            return
        named = {token.strip().lower() for token in lowered.get("connection", "").split(",")}
        forwarded = [(n, v) for n, v in headers if n.lower() not in _HOP_BY_HOP and n.lower() not in named]
        if "host" not in lowered:
            forwarded.insert(0, ("Host", parts.netloc))
        forwarded.append(("Connection", "close"))
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        request = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{n}: {v}\r\n" for n, v in forwarded) + "\r\n"

        try:
            upstream_reader, upstream_writer = await self._open(target)
        except UpstreamError as exc:
            self.events.append(ProxyEvent("failed", url, host, port, str(exc)))
            await self._reply(writer, exc.status, str(exc))
            return
        self.events.append(ProxyEvent("allowed", url, host, port))
        try:
            upstream_writer.write(request.encode("latin-1"))
            if int(length):
                upstream_writer.write(await asyncio.wait_for(reader.readexactly(int(length)), self.idle_timeout))
            await upstream_writer.drain()
            while True:  # forward 1xx interim responses, then the final head with Connection: close
                head = await asyncio.wait_for(upstream_reader.readuntil(b"\r\n\r\n"), self.idle_timeout)
                status = head.split(b" ", 2)[1] if head.count(b" ") >= 1 else b""
                if status.startswith(b"1") and status != b"101" and len(status) == 3:
                    writer.write(head)
                    continue
                break
            writer.write(_close_after(head))
            await writer.drain()
            await self._relay(reader, writer, upstream_reader, upstream_writer, client_to_site=False)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
            return
        finally:
            upstream_writer.close()

    async def _relay(self, client_reader, client_writer, upstream_reader, upstream_writer,
                     client_to_site: bool = True) -> None:
        """Copy bytes both ways until one side closes. For plain http the client's
        side is only read to notice when it goes away (one request per connection)."""

        async def pipe(src: asyncio.StreamReader, dst: Optional[asyncio.StreamWriter]) -> None:
            try:
                while True:
                    data = await asyncio.wait_for(src.read(65536), self.idle_timeout)
                    if not data:
                        return
                    if dst is not None:
                        dst.write(data)
                        await dst.drain()
            except (asyncio.TimeoutError, ConnectionError, OSError):
                return

        tasks = {asyncio.ensure_future(pipe(upstream_reader, client_writer)),
                 asyncio.ensure_future(pipe(client_reader, upstream_writer if client_to_site else None))}
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _reply(self, writer: asyncio.StreamWriter, status: int, message: str) -> None:
        body = (message + "\n").encode("utf-8")
        head = (f"HTTP/1.1 {status} {_STATUS_TEXT.get(status, 'Error')}\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n"
                f"{GUARD_HEADER}: {self.token}\r\n\r\n")
        try:
            writer.write(head.encode("latin-1") + body)
            await writer.drain()
        except (ConnectionError, OSError):
            pass


def _close_after(head: bytes) -> bytes:
    """The site's response head without hop-by-hop connection headers, plus Connection: close."""
    lines = head[:-4].split(b"\r\n")
    kept = [lines[0]] + [line for line in lines[1:]
                         if line.split(b":", 1)[0].strip().lower().decode("latin-1") not in _HOP_BY_HOP]
    return b"\r\n".join(kept + [b"Connection: close"]) + b"\r\n\r\n"
