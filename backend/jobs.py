"""Background jobs (FIFO, bounded worker threads), per-client rate limiting and a result cache.

All state is in memory (Render Free runs one process and may restart at any time): callers must treat a
missing job as 404, never assume it survived a restart.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

FINAL = ("done", "error")


@dataclass
class Job:
    job_id: str
    kind: str
    status: str = "queued"  # queued | running | done | error
    stage: Optional[str] = None
    result_run_id: Optional[str] = None
    error: Optional[str] = None
    created_at: str = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc).isoformat())
    finished_at: Optional[str] = None
    events: List[Dict[str, Any]] = field(default_factory=list)
    dropped: int = 0  # events removed from the front (bounded buffer); indices stay global

    def public(self) -> Dict[str, Any]:
        return {"job_id": self.job_id, "kind": self.kind, "status": self.status, "stage": self.stage,
                "result_run_id": self.result_run_id, "error": self.error, "created_at": self.created_at,
                "finished_at": self.finished_at}


class JobContext:
    """Handed to a job function: emit events and stage changes."""

    def __init__(self, manager: "JobManager", job: Job) -> None:
        self._manager, self.job = manager, job

    def emit(self, type_: str, data: Optional[Dict[str, Any]] = None) -> None:
        self._manager.emit(self.job.job_id, type_, data or {})

    def stage(self, name: str, status: str, **extra: Any) -> None:
        if status == "running":
            self.job.stage = name
        self.emit("stage", {"name": name, "status": status, **extra})

    def on_run_event(self, record: Dict[str, Any]) -> None:
        """Adapter for RunLogger on_event records."""
        self.emit(record.get("event", "event"), {"step": record.get("step"), **(record.get("data") or {})})


JobFn = Callable[[JobContext], Optional[str]]  # returns the result run_id


class JobManager:
    """FIFO queue processed by `workers` daemon threads (MAX_CONCURRENT_RUNS)."""

    def __init__(self, workers: int = 1, max_events: int = 500, semaphore: Optional[threading.Semaphore] = None) -> None:
        self._workers, self._max_events, self._semaphore = max(1, workers), max_events, semaphore
        self._jobs: Dict[str, Job] = {}
        self._queue: "queue.Queue[Tuple[Job, JobFn]]" = queue.Queue()
        self._cond = threading.Condition()
        self._threads: List[threading.Thread] = []

    def _ensure_workers(self) -> None:
        while len(self._threads) < self._workers:
            t = threading.Thread(target=self._loop, name=f"job-worker-{len(self._threads)}", daemon=True)
            self._threads.append(t)
            t.start()

    def _new_job(self, kind: str) -> Job:
        job = Job(job_id=uuid.uuid4().hex[:12], kind=kind)
        with self._cond:
            self._jobs[job.job_id] = job
        return job

    def submit(self, fn: JobFn, kind: str = "research") -> Job:
        job = self._new_job(kind)
        self.emit(job.job_id, "job_queued", {"kind": kind})
        self._queue.put((job, fn))
        self._ensure_workers()
        return job

    def completed(self, run_id: str, kind: str = "research", **info: Any) -> Job:
        """A job that is already done (e.g. cache hit)."""
        job = self._new_job(kind)
        job.status, job.result_run_id, job.stage = "done", run_id, "cache"
        job.finished_at = job.created_at
        self.emit(job.job_id, "stage", {"name": "cache", "status": "hit", **info})
        self.emit(job.job_id, "job_finished", {"status": "done", "result_run_id": run_id})
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._cond:
            return self._jobs.get(job_id)

    def emit(self, job_id: str, type_: str, data: Dict[str, Any]) -> None:
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.events.append({"index": job.dropped + len(job.events), "type": type_, "data": data,
                               "ts": dt.datetime.now(dt.timezone.utc).isoformat()})
            overflow = len(job.events) - self._max_events
            if overflow > 0:
                del job.events[:overflow]
                job.dropped += overflow
            self._cond.notify_all()

    def events_after(self, job_id: str, after: int = 0) -> Tuple[List[Dict[str, Any]], int]:
        """Events with index >= after, and the next index to ask for."""
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return [], after
            start = max(0, after - job.dropped)
            events = list(job.events[start:])
            return events, job.dropped + len(job.events)

    def wait(self, job_id: str, after: int, timeout: float) -> bool:
        """Block until an event with index >= after exists or the job is final. True if something changed."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                job = self._jobs.get(job_id)
                if job is None or job.status in FINAL or job.dropped + len(job.events) > after:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)

    def _loop(self) -> None:
        while True:
            job, fn = self._queue.get()
            ctx = JobContext(self, job)
            with self._cond:
                job.status = "running"
            self.emit(job.job_id, "job_started", {})
            try:
                if self._semaphore is not None:
                    with self._semaphore:
                        run_id = fn(ctx)
                else:
                    run_id = fn(ctx)
                with self._cond:
                    job.status, job.result_run_id = "done", run_id
            except Exception as exc:  # a failing job must never kill the worker
                logger.exception("job %s failed", job.job_id)
                with self._cond:
                    job.status = "error"
                    job.error = getattr(exc, "public_message", None) or f"{type(exc).__name__}: job failed"
            finally:
                with self._cond:
                    job.finished_at = dt.datetime.now(dt.timezone.utc).isoformat()
                self.emit(job.job_id, "job_finished", {"status": job.status, "result_run_id": job.result_run_id,
                                                       "error": job.error})
                self._queue.task_done()


class RateLimiter:
    """Sliding one-hour window per key (client IP)."""

    def __init__(self, per_hour: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_hour, self._clock = per_hour, clock
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> Optional[int]:
        """Record a hit; return None if allowed, else seconds until the next hit is allowed."""
        now = self._clock()
        with self._lock:
            window = self._hits.setdefault(key, deque())
            while window and now - window[0] >= 3600:
                window.popleft()
            if len(window) >= self.per_hour:
                return max(1, int(3600 - (now - window[0])) + 1)
            window.append(now)
            return None


def _normalise(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, dict):
        return {k: _normalise(value[k]) for k in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_normalise(v) for v in value]
    return value


def cache_key(payload: Dict[str, Any], model: str) -> str:
    """sha256 of the normalised payload (confirmed plan or request) plus the model."""
    blob = json.dumps(_normalise(payload), sort_keys=True, ensure_ascii=False) + "|" + (model or "")
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class ResultCache:
    """key -> run_id with a TTL. Callers must still check that the run's files exist."""

    def __init__(self, ttl_hours: float, clock: Callable[[], float] = time.time) -> None:
        self.ttl_s, self._clock = ttl_hours * 3600, clock
        self._items: Dict[str, Tuple[str, float]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[str]:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            if self._clock() - item[1] > self.ttl_s:
                del self._items[key]
                return None
            return item[0]

    def put(self, key: str, run_id: str) -> None:
        with self._lock:
            self._items[key] = (run_id, self._clock())

    def forget(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)
