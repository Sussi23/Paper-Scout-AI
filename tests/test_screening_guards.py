"""Budget visibility, code-enforced label rules, confidence ranking, year handling, observability and the
full `screened` list (offline: FakeLLM / FakeOpenAlex)."""
from __future__ import annotations

import csv
import datetime as dt
import json
from typing import Any, Dict, List

import pytest
from google.genai import errors, types

from backend.agent.llm import GeminiClient
from backend.agent.research_agent import run_research
from backend.agent.schemas import PaperAssessment, PaperMetadata, RelevanceLabel, ResearchRequest, max_year
from backend.agent.screening_rules import ABSTRACT_REQUIRED, MIN_ABSTRACT_CHARS, enforce_label_rules
from backend.tools.export import export_csv
from scripts.baseline_script import compare, run_baseline
from tests.fakes import FakeLLM, FakeOpenAlex, fc, screen_all, tool_responses, turn

QUERIES = ["adaptive learning", "learning analytics", "virtual reality education"]


def W(n: int) -> str:
    return f"W90000000{n:02d}"


def req(**kw: Any) -> ResearchRequest:
    base: Dict[str, Any] = dict(topic="adaptive learning", year_from=2019, year_to=2024, num_papers=3)
    base.update(kw)
    return ResearchRequest(**base)


def assess(pid: str, label: str, reason: str = "Judged from title and abstract.", **extra: Any) -> Dict[str, Any]:
    return {"paper_id": pid, "label": label, "reason": reason, **extra}


def run(script, settings, request=None, backend=None, llm=None):
    llm = llm or FakeLLM(script)
    result = run_research(request or req(), llm=llm, search_backend=backend or FakeOpenAlex(), settings=settings)
    return result, llm


