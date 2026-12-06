"""Phase 5: research gaps (gap_analyst) and gap verification (gap_verifier). Offline only."""
from __future__ import annotations

import time
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.agent.gaps import DISCLAIMER, GapAnalyst, clean_gaps, compute_verdict, verify_gap
from backend.agent.llm import LLMError
from backend.agent.schemas import CardField, PaperCard, ResearchGap, ScreenedEntry
from backend.main import create_app, get_llm_factory, get_search_factory, load_result, persist_result
from tests.conftest import make_result, make_selected
from tests.fakes import FakeOpenAlex, JsonLLM

W = "W90000000{:02d}".format
ABSTRACT = "An adaptive learning system with knowledge tracing improved test scores of 200 students by 15 percent."


# ----- proposal -----------------------------------------------------------------------------------------
def test_clean_gaps_keeps_only_run_ids_and_caps_at_three():
    raw = [
        {"title": "A", "description": "d", "based_on": ["W1", "W9", "W1"], "search_queries": ["q1", " ", "q2"]},
        {"title": "B", "description": "d", "based_on": ["W404"], "search_queries": ["q"]},  # no valid id: dropped
        {"title": "", "description": "d", "based_on": ["W1"], "search_queries": []},  # no title: dropped
        {"title": "C", "description": "d", "based_on": ["W2"], "search_queries": []},
        {"title": "D", "description": "d", "based_on": ["W2"], "search_queries": ["x"]},
        {"title": "E", "description": "d", "based_on": ["W2"], "search_queries": ["x"]},
        "junk",
    ]
    gaps = clean_gaps(raw, ["W1", "W2"])
    assert [(g.gap_id, g.title) for g in gaps] == [("G1", "A"), ("G2", "C"), ("G3", "D")]
    assert gaps[0].based_on == ["W1"] and gaps[0].search_queries == ["q1", "q2"]
    assert gaps[1].search_queries == ["C"]  # no query given: the title is used
    assert clean_gaps("nope", ["W1"]) == []


def _card(pid, verified_text, unverified_text):
    return PaperCard(
        paper_id=pid, source="abstract",
        problem=CardField(text=verified_text, evidence_quote="q", verified=True),
        technique=CardField(text=unverified_text, verified=False),
        results=CardField(text="not_stated"), compared_against=CardField(text="not_stated"),
        data=CardField(text="not_stated"), limitations=CardField(text="not_stated"),
    )


def test_gap_analyst_uses_only_verified_card_text_and_falls_back_on_quota():
    sel = [make_selected("W1", "P1", abstract=ABSTRACT), make_selected("W2", "P2", abstract=ABSTRACT)]
    result = make_result(sel, cards=[_card("W1", "VERIFIED-CLAIM", "UNVERIFIED-CLAIM")])
    reply = {"gaps": [{"title": "T", "description": "D", "based_on": ["W1", "W2"], "search_queries": ["q"]}]}
    llm = JsonLLM([LLMError("QUOTA_EXHAUSTED", "daily budget"), reply], models=["gap-model", "main-model"])
    report = GapAnalyst(llm).propose(result)
    assert llm.model == "main-model" and len(llm.prompts) == 2  # retried as a new call on the main model
    prompt = llm.prompts[-1]
    assert "VERIFIED-CLAIM" in prompt and "UNVERIFIED-CLAIM" not in prompt
    assert "Abstract: " + ABSTRACT[:50] in prompt  # W2 has no card: its abstract is used
    assert [g.based_on for g in report.gaps] == [["W1", "W2"]]


# ----- verdict and verification -----------------------------------------------------------------------
@pytest.mark.parametrize("counts,verdict", [
    ({"yes": 2, "partly": 0, "no": 5}, "likely_already_studied"),
    ({"yes": 1, "partly": 0, "no": 5}, "partially_studied"),
    ({"yes": 0, "partly": 1, "no": 5}, "partially_studied"),
    ({"yes": 0, "partly": 0, "no": 9}, "not_found_in_openalex"),
    ({}, "not_found_in_openalex"),
])
def test_compute_verdict(counts, verdict):
    assert compute_verdict(counts) == verdict


def gap(**kw):
    base = dict(gap_id="G1", title="Gap title", description="Something missing.", based_on=[W(1)],
                search_queries=["adaptive learning", "learning analytics", "virtual reality education"])
    base.update(kw)
    return ResearchGap(**base)


def judge_all(answers):
    def build(prompt):
        import re

        ids = re.findall(r"--- (W\d+) ---", prompt)
        out = [{"paper_id": pid, "addresses": answers.get(pid, "no"), "reason": "Judged."} for pid in ids]
        return {"judgements": out + [{"paper_id": "W123", "addresses": "yes", "reason": "not a candidate"},
                                     out[0]]}  # unknown id and a duplicate: both ignored
    return build


