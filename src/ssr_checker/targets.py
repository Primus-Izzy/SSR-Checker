"""Which URLs and network addresses the checker is willing to load.

The policy is one function, :func:`check_target`. :class:`TargetPolicy` holds
its settings (the local-testing override, extra blocked networks and the
resolver) and calls it. It is applied:

1. when a job is created (:func:`clean_url_list`, without DNS: scheme, host
   syntax, numeric addresses and reserved names);
2. before every top-level navigation (``Browser.capture``), with DNS;
3. in the Playwright route handler, for every request that Playwright shows
   us (it does not show redirect hops or WebSockets);
4. in the guard proxy (``guard_proxy.py``) for every connection the browser
   opens: top-level loads, redirect hops, subresources, WebSockets, workers.
   The proxy resolves the host itself and connects to an address it has just
   checked, so a name cannot pass the check with a public address and then be
   loaded from a private one (DNS rebinding).

A host is refused when it has no address, or when ANY of its A/AAAA records is
loopback, private (RFC 1918, ULA), link-local, carrier-grade NAT, multicast,
reserved, unspecified, documentation, a cloud metadata address, or an
IPv4-mapped/compatible/NAT64 form of one of these. Numeric hosts are parsed the
way browsers parse them (``2130706433``, ``0x7f.1`` and ``0177.0.0.1`` are all
127.0.0.1).

``allow_loopback`` is the local-testing override (``SSR_UNSAFE_ALLOW_LOOPBACK``,
off by default and refused in production). It allows 127.0.0.0/8, ::1 and
``localhost`` and nothing else: private, link-local, metadata and 0.0.0.0 stay
blocked.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

ALLOWED_SCHEMES = ("http", "https")
DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_URL_LENGTH = 2048
RESOLVE_TIMEOUT = 10.0  # seconds; a slower answer counts as "could not be resolved"

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
Resolver = Callable[[str, int], Iterable[str]]


class TargetNotAllowed(ValueError):
    """Raised when a URL must not be loaded.

    ``kind`` says why: ``"invalid"`` (not a usable http or https URL),
    ``"blocked"`` (the address policy refuses it) or ``"unresolvable"`` (the
    host name has no address).
    """

    def __init__(self, message: str, kind: str = "blocked"):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class CheckedTarget:
    """A URL that passed the policy. ``addresses`` are the checked IP addresses
    (empty when the check ran without DNS)."""

    url: str
    scheme: str
    host: str
    port: int
    addresses: Tuple[str, ...] = ()


# -- address rules -----------------------------------------------------------

def _rules(pairs: Sequence[Tuple[str, str]]) -> Tuple[Tuple[IPNetwork, str], ...]:
    return tuple((ipaddress.ip_network(cidr), reason) for cidr, reason in pairs)


# Named first so that the error says what the address is.
METADATA_ADDRESSES: Dict[IPAddress, str] = {
    ipaddress.ip_address("169.254.169.254"): "the cloud metadata service (AWS, Google Cloud, Azure, OpenStack and others)",
    ipaddress.ip_address("169.254.170.2"): "the AWS ECS task metadata service",
    ipaddress.ip_address("169.254.170.23"): "the AWS EKS Pod Identity agent",
    ipaddress.ip_address("100.100.100.200"): "the Alibaba Cloud metadata service",
    ipaddress.ip_address("168.63.129.16"): "the Azure host address (WireServer)",
    ipaddress.ip_address("fd00:ec2::254"): "the AWS metadata service (IPv6)",
    ipaddress.ip_address("fd00:ec2::23"): "the AWS EKS Pod Identity agent (IPv6)",
}

_IPV4_LOOPBACK = ipaddress.ip_network("127.0.0.0/8")
_IPV6_LOOPBACK = ipaddress.ip_address("::1")

_IPV4_BLOCKED = _rules([
    ("0.0.0.0/8", "is a 'this network' address (0.0.0.0/8); 0.0.0.0 reaches the local machine on most systems"),
    ("10.0.0.0/8", "is a private network address (10.0.0.0/8)"),
    ("100.64.0.0/10", "is a carrier-grade NAT address (100.64.0.0/10)"),
    ("127.0.0.0/8", "is a loopback address (127.0.0.0/8)"),
    ("169.254.0.0/16", "is a link-local address (169.254.0.0/16), the range of cloud metadata services"),
    ("172.16.0.0/12", "is a private network address (172.16.0.0/12)"),
    ("192.0.0.0/24", "is reserved for IETF protocol assignments (192.0.0.0/24)"),
    ("192.0.2.0/24", "is a documentation address (192.0.2.0/24)"),
    ("192.88.99.0/24", "is a deprecated 6to4 relay address (192.88.99.0/24)"),
    ("192.168.0.0/16", "is a private network address (192.168.0.0/16)"),
    ("198.18.0.0/15", "is reserved for benchmarking (198.18.0.0/15)"),
    ("198.51.100.0/24", "is a documentation address (198.51.100.0/24)"),
    ("203.0.113.0/24", "is a documentation address (203.0.113.0/24)"),
    ("224.0.0.0/4", "is a multicast address (224.0.0.0/4)"),
    ("240.0.0.0/4", "is a reserved address (240.0.0.0/4, includes the broadcast address)"),
])

_IPV4_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV6_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")

_IPV6_BLOCKED = _rules([
    ("::/128", "is the unspecified address (::)"),
    ("::1/128", "is the loopback address (::1)"),
    ("64:ff9b:1::/48", "is a local-use NAT64 address (64:ff9b:1::/48)"),
    ("100::/64", "is a discard-only address (100::/64)"),
    ("2001::/23", "is reserved for IETF protocol assignments (2001::/23, includes Teredo)"),
    ("2001:db8::/32", "is a documentation address (2001:db8::/32)"),
    ("2002::/16", "is a deprecated 6to4 address (2002::/16) that embeds an IPv4 address"),
    ("3fff::/20", "is a documentation address (3fff::/20)"),
    ("5f00::/16", "is a segment-routing address (5f00::/16)"),
    ("fc00::/7", "is a unique local (private) address (fc00::/7)"),
    ("fe80::/10", "is a link-local address (fe80::/10)"),
    ("fec0::/10", "is a deprecated site-local address (fec0::/10)"),
    ("ff00::/8", "is a multicast address (ff00::/8)"),
])


def _extra_problem(address: IPAddress, extra: Sequence[IPNetwork]) -> Optional[str]:
    for network in extra:
        if network.version == address.version and address in network:
            return f"is in a network the operator blocked ({network})"
    return None


def _ipv4_problem(address: ipaddress.IPv4Address, allow_loopback: bool,
                  extra: Sequence[IPNetwork]) -> Optional[str]:
    if address in METADATA_ADDRESSES:
        return f"is {METADATA_ADDRESSES[address]}"
    problem = _extra_problem(address, extra)
    if problem:
        return problem
    if allow_loopback and address in _IPV4_LOOPBACK:
        return None
    for network, reason in _IPV4_BLOCKED:
        if address in network:
            return reason
    return None


def _ipv6_problem(address: ipaddress.IPv6Address, allow_loopback: bool,
                  extra: Sequence[IPNetwork]) -> Optional[str]:
    if address.scope_id:
        return "carries a zone index, which only link-local addresses use"
    if address in METADATA_ADDRESSES:
        return f"is {METADATA_ADDRESSES[address]}"
    problem = _extra_problem(address, extra)
    if problem:
        return problem
    if address in _IPV4_MAPPED:
        inner = address.ipv4_mapped
        problem = _ipv4_problem(inner, allow_loopback, extra)
        return f"is the IPv4-mapped form of {inner}, which {problem}" if problem else None
    if address in _NAT64:
        inner = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        problem = _ipv4_problem(inner, allow_loopback, extra)
        return f"is the NAT64 form of {inner}, which {problem}" if problem else None
    if allow_loopback and address == _IPV6_LOOPBACK:
        return None
    for network, reason in _IPV6_BLOCKED:
        if address in network:
            return reason
    if address in _IPV4_COMPATIBLE:
        inner = ipaddress.IPv4Address(int(address))
        return f"is a deprecated IPv4-compatible form of {inner} (::/96)"
    if address not in _IPV6_GLOBAL_UNICAST:
        return "is outside the global unicast range (2000::/3), so it is reserved or unassigned"
    return None


def address_problem(address: IPAddress, allow_loopback: bool = False,
                    extra: Sequence[IPNetwork] = ()) -> Optional[str]:
    """Why ``address`` must not be contacted, as a phrase ("is a loopback address ..."),
    or ``None`` when it is a public address."""
    if isinstance(address, ipaddress.IPv4Address):
        return _ipv4_problem(address, allow_loopback, extra)
    return _ipv6_problem(address, allow_loopback, extra)


# -- host names --------------------------------------------------------------

# Names that never belong to a public web site.
_RESERVED_SUFFIXES = (
    ("localhost", "always means the local machine (RFC 6761)"),
    ("local", "is resolved by multicast DNS on the local network (RFC 6762)"),
    ("internal", "is reserved for private networks; cloud metadata services use it (metadata.google.internal)"),
    ("home.arpa", "is reserved for home networks (RFC 8375)"),
)

_LABEL = re.compile(r"[a-z0-9_-]{1,63}")
_DECIMAL = re.compile(r"[0-9]+")
_OCTAL = re.compile(r"[0-7]+")
_HEX = re.compile(r"[0-9a-f]*")


def _invalid(message: str) -> TargetNotAllowed:
    return TargetNotAllowed(message, kind="invalid")


def _ipv4_number(part: str) -> Optional[int]:
    """Parse one part of a numeric host like a browser does (WHATWG URL standard):
    ``0x`` means hex, a leading ``0`` means octal. ``None`` if it is not a number."""
    if not part:
        return None
    if part.startswith("0x"):
        digits = part[2:]
        if not _HEX.fullmatch(digits):
            return None
        return int(digits, 16) if digits else 0
    if len(part) > 1 and part.startswith("0"):
        digits = part[1:]
        return int(digits, 8) if _OCTAL.fullmatch(digits) else None
    return int(part) if _DECIMAL.fullmatch(part) else None


def _ends_in_a_number(host: str) -> bool:
    """WHATWG "ends in a number": such a host is an IPv4 address or an invalid URL."""
    parts = host.split(".")
    if parts[-1] == "":
        if len(parts) == 1:
            return False
        parts.pop()
    last = parts[-1]
    if last and _DECIMAL.fullmatch(last):
        return True
    return _ipv4_number(last) is not None


def _parse_numeric_ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    """WHATWG IPv4 parser: 1 to 4 parts, the last one fills the remaining bytes."""
    parts = host.split(".")
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    if len(parts) > 4:
        return None
    numbers = [_ipv4_number(part) for part in parts]
    if any(number is None for number in numbers):
        return None
    if any(number > 255 for number in numbers[:-1]):
        return None
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    value = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        value += number * 256 ** (3 - index)
    return ipaddress.IPv4Address(value)


def normalise_host(raw_host: str) -> Tuple[str, Optional[IPAddress]]:
    """Return ``(host, address)`` the way a browser would read the host of a URL.

    ``address`` is set for IP literals and numeric hosts (``host`` is then the
    canonical address); for names ``host`` is the lower-case ASCII (IDNA) name
    without a trailing dot. Raises :class:`TargetNotAllowed` for invalid hosts.
    """
    host = raw_host.strip()
    if not host:
        raise _invalid("The URL has no host name.")
    if ":" in host:  # an IPv6 literal; urlsplit has removed the brackets
        if "%" in host:
            raise _invalid("IPv6 addresses with a zone index cannot be analysed.")
        try:
            address = ipaddress.IPv6Address(host)
        except ValueError:
            raise _invalid("The host is not a valid IPv6 address.")
        return str(address), address
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise _invalid("The host name is not a valid international domain name.")
    host = host.lower()
    if host.endswith("."):
        host = host[:-1]
    if _ends_in_a_number(host):
        address = _parse_numeric_ipv4(host)
        if address is None:
            raise _invalid("The host looks like a numeric address but is not a valid one.")
        return str(address), address
    if len(host) > 253 or not all(_LABEL.fullmatch(label) for label in host.split(".")):
        raise _invalid("The host name is not valid.")
    return host, None


def _name_problem(host: str, allow_loopback: bool) -> Optional[str]:
    if host == "localhost" or host.endswith(".localhost"):
        if allow_loopback:
            return None
        return f"{host} always means the local machine (RFC 6761)."
    if "." not in host:
        return (f"'{host}' has no domain. Names without a dot are looked up in the local network, "
                "so only public domain names can be analysed.")
    for suffix, why in _RESERVED_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return f"{host} is a .{suffix} name, which {why}."
    return None


# -- resolving ---------------------------------------------------------------

class SystemResolver:
    """``getaddrinfo`` with a short cache, so that the route handler and the
    guard proxy see the same answer for a host during one page load."""

    def __init__(self, ttl: float = 30.0, max_entries: int = 4096):
        self.ttl = ttl
        self.max_entries = max_entries
        self._cache: Dict[str, Tuple[float, Tuple[str, ...]]] = {}
        self._lock = threading.Lock()

    def __call__(self, host: str, port: int) -> Tuple[str, ...]:
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(host)
            if cached and cached[0] > now:
                return cached[1]
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = tuple(dict.fromkeys(str(info[4][0]) for info in infos))
        if addresses:
            with self._lock:
                if len(self._cache) >= self.max_entries:
                    self._cache.clear()
                self._cache[host] = (now + self.ttl, addresses)
        return addresses


SYSTEM_RESOLVER = SystemResolver()


def _resolve(resolver: Resolver, host: str, port: int) -> List[str]:
    try:
        return [str(a) for a in resolver(host, port)]
    except (OSError, UnicodeError):
        return []


# -- the policy ----------------------------------------------------------------

def check_target(url: str, *, allow_loopback: bool = False, blocked_networks: Sequence[IPNetwork] = (),
                 resolver: Optional[Resolver] = None, resolve: bool = True) -> CheckedTarget:
    """Return the checked target if ``url`` may be loaded, otherwise raise :class:`TargetNotAllowed`.

    With ``resolve=False`` the host name is not looked up: only the scheme, the
    syntax, IP literals, numeric hosts and reserved names are checked.
    """
    if not url or len(url) > MAX_URL_LENGTH:
        raise _invalid("The URL is empty or too long.")
    if any(ch.isspace() for ch in url):
        raise _invalid("The URL contains spaces.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise _invalid("The URL contains control characters.")
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError for a malformed port
    except ValueError:
        raise _invalid("The URL is not valid.")
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise _invalid(f"Only http and https URLs can be analysed, not '{parts.scheme or 'none'}'.")
    # Browsers read "\" as "/" in http(s) URLs, Python does not: refuse rather than guess.
    if "\\" in url.split("#", 1)[0].split("?", 1)[0]:
        raise _invalid("The URL contains a backslash before the query string.")
    if "@" in parts.netloc:
        raise _invalid("The URL contains a user name or password; the checker only loads pages anonymously.")
    if not parts.hostname:
        raise _invalid("The URL has no host name.")
    host, literal = normalise_host(parts.hostname)
    port = DEFAULT_PORTS[scheme] if port is None else port
    if port == 0:
        raise _invalid("Port 0 cannot be used.")

    if literal is not None:
        problem = address_problem(literal, allow_loopback, blocked_networks)
        if problem:
            raise TargetNotAllowed(f"{host} {problem}.")
        return CheckedTarget(url, scheme, host, port, (str(literal),))

    problem = _name_problem(host, allow_loopback)
    if problem:
        raise TargetNotAllowed(problem)
    if not resolve:
        return CheckedTarget(url, scheme, host, port)

    addresses = _resolve(resolver or SYSTEM_RESOLVER, host, port)
    if not addresses:
        raise TargetNotAllowed(f"The host name {host} could not be resolved.", kind="unresolvable")
    for text in addresses:
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            raise TargetNotAllowed(f"{host} resolves to {text}, which is not an IP address.")
        problem = address_problem(address, allow_loopback, blocked_networks)
        if problem:
            shown = text.split("%", 1)[0]
            raise TargetNotAllowed(f"{host} resolves to {shown}, which {problem}.")
    return CheckedTarget(url, scheme, host, port, tuple(addresses))


@dataclass(frozen=True)
class TargetPolicy:
    """The settings of :func:`check_target`. The default instance is the production policy.

    ``resolver`` is a seam for tests (``(host, port) -> addresses``); the
    application always uses the system resolver.
    """

    allow_loopback: bool = False
    blocked_networks: Tuple[IPNetwork, ...] = ()
    resolver: Optional[Resolver] = None

    def check(self, url: str, *, resolve: bool = True) -> CheckedTarget:
        return check_target(url, allow_loopback=self.allow_loopback, blocked_networks=self.blocked_networks,
                            resolver=self.resolver, resolve=resolve)

    async def check_async(self, url: str, timeout: float = RESOLVE_TIMEOUT) -> CheckedTarget:
        """:meth:`check` in a worker thread (DNS blocks), with a time limit."""
        try:
            return await asyncio.wait_for(asyncio.to_thread(self.check, url), timeout)
        except asyncio.TimeoutError:
            host = urlsplit(url).hostname or url
            raise TargetNotAllowed(f"The host name {host} could not be resolved in time.", kind="unresolvable")


DEFAULT_POLICY = TargetPolicy()


def normalize_url(raw: str) -> str:
    """Trim a user-supplied URL and add ``https://`` when no scheme was given."""
    url = (raw or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    return url


def validate_target_url(url: str, policy: Optional[TargetPolicy] = None, *, resolve: bool = True) -> str:
    """Return ``url`` if it may be loaded, otherwise raise :class:`TargetNotAllowed`."""
    (policy or DEFAULT_POLICY).check(url, resolve=resolve)
    return url


def clean_url_list(raw_urls: Iterable[str], policy: Optional[TargetPolicy] = None,
                   limit: Optional[int] = None) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Normalise a list of URLs, drop duplicates and report the ones that are not usable.

    Runs the policy without DNS (the full check runs before each page load).
    Returns ``(urls, rejected)`` where ``rejected`` holds ``(input, reason)``.
    With ``limit``, stops reading once more than ``limit`` URLs were accepted.
    """
    policy = policy or DEFAULT_POLICY
    urls: List[str] = []
    rejected: List[Tuple[str, str]] = []
    seen = set()
    for raw in raw_urls:
        text = (raw or "").strip()
        if not text or text.startswith("#"):
            continue
        url = normalize_url(text)
        try:
            policy.check(url, resolve=False)
        except TargetNotAllowed as exc:
            rejected.append((text, str(exc)))
            continue
        if url not in seen:
            seen.add(url)
            urls.append(url)
            if limit is not None and len(urls) > limit:
                break
    return urls, rejected
