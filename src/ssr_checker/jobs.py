"""Background jobs: a queue of analyses run in-process, persisted as JSON files.

Layout under the data directory::

    jobs/<job id>/job.json      status, options, progress
    jobs/<job id>/results.json  list of per-URL results (rewritten as results arrive)
    jobs/<job id>/shots/        screenshots
    jobs/<job id>/report.pdf    the PDF export of a finished job, made on first download

A job that was running when the process stopped is marked ``interrupted`` on
the next start; its finished results stay available.

Limits (settings in ``config.py``): at most ``max_running_jobs`` jobs run and
``max_queued_jobs`` wait, more are refused; page loads of all jobs share
``max_page_loads`` slots. Finished jobs are deleted after
``job_retention_hours``, beyond ``max_stored_jobs``, and oldest first while the
data directory is over ``max_data_mb`` (sparing jobs finished in the last
hour). When that budget is used up anyway, new jobs are refused and running
jobs stop saving screenshots.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Union

from .analyzer import analyze_url
from .browser import Browser, HostThrottle
from .config import Settings
from .limits import PageSlots

DEFAULT_OPTIONS = {"timeout": 30, "concurrency": 3, "viewport": "desktop", "settle_ms": 1000}
OPTION_LIMITS = {"timeout": (5, 120), "concurrency": (1, None), "settle_ms": (0, 5000)}
FINAL_STATES = ("completed", "failed", "cancelled", "interrupted")
JOB_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
STORAGE_FULL_WARNING = ("Screenshots were not saved: the storage limit for results (SSR_MAX_DATA_MB) "
                        "has been reached.")
STORAGE_GRACE = timedelta(hours=1)  # jobs finished more recently are not deleted to free space


class JobLimitError(Exception):
    """A job cannot be accepted right now: the queue or the storage is full."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = retry_after


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, payload) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _dir_size(path: Path) -> int:
    total = 0
    for folder, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _finished_time(job: Optional[Dict], folder: Path) -> datetime:
    for key in ("finished_at", "created_at"):
        try:
            return datetime.fromisoformat((job or {})[key])
        except (KeyError, TypeError, ValueError):
            continue
    return datetime.fromtimestamp(folder.stat().st_mtime, timezone.utc)