def read_log(log_dir, run_id) -> List[dict]:
    return [json.loads(l) for l in (log_dir / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines()]


SEARCH1 = turn(fc("search_papers", query="adaptive learning", rationale="Initial query."))


# ----- A1 budget visibility ---------------------------------------------------------------------
def test_progress_carries_budget_in_search_and_screening_results(settings):
    script = [SEARCH1, turn(fc("record_screening", rationale="Screen.", assessments=[assess(W(1), "Relevant")])), turn(text="stop")]
    _, llm = run(script, settings.model_copy(update={"max_model_steps": 3}))
    search_reply = tool_responses(llm.requests[1])[0]
    screening_reply = tool_responses(llm.requests[2])[0]
    for reply in (search_reply, screening_reply):
        assert reply["progress"]["searches_used"] == 1 and reply["progress"]["searches_remaining"] == 2


def test_premature_finish_carries_budget_and_eligible_seeds(settings):
    script = [
        SEARCH1,
        turn(fc("record_screening", rationale="Screen all.", assessments=[
            assess(W(1), "Relevant"), assess(W(2), "Possibly Relevant"), assess(W(3), "Not Relevant"),
            assess(W(4), "Insufficient Information"), assess(W(5), "Not Relevant"),
        ])),
        turn(fc("finish_research", reason="Stop.")),
        turn(fc("finish_research", reason="Confirmed.")),
    ]
    _, llm = run(script, settings)
    reply = tool_responses(llm.requests[3])[0]
    assert reply["code"] == "PREMATURE_FINISH_CONFIRM"
    assert reply["budget"] == {"searches_used": 1, "searches_remaining": 2}
    assert reply["eligible_seeds"] == [W(1), W(2)]
    assert "searches_used 1 of 3" in reply["message"]


def test_used_seed_is_no_longer_eligible(settings):
    script = [
        SEARCH1,
        turn(fc("record_screening", rationale="Screen.", assessments=[
            assess(W(1), "Relevant"), assess(W(2), "Not Relevant"), assess(W(3), "Not Relevant"),
            assess(W(4), "Not Relevant"), assess(W(5), "Not Relevant"),
        ])),
        turn(fc("find_related_papers", seed_paper_id=W(1), rationale="Expand the only Relevant paper.")),
        screen_all("Not Relevant"),
        turn(fc("finish_research", reason="Stop.")),
        turn(fc("finish_research", reason="Confirmed.")),
    ]
    _, llm = run(script, settings)
    reply = tool_responses(llm.requests[5])[0]
    assert reply["code"] == "PREMATURE_FINISH_CONFIRM" and reply["eligible_seeds"] == []
    assert reply["budget"] == {"searches_used": 2, "searches_remaining": 1}


# ----- A2 code-enforced label rule --------------------------------------------------------------
def _paper(abstract):
    return PaperMetadata(paper_id="W1", title="T", source_url="https://x", abstract=abstract)


@pytest.mark.parametrize("abstract", [None, "too short", "x" * (MIN_ABSTRACT_CHARS - 1)])
def test_relevant_without_usable_abstract_is_downgraded(abstract):
    stored, code = enforce_label_rules(_paper(abstract), PaperAssessment(paper_id="W1", label="Relevant", reason="Looks good."))
    assert stored.label == RelevanceLabel.POSSIBLY_RELEVANT and code == ABSTRACT_REQUIRED
    assert stored.reason == "Looks good."


def test_long_abstract_or_other_label_unchanged():
    keep, code = enforce_label_rules(_paper("x" * MIN_ABSTRACT_CHARS), PaperAssessment(paper_id="W1", label="Relevant", reason="Looks good."))
    assert keep.label == RelevanceLabel.RELEVANT and code is None
    other, code = enforce_label_rules(_paper(None), PaperAssessment(paper_id="W1", label="Not Relevant", reason="Off topic."))
    assert other.label == RelevanceLabel.NOT_RELEVANT and code is None


def test_agent_downgrades_and_reports_adjustment(settings):
    script = [SEARCH1, turn(fc("record_screening", rationale="Screen.", assessments=[
        assess(W(4), "Relevant"), assess(W(1), "Relevant"),
    ])), turn(text="stop")]
    result, llm = run(script, settings.model_copy(update={"max_model_steps": 3}))
    reply = tool_responses(llm.requests[2])[0]
    assert reply["adjusted"] == [{"paper_id": W(4), "from": "Relevant", "to": "Possibly Relevant", "code": ABSTRACT_REQUIRED}]
    labels = {e.metadata.paper_id: e.label.value for e in result.screened if e.label}
    assert labels == {W(4): "Possibly Relevant", W(1): "Relevant"}
    guards = [e["data"] for e in read_log(settings.log_dir, result.run_id) if e["event"] == "guard"]
    assert any(g["kind"] == ABSTRACT_REQUIRED and g["paper_id"] == W(4) for g in guards)
    assert result.tool_history[1].metrics.labels_this_step["Possibly Relevant"] == 1


def test_paper_view_flags_use_the_same_threshold(settings):
    _, llm = run([SEARCH1, turn(text="x"), turn(text="y")], settings)
    views = {p["paper_id"]: p for p in tool_responses(llm.requests[1])[0]["new_papers"]}
    assert views[W(4)]["has_abstract"] is False and views[W(4)]["abstract_chars"] == 0
    assert views[W(1)]["has_abstract"] is True and views[W(1)]["abstract_chars"] >= MIN_ABSTRACT_CHARS


def test_baseline_applies_the_same_rule(settings):
    items = [assess(W(n), "Relevant", confidence="high") for n in (1, 2, 3, 4, 5, 10, 11, 12, 13, 15)]
    result = run_baseline(req(num_papers=10), QUERIES, llm=FakeLLM([turn(text=json.dumps(items))]),
                          search_backend=FakeOpenAlex(), settings=settings)
    labels = {e.metadata.paper_id: e.label.value for e in result.screened}
    assert labels[W(4)] == "Possibly Relevant" and labels[W(1)] == "Relevant"
    guards = [e["data"] for e in read_log(settings.log_dir, result.run_id) if e["event"] == "guard"]
    assert [g["paper_id"] for g in guards if g["kind"] == ABSTRACT_REQUIRED] == [W(4)]


# ----- A3 confidence and ranking ----------------------------------------------------------------
def test_confidence_defaults_to_medium_and_is_never_a_rejection(settings):
    assert PaperAssessment(paper_id="W1", label="Relevant", reason="Looks good.").confidence == "medium"
    script = [SEARCH1, turn(fc("record_screening", rationale="Screen.", assessments=[
        assess(W(1), "Relevant"), assess(W(2), "Relevant", confidence="very sure"), assess(W(3), "Relevant", confidence="HIGH"),
    ])), turn(text="stop")]
    result, llm = run(script, settings.model_copy(update={"max_model_steps": 3}))
    reply = tool_responses(llm.requests[2])[0]
    assert reply["rejected"] == [] and len(reply["accepted"]) == 3
    conf = {e.metadata.paper_id: e.confidence for e in result.screened if e.label}
    assert conf == {W(1): "medium", W(2): "medium", W(3): "high"}


def test_selected_ranking_and_csv_confidence(settings, tmp_path):
    script = [
        SEARCH1,
        turn(fc("record_screening", rationale="Screen.", assessments=[
            assess(W(1), "Relevant", confidence="low"), assess(W(2), "Relevant", confidence="high"),
            assess(W(3), "Relevant", confidence="medium"), assess(W(4), "Possibly Relevant", confidence="high"),
            assess(W(5), "Possibly Relevant", confidence="high"),
        ])),
        turn(fc("finish_research", reason="Done.")),
        turn(fc("finish_research", reason="Confirmed: enough for the user.")),
    ]
    result, _ = run(script, settings, request=req(num_papers=5))
    # Relevant by confidence; then Possibly: same confidence, W5 has an abstract so it comes before W4
    assert result.selected_ids == [W(2), W(3), W(1), W(5), W(4)]
    assert [s.confidence for s in result.selected] == ["high", "medium", "low", "high", "high"]
    path = export_csv(result, tmp_path / "r.csv")
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][-2] == "Confidence" and [r[-2] for r in rows[1:]] == ["high", "medium", "low", "high", "high"]
    assert rows[0][-1] == "Paper Type" and {r[-1] for r in rows[1:]} == {"other"}  # not given -> "other"


