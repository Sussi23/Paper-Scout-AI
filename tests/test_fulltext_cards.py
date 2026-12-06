"""Phase 4: full text (TEI) fetching/parsing, paper cards with evidence checks, pipeline stages. Offline only."""
from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import uuid
from typing import Any, List

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import types

from backend.agent.extractor import (
    CARD_FIELDS,
    UNVERIFIED_TEXT,
    Extractor,
    _batches,
    verify_quote,
)
from backend.agent.llm import LLMError, LLMResponse
from backend.agent.pipeline import enrich_result, load_texts
from backend.agent.schemas import PaperMetadata
from backend.main import create_app, get_llm_factory, get_research_fn, role_models
from backend.tools.fulltext import (
    DailyCounter,
    FulltextCache,
    FulltextClient,
    FulltextError,
    PaperText,
    Section,
    budget_text,
    fetch_texts,
    parse_tei,
)
from tests.conftest import FAKE_OPENALEX_KEY, make_result, make_selected
from tests.fakes import JsonLLM

TEI = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <teiHeader><profileDesc><abstract><p>We study adaptive feedback in online courses.</p></abstract></profileDesc></teiHeader>
  <text><body>
    <div><head>1 Introduction</head><p>Online learners often drop out.</p><p>Feedback may help them.</p></div>
    <div><head>2 Method</head><p>We ran a randomized trial with 412 students across three universities.</p></div>
    <div><head>3 Results</head><p>Completion rose by 12 percent compared with the static-feedback control group.</p></div>
    <div><head>4 Limitations</head><p>The sample covered only engineering courses.</p></div>
  </body></text>