def test_verify_gap_searches_excludes_run_papers_and_computes_verdict():
    backend = FakeOpenAlex()
    llm = JsonLLM([judge_all({W(9): "yes", W(10): "partly"})])
    result = verify_gap(gap(), llm=llm, backend=backend, exclude_ids=[W(1), W(2), W(3)], searches=2)
    assert [c["query"] for c in backend.calls] == ["adaptive learning", "learning analytics"]  # GAP_VERIFY_SEARCHES
    assert all(c["year_from"] is None for c in backend.calls)
    assert len(llm.prompts) == 1  # one JSON call for all candidates
    prompt = llm.prompts[0]
    assert f"--- {W(1)} ---" not in prompt and f"--- {W(2)} ---" not in prompt  # run's own papers excluded
    assert f"--- {W(4)} ---" not in prompt  # no abstract: cannot be judged
    assert result.counts == {"yes": 1, "partly": 1, "no": result.checked - 2}
    assert result.verdict == "partially_studied"
    assert [(e.paper_id, e.judgement) for e in result.evidence] == [(W(9), "yes"), (W(10), "partly")]
    assert result.evidence[0].title  # metadata from OpenAlex, not from the model


def test_verify_gap_with_no_candidates_skips_llm():
    llm = JsonLLM([])
    result = verify_gap(gap(search_queries=["nothing here"]), llm=llm, backend=FakeOpenAlex(), exclude_ids=[],
                        searches=2)
    assert result.verdict == "not_found_in_openalex" and result.checked == 0 and llm.prompts == []
    assert result.queries == ["nothing here", "Gap title"]  # title used as the second query


# ----- API ----------------------------------------------------------------------------------------------
def saved_run(settings, gaps=2):
    sel = [make_selected(W(1), "P1", abstract=ABSTRACT), make_selected(W(2), "P2", abstract=ABSTRACT)]
    result = make_result(
        sel, run_id=uuid.uuid4().hex[:12],
        screened=[ScreenedEntry(metadata=s.metadata) for s in sel],
        gaps=[gap(gap_id=f"G{i}") for i in range(1, gaps + 1)], gaps_disclaimer=DISCLAIMER["vi"],
    )
    persist_result(settings, result)
    return result.run_id


class Harness:
    def __init__(self, settings, script, **overrides):
        self.settings = settings.model_copy(update={"gap_verify_searches": 2, **overrides})
        self.llm = JsonLLM(script)
        self.backend = FakeOpenAlex()
        self.app = create_app(self.settings)
        self.app.dependency_overrides[get_llm_factory] = lambda: (lambda role, s: self.llm)
        self.app.dependency_overrides[get_search_factory] = lambda: (lambda s: self.backend)
        self.client = TestClient(self.app)

    def verify(self, run_id, gap_id):
        return self.client.post(f"/api/runs/{run_id}/gaps/{gap_id}/verify")

    def wait(self, job_id):
        deadline = time.time() + 5
        while time.time() < deadline:
            state = self.client.get(f"/api/jobs/{job_id}").json()
            if state["status"] in ("done", "error"):
                return state
            time.sleep(0.02)
        raise AssertionError("job did not finish")


def test_verify_endpoint_runs_job_saves_result_and_reuses_it(settings):
    h = Harness(settings, [judge_all({W(9): "yes", W(10): "yes"})])
    run_id = saved_run(h.settings)
    first = h.verify(run_id, "G1")
    assert first.status_code == 200 and first.json()["job_id"]
    state = h.wait(first.json()["job_id"])
    assert state["status"] == "done" and state["result_run_id"] == run_id
    assert any(e["type"] == "gap_verified" and e["data"]["verdict"] == "likely_already_studied" for e in state["events"])

    saved = h.client.get(f"/api/runs/{run_id}").json()
    assert saved["gaps"][0]["verification"]["verdict"] == "likely_already_studied"
    assert saved["gaps"][1]["verification"] is None and saved["gap_verifications_used"] == 1
    assert saved["gaps_disclaimer"] == DISCLAIMER["vi"]

    again = h.verify(run_id, "G1").json()  # already verified: no new LLM/OpenAlex calls
    assert again["status"] == "done" and again["verification"]["verdict"] == "likely_already_studied"
    assert len(h.llm.prompts) == 1 and len(h.backend.calls) == 2
    assert load_result(h.settings, run_id).gap_verifications_used == 1


def test_verify_limit_and_not_found(settings):
    h = Harness(settings, [judge_all({})], max_gap_verifications=1)
    run_id = saved_run(h.settings)
    h.wait(h.verify(run_id, "G1").json()["job_id"])
    limited = h.verify(run_id, "G2")
    assert limited.status_code == 429 and limited.json()["code"] == "GAP_VERIFY_LIMIT"
    assert h.verify(run_id, "G7").json()["code"] == "GAP_NOT_FOUND"
    assert h.verify("abcdefabcdef", "G1").json()["code"] == "RUN_NOT_FOUND"
    assert h.verify(run_id, "X1").status_code == 422


def test_verify_failure_is_a_job_error_and_still_counts(settings):
    h = Harness(settings, [LLMError("LLM_HTTP", "model down")])
    run_id = saved_run(h.settings)
    state = h.wait(h.verify(run_id, "G1").json()["job_id"])
    assert state["status"] == "error" and "LLM_HTTP" in state["error"]
    saved = load_result(h.settings, run_id)
    assert saved.gaps[0].verification is None and saved.gap_verifications_used == 1