# ----- A4 years -----------------------------------------------------------------------------------
def test_year_ignored_without_request_range(settings):
    script = [turn(fc("search_papers", query="adaptive learning", year_from=1900, year_to=max_year(), rationale="All."))]
    result, _ = run(script, settings.model_copy(update={"max_model_steps": 1}),
                    request=req(year_from=None, year_to=None), backend=(backend := FakeOpenAlex()))
    assert backend.calls[0]["year_from"] is None and backend.calls[0]["year_to"] is None
    kinds = [e["data"]["kind"] for e in read_log(settings.log_dir, result.run_id) if e["event"] == "guard"]
    assert "YEAR_IGNORED" in kinds and "YEAR_CLAMPED" not in kinds


@pytest.mark.parametrize("year_to", [dt.date.today().year, max_year()])
def test_year_to_from_current_year_is_ignored_without_range(settings, year_to):
    script = [turn(fc("search_papers", query="adaptive learning", year_to=year_to, rationale="Up to now."))]
    result, _ = run(script, settings.model_copy(update={"max_model_steps": 1}),
                    request=req(year_from=None, year_to=None), backend=(backend := FakeOpenAlex()))
    assert backend.calls[0]["year_to"] is None
    guards = [e["data"] for e in read_log(settings.log_dir, result.run_id)
              if e["event"] == "guard" and e["data"]["kind"].startswith("YEAR_")]
    assert guards == [{"kind": "YEAR_IGNORED", "ignored": {"year_to": year_to}}]


def test_earlier_year_to_is_kept_without_range(settings):
    year_to = dt.date.today().year - 1
    script = [turn(fc("search_papers", query="adaptive learning", year_to=year_to, rationale="Older work."))]
    result, _ = run(script, settings.model_copy(update={"max_model_steps": 1}),
                    request=req(year_from=None, year_to=None), backend=(backend := FakeOpenAlex()))
    assert backend.calls[0]["year_to"] == year_to
    assert not [e for e in read_log(settings.log_dir, result.run_id)
                if e["event"] == "guard" and e["data"]["kind"].startswith("YEAR_")]


def test_far_past_year_is_ignored_not_rejected_without_range(settings):
    script = [turn(fc("search_papers", query="adaptive learning", year_from=1800, rationale="All years."))]
    result, _ = run(script, settings.model_copy(update={"max_model_steps": 1}),
                    request=req(year_from=None, year_to=None), backend=(backend := FakeOpenAlex()))
    assert result.tool_history[0].status == "ok" and backend.calls[0]["year_from"] is None


def test_clamping_unchanged_when_request_has_a_range(settings):
    script = [turn(fc("search_papers", query="adaptive learning", year_from=1900, year_to=max_year(), rationale="All."))]
    result, _ = run(script, settings.model_copy(update={"max_model_steps": 1}), backend=(backend := FakeOpenAlex()))
    assert (backend.calls[0]["year_from"], backend.calls[0]["year_to"]) == (2019, 2024)
    kinds = [e["data"]["kind"] for e in read_log(settings.log_dir, result.run_id) if e["event"] == "guard"]
    assert "YEAR_CLAMPED" in kinds and "YEAR_IGNORED" not in kinds


