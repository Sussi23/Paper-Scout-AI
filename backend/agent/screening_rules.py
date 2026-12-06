"""Label rules enforced by code (shared by the agent and the non-agent baseline).

The model may propose any label; these rules decide what is stored. Keeping them here means both
pipelines apply exactly the same guard.
"""
from __future__ import annotations

from typing import Any, Optional, Tuple

from backend.agent.schemas import CONFIDENCE_LEVELS, PAPER_TYPES, PaperAssessment, PaperMetadata, RelevanceLabel

MIN_ABSTRACT_CHARS = 150
ABSTRACT_REQUIRED = "ABSTRACT_REQUIRED"
DEFAULT_CONFIDENCE = "medium"
DEFAULT_PAPER_TYPE = "other"


def has_usable_abstract(paper: PaperMetadata) -> bool:
    """True when the abstract is long enough to judge relevance from."""
    return paper.abstract is not None and len(paper.abstract.strip()) >= MIN_ABSTRACT_CHARS


def normalize_confidence(value: Any) -> str:
    """Map a model-supplied confidence to high/medium/low; anything missing or invalid becomes medium."""
    if isinstance(value, str) and value.strip().lower() in CONFIDENCE_LEVELS:
        return value.strip().lower()
    return DEFAULT_CONFIDENCE


def normalize_paper_type(value: Any) -> str:
    """Map a model-supplied paper type to one of PAPER_TYPES; missing or invalid becomes "other" (never rejects)."""
    if isinstance(value, str):
        text = value.strip().lower().replace("-", "_").replace(" ", "_")
        if text in PAPER_TYPES:
            return text
    return DEFAULT_PAPER_TYPE


def enforce_label_rules(paper: PaperMetadata, assessment: PaperAssessment) -> Tuple[PaperAssessment, Optional[str]]:
    """Downgrade Relevant to Possibly Relevant when the abstract is missing or too short.

    Returns (assessment to store, guard code or None). The reason text is kept as the model wrote it.
    """
    if assessment.label == RelevanceLabel.RELEVANT and not has_usable_abstract(paper):
        return assessment.model_copy(update={"label": RelevanceLabel.POSSIBLY_RELEVANT}), ABSTRACT_REQUIRED
    return assessment, None
