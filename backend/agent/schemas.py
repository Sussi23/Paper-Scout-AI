"""Pydantic v2 schemas: request, paper metadata, assessments, logs and final result."""
from __future__ import annotations

import datetime as dt
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MIN_YEAR = 1900
CONFIDENCE_LEVELS = ("high", "medium", "low")
Confidence = Literal["high", "medium", "low"]
PAPER_TYPES = ("review", "method", "empirical", "dataset_benchmark", "other")
PaperType = Literal["review", "method", "empirical", "dataset_benchmark", "other"]


def max_year() -> int:
    """Latest accepted publication year (current year + 1, for early-access papers)."""
    return dt.date.today().year + 1


class RelevanceLabel(str, Enum):
    """The four allowed screening labels."""

    RELEVANT = "Relevant"
    POSSIBLY_RELEVANT = "Possibly Relevant"
    NOT_RELEVANT = "Not Relevant"
    INSUFFICIENT_INFORMATION = "Insufficient Information"


class ResearchRequest(BaseModel):
    """Input from the website."""

    topic: str
    year_from: Optional[int] = None
    year_to: Optional[int] = None
    num_papers: int = Field(default=10, ge=1, le=30)
    criteria: Optional[str] = None
    language: Literal["vi", "en"] = "vi"
    plan: Optional[Dict[str, Any]] = None  # confirmed chat plan (hints only; added later, optional)

    @field_validator("topic", mode="before")
    @classmethod
    def _strip_topic(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v

    @field_validator("topic")
    @classmethod
    def _topic_length(cls, v: str) -> str:
        if not 3 <= len(v) <= 300:
            raise ValueError("topic must be 3-300 characters after trimming")
        return v

    @field_validator("year_from", "year_to")
    @classmethod
    def _year_range(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not MIN_YEAR <= v <= max_year():
            raise ValueError(f"year must be between {MIN_YEAR} and {max_year()}")
        return v

    @field_validator("criteria", mode="before")
    @classmethod
    def _clean_criteria(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("criteria")
    @classmethod
    def _criteria_length(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) > 1000:
            raise ValueError("criteria must be at most 1000 characters")
        return v

    @model_validator(mode="after")
    def _years_ordered(self) -> "ResearchRequest":
        if self.year_from is not None and self.year_to is not None and self.year_from > self.year_to:
            raise ValueError("year_from must be <= year_to")
        return self


class PaperMetadata(BaseModel):
    """Bibliographic data. Comes ONLY from OpenAlex (via code), never from the LLM."""

    model_config = ConfigDict(frozen=True)

    paper_id: str
    title: str
    authors: List[str] = Field(default_factory=list)
    year: Optional[int] = None
    doi: Optional[str] = None
    source_url: str
    abstract: Optional[str] = None
    source: str = "openalex"
    # venue / access data (added later, all optional, all read from OpenAlex by code; None = not given)
    venue_name: Optional[str] = None  # primary_location.source.display_name
    venue_type: Optional[str] = None  # primary_location.source.type (journal, conference, repository, ...)
    publisher: Optional[str] = None  # primary_location.source.host_organization_name
    issn_l: Optional[str] = None  # primary_location.source.issn_l, as NNNN-NNNN
    work_type: Optional[str] = None  # work `type` (article, review, preprint, ...)
    is_oa: Optional[bool] = None  # open_access.is_oa
    cited_by_count: Optional[int] = None
    has_fulltext: Optional[bool] = None  # has_content.grobid_xml (downloadable TEI XML)


class VenueRanking(BaseModel):
    """SCImago journal ranking matched by code from a local CSV (never from the LLM)."""

    sjr_quartile: Optional[str] = None  # Q1..Q4
    sjr_year: Optional[int] = None
    sjr_title: Optional[str] = None


class PaperAssessment(BaseModel):
    """What the LLM may say about a paper: id + label + reason. Extra fields are ignored."""

    model_config = ConfigDict(extra="ignore")

    paper_id: str
    label: RelevanceLabel
    reason: str = Field(min_length=5, max_length=600)
    confidence: Confidence = "medium"
    paper_type: PaperType = "other"


class SelectedPaper(BaseModel):
    """A paper in the final answer: registry metadata plus the model's label/reason."""

    metadata: PaperMetadata
    label: RelevanceLabel
    reason: str
    confidence: Confidence = "medium"
    paper_type: PaperType = "other"
    ranking: Optional[VenueRanking] = None  # None = journal not found in SCImago / rankings disabled


class StepMetrics(BaseModel):
    """Numbers for one tool call, for the UI. Computed by code; never sent to the model.

    Search fields are set only for successful search_papers / find_related_papers calls, screening fields
    only for record_screening; the state snapshot (taken AFTER the step) is present for every call.
    """

    # search_papers / find_related_papers only
    returned: Optional[int] = None
    new_papers: Optional[int] = None
    dropped_year: Optional[int] = None
    dropped_duplicate: Optional[int] = None
    dropped_invalid: Optional[int] = None
    # record_screening only
    accepted: Optional[int] = None
    rejected: Optional[int] = None
    relabeled: Optional[int] = None
    labels_this_step: Optional[Dict[str, int]] = None
    # snapshot of the run state after this step (every step)
    papers_found: int = 0
    screened: int = 0
    unscreened: int = 0
    relevant: int = 0
    possibly_relevant: int = 0
    searches_used: int = 0


class ToolCallLog(BaseModel):
    """One tool call as shown on the Agent Activity screen."""

    step: int
    tool: str
    args: Dict[str, Any] = Field(default_factory=dict)
    rationale: Optional[str] = None
    status: Literal["ok", "error", "rejected"]
    error_code: Optional[str] = None
    summary: str = ""
    latency_ms: int = 0
    timestamp: dt.datetime = Field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    metrics: Optional[StepMetrics] = None  # None in results saved before this field existed


class ScreenedPaper(BaseModel):
    """Every paper found in the run (bibliographic data from the registry; label/reason from the model)."""

    paper_id: str
    title: str
    authors: List[str] = Field(default_factory=list)
    year: Optional[int] = None
    doi: Optional[str] = None
    source_url: str
    has_abstract: bool = False
    label: Optional[RelevanceLabel] = None  # None = not screened
    reason: Optional[str] = None
    selected: bool = False
    found_at_step: int = 0
    found_by_tool: str = ""
    found_via: str = ""  # the search query, or "related:<seed_id>"


class ScreenedEntry(BaseModel):
    """Every registry paper with full metadata (incl. abstract), for evaluation pools.

    `label`, `reason` and `confidence` are None when the paper was never screened.
    """

    metadata: PaperMetadata
    label: Optional[RelevanceLabel] = None
    reason: Optional[str] = None
    confidence: Optional[Confidence] = None
    found_by_step: int = 0
    found_via: Literal["search", "related"] = "search"
    paper_type: Optional[PaperType] = None  # None when never screened
    ranking: Optional[VenueRanking] = None


class Funnel(BaseModel):
    """Totals over successful searches. Invariant:
    returned == dropped_invalid + dropped_year + dropped_duplicate + unique_found."""

    returned: int = 0
    dropped_invalid: int = 0
    dropped_year: int = 0
    dropped_duplicate: int = 0
    unique_found: int = 0
    screened: int = 0
    selected: int = 0
    unscreened: int = 0  # unique_found - screened (added later; older results do not have it)


class ResultGroups(BaseModel):
    """Selected paper ids grouped by code (no LLM): by paper type, venue type and SJR quartile."""

    by_type: Dict[str, List[str]] = Field(default_factory=dict)
    by_venue_type: Dict[str, List[str]] = Field(default_factory=dict)  # "unknown" when OpenAlex has none
    by_quartile: Dict[str, List[str]] = Field(default_factory=dict)  # Q1..Q4 or "Unranked"


class CardField(BaseModel):
    """One field of a paper card. `verified` is set by code: True when evidence_quote was found in the source
    text, False when it was not (text then replaced by a fixed message), None for "not_stated"."""

    text: str
    evidence_quote: Optional[str] = None
    verified: Optional[bool] = None


class PaperCard(BaseModel):
    """Structured summary of one selected paper (role extractor), checked against its source text by code."""

    paper_id: str
    source: Literal["fulltext", "abstract", "none"]
    problem: CardField
    technique: CardField
    results: CardField
    compared_against: CardField
    data: CardField
    limitations: CardField
    fallback_reason: Optional[str] = None  # why full text was not used (disabled, no_fulltext, run_limit, ...)


class FulltextStats(BaseModel):
    """Full-text fetching for one run (code only)."""

    enabled: bool = False
    attempted: int = 0  # downloads tried (each one is billed by OpenAlex)
    fetched: int = 0  # downloads that produced usable text
    cached: int = 0  # served from the in-memory cache, no download
    fallback: int = 0  # papers that used the abstract (or nothing) instead
    reasons: Dict[str, int] = Field(default_factory=dict)  # fallback reason -> count


class StageInfo(BaseModel):
    """One post-research pipeline stage. A failing stage degrades the result, it never fails it."""

    name: str
    status: Literal["done", "skipped", "degraded", "error"]
    detail: Dict[str, Any] = Field(default_factory=dict)


class GapEvidence(BaseModel):
    """A paper found while verifying a gap. Metadata from OpenAlex; judgement/reason from the model."""

    paper_id: str
    title: str
    year: Optional[int] = None
    doi: Optional[str] = None
    source_url: str
    judgement: Literal["yes", "partly"]
    reason: str = ""


class GapVerification(BaseModel):
    """Result of POST /api/runs/{run_id}/gaps/{gap_id}/verify. The verdict is computed by code."""

    verdict: Literal["likely_already_studied", "partially_studied", "not_found_in_openalex"]
    queries: List[str] = Field(default_factory=list)
    checked: int = 0  # candidate papers judged by the model
    counts: Dict[str, int] = Field(default_factory=dict)  # yes / partly / no
    evidence: List[GapEvidence] = Field(default_factory=list)
    verified_at: dt.datetime = Field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))


class ResearchGap(BaseModel):
    """A possible research gap proposed by the model (role gap_analyst). Speculative until verified."""

    gap_id: str  # G1, G2, G3 (assigned by code)
    title: str
    description: str
    based_on: List[str] = Field(default_factory=list)  # paper ids of this run only (checked by code)
    search_queries: List[str] = Field(default_factory=list)
    verification: Optional[GapVerification] = None


class ResearchResult(BaseModel):
    """Final output. All metadata here was read from the registry, not from the model."""

    run_id: str
    status: Literal["completed", "partial", "error"]
    message: str
    request: ResearchRequest
    selected_ids: List[str] = Field(default_factory=list)
    selected: List[SelectedPaper] = Field(default_factory=list)
    label_counts: Dict[str, int] = Field(default_factory=dict)
    searches_used: int = 0
    queries: List[str] = Field(default_factory=list)
    tool_history: List[ToolCallLog] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    terminated_by: str = ""
    model: str = ""
    started_at: dt.datetime
    finished_at: dt.datetime
    # added later; results saved before these existed still validate with the defaults
    screened_papers: List[ScreenedPaper] = Field(default_factory=list)
    funnel: Optional[Funnel] = None
    screened: List[ScreenedEntry] = Field(default_factory=list)
    model_version: Optional[str] = None  # model version reported by the API (last value seen)
    models_tried: List[str] = Field(default_factory=list)  # model fallback: all models attempted; last = `model`
    groups: Optional[ResultGroups] = None
    cards: List[PaperCard] = Field(default_factory=list)  # empty unless the chat/job pipeline ran
    fulltext_stats: Optional[FulltextStats] = None
    stages: List[StageInfo] = Field(default_factory=list)
    llm_calls_by_role: Dict[str, int] = Field(default_factory=dict)
    gaps: List[ResearchGap] = Field(default_factory=list)
    gaps_disclaimer: Optional[str] = None  # fixed text added by code whenever gaps are shown
    gap_verifications_used: int = 0
