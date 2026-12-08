"""Abuse limits shared by the web app and the job runner."""

from __future__ import annotations

import asyncio
import ipaddress
import threading
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from typing import Callable, Deque, Optional


def client_key(remote_addr: Optional[str]) -> str:
    """The rate-limit key of a client: its IPv4 address, or the /64 of an IPv6 address
    (one host usually controls a whole /64)."""
    text = (remote_addr or "").strip()
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return text or "unknown"
    if address.version == 6:
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


class RateLimiter:
    """At most ``limit`` hits per ``window`` seconds per key (sliding window). Thread safe.

    Remembers at most ``max_keys`` clients; the least recently seen are forgotten first.
    """

    def __init__(self, limit: int, window: float, max_keys: int = 10_000,
                 clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._clock = clock
        self._hits: "OrderedDict[str, Deque[float]]" = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, key: str) -> Optional[float]:
        """Count one hit. Returns ``None`` if it is allowed, else the seconds until the next one is."""
        if self.limit <= 0:
            return None
        now = self._clock()
        with self._lock:
            hits = self._hits.pop(key, None) or deque()
            self._hits[key] = hits  # most recently seen last
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(0.0, hits[0] + self.window - now)
            hits.append(now)
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
            return None


class PageSlots:
    """A cap on page loads running at the same time, across all jobs.

    Jobs run in their own threads and event loops, so this uses a thread
    semaphore and polls instead of blocking an event loop.
    """

    def __init__(self, limit: int, poll: float = 0.05):
        self.limit = max(1, limit)
        self.poll = poll
        self._semaphore = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self.running = 0
        self.peak = 0  # the highest number of loads seen at once (for tests and logs)

    @asynccontextmanager
    async def hold(self):
        while not self._semaphore.acquire(blocking=False):
            await asyncio.sleep(self.poll)
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            yield
        finally:
            with self._lock:
                self.running -= 1
            self._semaphore.release()
