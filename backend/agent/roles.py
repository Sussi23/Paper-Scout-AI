"""Role wrapper for LLM clients: every call goes through the daily budget and is logged by role.

Roles: planner, assistant, searcher, extractor, gap_analyst, gap_verifier, paper_chat. Each role runs its own
conversation, so different roles may use different models; a model is never switched inside one.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional, Sequence

from backend.agent.budget import LLMBudget
from backend.agent.llm import LLMError, LLMResponse

ROLES = ("planner", "assistant", "searcher", "extractor", "gap_analyst", "gap_verifier", "paper_chat")
LogFn = Callable[..., Any]  # e.g. RunLogger.log(event, step, **data)


class RoleLLM:
    """Wraps an LLM client for one role.

    Budget: if the inner client supports `set_attempt_hook` (GeminiClient), every HTTP attempt (retries
    included) is counted there; otherwise one unit is counted per call. Each call is logged as event
    "llm_call" with role, model, latency_ms, usage tokens and status. Other attributes (model,
    advance_model, set_retry_listener, ...) are delegated to the inner client.
    """

    def __init__(
        self,
        inner: Any,
        role: str,
        budget: Optional[LLMBudget] = None,
        log: Optional[LogFn] = None,
        counts: Optional[Dict[str, int]] = None,
    ) -> None:
        self._inner, self.role, self._budget, self._log = inner, role, budget, log
        self.counts = counts if counts is not None else {}
        self._per_attempt = bool(budget is not None and hasattr(inner, "set_attempt_hook"))
        if self._per_attempt:
            inner.set_attempt_hook(lambda model: budget.check_and_consume(model, role))

    def __getattr__(self, name: str) -> Any:  # delegate everything else to the wrapped client
        return getattr(self._inner, name)

    def detach(self) -> None:
        """Remove the attempt hook (call when the run that owns this wrapper ends)."""
        if self._per_attempt:
            self._inner.set_attempt_hook(None)

    def _model(self) -> str:
        return str(getattr(self._inner, "model", "") or "")

    def _run(self, call: Callable[[], LLMResponse]) -> LLMResponse:
        if self._budget is not None and not self._per_attempt:
            self._budget.check_and_consume(self._model(), self.role)
        started = time.perf_counter()
        self.counts[self.role] = self.counts.get(self.role, 0) + 1
        try:
            resp = call()
        except LLMError as exc:
            self._emit(started, status="error", error_code=exc.code)
            raise
        self._emit(started, status="ok", usage=resp.usage, model_version=resp.model_version)
        return resp

    def _emit(self, started: float, **data: Any) -> None:
        if self._log is not None:
            self._log("llm_call", None, role=self.role, model=self._model(),
                      latency_ms=int((time.perf_counter() - started) * 1000), **data)

    def generate(self, contents: Sequence[Any], tools: Sequence[Any], system_instruction: str) -> LLMResponse:
        return self._run(lambda: self._inner.generate(contents, tools, system_instruction))

    def generate_json(self, contents: Sequence[Any], system_instruction: str, response_schema: Dict[str, Any]) -> LLMResponse:
        if not hasattr(self._inner, "generate_json"):
            raise AttributeError("generate_json")
        return self._run(lambda: self._inner.generate_json(contents, system_instruction, response_schema))


QUOTA_CODES = ("LLM_QUOTA", "QUOTA_EXHAUSTED")


def generate_json_with_fallback(
    llm: Any, prompt: str, system_instruction: str, schema: Dict[str, Any], log: Optional[LogFn] = None
) -> Dict[str, Any]:
    """One single-turn JSON call. On a quota error the client moves to its next model (if any) and the call
    is repeated as a NEW conversation, so no conversation ever mixes models. Raises LLMError / ValueError."""
    import json

    from google.genai import types

    contents = [types.Content(role="user", parts=[types.Part.from_text(text=prompt)])]
    while True:
        try:
            resp = llm.generate_json(contents, system_instruction, schema)
            break
        except LLMError as exc:
            if exc.code in QUOTA_CODES and hasattr(llm, "advance_model"):
                nxt = llm.advance_model(daily_quota=getattr(exc, "daily_quota", False))
                if nxt:
                    if log is not None:
                        log("model_fallback", None, role=getattr(llm, "role", ""), to_model=nxt)
                    continue
            raise
    data = json.loads(resp.text or "")
    if not isinstance(data, dict):
        raise ValueError("model reply is not a JSON object")
    return data
