"""The agent loop: Gemini decides what to do, this code executes, validates and decides the outcome."""
from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any, Dict, List, Optional

from google.genai import types

from backend.agent.budget import LLMBudget, shared_budget
from backend.agent.instructions import build_system_instruction, load_criteria, task_message
from backend.agent.roles import RoleLLM
from backend.agent.llm import GeminiClient, LLMClient, LLMError
from backend.agent.run_logger import EventCallback, RunLogger
from backend.agent.schemas import (
    Funnel,
    RelevanceLabel,
    ResearchRequest,
    ResearchResult,
    ResultGroups,
    ScreenedEntry,
    ScreenedPaper,
    SelectedPaper,
)
from backend.agent.state import RunState
from backend.agent.tool_registry import ToolRegistry
from backend.config import Settings, load_settings
from backend.tools.rankings import UNRANKED, Rankings, load_rankings
from backend.tools.search import OpenAlexClient, SearchBackend

logger = logging.getLogger(__name__)

MAX_SCREENING_REJECTIONS = 2  # circuit breaker: consecutive record_screening calls with 0 accepted

NUDGE_TEXT = (
    "You answered without calling a tool. Either continue (search_papers / find_related_papers / "
    "record_screening) or call finish_research if you are done."
)

_MESSAGES = {
    "vi": {
        "completed": "Đã tìm đủ {relevant}/{target} bài Relevant sau {searches} lượt tìm.",
        "completed_over": "Đã tìm đủ: {relevant} bài Relevant (mục tiêu {target}) sau {searches} lượt tìm; hiển thị {target} bài.",
        "partial": "Chỉ tìm được {relevant}/{target} bài Relevant sau {searches} lượt tìm (có {possibly} bài Possibly Relevant).",
        "no_search": "Không có lượt tìm nào thành công, chưa có kết quả nào.",
        "llm": "Gemini gặp sự cố ({detail}); đã dừng sớm. Hiện có {relevant}/{target} bài Relevant.",
        "screening": "Đã dừng: model gửi kết quả sàng lọc không hợp lệ {n} lần liên tiếp (không bài nào được ghi nhận). "
                     "Hiện có {relevant}/{target} bài Relevant.",
    },
    "en": {
        "completed": "Found {relevant}/{target} Relevant papers after {searches} searches.",
        "completed_over": "Target met: {relevant} Relevant papers found (target {target}) after {searches} searches; showing {target}.",
        "partial": "Only {relevant}/{target} Relevant papers found after {searches} searches ({possibly} Possibly Relevant).",
        "no_search": "No search succeeded, so there are no results.",
        "llm": "Gemini failed ({detail}); stopped early. Currently {relevant}/{target} Relevant papers.",
        "screening": "Stopped: the model sent invalid screening results {n} times in a row (no paper was accepted). "
                     "Currently {relevant}/{target} Relevant papers.",
    },
}


def build_screened_papers(state: RunState, selected_ids: List[str]) -> List[ScreenedPaper]:
    """Every registry paper in discovery order. Bibliographic fields come verbatim from the registry;
    only label and reason come from the model's (validated) assessments. No abstract, to keep it light."""
    chosen = set(selected_ids)
    papers = []
    for pid, meta in state.registry.items():
        assessment = state.assessments.get(pid)
        origin = state.origins.get(pid)
        papers.append(ScreenedPaper(
            paper_id=meta.paper_id,
            title=meta.title,
            authors=list(meta.authors),
            year=meta.year,
            doi=meta.doi,
            source_url=meta.source_url,
            has_abstract=meta.abstract is not None,
            label=assessment.label if assessment else None,
            reason=assessment.reason if assessment else None,
            selected=pid in chosen,
            found_at_step=origin.step if origin else 0,
            found_by_tool=origin.tool if origin else "",
            found_via=origin.via if origin else "",
        ))
    return papers