</TEI>"""

ABSTRACT = ("This paper proposes an adaptive learning system that personalises exercises using knowledge tracing. "
            "In a study with 200 students, test scores improved by 15% compared with a fixed curriculum. "
            "The evaluation was limited to one secondary school.")


def paper(pid: str, abstract: str = ABSTRACT, has_fulltext=None) -> PaperMetadata:
    return PaperMetadata(paper_id=pid, title="Paper " + pid, source_url="https://openalex.org/" + pid,
                         abstract=abstract, has_fulltext=has_fulltext)


# ----- TEI parsing ---------------------------------------------------------------------------------
def test_parse_tei_sections_and_kinds():
    sections = parse_tei(TEI.encode())
    assert [(s.head, s.kind) for s in sections] == [
        ("Abstract", "abstract"), ("1 Introduction", "introduction"), ("2 Method", "method"),
        ("3 Results", "results"), ("4 Limitations", "discussion"),
    ]
    assert sections[1].text == "Online learners often drop out. Feedback may help them."


def test_parse_tei_rejects_entity_expansion_and_garbage():
    bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><x>&b;</x>'
    for data in (bomb, b"not xml", b""):
        with pytest.raises(FulltextError) as info:
            parse_tei(data)
        assert info.value.code == "parse_error"


def test_budget_text_caps_and_gives_each_kind_its_share():
    sections = [Section("Intro", "introduction", "i" * 50000), Section("Method", "method", "m" * 50000),
                Section("Results", "results", "r" * 50000)]
    text = budget_text(sections, 12000)
    assert len(text) <= 12000
    assert text.count("m") >= 3000 and text.count("r") >= 3000  # a long intro cannot eat the method budget
    short = budget_text([Section("Intro", "introduction", "short intro"), Section("Method", "method", "x" * 30000)], 5000)
    assert "short intro" in short and len(short) <= 5000 and short.count("x") > 4000  # leftovers redistributed


# ----- download client ------------------------------------------------------------------------------
def _client(handler) -> FulltextClient:
    return FulltextClient(FAKE_OPENALEX_KEY, transport=httpx.MockTransport(handler))


def test_client_fetches_gzip_tei_with_key_param():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"], seen["key"] = request.url.path, request.url.params.get("api_key")
        return httpx.Response(200, content=gzip.compress(TEI.encode()),
                              headers={"Content-Type": "application/xml", "Content-Encoding": "gzip"})

    data = _client(handler).fetch_tei("W123")
    assert parse_tei(data)[2].head == "2 Method"
    assert seen == {"path": "/works/W123.grobid-xml", "key": FAKE_OPENALEX_KEY}


@pytest.mark.parametrize("status,code", [(404, "not_found"), (401, "auth"), (429, "rate_limited"), (500, "http_500")])
def test_client_maps_status_codes(status, code):
    with pytest.raises(FulltextError) as info:
        _client(lambda r: httpx.Response(status, text="nope")).fetch_tei("W1")
    assert info.value.code == code


def test_client_network_error_never_exposes_url_or_key():
    def handler(request):
        raise httpx.ConnectError(f"failed to connect to {request.url}", request=request)

    with pytest.raises(FulltextError) as info:
        _client(handler).fetch_tei("W1")
    assert info.value.code == "network"
    assert FAKE_OPENALEX_KEY not in str(info.value) and info.value.__cause__ is None
    assert info.value.__suppress_context__  # raised `from None`: traceback does not chain the httpx error


def test_client_rejects_bad_ids_without_request():
    with pytest.raises(FulltextError) as info:
        _client(lambda r: pytest.fail("no request expected")).fetch_tei("../W1")
    assert info.value.code == "invalid_id"


# ----- fetch_texts: limits, cache, fallbacks ----------------------------------------------------------
def _fetch(papers, client, **kw):
    args = dict(enabled=True, client=client, max_per_run=10, daily_limit=100, chars_per_paper=12000,
                cache=FulltextCache(), daily=DailyCounter())
    args.update(kw)
    return fetch_texts(papers, **args)


def test_disabled_uses_abstracts():
    texts, stats = _fetch([paper("W1"), paper("W2", abstract=None)], None, enabled=False)
    assert texts["W1"].source == "abstract" and texts["W1"].reason == "disabled"
    assert texts["W2"].source == "none" and texts["W2"].text == ""
    assert stats.enabled is False and stats.reasons == {"disabled": 2} and stats.attempted == 0


def test_limits_cache_and_fallback_reasons():
    calls: List[str] = []

    def handler(request):
        pid = request.url.path.split("/")[-1].split(".")[0]
        calls.append(pid)
        if pid == "W3":
            return httpx.Response(404)
        return httpx.Response(200, content=TEI.encode())

    client, cache, daily = _client(handler), FulltextCache(), DailyCounter()
    papers = [paper("W1", has_fulltext=True), paper("W2", has_fulltext=False), paper("W3", has_fulltext=True),
              paper("W4", has_fulltext=True), paper("W5", has_fulltext=True)]
    texts, stats = _fetch(papers, client, max_per_run=3, cache=cache, daily=daily)
    assert texts["W1"].source == "fulltext" and "[2 Method]" in texts["W1"].text
    assert texts["W2"].reason == "no_fulltext"
    assert texts["W3"].source == "abstract" and texts["W3"].reason == "not_found"
    assert texts["W4"].source == "fulltext"
    assert texts["W5"].reason == "run_limit"
    assert stats.attempted == 3 and stats.fetched == 2 and calls == ["W1", "W3", "W4"]

    texts2, stats2 = _fetch(papers[:3], client, cache=cache, daily=daily)
    assert calls == ["W1", "W3", "W4"]  # W1 from cache, W3's 404 cached: no new download
    assert stats2.cached == 1 and texts2["W3"].reason == "not_found"

    texts3, stats3 = _fetch([paper("W9", has_fulltext=True)], client, daily_limit=3, cache=cache, daily=daily)
    assert texts3["W9"].reason == "daily_limit" and stats3.attempted == 0


def test_daily_counter_resets_each_utc_day():
    now = [dt.datetime(2026, 12, 6, 23, 0, tzinfo=dt.timezone.utc)]
    counter = DailyCounter(clock=lambda: now[0])
    assert counter.try_consume(1) and not counter.try_consume(1)
    now[0] += dt.timedelta(hours=2)
    assert counter.try_consume(1)


# ----- evidence checks --------------------------------------------------------------------------------
SOURCE = "We ran a randomized   trial with 412 Students across three universities. Completion rose by 12 percent."


@pytest.mark.parametrize("quote", [
    "we ran a randomized trial with 412 students",
    "“We ran a randomized trial with 412 students across three universities.”",
    "We ran a randomized trial ... 412 Students ... Completion rose by 12 percent",
    "randomized trial … three universities",
])
def test_verify_quote_accepts(quote):
    assert verify_quote(quote, SOURCE)


@pytest.mark.parametrize("quote", [
    "We ran a randomized trial with 500 students",  # fabricated number
    "Completion rose by 12 percent ... We ran a randomized trial",  # out of order
    "We ran ... randomized ... trial with ... 412 Students",  # 4 fragments
    "ran ... 412",  # fragments too short
    "", None,
])
def test_verify_quote_rejects(quote):
    assert not verify_quote(quote, SOURCE)


# ----- extractor ----------------------------------------------------------------------------------------
def good_card(pid: str) -> dict:
    return {
        "paper_id": pid,
        "problem": {"text": "Personalising exercises.", "evidence_quote": "personalises exercises using knowledge tracing"},
        "technique": {"text": "Knowledge tracing.", "evidence_quote": "adaptive learning system ... knowledge tracing"},
        "results": {"text": "Scores up 15%.", "evidence_quote": "test scores improved by 15% compared with a fixed curriculum"},
        "compared_against": {"text": "Fixed curriculum.", "evidence_quote": "compared with a fixed curriculum"},
        "data": {"text": "200 students.", "evidence_quote": "INVENTED: 9000 participants"},
        "limitations": {"text": "not_stated"},
    }


def cards_for_prompt(prompt: str) -> dict:
    ids = re.findall(r"=== PAPER (W\d+) ===", prompt)
    return {"cards": [good_card(pid) for pid in ids] + [good_card("W999")]}  # W999 is not in the batch


def test_extractor_batches_verifies_and_drops_unknown_ids():
    papers = [paper(f"W{n}") for n in range(1, 8)] + [paper("W8", abstract=None)]
    texts = {p.paper_id: PaperText(p.paper_id, "abstract" if p.abstract else "none", p.abstract or "", "disabled")
             for p in papers}
    llm = JsonLLM([cards_for_prompt] * 3)
    report = Extractor(llm, "vi").extract(papers, texts)
    assert len(llm.prompts) == 3  # 7 papers with text -> batches of 3, 3, 1; W8 has no text: no call
    assert [c.paper_id for c in report.cards] == [f"W{n}" for n in range(1, 9)]
    card = report.cards[0]
    assert card.results.verified is True and card.results.evidence_quote.startswith("test scores")
    assert card.data.verified is False and card.data.text == UNVERIFIED_TEXT["vi"] and card.data.evidence_quote is None
    assert card.limitations.text == "not_stated" and card.limitations.verified is None
    assert report.unverified_fields == 7 and report.failed_batches == 0
    empty = report.cards[-1]
    assert empty.source == "none" and all(getattr(empty, f).text == "not_stated" for f in CARD_FIELDS)


def test_extractor_batch_size_shrinks_for_long_texts():
    items = [PaperText(f"W{n}", "fulltext", "x" * 9000) for n in range(5)]
    assert [len(b) for b in _batches(items)] == [2, 2, 1]


def test_extractor_degrades_on_errors_and_falls_back_on_quota():
    papers = [paper(f"W{n}") for n in range(1, 7)]
    texts = {p.paper_id: PaperText(p.paper_id, "abstract", p.abstract) for p in papers}
    llm = JsonLLM([LLMError("LLM_HTTP", "boom"), LLMError("LLM_QUOTA", "quota"), cards_for_prompt],
                  models=["fake-extract", "fake-backup"])
    report = Extractor(llm, "en").extract(papers, texts)
    assert report.failed_batches == 1 and report.errors == ["LLM_HTTP"]
    assert report.skipped == ["W1", "W2", "W3"]
    assert [c.paper_id for c in report.cards] == ["W4", "W5", "W6"]  # retried on the backup model
    assert llm.model == "fake-backup"
    assert report.cards[0].data.text == UNVERIFIED_TEXT["en"]

    bad = Extractor(JsonLLM(["not json"]), "en").extract(papers[:2], texts)
    assert bad.errors == ["INVALID_JSON"] and bad.cards == []


# ----- pipeline -------------------------------------------------------------------------------------------
GAPS_REPLY = {"gaps": [
    {"title": "Gap one", "description": "Not tested in primary schools.", "based_on": ["W1", "W2"],
     "search_queries": ["adaptive learning primary school", "knowledge tracing children"]},
    {"title": "Gap two", "description": "No long-term follow-up.", "based_on": ["W1", "W404"],
     "search_queries": ["adaptive learning longitudinal"]},
]}


def selected_with_abstracts(n=3, has_fulltext=None):
    return [make_selected(f"W{i}", f"Paper {i}", abstract=ABSTRACT) for i in range(1, n + 1)]


def test_enrich_result_stages_cards_and_role_counts(settings):
    result = make_result(selected_with_abstracts(), llm_calls_by_role={"searcher": 4})
    llm = JsonLLM([cards_for_prompt, GAPS_REPLY])
    events = []
    out = enrich_result(result, settings=settings, llm_factory=lambda role, s: llm,
                        stage=lambda name, status, **kw: events.append((name, status)))
    assert [(s.name, s.status) for s in out.stages] == [
        ("venues", "done"), ("fulltext", "skipped"), ("cards", "done"), ("gaps", "done")]
    assert ("fulltext", "running") in events and ("cards", "running") in events
    assert [c.paper_id for c in out.cards] == ["W1", "W2", "W3"]
    assert out.fulltext_stats.reasons == {"disabled": 3}
    assert out.llm_calls_by_role == {"searcher": 4, "extractor": 1, "gap_analyst": 1}
    assert [g.gap_id for g in out.gaps] == ["G1", "G2"] and out.gaps[1].based_on == ["W1"]  # W404 dropped
    assert out.gaps_disclaimer.startswith("Đây là suy đoán")
    assert out.selected == result.selected and out.status == result.status  # old fields unchanged
    assert set(load_texts(settings, result.run_id)) == {"W1", "W2", "W3"}


def test_enrich_result_uses_fulltext_and_degrades_when_extractor_breaks(settings):
    sel = [make_selected("W1", "P1", abstract=ABSTRACT)]
    sel[0] = sel[0].model_copy(update={"metadata": sel[0].metadata.model_copy(update={"has_fulltext": True})})
    on = settings.model_copy(update={"fulltext_enabled": True})
    client = _client(lambda r: httpx.Response(200, content=TEI.encode()))

    def broken_factory(role, s):
        raise RuntimeError("no model")

    out = enrich_result(make_result(sel), settings=on, llm_factory=broken_factory, fulltext_client=client)
    assert [(s.name, s.status) for s in out.stages] == [
        ("venues", "done"), ("fulltext", "done"), ("cards", "error"), ("gaps", "skipped")]
    assert out.cards == [] and out.fulltext_stats.fetched == 1 and out.status == "completed"
    assert load_texts(on, out.run_id)["W1"].source == "fulltext"


def test_enrich_result_skips_when_nothing_selected(settings):
    out = enrich_result(make_result([]), settings=settings, llm_factory=lambda r, s: pytest.fail("no LLM"))
    assert [(s.name, s.status) for s in out.stages] == [
        ("venues", "done"), ("fulltext", "skipped"), ("cards", "skipped"), ("gaps", "skipped")]


def test_fulltext_failure_with_key_in_url_is_redacted_everywhere(settings):
    sel = [make_selected("W1", "P1", abstract=ABSTRACT)]
    sel[0] = sel[0].model_copy(update={"metadata": sel[0].metadata.model_copy(update={"has_fulltext": True})})
    on = settings.model_copy(update={"fulltext_enabled": True})

    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    llm = JsonLLM([cards_for_prompt])
    out = enrich_result(make_result(sel), settings=on, llm_factory=lambda r, s: llm, fulltext_client=_client(handler))
    assert out.fulltext_stats.reasons == {"network": 1} and out.cards[0].source == "abstract"
    assert FAKE_OPENALEX_KEY not in out.model_dump_json()
    log = (on.log_dir / f"{out.run_id}.jsonl").read_text(encoding="utf-8")
    assert FAKE_OPENALEX_KEY not in log and "network" in log


def test_role_models_chain(settings):
    s = settings.model_copy(update={"gemini_model": "main", "gemini_fallback_models": ("fb1", "main"),
                                    "extract_model": "ext", "gap_model": None})
    assert role_models("extractor", s) == ["ext", "main", "fb1"]
    assert role_models("gap_analyst", s) == ["main", "fb1"]
    assert role_models("searcher", s) == ["main", "fb1"]


# ----- API: job runs the pipeline; the old endpoint does not ------------------------------------------------
def test_job_result_has_cards_and_old_endpoint_unchanged(settings):
    def fake_run(request, settings=None, **kw):
        if "role_counts" in kw:  # only the job path passes it
            kw["role_counts"]["searcher"] = 2
        return make_result(selected_with_abstracts(2), run_id=uuid.uuid4().hex[:12], request=request)

    llm = JsonLLM([cards_for_prompt, GAPS_REPLY])
    app = create_app(settings)
    app.dependency_overrides[get_research_fn] = lambda: fake_run
    app.dependency_overrides[get_llm_factory] = lambda: (lambda role, s: llm)
    client = TestClient(app)
    body = {"topic": "adaptive learning", "num_papers": 2}
    job = client.post("/api/jobs/research", json=body).json()
    import time

    deadline = time.time() + 5
    while time.time() < deadline:
        state = client.get(f"/api/jobs/{job['job_id']}").json()
        if state["status"] in ("done", "error"):
            break
        time.sleep(0.02)
    assert state["status"] == "done", state
    names = [(e["type"], e["data"].get("name"), e["data"].get("status")) for e in state["events"] if e["type"] == "stage"]
    assert ("stage", "cards", "done") in names
    saved = client.get(f"/api/runs/{state['result_run_id']}").json()
    assert len(saved["cards"]) == 2
    assert saved["llm_calls_by_role"] == {"searcher": 2, "extractor": 1, "gap_analyst": 1}
    assert [s["name"] for s in saved["stages"]] == ["venues", "fulltext", "cards", "gaps"]

    old = client.post("/api/research", json=body).json()  # old endpoint: no pipeline, no extra LLM calls
    assert old["cards"] == [] and old["stages"] == [] and llm.script == []


@pytest.mark.parametrize("num_papers, ceiling, fetched", [(2, 30, 2), (4, 30, 4), (4, 3, 3)])
def test_fulltext_reads_as_many_papers_as_requested(settings, num_papers, ceiling, fetched):
    """Full text is read for num_papers papers (so cards and gaps rest on all of them), capped by the ceiling."""
    from backend.agent.schemas import ResearchRequest
    sel = []
    for i in range(1, 5):
        s = make_selected(f"W{i}", f"P{i}", abstract=ABSTRACT)
        sel.append(s.model_copy(update={"metadata": s.metadata.model_copy(update={"has_fulltext": True})}))
    on = settings.model_copy(update={"fulltext_enabled": True, "max_fulltext_per_run": ceiling})
    client = _client(lambda r: httpx.Response(200, content=TEI.encode()))
    result = make_result(sel, request=ResearchRequest(topic="test topic", num_papers=num_papers))

    def no_llm(role, s):
        raise RuntimeError("no model")

    out = enrich_result(result, settings=on, llm_factory=no_llm, fulltext_client=client)
    assert out.fulltext_stats.fetched == fetched
    assert out.fulltext_stats.reasons.get("run_limit", 0) == 4 - fetched