class JobStore:
    """JSON-file persistence plus the in-memory handles of running jobs.

    ``browser_factory`` is a seam for tests; the app always uses :class:`Browser`.
    """

    def __init__(self, settings: Settings, browser_factory: Optional[Callable[[], Browser]] = None):
        self.settings = settings
        self.root = settings.data_dir / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()  # job.json writes
        self._state = threading.Lock()  # active jobs and storage usage
        self._cleanup_lock = threading.Lock()
        self._cancel: Dict[str, threading.Event] = {}
        self._active: Set[str] = set()  # queued or running in this process
        self._executor = ThreadPoolExecutor(max_workers=settings.max_running_jobs, thread_name_prefix="ssr-job")
        self.throttle = HostThrottle(settings.host_delay)
        self.policy = settings.target_policy()
        self.page_slots = PageSlots(settings.max_page_loads)
        self._browser_factory = browser_factory or self._new_browser
        self._mark_interrupted()
        self._usage = _dir_size(self.root)
        self.cleanup()

    def _new_browser(self) -> Browser:
        return Browser(self.settings.chromium_path, throttle=self.throttle, policy=self.policy,
                       page_slots=self.page_slots)

    # -- paths -------------------------------------------------------------
    def job_dir(self, job_id: str) -> Path:
        if not job_id or not JOB_ID.fullmatch(job_id):
            raise KeyError(job_id)
        return self.root / job_id

    def shots_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "shots"

    def report_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "report.pdf"

    # -- storage budget ------------------------------------------------------
    @property
    def max_bytes(self) -> int:
        return self.settings.max_data_mb * 1024 * 1024

    @property
    def usage(self) -> int:
        with self._state:
            return self._usage

    def storage_full(self) -> bool:
        return self.usage >= self.max_bytes

    def _add_usage(self, delta: int) -> None:
        with self._state:
            self._usage = max(0, self._usage + delta)

    def write_file(self, path: Path, data: Union[bytes, str]) -> None:
        """Write a file in a job's directory and count it against the storage budget."""
        old = _file_size(path)
        tmp = path.with_suffix(path.suffix + ".tmp")
        if isinstance(data, str):
            tmp.write_text(data, encoding="utf-8")
        else:
            tmp.write_bytes(data)
        os.replace(tmp, path)
        self._add_usage(_file_size(path) - old)

    def _write_json(self, path: Path, payload) -> None:
        self.write_file(path, json.dumps(payload, indent=2, ensure_ascii=False))

    # -- reading -----------------------------------------------------------
    def get(self, job_id: str) -> Optional[Dict]:
        try:
            path = self.job_dir(job_id) / "job.json"
        except KeyError:
            return None
        return _read_json(path)

    def results(self, job_id: str) -> List[Dict]:
        try:
            path = self.job_dir(job_id) / "results.json"
        except KeyError:
            return []
        return _read_json(path) or []

    def list(self, limit: int = 50) -> List[Dict]:
        jobs = [job for job in (_read_json(p) for p in self.root.glob("*/job.json")) if job]
        jobs.sort(key=lambda j: j.get("created_at", ""), reverse=True)
        return jobs[:limit]

    # -- writing -----------------------------------------------------------
    def _save(self, job: Dict) -> None:
        with self._lock:
            self._write_json(self.job_dir(job["id"]) / "job.json", job)

    def _mark_interrupted(self) -> None:
        for path in self.root.glob("*/job.json"):
            job = _read_json(path)
            if job and job.get("status") in ("queued", "running"):
                job["status"] = "interrupted"
                job["finished_at"] = _now()
                job["error"] = "The server stopped before this job finished."
                _write_json(path, job)

    def clean_options(self, options: Optional[Dict]) -> Dict:
        merged = dict(DEFAULT_OPTIONS)
        for key, value in (options or {}).items():
            if key not in DEFAULT_OPTIONS or value in (None, ""):
                continue
            if key == "viewport":
                merged[key] = value if value in ("desktop", "mobile") else "desktop"
                continue
            try:
                number = int(float(value))
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"Option '{key}' must be a number.")
            low, high = OPTION_LIMITS[key]
            if key == "concurrency":
                high = self.settings.max_concurrency
            merged[key] = max(low, min(high, number))
        return merged

    def create(self, urls: List[str], options: Optional[Dict] = None, source: str = "") -> Dict:
        if not urls:
            raise ValueError("No usable URLs were provided.")
        if len(urls) > self.settings.max_urls_per_job:
            raise ValueError(f"A job can contain at most {self.settings.max_urls_per_job} URLs; "
                             f"{len(urls)} were provided.")
        options = self.clean_options(options)
        self.cleanup()
        with self._state:
            if len(self._active) >= self.settings.max_running_jobs + self.settings.max_queued_jobs:
                raise JobLimitError("Too many jobs are running or waiting. Try again in a few minutes.", 60)
            if self._usage >= self.max_bytes:
                raise JobLimitError("The storage for results is full. Try again when older jobs have been deleted.",
                                    600)
            job_id = uuid.uuid4().hex[:16]
            self._active.add(job_id)
        job = {
            "id": job_id,
            "status": "queued",
            "source": source[:200],
            "created_at": _now(),
            "started_at": None,
            "finished_at": None,
            "options": options,
            "urls": urls,
            "total": len(urls),
            "done": 0,
            "current": [],
            "error": None,
        }
        try:
            (self.job_dir(job_id) / "shots").mkdir(parents=True)
            self._write_json(self.job_dir(job_id) / "results.json", [])
            self._save(job)
            self._cancel[job_id] = threading.Event()
            self._executor.submit(self._run, job_id)
        except Exception:
            with self._state:
                self._active.discard(job_id)
            raise
        return job

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if not job or job["status"] in FINAL_STATES:
            return False
        event = self._cancel.get(job_id)
        if event is None:
            return False
        event.set()
        return True

    # -- clean-up ----------------------------------------------------------
    def cleanup(self) -> None:
        """Delete finished jobs that are older than the retention time or beyond the
        stored-jobs cap, then the oldest ones while the data is over its budget."""
        with self._cleanup_lock:
            with self._state:
                active = set(self._active)
            finished = []
            for folder in self.root.iterdir():
                if not folder.is_dir() or not JOB_ID.fullmatch(folder.name) or folder.name in active:
                    continue
                job = _read_json(folder / "job.json")
                if job is not None and job.get("status") not in FINAL_STATES:
                    continue
                finished.append((_finished_time(job, folder), folder))
            finished.sort(key=lambda entry: entry[0])  # oldest first
            doomed = []
            if self.settings.job_retention_hours > 0:
                cutoff = datetime.now(timezone.utc) - timedelta(hours=self.settings.job_retention_hours)
                doomed = [folder for stamp, folder in finished if stamp < cutoff]
                finished = [(stamp, folder) for stamp, folder in finished if stamp >= cutoff]
            excess = len(finished) - self.settings.max_stored_jobs
            if excess > 0:
                doomed += [folder for _, folder in finished[:excess]]
                finished = finished[excess:]
            for folder in doomed:
                self._delete(folder)
            # Over budget: oldest first, but never results that someone may be waiting for.
            spare_after = datetime.now(timezone.utc) - STORAGE_GRACE
            while finished and finished[0][0] < spare_after and self.storage_full():
                self._delete(finished.pop(0)[1])

    def _delete(self, folder: Path) -> None:
        size = _dir_size(folder)
        shutil.rmtree(folder, ignore_errors=True)
        self._add_usage(-size)

    # -- running -----------------------------------------------------------
    def _run(self, job_id: str) -> None:
        try:
            job = self.get(job_id)
            cancel = self._cancel[job_id]
            if cancel.is_set():
                job.update(status="cancelled", finished_at=_now())
                self._save(job)
                return
            job.update(status="running", started_at=_now())
            self._save(job)
            try:
                asyncio.run(self._run_async(job, cancel))
            except Exception as exc:
                job["status"] = "failed"
                job["error"] = f"{exc.__class__.__name__}: {exc}"
            else:
                job["status"] = "cancelled" if cancel.is_set() else "completed"
            job["finished_at"] = _now()
            job["current"] = []
            self._save(job)
        finally:
            self._cancel.pop(job_id, None)
            with self._state:
                self._active.discard(job_id)
            self.cleanup()

    async def _run_async(self, job: Dict, cancel: threading.Event) -> None:
        options = job["options"]
        urls = job["urls"]
        results: List[Optional[Dict]] = [None] * len(urls)
        semaphore = asyncio.Semaphore(options["concurrency"])
        shots = self.shots_dir(job["id"])

        async with self._browser_factory() as browser:
            async def work(index: int, url: str) -> None:
                async with semaphore:
                    if cancel.is_set():
                        return
                    job["current"].append(url)
                    self._save(job)
                    save_screenshots = not self.storage_full()
                    result = await analyze_url(
                        browser, url, shots, f"{index + 1:04d}",
                        timeout=options["timeout"], viewport=options["viewport"],
                        settle_quiet_ms=options["settle_ms"], screenshots=save_screenshots,
                    )
                    if not save_screenshots:
                        result["warnings"].append(STORAGE_FULL_WARNING)
                    self._add_usage(sum(_file_size(shots / name) for name in result["screenshots"].values() if name))
                    result["index"] = index + 1
                    results[index] = result
                    job["done"] += 1
                    job["current"].remove(url)
                    self._write_json(self.job_dir(job["id"]) / "results.json", [r for r in results if r])
                    self._save(job)

            await asyncio.gather(*(work(i, u) for i, u in enumerate(urls)))
