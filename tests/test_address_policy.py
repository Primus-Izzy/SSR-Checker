"""The address policy in targets.py: every blocked range, numeric hosts, names, DNS answers.

DNS answers come from a resolver seam (TargetPolicy(resolver=...)); nothing here
needs the network, and nothing changes the production policy TargetPolicy().
"""

import asyncio
import ipaddress
import time

import pytest

from ssr_checker.config import ConfigError, Settings, load_settings
from ssr_checker.targets import (DEFAULT_POLICY, TargetNotAllowed, TargetPolicy, address_problem, check_target,
                                 clean_url_list, normalise_host)

PUBLIC_V4 = "93.184.215.14"
PUBLIC_V6 = "2606:2800:21f:cb07:6820:80da:af6b:8b2c"


def fixed(*answers):
    """A resolver seam that answers every name with ``answers`` and records the lookups."""
    calls = []

    def resolver(host, port):
        calls.append((host, port))
        return list(answers)

    resolver.calls = calls
    return resolver


def refused(url, policy=DEFAULT_POLICY):
    with pytest.raises(TargetNotAllowed) as excinfo:
        policy.check(url)
    return excinfo.value


# -- every blocked range, as an IP literal --------------------------------------------------------

BLOCKED_V4 = [
    ("0.0.0.0", "this network"), ("0.1.2.3", "this network"),
    ("10.0.0.1", "private"), ("10.255.255.255", "private"),
    ("100.64.0.1", "carrier-grade NAT"), ("100.127.255.254", "carrier-grade NAT"),
    ("127.0.0.1", "loopback"), ("127.255.255.254", "loopback"),
    ("169.254.0.1", "link-local"), ("169.254.169.254", "cloud metadata"),
    ("169.254.170.2", "ECS task metadata"), ("169.254.170.23", "Pod Identity"),
    ("172.16.0.1", "private"), ("172.31.255.255", "private"),
    ("192.0.0.1", "IETF protocol"), ("192.0.0.192", "IETF protocol"),
    ("192.0.2.1", "documentation"), ("192.88.99.1", "6to4"),
    ("192.168.1.1", "private"), ("198.18.0.1", "benchmarking"), ("198.19.255.255", "benchmarking"),
    ("198.51.100.1", "documentation"), ("203.0.113.1", "documentation"),
    ("224.0.0.1", "multicast"), ("239.255.255.250", "multicast"),
    ("240.0.0.1", "reserved"), ("255.255.255.255", "reserved"),
    ("100.100.100.200", "Alibaba Cloud"), ("168.63.129.16", "Azure"),
]

BLOCKED_V6 = [
    ("::", "unspecified"), ("::1", "loopback"),
    ("fc00::1", "unique local"), ("fd12:3456::1", "unique local"),
    ("fd00:ec2::254", "AWS metadata"), ("fd00:ec2::23", "Pod Identity"),
    ("fe80::1", "link-local"), ("febf::1", "link-local"), ("fec0::1", "site-local"),
    ("ff02::1", "multicast"), ("ff0e::1", "multicast"),
    ("2001:db8::1", "documentation"), ("3fff::1", "documentation"),
    ("2001::1", "IETF protocol"), ("2001:0:4136:e378:8000:63bf:3fff:fdd2", "Teredo"),
    ("2002:7f00:1::1", "6to4"), ("2002:a9fe:a9fe::1", "6to4"),
    ("100::1", "discard-only"), ("64:ff9b:1::1", "local-use NAT64"), ("5f00::1", "segment-routing"),
    ("4000::1", "global unicast"), ("e000::1", "global unicast"), ("::ff:1", "IPv4-compatible"),
]

# IPv4-mapped, IPv4-compatible and NAT64 forms of blocked IPv4 addresses.
EMBEDDED_V4 = [
    ("::ffff:127.0.0.1", "IPv4-mapped form of 127.0.0.1"),
    ("::ffff:7f00:1", "IPv4-mapped form of 127.0.0.1"),
    ("::ffff:169.254.169.254", "IPv4-mapped form of 169.254.169.254, which is the cloud metadata"),
    ("::ffff:10.0.0.1", "IPv4-mapped form of 10.0.0.1"),
    ("::ffff:0.0.0.0", "IPv4-mapped form of 0.0.0.0"),
    ("::127.0.0.1", "IPv4-compatible form of 127.0.0.1"),
    ("::169.254.169.254", "IPv4-compatible form of 169.254.169.254"),
    ("::10.0.0.1", "IPv4-compatible form of 10.0.0.1"),
    ("64:ff9b::127.0.0.1", "NAT64 form of 127.0.0.1"),
    ("64:ff9b::a9fe:a9fe", "NAT64 form of 169.254.169.254"),
    ("64:ff9b::192.168.0.1", "NAT64 form of 192.168.0.1"),
]