def build_screened(state: RunState, rankings: Optional[Rankings] = None) -> List[ScreenedEntry]:
    """Every registry paper with full metadata (incl. abstract), screened or not, in discovery order."""
    rankings = rankings or Rankings.disabled()
    entries = []
    for pid, meta in state.registry.items():
        assessment = state.assessments.get(pid)
        origin = state.origins.get(pid)
        entries.append(ScreenedEntry(
            metadata=meta,
            label=assessment.label if assessment else None,
            reason=assessment.reason if assessment else None,
            confidence=assessment.confidence if assessment else None,
            found_by_step=origin.step if origin else 0,
            found_via="related" if origin and origin.tool == "find_related_papers" else "search",
            paper_type=assessment.paper_type if assessment else None,
            ranking=rankings.lookup(meta),
        ))
    return entries


def build_groups(selected: List[SelectedPaper]) -> ResultGroups:
    """Group the selected paper ids by paper type, venue type and SJR quartile (code only, order kept)."""
    groups = ResultGroups()
    for item in selected:
        pid = item.metadata.paper_id
        quartile = item.ranking.sjr_quartile if item.ranking and item.ranking.sjr_quartile else UNRANKED
        groups.by_type.setdefault(item.paper_type, []).append(pid)
        groups.by_venue_type.setdefault(item.metadata.venue_type or "unknown", []).append(pid)
        groups.by_quartile.setdefault(quartile, []).append(pid)
    return groups


def build_funnel(state: RunState, selected_ids: List[str]) -> Funnel:
    """Funnel totals from the RunState counters (successful searches only)."""
    totals = state.search_totals
    screened = sum(1 for pid in state.registry if pid in state.assessments)
    return Funnel(
        returned=totals.returned,
        dropped_invalid=totals.dropped_invalid,
        dropped_year=totals.dropped_year,
        dropped_duplicate=totals.dropped_duplicate,
        unique_found=len(state.registry),
        screened=screened,
        selected=len(selected_ids),
        unscreened=len(state.registry) - screened,
    )


def build_result(
    state: RunState, model: str, finished_at: Optional[dt.datetime] = None, rankings: Optional[Rankings] = None
) -> ResearchResult:
    """Compute the final result. Status and metadata come from code and the registry, not the model."""
    rankings = rankings or Rankings.disabled()
    request = state.request
    counts = state.label_counts()
    relevant = counts[RelevanceLabel.RELEVANT.value]
    possibly = counts[RelevanceLabel.POSSIBLY_RELEVANT.value]
    ids = state.selected_ids()
    selected = [
        SelectedPaper(
            metadata=state.registry[pid],
            label=state.assessments[pid].label,
            reason=state.assessments[pid].reason,
            confidence=state.assessments[pid].confidence,
            paper_type=state.assessments[pid].paper_type,
            ranking=rankings.lookup(state.registry[pid]),
        )
        for pid in ids
    ]
    msgs = _MESSAGES[request.language]
    fmt = dict(relevant=relevant, target=request.num_papers, searches=state.searches_used, possibly=possibly)
    llm_failed = state.terminated_by == "llm_error"
    if state.terminated_by == "screening_rejected":
        status = "partial" if ids else "error"
        message = msgs["screening"].format(n=MAX_SCREENING_REJECTIONS, **fmt)
    elif llm_failed:
        status = "error"
        message = msgs["llm"].format(detail=state.errors[-1] if state.errors else "unknown", **fmt)
    elif state.successful_searches == 0:
        status, message = "error", msgs["no_search"]
    elif relevant >= request.num_papers:
        status = "completed"
        message = msgs["completed" if relevant == request.num_papers else "completed_over"].format(**fmt)
    else:
        status, message = "partial", msgs["partial"].format(**fmt)
    return ResearchResult(
        run_id=state.run_id,
        status=status,
        message=message,
        request=request,
        selected_ids=ids,
        selected=selected,
        label_counts=counts,
        searches_used=state.searches_used,
        queries=list(state.queries),
        tool_history=list(state.tool_history),
        errors=list(state.errors),
        terminated_by=state.terminated_by,
        model=model,
        started_at=state.started_at,
        finished_at=finished_at or dt.datetime.now(dt.timezone.utc),
        screened_papers=build_screened_papers(state, ids),
        funnel=build_funnel(state, ids),
        screened=build_screened(state, rankings),
        model_version=state.model_version,
        models_tried=list(state.models_tried),
        groups=build_groups(selected),
    )


