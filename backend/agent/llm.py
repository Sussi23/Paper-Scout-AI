"""LLM access: a small Protocol plus the Gemini implementation (throttle, retry/backoff).

Function calling is manual: automatic function calling is disabled and the model's `Content`
objects are returned untouched so thought signatures survive the round trip.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence

import httpx
from google import genai
from google.genai import errors, types

from backend.agent.run_logger import redact_secrets

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 503, 504}
MAX_BACKOFF_SECONDS = 30.0
DAILY_QUOTA_MARKERS = ("perday", "per day", "per_day")  # Gemini 429 details name the exhausted quota
DAILY_COOLDOWN_SECONDS = 3600.0  # a model out of daily quota is skipped for an hour, then tried again
SHORT_COOLDOWN_SECONDS = 120.0  # still 429 after all retries, but not a daily quota


class ModelCooldowns:
    """Process-wide memory of models that ran out of quota (so later runs skip them for a while)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until: Dict[str, float] = {}
        self._lock = threading.Lock()

    def mark(self, model: str, seconds: float) -> None:
        with self._lock:
            self._until[model] = self._clock() + seconds

    def available(self, model: str) -> bool:
        with self._lock:
            return self._until.get(model, 0.0) <= self._clock()


SHARED_COOLDOWNS = ModelCooldowns()


