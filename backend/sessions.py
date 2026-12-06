"""In-memory chat sessions with a TTL and best-effort JSON persistence (may vanish on restart)."""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

STATES = ("clarifying", "plan_proposed", "running", "done", "error")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


@dataclass
class Session:
    session_id: str
    state: str = "clarifying"
    messages: List[Dict[str, Any]] = field(default_factory=list)
    pending_plan: Optional[Dict[str, Any]] = None
    plan_version: int = 0
    clarify_turns: int = 0
    job_id: Optional[str] = None
    run_id: Optional[str] = None
    created_at: str = field(default_factory=_now_iso)
    last_active: float = 0.0

    def add(self, role: str, kind: str, content: Any) -> Dict[str, Any]:
        message = {"role": role, "kind": kind, "content": content, "created_at": _now_iso()}
        self.messages.append(message)
        return message

    def public(self) -> Dict[str, Any]:
        return {"session_id": self.session_id, "state": self.state, "messages": self.messages,
                "pending_plan": self.pending_plan, "plan_version": self.plan_version or None,
                "job_id": self.job_id, "run_id": self.run_id, "created_at": self.created_at}


class SessionStore:
    def __init__(self, ttl_minutes: int, persist_dir: Optional[Path] = None, clock: Callable[[], float] = time.time) -> None:
        self.ttl_s, self._dir, self._clock = ttl_minutes * 60, persist_dir, clock
        self._items: Dict[str, Session] = {}
        self._lock = threading.RLock()

    def lock(self) -> threading.RLock:
        return self._lock

    def create(self) -> Session:
        session = Session(session_id=uuid.uuid4().hex[:12], last_active=self._clock())
        with self._lock:
            self._items[session.session_id] = session
        self.save(session)
        return session

    def get(self, session_id: str) -> Optional[Session]:
        """The live session, or None if unknown or expired (expired ones are removed)."""
        with self._lock:
            session = self._items.get(session_id)
            if session is None:
                return None
            if self._clock() - session.last_active > self.ttl_s:
                del self._items[session_id]
                return None
            return session

    def touch(self, session: Session) -> None:
        session.last_active = self._clock()
        self.save(session)

    def save(self, session: Session) -> None:
        if self._dir is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            (self._dir / f"{session.session_id}.json").write_text(
                json.dumps(asdict(session), ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            logger.warning("Could not persist session %s", session.session_id)