def _build_defaults(settings: Settings, llm: Optional[LLMClient], backend: Optional[SearchBackend]):
    if llm is None or backend is None:
        settings.require_ready()
    if llm is None:
        llm = GeminiClient(
            settings.gemini_key() or "",
            settings.gemini_model or "",
            temperature=settings.gemini_temperature,
            min_interval_seconds=settings.gemini_min_interval_seconds,
            secrets=settings.secret_values(),
            fallback_models=settings.gemini_fallback_models,
        )
    if backend is None:
        backend = OpenAlexClient(settings.openalex_key() or "")
    return llm, backend


def _agent_loop(
    state: RunState,
    llm: LLMClient,
    registry: ToolRegistry,
    system_instruction: str,
    log: RunLogger,
    current_step: Dict[str, int],
) -> Optional[LLMError]:
    """One attempt of the agent loop on a fresh state. Returns the LLMError that stopped it, if any."""
    settings, request = state.settings, state.request
    contents: List[types.Content] = [
        types.Content(role="user", parts=[types.Part.from_text(text=task_message(request, settings))])
    ]
    tools = registry.tools()
    for step in range(1, settings.max_model_steps + 1):
        current_step["step"] = step
        log.log("model_request", step, messages=len(contents))
        try:
            resp = llm.generate(contents, tools, system_instruction)
        except LLMError as exc:
            message = log.redact(f"{exc.code}: {exc.message}")
            state.errors.append(message)
            state.terminated_by = "llm_error"
            log.log("model_error", step, code=exc.code, message=message)
            return exc
        log.log(
            "model_response", step, text=resp.text,
            function_calls=[{"name": c.name, "args": dict(c.args or {})} for c in resp.function_calls],
            usage=resp.usage, finish_reason=resp.finish_reason, model_version=resp.model_version,
        )
        if resp.model_version:
            state.model_version = resp.model_version
        # Keep the model's Content object exactly as received (preserves thought signatures).
        contents.append(resp.content)

        calls = resp.function_calls
        if not calls:
            if not state.text_nudged:
                state.text_nudged = True
                log.guard("TEXT_WITHOUT_TOOL_CALL", step)
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=NUDGE_TEXT)]))
                continue
            state.terminated_by = "model_text_stop"
            return None

        response_parts: List[types.Part] = []
        for call in calls:  # parallel calls: handled in order, one response per call
            result: Dict[str, Any] = registry.dispatch(call, state, step, log)
            response_parts.append(types.Part.from_function_response(name=call.name or "", response=result))
            if call.name == "record_screening":
                entry = state.tool_history[-1]
                if entry.status == "rejected":  # rejected = not a single assessment was accepted
                    state.screening_rejections_in_a_row += 1
                else:
                    state.screening_rejections_in_a_row = 0
        contents.append(types.Content(role="user", parts=response_parts))

        if state.screening_rejections_in_a_row >= MAX_SCREENING_REJECTIONS:
            last = state.tool_history[-1]
            state.errors.append(
                f"SCREENING_REJECTED: record_screening was rejected {state.screening_rejections_in_a_row} times in a row "
                f"with 0 papers accepted (last: {last.error_code}); the run was stopped to avoid wasting model calls."
            )
            log.guard("SCREENING_REJECTED", step, rejections=state.screening_rejections_in_a_row, last_code=last.error_code)
            state.terminated_by = "screening_rejected"
            return None

        if state.finished:
            state.terminated_by = "model_finish"
            return None
        if state.searches_remaining == 0 and not state.unscreened_ids():
            state.terminated_by = "budget"  # nothing useful left to do; skip a pointless extra model call
            return None
    state.terminated_by = "step_cap"
    return None


