"""Model fallback when the active Gemini model runs out of quota (offline: stub clients and FakeLLM)."""
from __future__ import annotations

import json
from typing import Any, Dict, List

from google.genai import errors, types

from backend.agent.llm import DAILY_COOLDOWN_SECONDS, SHORT_COOLDOWN_SECONDS, GeminiClient, LLMError, ModelCooldowns
from backend.agent.research_agent import run_research
from backend.agent.schemas import ResearchRequest, ResearchResult
from backend.config import load_settings
from scripts.baseline_script import run_baseline
from tests.fakes import FakeLLM, FakeOpenAlex, fc, screen_all, turn

PRIMARY, FB1, FB2 = "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.1-flash-lite"
QUERIES = ["adaptive learning", "learning analytics", "virtual reality education"]
SEARCH1 = turn(fc("search_papers", query="adaptive learning", rationale="Initial query."))
FULL_RUN = [SEARCH1, screen_all("Relevant"), turn(fc("finish_research", reason="Done."))]


def req(**kw: Any) -> ResearchRequest:
    return ResearchRequest(**{**dict(topic="adaptive learning", year_from=2019, year_to=2024, num_papers=3), **kw})


def quota(daily: bool = False) -> LLMError:
    return LLMError("LLM_QUOTA", "Gemini HTTP 429: quota", 429, daily_quota=daily)


