"""Phase 6: paper chat (role paper_chat) - tool loop, limits, source_refs checks, endpoint. Offline only."""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from backend import main as main_mod
from backend.agent.llm import LLMError
from backend.agent.paper_chat import MAX_LISTED_PAPERS, MAX_LISTED_TITLE, MAX_STEPS, NO_ANSWER, ChatContext, PaperChat
from backend.agent.pipeline import save_texts
from backend.agent.schemas import ScreenedEntry
from backend.main import create_app, get_llm_factory, get_search_factory, persist_result
from backend.tools.fulltext import PaperText
from tests.conftest import make_result, make_selected
from tests.fakes import FakeLLM, FakeOpenAlex, fc, tool_responses, turn

W = "W90000000{:02d}".format
ABSTRACT = "We evaluate an adaptive tutoring system with 300 students and report a 10 percent gain in scores."


def ctx(language="en", texts=None):
    focus = make_selected(W(1), "Focus paper", abstract=ABSTRACT).metadata
    other = make_selected(W(2), "Other paper", abstract="Another abstract about learning analytics dashboards.").metadata
    return ChatContext(focus=focus, run_papers={W(1): focus, W(2): other}, texts=texts or {}, cards={},
                       language=language)


def answer(text="The paper reports a 10 percent gain.", refs=None):
    return turn(fc("answer", text=text, source_refs=refs if refs is not None else [W(1)]))


def test_reads_text_answers_and_drops_unseen_refs():
    first = turn(fc("get_paper_text"))
    llm = FakeLLM([first, answer(refs=[W(1), "W77777", "https://openalex.org/" + W(1)])])
    texts = {W(1): PaperText(W(1), "fulltext", "[Results]\nScores rose by 10 percent.", None, ["Results"])}
    reply = PaperChat(llm, FakeOpenAlex()).ask(ctx(texts=texts), "What did they find?")
    assert reply.answer == "The paper reports a 10 percent gain." and reply.steps == 2
    assert [r["paper_id"] for r in reply.source_refs] == [W(1)]  # duplicate URL form merged
    assert reply.source_refs[0]["title"] == "Focus paper" and reply.source_refs[0]["in_run"] is True
    assert reply.dropped_refs == ["W77777"]
    assert llm.requests[1][1] is first  # model Content appended unchanged (thought signatures)
    tool_result = tool_responses(llm.requests[1])[0]
    assert tool_result["source"] == "fulltext" and "10 percent" in tool_result["text"]


def test_openalex_calls_capped_and_results_become_valid_refs():
    backend = FakeOpenAlex()
    llm = FakeLLM([
        turn(fc("get_references"), fc("get_citing_papers")),
        turn(fc("get_references")),  # repeated: served from cache, no third request
        answer(refs=[W(1), W(10), W(13)]),
    ])
    reply = PaperChat(llm, backend).ask(ctx(), "What does it build on?")
    assert reply.openalex_calls == 2 and [c["op"] for c in backend.calls] == ["references", "citing"]
    refs = {r["paper_id"]: r for r in reply.source_refs}
    assert set(refs) == {W(1), W(10)} and refs[W(10)]["in_run"] is False  # W13 never shown: dropped
    assert reply.dropped_refs == [W(13)]


def test_compare_with_only_accepts_run_papers():
    llm = FakeLLM([turn(fc("compare_with", paper_id="W55555"), fc("compare_with", paper_id=W(2))),
                   answer(refs=[W(2)])])
    reply = PaperChat(llm, FakeOpenAlex()).ask(ctx(), "How does it differ from the other one?")
    results = tool_responses(llm.requests[1])
    assert results[0]["code"] == "UNKNOWN_PAPER_ID" and results[1]["paper_id"] == W(2)
    assert [r["paper_id"] for r in reply.source_refs] == [W(2)]


def test_step_cap_offers_only_answer_on_last_step_then_gives_up():
    llm = FakeLLM([turn(fc("get_paper_text"))] * (MAX_STEPS - 1) + [turn(text="")])
    reply = PaperChat(llm, FakeOpenAlex()).ask(ctx(language="vi"), "?")
    last_tools = llm.tools_seen[MAX_STEPS - 1][0].function_declarations
    assert [d.name for d in last_tools] == ["answer"]
    assert len(llm.tools_seen[0][0].function_declarations) == 5
    assert reply.answer == NO_ANSWER["vi"] and reply.steps == MAX_STEPS and len(llm.requests) == MAX_STEPS


def test_history_last_four_in_first_message():
    llm = FakeLLM([answer()])
    history = [{"question": f"q{i}", "answer": f"a{i}"} for i in range(6)]
    PaperChat(llm, FakeOpenAlex()).ask(ctx(), "new question", history)
    first = llm.requests[0][0].parts[0].text
    assert "Q: q1" not in first and "Q: q2" in first and "Q: q5" in first and "User question: new question" in first


def test_first_message_lists_other_papers_with_titles_then_ids_only():
    llm = FakeLLM([answer()])
    PaperChat(llm, FakeOpenAlex()).ask(ctx(), "compare with the dashboards paper")
    first = llm.requests[0][0].parts[0].text
    assert f"- {W(2)} - Other paper (" in first and f"- {W(1)} -" not in first

    many = ctx()
    for i in range(3, 3 + MAX_LISTED_PAPERS + 2):
        many.run_papers[W(i)] = make_selected(W(i), f"Paper {i} " + "x" * 200).metadata
    llm = FakeLLM([answer()])
    PaperChat(llm, FakeOpenAlex()).ask(many, "q")
    first = llm.requests[0][0].parts[0].text
    listed = [line for line in first.splitlines() if line.startswith("- W")]
    assert len(listed) == MAX_LISTED_PAPERS and all(len(line) < MAX_LISTED_TITLE + 40 for line in listed)
    last_two = [W(i) for i in range(MAX_LISTED_PAPERS + 2, MAX_LISTED_PAPERS + 4)]
    assert f"- more, ids only: {', '.join(last_two)}" in first