# ----- A5 observability ---------------------------------------------------------------------------
class _Stub:
    def __init__(self, outcomes):
        self.outcomes, self.calls, self.models = list(outcomes), [], self

    def generate_content(self, *, model, contents, config):
        self.calls.append(config)
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _ok(text="hi", version="gemini-x-001"):
    content = types.Content(role="model", parts=[types.Part(text=text)])
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=content, finish_reason=types.FinishReason.STOP)], model_version=version)


def test_retry_listener_called_on_503_and_model_version_captured():
    stub = _Stub([errors.ServerError(503, {"error": {"message": "busy", "status": "UNAVAILABLE"}}), _ok()])
    seen: List[dict] = []
    client = GeminiClient("k", "m", client=stub, sleep=lambda s: None, min_interval_seconds=0)
    client.set_retry_listener(seen.append)
    resp = client.generate([], [], "sys")
    assert seen == [{"attempt": 1, "code": "LLM_UNAVAILABLE", "status": 503, "delay_s": 4.0}]
    assert resp.model_version == "gemini-x-001"


def test_generate_json_requests_structured_output():
    stub = _Stub([_ok('[{"paper_id": "W1"}]')])
    client = GeminiClient("k", "m", client=stub, sleep=lambda s: None, min_interval_seconds=0)
    schema = {"type": "array", "items": {"type": "object"}}
    assert client.generate_json([], "sys", schema).text == '[{"paper_id": "W1"}]'
    cfg = stub.calls[0]
    assert cfg.response_mime_type == "application/json" and cfg.response_json_schema == schema and cfg.tools is None


class _RetryingFakeLLM(FakeLLM):
    """FakeLLM that reports one retry through the listener, like GeminiClient would."""

    def set_retry_listener(self, listener):
        self.listener = listener

    def generate(self, contents, tools, system_instruction):
        if getattr(self, "listener", None) and not self.requests:
            self.listener({"attempt": 1, "code": "LLM_UNAVAILABLE", "status": 503, "delay_s": 4.0})
        return super().generate(contents, tools, system_instruction)


def test_agent_logs_llm_retry_and_model_version(settings):
    llm = _RetryingFakeLLM([SEARCH1], model_version="fake-model-001")
    result, _ = run(None, settings.model_copy(update={"max_model_steps": 1}), llm=llm)
    log = read_log(settings.log_dir, result.run_id)
    retries = [e for e in log if e["event"] == "llm_retry"]
    assert len(retries) == 1 and retries[0]["step"] == 1 and retries[0]["data"]["status"] == 503
    assert [e["data"]["model_version"] for e in log if e["event"] == "model_response"] == ["fake-model-001"]
    assert result.model_version == "fake-model-001"
    assert llm.listener is None  # detached after the run


# ----- A6 full screened list ----------------------------------------------------------------------
def test_screened_contains_every_registry_paper(settings):
    script = [
        SEARCH1,
        turn(fc("record_screening", rationale="Screen one.", assessments=[assess(W(1), "Relevant", confidence="high")])),
        turn(fc("find_related_papers", seed_paper_id=W(1), rationale="Expand.")),
    ]
    result, _ = run(script, settings.model_copy(update={"max_model_steps": 3}))
    ids = [e.metadata.paper_id for e in result.screened]
    assert ids == [W(n) for n in (1, 2, 3, 4, 5, 10, 11, 12)]
    by_id = {e.metadata.paper_id: e for e in result.screened}
    assert (by_id[W(1)].label.value, by_id[W(1)].confidence, by_id[W(1)].found_via) == ("Relevant", "high", "search")
    assert by_id[W(2)].label is None and by_id[W(2)].reason is None and by_id[W(2)].confidence is None
    assert (by_id[W(10)].found_via, by_id[W(10)].found_by_step) == ("related", 3)
    assert by_id[W(1)].metadata.abstract and by_id[W(4)].metadata.abstract is None


# ----- B fair baseline ----------------------------------------------------------------------------
def test_baseline_retries_only_missing_papers_once(settings):
    first = turn(text=json.dumps([assess(W(1), "Relevant"), assess(W(2), "Not Relevant")]))
    second = turn(text=json.dumps([assess(W(3), "Not Relevant")]))
    llm = FakeLLM([first, second])
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert len(llm.requests) == 2  # one batch + exactly one retry
    retry_prompt = llm.requests[1][0].parts[0].text
    assert W(3) in retry_prompt and W(1) not in retry_prompt and W(2) not in retry_prompt
    batch = [e["data"] for e in read_log(settings.log_dir, result.run_id) if e["event"] == "screening_batch"]
    assert batch == [{"papers": 10, "sent": 10, "parsed": 2, "retried": 8, "unscreened": 7, "screened": 3,
                      "raw_chars": len(first.parts[0].text) + len(second.parts[0].text)}]
    assert sum(1 for e in result.screened if e.label is None) == 7
    lines = "\n".join(compare({"label_counts": result.label_counts, "selected_ids": [], "status": "partial",
                               "searches_used": 1, "queries": ["q"], "screened": []}, result))
    assert "unscreened" in lines and " 7" in lines


