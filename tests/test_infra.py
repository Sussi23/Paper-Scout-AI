"""Phase 1: daily budget, role wrapper, jobs, SSE, polling, rate limit, cache, quota errors (offline)."""
from __future__ import annotations

import datetime as dt
import threading
import time
import uuid
from typing import Any, List

import pytest
from fastapi.testclient import TestClient
from google.genai import errors, types

from backend.agent.budget import LLMBudget, QuotaExhausted
from backend.agent.llm import GeminiClient, ModelCooldowns
from backend.agent.research_agent import run_research
from backend.agent.roles import RoleLLM
from backend.agent.schemas import ResearchRequest
from backend.jobs import JobManager, RateLimiter, ResultCache, cache_key
from backend.main import create_app, get_research_fn
from tests.conftest import make_result, make_selected
from tests.fakes import FakeLLM, FakeOpenAlex, fc, screen_all, turn

UTC = dt.timezone.utc


class Clock:
    def __init__(self, when: dt.datetime) -> None:
        self.now = when

    def __call__(self) -> dt.datetime:
        return self.now


# ----- budget -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("use_zoneinfo", [False, True])
def test_budget_limits_and_pacific_midnight_reset(use_zoneinfo):
    clock = Clock(dt.datetime(2026, 12, 6, 7, 58, tzinfo=UTC))  # 23:58 PST on Dec 5
    b = LLMBudget({"lite": 2}, clock=clock, use_zoneinfo=use_zoneinfo)
    b.check_and_consume("lite", "searcher")
    b.check_and_consume("lite", "planner")
    with pytest.raises(QuotaExhausted) as exc:
        b.check_and_consume("lite", "searcher")
    assert exc.value.code == "QUOTA_EXHAUSTED" and exc.value.reset_at == dt.datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
    for _ in range(5):
        b.check_and_consume("unknown-model")  # no limit configured -> never blocked
    clock.now = dt.datetime(2026, 12, 6, 8, 0, 1, tzinfo=UTC)  # 00:00 PST Dec 6 -> new quota day
    b.check_and_consume("lite")
    assert b.remaining("lite") == 1


def test_budget_reset_follows_daylight_saving():
    b = LLMBudget({}, clock=Clock(dt.datetime(2026, 7, 1, 6, 59, tzinfo=UTC)), use_zoneinfo=False)  # 23:59 PDT
    assert b.pacific_date() == dt.date(2026, 6, 30)
    assert b.next_reset() == dt.datetime(2026, 7, 1, 7, 0, tzinfo=UTC)
    winter = LLMBudget({}, clock=Clock(dt.datetime(2026, 12, 6, 10, 0, tzinfo=UTC)), use_zoneinfo=False)
    assert winter.next_reset() == dt.datetime(2026, 12, 7, 8, 0, tzinfo=UTC)


def test_budget_is_thread_safe_and_reports_usage():
    b = LLMBudget({"m": 20}, clock=Clock(dt.datetime(2026, 12, 6, 12, tzinfo=UTC)))
    ok, blocked = [], []

    def worker():
        try:
            b.check_and_consume("m", "searcher")
            ok.append(1)
        except QuotaExhausted:
            blocked.append(1)

    threads = [threading.Thread(target=worker) for _ in range(50)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert (len(ok), len(blocked)) == (20, 30)
    usage = b.usage()
    assert usage["models"]["m"] == {"used": 20, "limit": 20, "remaining": 0}
    assert usage["timezone"] == "America/Los_Angeles" and usage["by_role"] == {"searcher": 20}


# ----- role wrapper -------------------------------------------------------------------------------------
class _Stub:
    def __init__(self, outcomes):
        self.outcomes, self.models = list(outcomes), self

    def generate_content(self, *, model, contents, config):
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _ok():
    content = types.Content(role="model", parts=[types.Part(text="hi")])
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=content, finish_reason=types.FinishReason.STOP)],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=7, candidates_token_count=2))


def test_role_wrapper_counts_every_http_attempt_and_logs_calls():
    budget = LLMBudget({"m": 10}, clock=Clock(dt.datetime(2026, 12, 6, 12, tzinfo=UTC)))
    inner = GeminiClient("k", "m", client=_Stub([errors.ServerError(503, {"error": {"message": "busy"}}), _ok()]),
                         sleep=lambda s: None, min_interval_seconds=0, cooldowns=ModelCooldowns())
    logged: List[dict] = []
    llm = RoleLLM(inner, "planner", budget, lambda event, step, **data: logged.append({"event": event, **data}))
    llm.generate([], [], "sys")
    assert budget.usage()["models"]["m"]["used"] == 2  # the retry counts too
    assert logged[0]["event"] == "llm_call" and logged[0]["role"] == "planner" and logged[0]["model"] == "m"
    assert logged[0]["status"] == "ok" and logged[0]["usage"]["prompt_token_count"] == 7 and "latency_ms" in logged[0]
    assert llm.counts == {"planner": 1}
    llm.detach()