class FallbackLLM(FakeLLM):
    models = ["chat-a", "chat-b"]

    def advance_model(self, daily_quota=False):
        if self.model == "chat-a":
            self.model = "chat-b"
            return "chat-b"
        return None


def test_quota_restarts_question_on_next_model_without_new_openalex_calls():
    backend = FakeOpenAlex()
    llm = FallbackLLM([turn(fc("get_references")), LLMError("LLM_QUOTA", "quota"),
                       turn(fc("get_references")), answer(refs=[W(10)])])
    llm.model = "chat-a"
    reply = PaperChat(llm, backend).ask(ctx(), "refs?")
    assert reply.models_tried == ["chat-a", "chat-b"] and [r["paper_id"] for r in reply.source_refs] == [W(10)]
    assert len(backend.calls) == 1  # cached across the restart
    assert len(llm.requests[2]) == 1  # the restart is a brand-new conversation


# ----- endpoint -------------------------------------------------------------------------------------------
def saved_run(settings):
    sel = [make_selected(W(1), "Focus paper", abstract=ABSTRACT), make_selected(W(2), "Other", abstract=ABSTRACT)]
    extra = make_selected(W(3), "Screened only", abstract=ABSTRACT).metadata
    result = make_result(sel, run_id=uuid.uuid4().hex[:12],
                         screened=[ScreenedEntry(metadata=s.metadata) for s in sel] + [ScreenedEntry(metadata=extra)])
    persist_result(settings, result)
    return result.run_id


class Harness:
    def __init__(self, settings, script, **overrides):
        self.settings = settings.model_copy(update=overrides)
        self.llm = FakeLLM(script)
        self.backend = FakeOpenAlex()
        self.app = create_app(self.settings)
        self.app.dependency_overrides[get_llm_factory] = lambda: (lambda role, s: self.llm)
        self.app.dependency_overrides[get_search_factory] = lambda: (lambda s: self.backend)
        self.client = TestClient(self.app)

    def ask(self, run_id, paper_id, question="What is it about?", **extra):
        return self.client.post(f"/api/runs/{run_id}/papers/{paper_id}/chat", json={"question": question, **extra})


def test_endpoint_answers_uses_saved_text_and_keeps_history(settings):
    h = Harness(settings, [turn(fc("get_paper_text")), answer("First answer.", [W(1)]), answer("Second.", [W(1)]),
                          answer("Other session.", [W(1)])],
                max_paper_questions=2)
    run_id = saved_run(h.settings)
    save_texts(h.settings, run_id, {W(1): PaperText(W(1), "fulltext", "FULLTEXT-MARKER body", None, [])})
    first = h.ask(run_id, W(1))
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["answer"] == "First answer." and body["source_refs"][0]["paper_id"] == W(1)
    assert body["questions_left_paper"] == 1 and body["questions_left_run"] == 19
    assert "FULLTEXT-MARKER" in tool_responses(h.llm.requests[1])[0]["text"]

    second = h.ask(run_id, W(1), "And the limits?").json()
    assert second["answer"] == "Second." and second["questions_left_paper"] == 0
    assert "Q: What is it about?\nA: First answer." in h.llm.requests[2][0].parts[0].text

    third = h.ask(run_id, W(1), "More?")
    assert third.status_code == 429 and third.json()["code"] == "PAPER_QUESTION_LIMIT"
    other_session = h.ask(run_id, W(1), "Hi", session_id="abcdefabcdef")  # limits are per session
    assert other_session.status_code == 200 and other_session.json()["questions_left_paper"] == 1
    assert "Q: What is it about?" not in h.llm.requests[-1][0].parts[0].text  # history is per session too


def test_endpoint_run_limit_and_errors(settings, monkeypatch):
    monkeypatch.setattr(main_mod, "MAX_PAPER_QUESTIONS_PER_RUN", 2)
    h = Harness(settings, [answer(), answer(), LLMError("LLM_HTTP", "down")])
    run_id = saved_run(h.settings)
    assert h.ask(run_id, W(1)).status_code == 200
    assert h.ask(run_id, W(3)).status_code == 200  # screened-only papers can be discussed too
    limited = h.ask(run_id, W(2))
    assert limited.status_code == 429 and limited.json()["code"] == "RUN_QUESTION_LIMIT"
    assert h.ask(run_id, "W99999").json()["code"] == "PAPER_NOT_IN_RUN"
    assert h.ask(run_id, "X1").status_code == 422
    assert h.ask("abcdefabcdef", W(1)).json()["code"] == "RUN_NOT_FOUND"
    assert h.ask(run_id, W(1), "").status_code == 422


def test_endpoint_llm_failure_is_503(settings):
    h = Harness(settings, [LLMError("LLM_HTTP", "down")])
    run_id = saved_run(h.settings)
    resp = h.ask(run_id, W(1))
    assert resp.status_code == 503 and resp.json()["code"] == "LLM_UNAVAILABLE"


def test_disabled_when_max_paper_questions_zero(settings):
    h = Harness(settings, [], max_paper_questions=0)
    assert h.ask(saved_run(h.settings), W(1)).json()["code"] == "PAPER_QUESTION_LIMIT"
