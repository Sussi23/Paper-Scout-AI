"""Daily LLM request budget per model, reset at midnight America/Los_Angeles (Gemini's quota day).

Every HTTP attempt (including retries) must call `check_and_consume`. Thread-safe. Uses zoneinfo when the
time-zone database is available (Linux/Render); otherwise a built-in US Pacific rule (Windows without tzdata).
"""
from __future__ import annotations

import datetime as dt
import threading
from typing import Any, Callable, Dict, Optional

from backend.agent.llm import LLMError

PACIFIC = "America/Los_Angeles"
UTC = dt.timezone.utc


class QuotaExhausted(LLMError):
    """The local daily budget for a model is used up. Subclass of LLMError so the agent loop handles it."""

    def __init__(self, model: str, role: str, reset_at: dt.datetime, limit: int) -> None:
        super().__init__(
            "QUOTA_EXHAUSTED",
            f"Daily budget for {model} is used up ({limit} calls); resets at {reset_at.isoformat()}.",
            429,
            daily_quota=True,
        )
        self.model, self.role, self.reset_at, self.limit = model, role, reset_at, limit


def _zoneinfo(name: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # zoneinfo missing or no tz database (Windows without tzdata)
        return None


def _nth_sunday(year: int, month: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    first_sunday = first + dt.timedelta(days=(6 - first.weekday()) % 7)
    return first_sunday + dt.timedelta(weeks=n - 1)


def _pacific_offset_hours(local_date: dt.date, utc_now: Optional[dt.datetime] = None) -> int:
    """US rule: DST from the 2nd Sunday of March 02:00 to the 1st Sunday of November 02:00 local time."""
    start, end = _nth_sunday(local_date.year, 3, 2), _nth_sunday(local_date.year, 11, 1)
    if utc_now is not None:  # exact instant: DST starts 10:00 UTC, ends 09:00 UTC on those Sundays
        y = utc_now.year
        start_utc = dt.datetime.combine(_nth_sunday(y, 3, 2), dt.time(10), UTC)
        end_utc = dt.datetime.combine(_nth_sunday(y, 11, 1), dt.time(9), UTC)
        return -7 if start_utc <= utc_now < end_utc else -8
    return -7 if start < local_date <= end else -8  # local midnight of that date


class LLMBudget:
    """Per-model daily call counter. `limits` maps model -> calls per Pacific day; others are unlimited."""

    def __init__(
        self,
        limits: Optional[Dict[str, int]] = None,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(UTC),
        use_zoneinfo: bool = True,
    ) -> None:
        self.limits = dict(limits or {})
        self._clock = clock
        self._tz = _zoneinfo(PACIFIC) if use_zoneinfo else None
        self._lock = threading.Lock()
        self._day: Optional[dt.date] = None
        self._used: Dict[str, int] = {}
        self._by_role: Dict[str, int] = {}

    # -- time ------------------------------------------------------------------------------------
    def _now(self) -> dt.datetime:
        now = self._clock()
        return now if now.tzinfo else now.replace(tzinfo=UTC)

    def pacific_date(self, now: Optional[dt.datetime] = None) -> dt.date:
        now = now or self._now()
        if self._tz is not None:
            return now.astimezone(self._tz).date()
        return (now + dt.timedelta(hours=_pacific_offset_hours(now.date(), now))).date()

    def next_reset(self, now: Optional[dt.datetime] = None) -> dt.datetime:
        """Next midnight America/Los_Angeles, in UTC."""
        tomorrow = self.pacific_date(now) + dt.timedelta(days=1)
        if self._tz is not None:
            return dt.datetime.combine(tomorrow, dt.time(0), self._tz).astimezone(UTC)
        offset = _pacific_offset_hours(tomorrow)
        return dt.datetime.combine(tomorrow, dt.time(0), UTC) - dt.timedelta(hours=offset)

    def _roll(self, now: dt.datetime) -> None:
        day = self.pacific_date(now)
        if day != self._day:
            self._day, self._used, self._by_role = day, {}, {}

    # -- counting --------------------------------------------------------------------------------
    def check_and_consume(self, model: str, role: str = "") -> None:
        """Count one HTTP attempt for `model`; raise QuotaExhausted if the daily limit is reached."""
        with self._lock:
            now = self._now()
            self._roll(now)
            limit = self.limits.get(model)
            used = self._used.get(model, 0)
            if limit is not None and used >= limit:
                raise QuotaExhausted(model, role, self.next_reset(now), limit)
            self._used[model] = used + 1
            if role:
                self._by_role[role] = self._by_role.get(role, 0) + 1

    def remaining(self, model: str) -> Optional[int]:
        with self._lock:
            self._roll(self._now())
            limit = self.limits.get(model)
            return None if limit is None else max(0, limit - self._used.get(model, 0))

    def usage(self) -> Dict[str, Any]:
        """Per-model used/limit and the reset time (no secrets)."""
        with self._lock:
            now = self._now()
            self._roll(now)
            models = sorted(set(self.limits) | set(self._used))
            return {
                "timezone": PACIFIC,
                "day": self._day.isoformat() if self._day else None,
                "reset_at": self.next_reset(now).isoformat(),
                "models": {
                    m: {
                        "used": self._used.get(m, 0),
                        "limit": self.limits.get(m),
                        "remaining": None if m not in self.limits else max(0, self.limits[m] - self._used.get(m, 0)),
                    }
                    for m in models
                },
                "by_role": dict(self._by_role),
            }


_SHARED: Dict[str, LLMBudget] = {}
_SHARED_LOCK = threading.Lock()


def shared_budget(limits: Optional[Dict[str, int]] = None) -> LLMBudget:
    """One budget per process for a given limits configuration (the server has a single process)."""
    key = repr(sorted((limits or {}).items()))
    with _SHARED_LOCK:
        if key not in _SHARED:
            _SHARED[key] = LLMBudget(limits)
        return _SHARED[key]