def test_role_wrapper_without_attempt_hook_counts_per_call():
    budget = LLMBudget({"fake-model": 1})
    llm = RoleLLM(FakeLLM([turn(text="a"), turn(text="b")]), "paper_chat", budget)
    llm.generate([], [], "s")
    with pytest.raises(QuotaExhausted):
        llm.generate([], [], "s")


def _req(**kw):
    return ResearchRequest(**{**dict(topic="adaptive learning", year_from=2019, year_to=2024, num_papers=3), **kw})


def test_agent_run_logs_searcher_calls_and_stops_cleanly_on_quota(settings):
    events: List[dict] = []
    llm = FakeLLM([turn(fc("search_papers", query="adaptive learning", rationale="Initial query.")), turn(text="x")])
    result = run_research(_req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings,
                          on_event=events.append, budget=LLMBudget({"fake-model": 1}))
    assert result.terminated_by == "llm_error" and any("QUOTA_EXHAUSTED" in e for e in result.errors)
    calls = [e for e in events if e["event"] == "llm_call"]
    assert [c["data"]["role"] for c in calls] == ["searcher"] and calls[0]["data"]["status"] == "ok"


def test_budget_exhaustion_triggers_model_fallback(settings):
    from tests.test_model_fallback import FallbackFakeLLM

    script = [turn(fc("search_papers", query="adaptive learning", rationale="Initial query.")),
              turn(fc("search_papers", query="adaptive learning", rationale="Initial query.")),
              screen_all("Relevant"), turn(fc("finish_research", reason="Done."))]
    llm = FallbackFakeLLM(script, ["model-a", "model-b"])
    result = run_research(_req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings,
                          budget=LLMBudget({"model-a": 1}))
    assert result.models_tried == ["model-a", "model-b"] and result.status == "completed"


