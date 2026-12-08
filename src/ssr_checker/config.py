"""Settings read from environment variables (all optional).

SSR_ENV                   development (default) or production
SECRET_KEY                signs Flask sessions; required and must not be a placeholder in production
SSR_DATA_DIR              where jobs, results and screenshots are kept (default ./data)
SSR_MAX_URLS_PER_JOB      upper limit of URLs in one job (default 500)
SSR_MAX_CONCURRENCY       upper limit for pages analysed in parallel in one job (default 5)
SSR_MAX_RUNNING_JOBS      jobs running at the same time (default 1)
SSR_MAX_QUEUED_JOBS       jobs waiting to start; more are refused with 503 (default 10)
SSR_MAX_PAGE_LOADS        page loads at the same time across all jobs (default 5)
SSR_HOST_DELAY            minimum seconds between two page loads of the same host (default 1.0, at least 0.5)
SSR_MAX_UPLOAD_MB         upload size limit (default 5)
SSR_RATE_LIMIT            job creation requests per client, such as 30/hour; 0 turns it off (default 30/hour)
SSR_TRUSTED_PROXY_HOPS    reverse proxies in front of the app whose X-Forwarded-For is trusted (default 0:
                          the client is the socket address)
SSR_JOB_RETENTION_HOURS   finished jobs are deleted after this many hours; 0 keeps them (default 168)
SSR_MAX_STORED_JOBS       finished jobs kept at most; the oldest are deleted first (default 200)
SSR_MAX_DATA_MB           disk budget for jobs, results and screenshots (default 4096)
SSR_ALLOWED_HOSTS         host names the app answers to, comma-separated; * turns the check off
                          (default localhost,127.0.0.1,[::1])
SSR_LIST_JOBS             1 lets GET /api/jobs list every job (default off: job ids are the only key to results)
SSR_CHROMIUM_PATH         path to a Chromium/Chrome binary (default: Playwright's own browser)
SSR_BLOCKED_NETWORKS      extra networks pages must never reach, comma-separated CIDRs (default none)
SSR_UNSAFE_ALLOW_LOOPBACK local testing only: let pages reach 127.0.0.0/8, ::1 and localhost
                          (default off; refused when SSR_ENV=production)
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple

from .targets import IPNetwork, TargetPolicy

DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1")
MIN_HOST_DELAY = 0.5  # seconds; the per-host delay cannot go below this, and no request can change it
_PERIODS = {"second": 1.0, "minute": 60.0, "hour": 3600.0, "day": 86400.0}

PLACEHOLDER_SECRETS = {
    "",
    "change-me",
    "change-me-in-production",
    "changeme",
    "secret",
    "secret-key",
    "dev",
    "development",
    "your-secret-key",
    "your-secret-key-here",
}


class ConfigError(RuntimeError):
    """The configuration is not safe or not usable."""


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        raise ConfigError(f"{name} must be an integer")


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        raise ConfigError(f"{name} must be a number")


def _rate(name: str, default: str) -> Tuple[int, float]:
    """``30/hour`` -> (30, 3600.0); ``0`` or ``off`` -> (0, 3600.0), no limit."""
    value = os.environ.get(name, default).strip().lower()
    if value in ("0", "off", "none"):
        return 0, 3600.0
    count, _, period = value.partition("/")
    period = period.strip()
    period = period[:-1] if period.endswith("s") else period
    if not count.strip().isdigit() or period not in _PERIODS:
        raise ConfigError(f"{name} must look like 30/hour or 5/minute, or be 0 (got {value!r})")
    return int(count), _PERIODS[period]


def _hosts(name: str, default: str) -> Tuple[str, ...]:
    hosts = []
    for item in os.environ.get(name, default).split(","):
        item = item.strip().lower().rstrip(".")
        if item.startswith("[") and item.endswith("]"):
            item = item[1:-1]
        if item:
            hosts.append(item)
    return tuple(hosts)


def _flag(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if value in ("", "0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    raise ConfigError(f"{name} must be 1 or 0 (got {value!r})")


def _networks(name: str) -> Tuple[IPNetwork, ...]:
    networks = []
    for item in os.environ.get(name, "").replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise ConfigError(f"{name}: {item!r} is not a network such as 203.0.113.0/24 or 2001:db8::/32")
    return tuple(networks)


@dataclass
class Settings:
    env: str
    secret_key: str = field(repr=False)
    data_dir: Path
    max_urls_per_job: int
    max_concurrency: int
    max_running_jobs: int
    host_delay: float
    max_upload_mb: int
    chromium_path: str
    blocked_networks: Tuple[IPNetwork, ...] = ()
    # Local testing only. Allows loopback targets; never on in production (see load_settings).
    unsafe_allow_loopback: bool = False
    rate_limit: int = 30  # job creation requests per client per rate_window; 0 = no limit
    rate_window: float = 3600.0
    trusted_proxy_hops: int = 0
    max_queued_jobs: int = 10
    max_page_loads: int = 5
    job_retention_hours: float = 168.0
    max_stored_jobs: int = 200
    max_data_mb: int = 4096
    allowed_hosts: Tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    list_jobs: bool = False

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    def target_policy(self) -> TargetPolicy:
        """The address policy every page load of this app goes through."""
        return TargetPolicy(allow_loopback=self.unsafe_allow_loopback, blocked_networks=self.blocked_networks)


def load_settings() -> Settings:
    env = os.environ.get("SSR_ENV", os.environ.get("FLASK_ENV", "development")).strip().lower()
    secret = os.environ.get("SECRET_KEY", "").strip()
    if env == "production":
        if secret.lower() in PLACEHOLDER_SECRETS or len(secret) < 32:
            raise ConfigError(
                "Refusing to start in production without a real SECRET_KEY "
                "(at least 32 characters, not a placeholder). Generate one with: "
                "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )
    elif secret.lower() in PLACEHOLDER_SECRETS:
        secret = secrets.token_urlsafe(48)  # temporary key for this process only
    allow_loopback = _flag("SSR_UNSAFE_ALLOW_LOOPBACK")
    if allow_loopback and env == "production":
        raise ConfigError("SSR_UNSAFE_ALLOW_LOOPBACK is for local testing and cannot be used with SSR_ENV=production.")
    rate_limit, rate_window = _rate("SSR_RATE_LIMIT", "30/hour")
    settings = Settings(
        env=env,
        secret_key=secret,
        data_dir=Path(os.environ.get("SSR_DATA_DIR", "data")).resolve(),
        max_urls_per_job=_int("SSR_MAX_URLS_PER_JOB", 500),
        max_concurrency=_int("SSR_MAX_CONCURRENCY", 5),
        max_running_jobs=_int("SSR_MAX_RUNNING_JOBS", 1),
        host_delay=_float("SSR_HOST_DELAY", 1.0),
        max_upload_mb=_int("SSR_MAX_UPLOAD_MB", 5),
        chromium_path=os.environ.get("SSR_CHROMIUM_PATH", "").strip(),
        blocked_networks=_networks("SSR_BLOCKED_NETWORKS"),
        unsafe_allow_loopback=allow_loopback,
        rate_limit=rate_limit,
        rate_window=rate_window,
        trusted_proxy_hops=_int("SSR_TRUSTED_PROXY_HOPS", 0),
        max_queued_jobs=_int("SSR_MAX_QUEUED_JOBS", 10),
        max_page_loads=_int("SSR_MAX_PAGE_LOADS", 5),
        job_retention_hours=_float("SSR_JOB_RETENTION_HOURS", 168.0),
        max_stored_jobs=_int("SSR_MAX_STORED_JOBS", 200),
        max_data_mb=_int("SSR_MAX_DATA_MB", 4096),
        allowed_hosts=_hosts("SSR_ALLOWED_HOSTS", ",".join(DEFAULT_ALLOWED_HOSTS)),
        list_jobs=_flag("SSR_LIST_JOBS"),
    )
    _check_limits(settings)
    return settings


def _check_limits(settings: Settings) -> None:
    at_least_one = ("max_urls_per_job", "max_concurrency", "max_running_jobs", "max_page_loads",
                    "max_upload_mb", "max_stored_jobs", "max_data_mb")
    for name in at_least_one:
        if getattr(settings, name) < 1:
            raise ConfigError(f"SSR_{name.upper()} must be at least 1")
    for name in ("max_queued_jobs", "trusted_proxy_hops", "job_retention_hours"):
        if getattr(settings, name) < 0:
            raise ConfigError(f"SSR_{name.upper()} cannot be negative")
    if settings.host_delay < MIN_HOST_DELAY:
        raise ConfigError(f"SSR_HOST_DELAY must be at least {MIN_HOST_DELAY} seconds, so that one site is "
                          "never loaded in a fast loop")