class _JsonFakeLLM(FakeLLM):
    def generate_json(self, contents, system_instruction, response_schema):
        self.schemas = getattr(self, "schemas", []) + [response_schema]
        return self.generate(contents, [], system_instruction)


def test_baseline_prefers_structured_json_when_available(settings):
    items = [assess(W(n), "Not Relevant", confidence="low") for n in (1, 2, 3, 4, 5, 10, 11, 12, 13, 15)]
    llm = _JsonFakeLLM([turn(text=json.dumps(items))])
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    schema = llm.schemas[0]
    assert schema["items"]["required"] == ["paper_id", "label", "reason", "confidence"]
    assert sum(1 for e in result.screened if e.label is None) == 0
    assert {e.confidence for e in result.screened} == {"low"}


# ----- baseline: JSON-mode fallback and non-fatal retry failure -------------------------------------
from backend.agent.llm import LLMError  # noqa: E402


class _JsonRejectingLLM(FakeLLM):
    """generate_json fails like Gemini does when JSON mode / the schema is not supported."""

    def __init__(self, script, error):
        super().__init__(script)
        self.error, self.json_calls = error, 0

    def generate_json(self, contents, system_instruction, response_schema):
        self.json_calls += 1
        raise self.error


def _guards(settings, run_id, kind):
    return [e["data"] for e in read_log(settings.log_dir, run_id) if e["event"] == "guard" and e["data"]["kind"] == kind]


def test_json_mode_falls_back_to_generate_once_on_http_400(settings):
    first = turn(text=json.dumps([assess(W(1), "Relevant")]))
    llm = _JsonRejectingLLM([first, turn(text="[]")], LLMError("LLM_ERROR", "Gemini HTTP 400: schema not supported", 400))
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert llm.json_calls == 1 and len(llm.requests) == 2  # batch + retry both went through generate()
    assert len(_guards(settings, result.run_id, "JSON_MODE_FALLBACK")) == 1
    assert result.terminated_by == "fixed_pipeline"
    assert {e.metadata.paper_id: e.label.value for e in result.screened if e.label} == {W(1): "Relevant"}


def test_other_json_mode_errors_do_not_fall_back(settings):
    llm = _JsonRejectingLLM([], LLMError("LLM_QUOTA", "Gemini HTTP 429: quota", 429))
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.terminated_by == "llm_error" and llm.requests == []
    assert _guards(settings, result.run_id, "JSON_MODE_FALLBACK") == []


def test_retry_failure_keeps_the_run_and_reports_unscreened(settings):
    first = turn(text=json.dumps([assess(W(1), "Relevant"), assess(W(2), "Not Relevant")]))
    llm = FakeLLM([first, LLMError("LLM_UNAVAILABLE", "Gemini HTTP 503: busy", 503)])
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.terminated_by == "fixed_pipeline"  # not llm_error, so main() saves it
    assert result.status == "partial" and result.label_counts["Relevant"] == 1
    saved = result.model_dump(mode="json")
    assert saved["funnel"]["unscreened"] == 8 and saved["funnel"]["unique_found"] == 10
    assert sum(1 for e in saved["screened"] if e["label"] is None) == 8
    assert any("left unscreened" in e for e in result.errors)
    retry_guard = _guards(settings, result.run_id, "RETRY_FAILED")
    assert len(retry_guard) == 1 and retry_guard[0]["unscreened"] == 8 and retry_guard[0]["status"] == 503
    rows = {line.split()[0]: line for line in compare(
        {"label_counts": result.label_counts, "selected_ids": [], "status": "partial", "searches_used": 1,
         "queries": ["q"], "screened": []}, result)[1:]}
    assert rows["unscreened"].split()[-1] == "8"


def test_first_pass_failure_keeps_current_behaviour(settings):
    llm = FakeLLM([LLMError("LLM_UNAVAILABLE", "Gemini HTTP 503: busy", 503)])
    result = run_baseline(req(), QUERIES, llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert result.terminated_by == "llm_error"  # main() skips saving such a run
    assert result.funnel.unscreened == 10 and result.funnel.screened == 0
    assert _guards(settings, result.run_id, "RETRY_FAILED") == []