def run_research(
    request: ResearchRequest,
    *,
    llm: Optional[LLMClient] = None,
    search_backend: Optional[SearchBackend] = None,
    settings: Optional[Settings] = None,
    on_event: Optional[EventCallback] = None,
    budget: Optional[LLMBudget] = None,
    role_counts: Optional[Dict[str, int]] = None,
) -> ResearchResult:
    """Run one research request end to end and return the result (never raises for tool/LLM failures).

    Every model call goes through the daily `budget` (role "searcher") and is logged as "llm_call".

    Model fallback: if the model runs out of quota (LLM_QUOTA) and the client supports `advance_model()`
    with another model available, the attempt is discarded and the run restarts from scratch with the next
    model. The model is never switched inside a conversation, so thought signatures stay valid and every
    result comes from a single model (`models_tried` lists all models attempted, the last one produced it).
    """
    settings = settings or load_settings(strict=False)
    owns_backend = search_backend is None
    llm, backend = _build_defaults(settings, llm, search_backend)
    run_id = uuid.uuid4().hex[:12]
    log = RunLogger(run_id, settings.log_dir, settings.secret_values(), on_event)
    budget = budget if budget is not None else shared_budget(settings.llm_daily_limits)
    role_counts = role_counts if role_counts is not None else {}
    llm = RoleLLM(llm, "searcher", budget, log.log, role_counts)
    registry = ToolRegistry(settings, backend)
    model_name = getattr(llm, "model", None) or settings.gemini_model or ""

    log.log("run_started", None, request=request.model_dump(mode="json"), model=model_name,
            max_searches=settings.max_searches, max_model_steps=settings.max_model_steps)
    criteria_text, warning = load_criteria(settings.criteria_path)
    if warning:
        log.guard("CRITERIA_FALLBACK", None, message=warning)
    system_instruction = build_system_instruction(criteria_text)

    current_step = {"step": 0}
    if hasattr(llm, "set_retry_listener"):  # optional: only clients that support it (GeminiClient)
        llm.set_retry_listener(lambda info: log.log("llm_retry", current_step["step"], **info))

    models_tried = [model_name]
    started_at = dt.datetime.now(dt.timezone.utc)
    while True:
        state = RunState(request=request, settings=settings, run_id=run_id, started_at=started_at)
        state.models_tried = list(models_tried)
        error = _agent_loop(state, llm, registry, system_instruction, log, current_step)
        if error is None or error.code not in ("LLM_QUOTA", "QUOTA_EXHAUSTED") or not hasattr(llm, "advance_model"):
            break
        next_model = llm.advance_model(daily_quota=getattr(error, "daily_quota", False))
        if not next_model:
            break
        log.log("model_fallback", current_step["step"], from_model=models_tried[-1], to_model=next_model,
                daily_quota=getattr(error, "daily_quota", False), restart=True)
        models_tried.append(next_model)
        model_name = next_model

    if hasattr(llm, "set_retry_listener"):
        llm.set_retry_listener(None)  # do not log into this run's file from a later run
    llm.detach()
    if owns_backend and hasattr(backend, "close"):
        backend.close()
    rankings = load_rankings(settings.scimago_path)
    result = build_result(state, model_name, rankings=rankings)
    result.llm_calls_by_role = dict(role_counts)
    log.log("run_finished", None, status=result.status, terminated_by=result.terminated_by,
            relevant=result.label_counts.get(RelevanceLabel.RELEVANT.value, 0), searches_used=result.searches_used,
            model=model_name, models_tried=models_tried)
    return result