# ----- jobs -----------------------------------------------------------------------------------------------
def _wait_final(manager: JobManager, job_id: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job.status in ("done", "error"):
            return job
        manager.wait(job_id, 10 ** 9, timeout=0.05)
    raise AssertionError("job did not finish")


def test_job_lifecycle_fifo_and_errors():
    manager, order = JobManager(workers=1), []

    def make(name):
        def fn(ctx):
            ctx.stage("work", "running")
            order.append(name)
            ctx.emit("progress", {"name": name})
            return "abcdef012345"
        return fn

    first, second = manager.submit(make("first")), manager.submit(make("second"))
    assert _wait_final(manager, second.job_id).status == "done"
    assert order == ["first", "second"] and manager.get(first.job_id).result_run_id == "abcdef012345"
    types_ = [e["type"] for e in manager.events_after(first.job_id, 0)[0]]
    assert types_ == ["job_queued", "job_started", "stage", "progress", "job_finished"]

    def boom(ctx):
        raise RuntimeError("secret internal detail")

    failed = _wait_final(manager, manager.submit(boom).job_id)
    assert failed.status == "error" and "secret" not in failed.error


def test_job_events_are_bounded_with_global_indices():
    manager = JobManager(max_events=5)
    job = manager.completed("abcdef012345")
    for i in range(8):
        manager.emit(job.job_id, "tick", {"i": i})
    events, next_index = manager.events_after(job.job_id, 0)
    assert len(events) == 5 and events[0]["index"] == next_index - 5 and next_index == 10
    assert [e["index"] for e in manager.events_after(job.job_id, 8)[0]] == [8, 9]


def test_rate_limiter_and_cache_ttl():
    now = {"t": 0.0}
    limiter = RateLimiter(2, clock=lambda: now["t"])
    assert limiter.hit("a") is None and limiter.hit("a") is None
    assert limiter.hit("a") > 0 and limiter.hit("b") is None
    now["t"] = 3601
    assert limiter.hit("a") is None
    cache = ResultCache(1, clock=lambda: now["t"])
    key = cache_key({"topic": "  Adaptive   LEARNING "}, "m")
    assert key == cache_key({"topic": "adaptive learning"}, "m") != cache_key({"topic": "adaptive learning"}, "other")
    cache.put(key, "run1")
    assert cache.get(key) == "run1"
    now["t"] += 3601
    assert cache.get(key) is None


# ----- API ----------------------------------------------------------------------------------------------
VALID = {"topic": "adaptive learning", "year_from": 2020, "year_to": 2024, "num_papers": 3}


def fake_run(request, settings=None, **kw):
    if kw.get("on_event"):
        kw["on_event"]({"event": "tool_result", "step": 1, "data": {"name": "search_papers", "status": "ok"}})
    return make_result([make_selected("W1", "Paper")], run_id=uuid.uuid4().hex[:12], request=request)


@pytest.fixture
def api(settings):
    app = create_app(settings.model_copy(update={"rate_limit_research_per_hour": 3}))
    app.dependency_overrides[get_research_fn] = lambda: fake_run
    return app, TestClient(app)


def _poll(client, job_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/jobs/{job_id}").json()
        if body["status"] in ("done", "error"):
            return body
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_async_job_polling_with_after(api, settings):
    _, client = api
    start = client.post("/api/jobs/research", json=VALID).json()
    done = _poll(client, start["job_id"])
    assert done["status"] == "done" and done["result_run_id"]
    assert (settings.runs_dir / done["result_run_id"] / "result.json").is_file()
    types_ = [e["type"] for e in done["events"]]
    assert "tool_result" in types_ and types_[-1] == "job_finished"
    later = client.get(f"/api/jobs/{start['job_id']}?after={done['next_event_index'] - 1}").json()
    assert [e["type"] for e in later["events"]] == ["job_finished"]
    assert client.get("/api/jobs/aaaaaaaaaaaa").json()["code"] == "JOB_NOT_FOUND"


def test_sse_replays_events_heartbeats_and_ends(api):
    app, client = api
    app.state.sse_heartbeat_s = 0.05
    release = threading.Event()

    def slow(request, settings=None, **kw):
        release.wait(0.4)
        return fake_run(request, settings=settings, **kw)

    app.dependency_overrides[get_research_fn] = lambda: slow
    job_id = client.post("/api/jobs/research", json=VALID).json()["job_id"]
    with client.stream("GET", f"/api/jobs/{job_id}/events") as resp:
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache" and resp.headers["x-accel-buffering"] == "no"
        text = "".join(resp.iter_text())
    assert ": heartbeat" in text and "event: tool_result" in text and "event: job_finished" in text
    assert text.rstrip().split("\n\n")[-1].startswith("event: end")


def test_rate_limit_per_client_ip(api):
    _, client = api
    for _ in range(3):
        assert client.post("/api/jobs/research", json=VALID | {"topic": f"t {uuid.uuid4().hex}"},
                           headers={"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}).status_code == 200
    blocked = client.post("/api/jobs/research", json=VALID, headers={"X-Forwarded-For": "1.2.3.4"})
    assert blocked.status_code == 429 and blocked.json()["code"] == "RATE_LIMITED" and blocked.json()["retry_after_s"] > 0
    assert client.post("/api/jobs/research", json=VALID, headers={"X-Forwarded-For": "5.6.7.8"}).status_code == 200


def test_cache_hit_returns_a_finished_job(api):
    _, client = api
    first = _poll(client, client.post("/api/jobs/research", json=VALID).json()["job_id"])
    again = client.post("/api/jobs/research", json=VALID | {"topic": "  ADAPTIVE   learning "}).json()
    assert again["status"] == "done" and again["result_run_id"] == first["result_run_id"]
    events = client.get(f"/api/jobs/{again['job_id']}").json()["events"]
    assert events[0]["data"] == {"name": "cache", "status": "hit", "cache_key": events[0]["data"]["cache_key"]}


def test_quota_errors_are_429_not_500_and_usage_endpoint(api):
    app, client = api

    def exhausted(request, settings=None, **kw):
        raise QuotaExhausted("gemini-x", "searcher", dt.datetime(2026, 12, 7, 8, tzinfo=UTC), 450)

    app.dependency_overrides[get_research_fn] = lambda: exhausted
    resp = client.post("/api/research", json=VALID)
    assert resp.status_code == 429 and resp.json()["code"] == "QUOTA_EXHAUSTED"
    assert resp.json()["reset_at"] == "2026-12-07T08:00:00+00:00"
    usage = client.get("/api/usage").json()
    assert set(usage) >= {"timezone", "reset_at", "models", "by_role"}
