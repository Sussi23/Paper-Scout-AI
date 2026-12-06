"""Post-research pipeline for the chat/job flow: venues -> full text -> paper cards.

Runs after `run_research` on the finished result. Each stage is isolated: an exception or LLM failure marks
that stage "error"/"degraded" in `result.stages` and the next stage continues with what it has (cards fall
back to abstracts). The original fields of the result are never changed, only the new ones are filled.
The old POST /api/research does not run this pipeline, so its behaviour and cost are unchanged.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List, Optional

from backend.agent.budget import LLMBudget
from backend.agent.extractor import Extractor
from backend.agent.gaps import DISCLAIMER, MIN_GAPS, GapAnalyst
from backend.agent.roles import RoleLLM
from backend.agent.run_logger import RunLogger
from backend.agent.schemas import FulltextStats, PaperCard, ResearchGap, ResearchResult, StageInfo
from backend.config import Settings
from backend.tools.fulltext import FulltextClient, PaperText, fetch_texts
from backend.tools.rankings import load_rankings

logger = logging.getLogger(__name__)

LLMFactory = Callable[[str, Settings], Any]
StageFn = Callable[..., None]  # JobContext.stage(name, status, **detail)
TEXTS_FILE = "texts.json"


def save_texts(settings: Settings, run_id: str, texts: Dict[str, PaperText]) -> None:
    """Best effort: keep the texts the cards were built from, for paper chat (runs/{run_id}/texts.json)."""
    try:
        run_dir = settings.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / TEXTS_FILE).write_text(json.dumps({k: v.to_dict() for k, v in texts.items()}, ensure_ascii=False),
                                          encoding="utf-8")
    except (OSError, ValueError):
        logger.warning("Could not save texts for run %s", run_id)


def load_texts(settings: Settings, run_id: str) -> Dict[str, PaperText]:
    path = settings.runs_dir / run_id / TEXTS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: PaperText.from_dict(v) for k, v in data.items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


_LABEL_RANK = {"Relevant": 0, "Possibly Relevant": 1}
_CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}


def fulltext_priority(result: ResearchResult) -> List[str]:
    """Selected paper ids in the order full text is worth fetching: label, then confidence, then discovery."""
    discovery = {e.metadata.paper_id: i for i, e in enumerate(result.screened)}
    fallback = {s.metadata.paper_id: len(discovery) + i for i, s in enumerate(result.selected)}
    ordered = sorted(result.selected, key=lambda s: (
        _LABEL_RANK.get(s.label.value, 2), _CONFIDENCE_RANK.get(s.confidence, 1),
        discovery.get(s.metadata.paper_id, fallback[s.metadata.paper_id])))
    return [s.metadata.paper_id for s in ordered]


def enrich_result(
    result: ResearchResult,
    *,
    settings: Settings,
    llm_factory: LLMFactory,
    budget: Optional[LLMBudget] = None,
    stage: Optional[StageFn] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    role_counts: Optional[Dict[str, int]] = None,
    fulltext_client: Optional[FulltextClient] = None,
) -> ResearchResult:
    """Run the post-research stages and return a copy of `result` with cards, fulltext_stats and stages."""
    role_counts = role_counts if role_counts is not None else dict(result.llm_calls_by_role)
    log = RunLogger(result.run_id, settings.log_dir, settings.secret_values(), on_event)
    file_log = RunLogger(result.run_id, settings.log_dir, settings.secret_values(), None)  # stage events go via `stage`
    stages: List[StageInfo] = []

    def record(name: str, status: str, **detail: Any) -> None:
        stages.append(StageInfo(name=name, status=status, detail=detail))  # type: ignore[arg-type]
        (file_log if stage is not None else log).log("stage", None, name=name, status=status, **detail)
        if stage is not None:
            stage(name, status, **detail)

    def announce(name: str) -> None:  # live progress only; not stored in result.stages
        (file_log if stage is not None else log).log("stage", None, name=name, status="running")
        if stage is not None:
            stage(name, "running")

    papers = [s.metadata for s in result.selected]
    # 1. venues: OpenAlex fields and SCImago ranks were attached in build_result; report what is there
    try:
        record("venues", "done", with_venue=sum(1 for p in papers if p.venue_name),
               ranked=sum(1 for s in result.selected if s.ranking and s.ranking.sjr_quartile),
               rankings_loaded=load_rankings(settings.scimago_path).loaded)
    except Exception as exc:  # pragma: no cover - defensive
        record("venues", "error", error=type(exc).__name__)

    texts: Dict[str, PaperText] = {}
    stats: Optional[FulltextStats] = None
    cards: List[PaperCard] = []
    if result.status == "error" or not papers:
        record("fulltext", "skipped", reason="no_selected_papers")
        record("cards", "skipped", reason="no_selected_papers")
        record("gaps", "skipped", reason="no_selected_papers")
        return _finish(result, cards, stats, stages, role_counts)

    # 2. full text (falls back to abstracts on any failure)
    owns_client, client = False, None
    try:
        client = fulltext_client
        if client is None and settings.fulltext_enabled and settings.openalex_key():
            client, owns_client = FulltextClient(settings.openalex_key() or ""), True
        announce("fulltext")
        # Read as many full texts as the user asked papers for (num_papers), so the cards and the research
        # gaps rest on every requested paper; MAX_FULLTEXT_PER_RUN is only a server-side ceiling.
        max_per_run = min(result.request.num_papers, settings.max_fulltext_per_run)
        texts, stats = fetch_texts(
            papers, enabled=settings.fulltext_enabled, client=client, max_per_run=max_per_run,
            daily_limit=settings.fulltext_daily_limit, chars_per_paper=settings.fulltext_chars_per_paper,
            daily_credits=settings.openalex_daily_credits, reserve_credits=settings.openalex_reserve_credits,
            priority=fulltext_priority(result),
        )
        failed = stats.attempted - stats.fetched
        record("fulltext", "degraded" if failed else ("done" if settings.fulltext_enabled else "skipped"),
               fetched=stats.fetched, cached=stats.cached, fallback=stats.fallback, reasons=dict(stats.reasons))
    except Exception as exc:
        logger.exception("Full-text stage failed")
        texts = {p.paper_id: PaperText(p.paper_id, "abstract" if p.abstract else "none", p.abstract or "",
                                       "stage_error") for p in papers}
        stats = FulltextStats(enabled=settings.fulltext_enabled, fallback=len(papers), reasons={"stage_error": len(papers)})
        record("fulltext", "error", error=type(exc).__name__)
    finally:
        if owns_client and client is not None:
            client.close()
    save_texts(settings, result.run_id, texts)

    # 3. cards (role extractor)
    llm = None
    announce("cards")
    try:
        llm = RoleLLM(llm_factory("extractor", settings), "extractor", budget, log.log, role_counts)
        report = Extractor(llm, result.request.language, log.log).extract(papers, texts)
        cards = report.cards
        degraded = bool(report.failed_batches or report.skipped)
        record("cards", "degraded" if degraded else "done", cards=len(cards), batches=report.batches,
               failed_batches=report.failed_batches, unverified_fields=report.unverified_fields,
               skipped=report.skipped, errors=report.errors)
    except Exception as exc:
        logger.warning("Card stage failed: %s", type(exc).__name__)
        record("cards", "error", error=getattr(exc, "code", type(exc).__name__))
    finally:
        if llm is not None:
            llm.detach()

    # 4. research gaps (role gap_analyst; GAP_MODEL, then the main model on quota)
    gaps: List[ResearchGap] = []
    if len(papers) < MIN_GAPS:
        record("gaps", "skipped", reason="too_few_papers")
    else:
        llm = None
        announce("gaps")
        try:
            llm = RoleLLM(llm_factory("gap_analyst", settings), "gap_analyst", budget, log.log, role_counts)
            with_cards = result.model_copy(update={"cards": cards})
            gaps = GapAnalyst(llm, log.log).propose(with_cards).gaps
            record("gaps", "done" if len(gaps) >= MIN_GAPS else "degraded", gaps=len(gaps),
                   model=str(getattr(llm, "model", "") or ""))
        except Exception as exc:
            logger.warning("Gap stage failed: %s", type(exc).__name__)
            record("gaps", "error", error=getattr(exc, "code", type(exc).__name__))
        finally:
            if llm is not None:
                llm.detach()
    return _finish(result, cards, stats, stages, role_counts, gaps)


def _finish(result: ResearchResult, cards: List[PaperCard], stats: Optional[FulltextStats],
            stages: List[StageInfo], role_counts: Dict[str, int], gaps: Optional[List[ResearchGap]] = None) -> ResearchResult:
    gaps = gaps or []
    return result.model_copy(update={
        "cards": cards, "fulltext_stats": stats, "stages": stages,
        "llm_calls_by_role": dict(role_counts), "gaps": gaps,
        "gaps_disclaimer": DISCLAIMER.get(result.request.language, DISCLAIMER["en"]) if gaps else None,
    })