@pytest.mark.parametrize("address, reason", BLOCKED_V4)
def test_every_blocked_ipv4_range(address, reason):
    error = refused(f"http://{address}/")
    assert error.kind == "blocked" and reason in str(error)
    assert reason in address_problem(ipaddress.ip_address(address))


@pytest.mark.parametrize("address, reason", BLOCKED_V6)
def test_every_blocked_ipv6_range(address, reason):
    error = refused(f"http://[{address}]/")
    assert error.kind == "blocked" and reason in str(error)


@pytest.mark.parametrize("address, reason", EMBEDDED_V4)
def test_ipv6_forms_of_blocked_ipv4_addresses(address, reason):
    assert reason in str(refused(f"http://[{address}]/"))


@pytest.mark.parametrize("address", [PUBLIC_V4, "8.8.8.8", "1.1.1.1", "100.63.255.255", "100.128.0.0",
                                     "172.15.255.255", "172.32.0.0", "192.169.0.0", "223.255.255.255",
                                     "169.253.255.255", "168.63.129.17"])
def test_public_ipv4_addresses_are_allowed(address):
    assert DEFAULT_POLICY.check(f"http://{address}/").addresses == (address,)


@pytest.mark.parametrize("address", [PUBLIC_V6, "2a00:1450:4001:82a::200e", "::ffff:93.184.215.14",
                                     "64:ff9b::93.184.215.14", "2001:200::1"])
def test_public_ipv6_addresses_are_allowed(address):
    DEFAULT_POLICY.check(f"http://[{address}]:8080/")


# -- numeric host forms ------------------------------------------------------------------------

@pytest.mark.parametrize("host, canonical", [
    ("2130706433", "127.0.0.1"), ("0x7f000001", "127.0.0.1"), ("0X7F000001", "127.0.0.1"),
    ("017700000001", "127.0.0.1"), ("0177.0.0.1", "127.0.0.1"), ("0x7f.0.0.1", "127.0.0.1"),
    ("0x7f.1", "127.0.0.1"), ("127.1", "127.0.0.1"), ("127.0.1", "127.0.0.1"), ("127.000.000.001", "127.0.0.1"),
    ("0", "0.0.0.0"), ("0x", "0.0.0.0"), ("0.0", "0.0.0.0"),
    ("2852039166", "169.254.169.254"), ("0xa9fea9fe", "169.254.169.254"), ("0251.0376.0251.0376", "169.254.169.254"),
    ("0xa9.0xfe.0xa9.0xfe", "169.254.169.254"), ("169.254.43518", "169.254.169.254"), ("169.16689662", "169.254.169.254"),
    ("012.0.0.1", "10.0.0.1"), ("167772161", "10.0.0.1"), ("3232235777", "192.168.1.1"),
    ("127.0.0.1.", "127.0.0.1"),  # trailing dot
    ("１２７.０.０.１", "127.0.0.1"),  # full-width digits
    ("127。0。0。1", "127.0.0.1"),  # ideographic full stops
])
def test_numeric_host_forms_are_read_like_a_browser(host, canonical):
    assert normalise_host(host) == (canonical, ipaddress.ip_address(canonical))
    error = refused(f"http://{host}/")
    assert error.kind == "blocked" and str(error).startswith(canonical)


@pytest.mark.parametrize("host", ["1.2.3.4.5", "256.0.0.1", "1.2.3.256", "1.16777216", "4294967296",
                                  "0x100000000", "08.0.0.1", "0x7g.0.0.1", "example.123", "cafe.0xbeef", "1..1"])
def test_invalid_numeric_hosts_are_refused(host):
    assert refused(f"http://{host}/").kind == "invalid"


def test_numeric_public_address_is_allowed():
    assert DEFAULT_POLICY.check("http://1572394766/").addresses == (PUBLIC_V4,)  # 93.184.215.14


# -- names -----------------------------------------------------------------------------------

