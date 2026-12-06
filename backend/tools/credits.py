"""OpenAlex credit ledger: what this process spent today, so full-text downloads never eat the search budget.

Costs and reset time come from the OpenAlex `/rate-limit` endpoint (checked 2026-12-06 with the project key):
`credit_costs` = singleton 0, list 1, search 10, content 100 (credits; 10,000 credits = 1 USD = the free daily
budget) and `resets_at` = next midnight UTC. The ledger only counts requests made by THIS process (other
machines using the same key, e.g. local runs vs Render, are not seen), so the reserve is a safety margin, not
an exact mirror of the OpenAlex balance. Searches are never blocked here; only full-text downloads check it.
"""
from __future__ import annotations

import datetime as dt
import threading
from typing import Any, Callable, Dict, Mapping, Optional

CREDIT_COSTS: Dict[str, int] = {"singleton": 0, "list": 1, "search": 10, "content": 100}


def classify(path: str, params: Optional[Mapping[str, Any]]) -> str:
    """Kind of an api.openalex.org request, as priced by OpenAlex: search (has `search=`), list, or singleton."""
    params = params or {}
    if path.rstrip("/") in ("/works", "/authors", "/sources", "/institutions", "/topics", "/publishers", "/funders"):
        return "search" if params.get("search") else "list"
    return "singleton"


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class CreditLedger:
    """Credits spent per UTC day, by kind of request. Thread-safe."""

    def __init__(self, clock: Callable[[], dt.datetime] = _utcnow) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._day: Optional[dt.date] = None
        self._spent = 0
        self._by_kind: Dict[str, Dict[str, int]] = {}

    def _roll(self) -> None:
        today = self._clock().date()
        if today != self._day:
            self._day, self._spent, self._by_kind = today, 0, {}

    def spend(self, kind: str, credits: Optional[int] = None) -> int:
        cost = CREDIT_COSTS.get(kind, 0) if credits is None else credits
        with self._lock:
            self._roll()
            self._spent += cost
            entry = self._by_kind.setdefault(kind, {"requests": 0, "credits": 0})
            entry["requests"] += 1
            entry["credits"] += cost
        return cost

    def spent_today(self) -> int:
        with self._lock:
            self._roll()
            return self._spent

    def can_spend(self, credits: int, daily_credits: int, reserve_credits: int) -> bool:
        """True if spending `credits` keeps the day's remaining credits at or above the reserve."""
        with self._lock:
            self._roll()
            return daily_credits - (self._spent + credits) >= reserve_credits

    def usage(self, daily_credits: int, reserve_credits: int) -> Dict[str, Any]:
        with self._lock:
            self._roll()
            now = self._clock()
            reset = dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(0, 0), tzinfo=dt.timezone.utc)
            return {
                "day_utc": self._day.isoformat() if self._day else None,
                "resets_at": reset.isoformat(),
                "daily_credits": daily_credits,
                "reserve_credits": reserve_credits,
                "spent": self._spent,
                "remaining": max(0, daily_credits - self._spent),
                "available_for_fulltext": max(0, daily_credits - reserve_credits - self._spent),
                "by_kind": {k: dict(v) for k, v in self._by_kind.items()},
                "costs": dict(CREDIT_COSTS),
                "scope": "this server process only",
            }


SHARED_LEDGER = CreditLedger()


def shared_ledger() -> CreditLedger:
    """The process-wide ledger (looked up at call time so tests can replace it)."""
    return SHARED_LEDGER