class LLMError(Exception):
    """Unrecoverable LLM failure. `code` is LLM_QUOTA, LLM_UNAVAILABLE or LLM_ERROR."""

    def __init__(self, code: str, message: str, status: Optional[int] = None, daily_quota: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.daily_quota = daily_quota  # True when the 429 names a per-day quota (retrying is pointless)


@dataclass
class LLMResponse:
    """One model turn. `content` is the original object from the API (never rebuilt)."""

    content: types.Content
    text: str = ""
    function_calls: List[types.FunctionCall] = field(default_factory=list)
    usage: Dict[str, int] = field(default_factory=dict)
    finish_reason: Optional[str] = None
    model_version: Optional[str] = None  # what the API says actually served the call

    @classmethod
    def from_content(
        cls,
        content: types.Content,
        usage: Optional[Dict[str, int]] = None,
        finish_reason: Optional[str] = None,
        model_version: Optional[str] = None,
    ) -> "LLMResponse":
        """Derive text and function calls from a model Content."""
        parts = content.parts or []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls = [p.function_call for p in parts if p.function_call is not None]
        return cls(content=content, text=text, function_calls=calls, usage=usage or {},
                   finish_reason=finish_reason, model_version=model_version)


RetryListener = Callable[[Dict[str, Any]], None]


class LLMClient(Protocol):
    """What the agent loop needs from a model. Tests replace it with FakeLLM."""

    def generate(
        self,
        contents: Sequence[types.Content],
        tools: Sequence[types.Tool],
        system_instruction: str,
    ) -> LLMResponse:
        """Return the next model turn or raise LLMError."""


class GeminiClient:
    """Gemini via google-genai with min-interval throttling, bounded retry/backoff and optional model
    fallback (`fallback_models`): when the active model runs out of quota, callers can switch to the next
    model with `advance_model()`. The client never switches on its own in the middle of a conversation."""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        temperature: Optional[float] = None,
        min_interval_seconds: float = 2.0,
        max_retries: int = 3,
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        secrets: Iterable[str] = (),
        fallback_models: Sequence[str] = (),
        cooldowns: Optional[ModelCooldowns] = None,
    ) -> None:
        self.models: List[str] = []
        for name in [model, *fallback_models]:
            if name and name not in self.models:
                self.models.append(name)
        self._cooldowns = cooldowns or SHARED_COOLDOWNS
        # start on the first model that is not cooling down (the primary when all are)
        self.model = next((m for m in self.models if self._cooldowns.available(m)), self.models[0] if self.models else model)
        self._temperature = temperature
        self._min_interval = min_interval_seconds
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._secrets = [s for s in [api_key, *secrets] if s]
        self._last_call: Optional[float] = None
        self._retry_listener: Optional[RetryListener] = None
        self._attempt_hook: Optional[Callable[[str], None]] = None
        self._client = client or genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=120_000))

    def _throttle(self) -> None:
        if self._last_call is not None:
            wait = self._min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._clock()

    def _config(self, tools: Sequence[types.Tool], system_instruction: str) -> types.GenerateContentConfig:
        kwargs: Dict[str, Any] = dict(system_instruction=system_instruction)
        if tools:  # plain text calls (e.g. the non-agent baseline) carry no tool configuration
            kwargs.update(
                tools=list(tools),
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                tool_config=types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(mode=types.FunctionCallingConfigMode.AUTO)
                ),
            )
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        return types.GenerateContentConfig(**kwargs)

    def _safe(self, text: str) -> str:
        return redact_secrets(text, self._secrets)[:400]

    def advance_model(self, daily_quota: bool = False) -> Optional[str]:
        """Mark the active model as out of quota and switch to the next available fallback.

        Returns the new model name, or None when no other model is available (the active model is kept).
        """
        self._cooldowns.mark(self.model, DAILY_COOLDOWN_SECONDS if daily_quota else SHORT_COOLDOWN_SECONDS)
        for name in self.models:
            if name != self.model and self._cooldowns.available(name):
                logger.warning("Gemini model %s out of quota, switching to %s", self.model, name)
                self.model = name
                return name
        return None

    def set_attempt_hook(self, hook: Optional[Callable[[str], None]]) -> None:
        """Called with the model name before EVERY HTTP attempt (retries included); may raise to stop
        (the daily budget raises QuotaExhausted). None detaches it."""
        self._attempt_hook = hook

    def set_retry_listener(self, listener: Optional[RetryListener]) -> None:
        """Called on every retry with {"attempt", "code", "status", "delay_s"} (None detaches it)."""
        self._retry_listener = listener

    def _notify_retry(self, attempt: int, error: LLMError, delay: float) -> None:
        if self._retry_listener is None:
            return
        try:
            self._retry_listener({"attempt": attempt, "code": error.code, "status": error.status, "delay_s": delay})
        except Exception:  # a broken listener must never break the call
            logger.exception("retry listener failed")

    def generate(
        self,
        contents: Sequence[types.Content],
        tools: Sequence[types.Tool],
        system_instruction: str,
    ) -> LLMResponse:
        return self._call(contents, self._config(tools, system_instruction))

    def generate_json(
        self,
        contents: Sequence[types.Content],
        system_instruction: str,
        response_schema: Dict[str, Any],
    ) -> LLMResponse:
        """Structured output: the reply text is JSON matching `response_schema` (a JSON Schema dict)."""
        kwargs: Dict[str, Any] = dict(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_json_schema=response_schema,
        )
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        return self._call(contents, types.GenerateContentConfig(**kwargs))

    def _call(self, contents: Sequence[types.Content], config: types.GenerateContentConfig) -> LLMResponse:
        last: Optional[LLMError] = None
        for attempt in range(self._max_retries + 1):
            if self._attempt_hook is not None:
                self._attempt_hook(self.model)  # budget check: raises before any request is sent
            self._throttle()
            try:
                resp = self._client.models.generate_content(
                    model=self.model, contents=list(contents), config=config
                )
                candidate = resp.candidates[0] if resp.candidates else None
                if candidate is None or candidate.content is None or not candidate.content.parts:
                    reason = getattr(getattr(candidate, "finish_reason", None), "name", None)
                    last = LLMError("LLM_UNAVAILABLE", f"Gemini returned an empty response (finish_reason={reason}).")
                else:
                    return self._to_response(resp, candidate)
            except errors.APIError as exc:
                status = exc.code
                text = self._safe(str(getattr(exc, "message", "") or exc))
                if status == 429 and self._is_daily_quota(exc):
                    # daily quota: waiting a few seconds cannot help, so fail fast (callers may switch model)
                    raise LLMError("LLM_QUOTA", f"Gemini HTTP 429 (daily quota): {text}", 429, daily_quota=True) from None
                if status in RETRYABLE_STATUS:
                    code = "LLM_QUOTA" if status == 429 else "LLM_UNAVAILABLE"
                    last = LLMError(code, f"Gemini HTTP {status}: {text}", status)
                else:
                    raise LLMError("LLM_ERROR", f"Gemini HTTP {status}: {text}", status) from None
            except (httpx.HTTPError, TimeoutError, ConnectionError) as exc:
                last = LLMError("LLM_UNAVAILABLE", f"Gemini network error: {type(exc).__name__}")
            if attempt < self._max_retries:
                delay = min(4.0 * (2 ** attempt), MAX_BACKOFF_SECONDS)
                logger.warning("Gemini %s, retry %d/%d in %.0fs", last.code, attempt + 1, self._max_retries, delay)
                self._notify_retry(attempt + 1, last, delay)
                self._sleep(delay)
        assert last is not None
        raise last

    @staticmethod
    def _is_daily_quota(exc: Exception) -> bool:
        """Best effort: Gemini's 429 details usually name the quota (e.g. ...PerDay...)."""
        try:
            blob = json.dumps(getattr(exc, "details", None), default=str) + " " + str(getattr(exc, "message", "") or "")
        except (TypeError, ValueError):
            blob = str(exc)
        blob = blob.lower()
        return any(marker in blob for marker in DAILY_QUOTA_MARKERS)

    @staticmethod
    def _to_response(resp: Any, candidate: Any) -> LLMResponse:
        usage_meta = getattr(resp, "usage_metadata", None)
        usage: Dict[str, int] = {}
        if usage_meta is not None:
            for name in ("prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count"):
                value = getattr(usage_meta, name, None)
                if isinstance(value, int):
                    usage[name] = value
        finish = getattr(candidate.finish_reason, "name", None) or (
            str(candidate.finish_reason) if candidate.finish_reason else None
        )
        version = getattr(resp, "model_version", None)
        return LLMResponse.from_content(
            candidate.content, usage=usage, finish_reason=finish,
            model_version=version if isinstance(version, str) else None,
        )