@pytest.mark.parametrize("url, reason", [
    ("http://localhost/", "local machine"), ("http://LOCALHOST:8080/", "local machine"),
    ("http://localhost./", "local machine"), ("http://app.localhost/", "local machine"),
    ("http://ｌｏｃａｌｈｏｓｔ/", "local machine"),
    ("http://printer.local/", "multicast DNS"), ("http://metadata.google.internal/", "metadata.google.internal"),
    ("http://db.internal/", ".internal"), ("http://router.home.arpa/", "home networks"),
    ("http://intranet/", "no domain"), ("http://metadata/", "no domain"), ("http://instance-data/", "no domain"),
])
def test_reserved_and_single_label_names_are_refused_without_dns(url, reason):
    resolver = fixed(PUBLIC_V4)
    error = refused(url, TargetPolicy(resolver=resolver))
    assert reason in str(error) and resolver.calls == []


def test_every_dns_answer_is_checked():
    ok = TargetPolicy(resolver=fixed(PUBLIC_V4, PUBLIC_V6)).check("https://example.com/a")
    assert ok.host == "example.com" and ok.port == 443 and ok.addresses == (PUBLIC_V4, PUBLIC_V6)
    # One private record among public ones refuses the host: the browser could pick it.
    for answers, shown in [((PUBLIC_V4, "10.0.0.7"), "10.0.0.7"), ((PUBLIC_V4, "fd00:ec2::254"), "fd00:ec2::254"),
                           (("127.0.0.1",), "127.0.0.1"), ((PUBLIC_V6, "::ffff:169.254.169.254"), "::ffff:169.254.169.254"),
                           (("fe80::1%eth0",), "fe80::1")]:
        error = refused("https://rebind.example/", TargetPolicy(resolver=fixed(*answers)))
        assert error.kind == "blocked" and f"rebind.example resolves to {shown}, which" in str(error)


def test_hosts_that_do_not_resolve_are_refused():
    error = refused("https://nothing-here.example/", TargetPolicy(resolver=fixed()))
    assert error.kind == "unresolvable" and "could not be resolved" in str(error)

    def broken(host, port):
        raise OSError("SERVFAIL")

    assert refused("https://x.example/", TargetPolicy(resolver=broken)).kind == "unresolvable"
    assert refused("https://x.example/", TargetPolicy(resolver=fixed("not-an-ip"))).kind == "blocked"


def test_names_are_normalised_before_the_lookup():
    resolver = fixed(PUBLIC_V4)
    policy = TargetPolicy(resolver=resolver)
    assert policy.check("http://WWW.Example.COM./").host == "www.example.com"
    assert policy.check("http://bücher.example/").host == "xn--bcher-kva.example"
    assert [host for host, _ in resolver.calls] == ["www.example.com", "xn--bcher-kva.example"]


def test_check_without_dns_does_not_resolve():
    resolver = fixed("10.0.0.1")
    target = TargetPolicy(resolver=resolver).check("https://example.com/", resolve=False)
    assert target.addresses == () and resolver.calls == []


def test_slow_dns_counts_as_unresolvable():
    def slow(host, port):
        time.sleep(1)
        return [PUBLIC_V4]

    with pytest.raises(TargetNotAllowed) as excinfo:
        asyncio.run(TargetPolicy(resolver=slow).check_async("https://slow.example/", timeout=0.2))
    assert excinfo.value.kind == "unresolvable"


# -- the local-testing override ------------------------------------------------------------

def test_override_allows_loopback_only():
    policy = TargetPolicy(allow_loopback=True, resolver=fixed("127.0.0.1"))
    for url in ("http://127.0.0.1:8765/", "http://127.9.9.9/", "http://[::1]/", "http://localhost:5000/",
                "http://[::ffff:127.0.0.1]/", "http://2130706433/"):
        policy.check(url)
    for url, reason in [("http://0.0.0.0:8765/", "this network"), ("http://[::]/", "unspecified"),
                        ("http://10.0.0.1/", "private"), ("http://169.254.169.254/", "metadata"),
                        ("http://[::ffff:169.254.169.254]/", "metadata"), ("http://[fe80::1]/", "link-local"),
                        ("http://printer.local/", "multicast DNS"), ("http://intranet/", "no domain")]:
        assert reason in str(refused(url, policy))
    assert "private" in str(refused("http://lan.example/", TargetPolicy(allow_loopback=True, resolver=fixed("192.168.1.2"))))