def read_log(settings, run_id) -> List[dict]:
    return [json.loads(l) for l in (settings.log_dir / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines()]


class FallbackFakeLLM(FakeLLM):
    """FakeLLM with the GeminiClient fallback surface (`model`, `advance_model`)."""

    def __init__(self, script, models):
        super().__init__(script)
        self.models, self.model, self.daily_flags = list(models), models[0], []

    def advance_model(self, daily_quota: bool = False):
        self.daily_flags.append(daily_quota)
        i = self.models.index(self.model)
        if i + 1 < len(self.models):
            self.model = self.models[i + 1]
            return self.model
        return None


# ----- configuration --------------------------------------------------------------------------------
def test_fallback_models_parsed_from_env():
    env = {"GEMINI_API_KEY": "k", "GEMINI_MODEL": PRIMARY, "OPENALEX_API_KEY": "o"}
    assert load_settings(env_file=None, environ=env).gemini_fallback_models == ()
    s = load_settings(env_file=None, environ={**env, "GEMINI_FALLBACK_MODELS": f" {FB1}, ,{FB2} "})
    assert s.gemini_fallback_models == (FB1, FB2)


# ----- GeminiClient ---------------------------------------------------------------------------------
class _Stub:
    """generate_content stub: `plan` maps model name -> list of outcomes (exceptions or responses)."""

    def __init__(self, plan: Dict[str, list]):
        self.plan, self.calls, self.models = plan, [], self

    def generate_content(self, *, model, contents, config):
        self.calls.append(model)
        queue = self.plan[model]
        out = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(out, Exception):
            raise out
        return out


def _text(text="ok"):
    content = types.Content(role="model", parts=[types.Part(text=text)])
    return types.GenerateContentResponse(candidates=[types.Candidate(content=content, finish_reason=types.FinishReason.STOP)])


def _daily_429():
    return errors.ClientError(429, {"error": {"message": "You exceeded your current quota", "status": "RESOURCE_EXHAUSTED",
                                              "details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})


def _minute_429():
    return errors.ClientError(429, {"error": {"message": "Rate limit", "status": "RESOURCE_EXHAUSTED",
                                              "details": [{"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}]}]}})


def _client(plan, cooldowns=None, fallbacks=(FB1, FB2), clock=None):
    sleeps: List[float] = []
    kw = dict(clock=clock) if clock else {}
    c = GeminiClient("k", PRIMARY, client=_Stub(plan), sleep=sleeps.append, min_interval_seconds=0,
                     fallback_models=fallbacks, cooldowns=cooldowns or ModelCooldowns(), **kw)
    return c, sleeps


def test_models_order_dedup_and_advance():
    c, _ = _client({}, fallbacks=(FB1, PRIMARY, FB2))
    assert c.models == [PRIMARY, FB1, FB2] and c.model == PRIMARY
    assert c.advance_model() == FB1 and c.advance_model() == FB2
    assert c.advance_model() is None and c.model == FB2  # nothing left: keep the last one


def test_no_fallbacks_means_no_switch():
    c, _ = _client({}, fallbacks=())
    assert c.models == [PRIMARY] and c.advance_model() is None and c.model == PRIMARY


def test_daily_quota_fails_fast_without_retries():
    c, sleeps = _client({PRIMARY: [_daily_429()]})
    try:
        c.generate([], [], "s")
        raise AssertionError("expected LLMError")
    except LLMError as exc:
        assert exc.code == "LLM_QUOTA" and exc.daily_quota is True
    assert c._client.calls == [PRIMARY] and sleeps == []


def test_per_minute_quota_is_retried_first():
    c, sleeps = _client({PRIMARY: [_minute_429()]})
    try:
        c.generate([], [], "s")
        raise AssertionError("expected LLMError")
    except LLMError as exc:
        assert exc.code == "LLM_QUOTA" and exc.daily_quota is False
    assert len(c._client.calls) == 4 and sleeps == [4.0, 8.0, 16.0]


def test_cooldown_is_shared_and_expires():
    now = {"t": 0.0}
    clock = lambda: now["t"]  # noqa: E731
    shared = ModelCooldowns(clock=clock)
    first, _ = _client({}, cooldowns=shared, clock=clock)
    first.advance_model(daily_quota=True)  # PRIMARY out of daily quota
    second, _ = _client({}, cooldowns=shared, clock=clock)
    assert second.model == FB1  # a new client (next run) skips the exhausted model
    now["t"] += DAILY_COOLDOWN_SECONDS + 1
    third, _ = _client({}, cooldowns=shared, clock=clock)
    assert third.model == PRIMARY  # tried again after the cooldown
    first.advance_model(daily_quota=False)  # FB1 per-minute exhaustion -> short cooldown only
    now["t"] += SHORT_COOLDOWN_SECONDS + 1
    assert shared.available(FB1)


# ----- agent: restart the run on the next model -------------------------------------------------------
def test_agent_restarts_on_next_model_after_quota(settings):
    llm = FallbackFakeLLM([quota(daily=True)] + FULL_RUN, [PRIMARY, FB1, FB2])
    result = run_research(req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.status == "completed" and result.terminated_by == "model_finish"
    assert result.model == FB1 and result.models_tried == [PRIMARY, FB1]
    assert llm.daily_flags == [True]
    fallback = [e for e in read_log(settings, result.run_id) if e["event"] == "model_fallback"]
    assert len(fallback) == 1 and fallback[0]["data"]["from_model"] == PRIMARY and fallback[0]["data"]["to_model"] == FB1
    assert result.errors == []  # the discarded attempt stays in the log, not in the result


def test_quota_mid_run_discards_the_attempt_and_starts_fresh(settings):
    backend = FakeOpenAlex()
    llm = FallbackFakeLLM([SEARCH1, quota()] + FULL_RUN, [PRIMARY, FB1])
    result = run_research(req(), llm=llm, search_backend=backend, settings=settings)
    assert len(backend.calls) == 2  # the search is redone by the new model
    assert result.searches_used == 1 and len(result.tool_history) == 3  # only the successful attempt
    assert result.models_tried == [PRIMARY, FB1] and result.status == "completed"


def test_all_models_exhausted_ends_with_llm_error(settings):
    llm = FallbackFakeLLM([quota(), quota(), quota()], [PRIMARY, FB1, FB2])
    result = run_research(req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.status == "error" and result.terminated_by == "llm_error"
    assert result.models_tried == [PRIMARY, FB1, FB2] and result.model == FB2


def test_non_quota_errors_do_not_switch_model(settings):
    llm = FallbackFakeLLM([LLMError("LLM_UNAVAILABLE", "Gemini HTTP 503", 503)], [PRIMARY, FB1])
    result = run_research(req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.terminated_by == "llm_error" and result.models_tried == [PRIMARY] and llm.model == PRIMARY


def test_real_client_switches_model_through_run_research(settings):
    stub_plan = {PRIMARY: [_daily_429()], FB1: [_text("thinking aloud")]}
    client, _ = _client(stub_plan)
    result = run_research(req(), llm=client, search_backend=FakeOpenAlex(), settings=settings)
    assert client._client.calls == [PRIMARY, FB1, FB1]  # daily 429 once, then the nudge round on FB1
    assert result.models_tried == [PRIMARY, FB1] and result.terminated_by == "model_text_stop"


def test_old_results_without_models_tried_still_load():
    from pathlib import Path

    raw = (Path(__file__).resolve().parent.parent / "demo" / "sample_result.json").read_text(encoding="utf-8")
    assert ResearchResult.model_validate_json(raw).models_tried == []


# ----- baseline: switch model between independent batch calls ----------------------------------------
def test_baseline_switches_model_and_repeats_the_batch(settings):
    items = [{"paper_id": f"W90000000{n:02d}", "label": "Not Relevant", "reason": "Judged from abstract.", "confidence": "low"}
             for n in (1, 2, 3, 4, 5, 10, 11, 12, 13, 15)]
    llm = FallbackFakeLLM([quota(daily=True), turn(text=json.dumps(items))], [PRIMARY, FB1])
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.terminated_by == "fixed_pipeline" and result.funnel.unscreened == 0
    assert result.models_tried == [PRIMARY, FB1] and result.model == FB1
    guards = [e["data"] for e in read_log(settings, result.run_id) if e["event"] == "guard" and e["data"]["kind"] == "MODEL_FALLBACK"]
    assert guards == [{"kind": "MODEL_FALLBACK", "from_model": PRIMARY, "to_model": FB1, "daily_quota": True}]


def test_baseline_without_fallback_keeps_current_behaviour(settings):
    llm = FallbackFakeLLM([quota()], [PRIMARY])
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.terminated_by == "llm_error" and result.models_tried == [PRIMARY]