def test_operator_blocked_networks():
    extra = (ipaddress.ip_network("93.184.0.0/16"), ipaddress.ip_network("2606:2800::/32"))
    policy = TargetPolicy(blocked_networks=extra, resolver=fixed(PUBLIC_V4))
    assert "network the operator blocked (93.184.0.0/16)" in str(refused("http://example.com/", policy))
    assert "operator blocked" in str(refused(f"http://[{PUBLIC_V6}]/", policy))
    assert "operator blocked" in str(refused(f"http://[::ffff:{PUBLIC_V4}]/", policy))
    TargetPolicy(blocked_networks=extra).check("http://8.8.8.8/")


# -- URL syntax that browsers and Python read differently --------------------------------------

@pytest.mark.parametrize("url, reason", [
    ("http://169.254.169.254\\@example.com/", "backslash"),
    ("http://example.com\\..\\x", "backslash"),
    ("http://user:pass@example.com/", "user name or password"),
    ("http://169.254.169.254@example.com/", "user name or password"),
    ("http://example.com/\x00", "control characters"),
    ("http://[fe80::1%25eth0]/", "zone index"),
    ("http://%31%32%37.0.0.1/", "numeric address"),
    ("http://exa_mple..com/", "not valid"),
    ("http://example.com:0/", "Port 0"),
    ("ws://example.com/", "Only http and https"),
    ("http://[::1/", "not valid"),
])
def test_ambiguous_urls_are_refused(url, reason):
    error = refused(url, TargetPolicy(resolver=fixed(PUBLIC_V4)))
    assert error.kind == "invalid" and reason in str(error)


def test_backslash_after_the_query_is_allowed():
    TargetPolicy(resolver=fixed(PUBLIC_V4)).check("https://example.com/search?q=a\\b")


def test_clean_url_list_refuses_private_literals_without_dns():
    urls, rejected = clean_url_list(["example.com", "http://10.1.2.3/", "http://[::1]/", "0x7f.1",
                                     "http://metadata.google.internal/latest"])
    assert urls == ["https://example.com"]
    assert [r[0] for r in rejected] == ["http://10.1.2.3/", "http://[::1]/", "0x7f.1",
                                       "http://metadata.google.internal/latest"]
    assert "private" in rejected[0][1] and "loopback" in rejected[2][1]


def test_clean_url_list_stops_after_the_limit():
    urls, _ = clean_url_list((f"https://h{i}.example/" for i in range(10_000)), limit=3)
    assert len(urls) == 4  # one over the limit tells the caller there were too many


def test_check_target_is_the_one_policy_function():
    # TargetPolicy only carries settings into check_target.
    resolver = fixed("10.0.0.1")
    with pytest.raises(TargetNotAllowed):
        check_target("https://example.com/", resolver=resolver)
    assert check_target("http://127.0.0.1/", allow_loopback=True).addresses == ("127.0.0.1",)


# -- settings ---------------------------------------------------------------------------------

def test_override_is_off_by_default_and_refused_in_production(monkeypatch, tmp_path):
    monkeypatch.setenv("SSR_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SSR_UNSAFE_ALLOW_LOOPBACK", raising=False)
    monkeypatch.setenv("SSR_ENV", "development")
    settings = load_settings()
    assert settings.unsafe_allow_loopback is False and settings.target_policy() == TargetPolicy()
    monkeypatch.setenv("SSR_UNSAFE_ALLOW_LOOPBACK", "1")
    assert load_settings().target_policy().allow_loopback is True
    monkeypatch.setenv("SSR_UNSAFE_ALLOW_LOOPBACK", "maybe")
    with pytest.raises(ConfigError, match="SSR_UNSAFE_ALLOW_LOOPBACK"):
        load_settings()
    monkeypatch.setenv("SSR_UNSAFE_ALLOW_LOOPBACK", "1")
    monkeypatch.setenv("SSR_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    with pytest.raises(ConfigError, match="cannot be used with SSR_ENV=production"):
        load_settings()


def test_blocked_networks_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("SSR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SSR_BLOCKED_NETWORKS", "203.0.113.0/24, 2001:db8::/32;198.51.100.7")
    assert [str(n) for n in load_settings().blocked_networks] == ["203.0.113.0/24", "2001:db8::/32", "198.51.100.7/32"]
    monkeypatch.setenv("SSR_BLOCKED_NETWORKS", "office")
    with pytest.raises(ConfigError, match="SSR_BLOCKED_NETWORKS"):
        load_settings()


def test_secret_key_is_not_in_the_settings_repr(settings):
    assert isinstance(settings, Settings) and "test-secret" not in repr(settings)
