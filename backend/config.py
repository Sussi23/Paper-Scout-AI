"""Application settings read from environment variables / `.env`, validated early.

Environment variables override values in `.env` (so Render's dashboard variables win).
Secrets are kept as `SecretStr` so they never show up in `repr()` or logs.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple, Union

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, SecretStr

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = REPO_ROOT / ".env"

ENV_NAMES = (
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "GEMINI_FALLBACK_MODELS",
    "GEMINI_TEMPERATURE",
    "GEMINI_MIN_INTERVAL_SECONDS",
    "OPENALEX_API_KEY",
    "MAX_SEARCHES",
    "MAX_MODEL_STEPS",
    "SEARCH_PAGE_SIZE",
    "ABSTRACT_CHARS_FOR_MODEL",
    "MAX_CONCURRENT_RUNS",
    "ALLOWED_ORIGINS",
    "LOG_DIR",
    "RUNS_DIR",
    "CRITERIA_PATH",
    "LLM_DAILY_LIMITS",
    "RATE_LIMIT_RESEARCH_PER_HOUR",
    "RATE_LIMIT_MESSAGES_PER_HOUR",
    "CACHE_TTL_HOURS",
    "MAX_CLARIFY_TURNS",
    "SESSION_TTL_MINUTES",
    "SCIMAGO_PATH",
    "EXTRACT_MODEL",
    "GAP_MODEL",
    "FULLTEXT_ENABLED",
    "MAX_FULLTEXT_PER_RUN",
    "FULLTEXT_DAILY_LIMIT",
    "FULLTEXT_CHARS_PER_PAPER",
    "MAX_GAP_VERIFICATIONS",
    "GAP_VERIFY_SEARCHES",
    "MAX_PAPER_QUESTIONS",
    "OPENALEX_DAILY_CREDITS",
    "OPENALEX_RESERVE_CREDITS",
)

_MISSING_HINTS = {
    "GEMINI_API_KEY": "GEMINI_API_KEY is not set. Create a key at https://aistudio.google.com/apikey and put it in .env.",
    "GEMINI_MODEL": (
        "GEMINI_MODEL is not set (no default on purpose). Run `python scripts/list_models.py`, "
        "choose a model that supports generateContent and put it in .env, e.g. GEMINI_MODEL=<name>."
    ),
    "OPENALEX_API_KEY": "OPENALEX_API_KEY is not set. Get a free key at https://openalex.org/settings/api and put it in .env.",
}


class ConfigError(RuntimeError):
    """Raised when configuration is missing or invalid. Message is safe to show (no secrets)."""


class Settings(BaseModel):
    """Validated runtime settings."""

    model_config = ConfigDict(frozen=True)

    gemini_api_key: Optional[SecretStr] = None
    gemini_model: Optional[str] = None
    gemini_fallback_models: Tuple[str, ...] = ()  # tried in order when the active model runs out of quota
    gemini_temperature: Optional[float] = None
    gemini_min_interval_seconds: float = 2.0
    openalex_api_key: Optional[SecretStr] = None
    max_searches: int = 3
    max_model_steps: int = 12
    search_page_size: int = 25
    abstract_chars_for_model: int = 1200
    max_concurrent_runs: int = 1
    allowed_origins: Tuple[str, ...] = ()
    log_dir: Path = REPO_ROOT / "logs"
    runs_dir: Path = REPO_ROOT / "runs"
    criteria_path: Path = REPO_ROOT / "evaluation" / "screening_criteria.md"
    llm_daily_limits: Dict[str, int] = {}  # model -> requests per day (Pacific day); unknown model = no limit
    rate_limit_research_per_hour: int = 6
    rate_limit_messages_per_hour: int = 60
    cache_ttl_hours: float = 24.0
    max_clarify_turns: int = 3
    session_ttl_minutes: int = 120
    scimago_path: Path = REPO_ROOT / "data" / "scimago" / "scimago_journals.csv"  # missing file = no rankings
    extract_model: Optional[str] = None  # None = use gemini_model
    gap_model: Optional[str] = None  # None = use gemini_model
    fulltext_enabled: bool = False
    max_fulltext_per_run: int = 30
    fulltext_daily_limit: int = 50
    fulltext_chars_per_paper: int = 12000
    max_gap_verifications: int = 3
    gap_verify_searches: int = 2
    max_paper_questions: int = 5
    openalex_daily_credits: int = 10000  # free key: 10,000 credits = 1 USD per UTC day
    openalex_reserve_credits: int = 4000  # full-text downloads never take the day below this

    # -- secret access -------------------------------------------------------------------
    def gemini_key(self) -> Optional[str]:
        """Return the raw Gemini key (or None)."""
        return self.gemini_api_key.get_secret_value() if self.gemini_api_key else None

    def openalex_key(self) -> Optional[str]:
        """Return the raw OpenAlex key (or None)."""
        return self.openalex_api_key.get_secret_value() if self.openalex_api_key else None

    def secret_values(self) -> List[str]:
        """All secret strings that must be redacted from logs and messages."""
        return [s for s in (self.gemini_key(), self.openalex_key()) if s]

    # -- readiness -----------------------------------------------------------------------
    def missing_required(self) -> List[str]:
        """Names of required variables that are not configured."""
        missing = []
        if not self.gemini_key():
            missing.append("GEMINI_API_KEY")
        if not self.gemini_model:
            missing.append("GEMINI_MODEL")
        if not self.openalex_key():
            missing.append("OPENALEX_API_KEY")
        return missing

    def require_ready(self) -> "Settings":
        """Raise ConfigError with actionable hints if a required variable is missing."""
        missing = self.missing_required()
        if missing:
            raise ConfigError("Configuration incomplete:\n- " + "\n- ".join(_MISSING_HINTS[m] for m in missing))
        return self


def _resolve_path(raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else REPO_ROOT / path


def _parse_number(
    name: str, raw: Optional[str], default: Union[int, float, None], kind: type, lo: float, hi: float, errors: List[str]
) -> Union[int, float, None]:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = kind(raw.strip())
    except ValueError:
        errors.append(f"{name}={raw!r} is not a valid {kind.__name__}.")
        return default
    if not (lo <= value <= hi):
        errors.append(f"{name}={value} must be between {lo} and {hi}.")
        return default
    return value


def _parse_bool(name: str, raw: Optional[str], default: bool, errors: List[str]) -> bool:
    if raw is None or raw.strip() == "":
        return default
    text = raw.strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    errors.append(f"{name}={raw!r} must be true or false.")
    return default


def _parse_limits(raw: Optional[str], errors: List[str]) -> Dict[str, int]:
    """'model-a=450,model-b=18' -> {'model-a': 450, 'model-b': 18}."""
    limits: Dict[str, int] = {}
    for item in (raw or "").split(","):
        if not item.strip():
            continue
        name, sep, value = item.partition("=")
        try:
            number = int(value.strip())
        except ValueError:
            number = -1
        if not sep or not name.strip() or number < 0:
            errors.append(f"LLM_DAILY_LIMITS item {item.strip()!r} must look like model=number.")
            continue
        limits[name.strip()] = number
    return limits


def load_settings(
    env_file: Union[str, Path, None] = DEFAULT_ENV_FILE,
    environ: Optional[Mapping[str, str]] = None,
    strict: bool = True,
) -> Settings:
    """Load settings from `env_file` then `environ` (environ wins).

    Args:
        env_file: path to a dotenv file, or None to skip it.
        environ: mapping to read instead of `os.environ` (useful in tests).
        strict: if True, raise ConfigError when required keys/model are missing.
    """
    values: Dict[str, str] = {}
    if env_file is not None and Path(env_file).is_file():
        for key, val in dotenv_values(env_file).items():
            if val is not None and val.strip() != "":
                values[key] = val.strip()
    env = os.environ if environ is None else environ
    for name in ENV_NAMES:
        val = env.get(name)
        if val is not None and val.strip() != "":
            values[name] = val.strip()

    errors: List[str] = []
    temperature = _parse_number("GEMINI_TEMPERATURE", values.get("GEMINI_TEMPERATURE"), None, float, 0.0, 2.0, errors)
    settings_kwargs = dict(
        gemini_api_key=SecretStr(values["GEMINI_API_KEY"]) if values.get("GEMINI_API_KEY") else None,
        gemini_model=values.get("GEMINI_MODEL") or None,
        gemini_fallback_models=tuple(
            m.strip() for m in values.get("GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()
        ),
        gemini_temperature=temperature,
        gemini_min_interval_seconds=_parse_number(
            "GEMINI_MIN_INTERVAL_SECONDS", values.get("GEMINI_MIN_INTERVAL_SECONDS"), 2.0, float, 0.0, 60.0, errors
        ),
        openalex_api_key=SecretStr(values["OPENALEX_API_KEY"]) if values.get("OPENALEX_API_KEY") else None,
        max_searches=_parse_number("MAX_SEARCHES", values.get("MAX_SEARCHES"), 3, int, 1, 20, errors),
        max_model_steps=_parse_number("MAX_MODEL_STEPS", values.get("MAX_MODEL_STEPS"), 12, int, 1, 50, errors),
        search_page_size=_parse_number("SEARCH_PAGE_SIZE", values.get("SEARCH_PAGE_SIZE"), 25, int, 1, 100, errors),
        abstract_chars_for_model=_parse_number(
            "ABSTRACT_CHARS_FOR_MODEL", values.get("ABSTRACT_CHARS_FOR_MODEL"), 1200, int, 100, 10000, errors
        ),
        max_concurrent_runs=_parse_number(
            "MAX_CONCURRENT_RUNS", values.get("MAX_CONCURRENT_RUNS"), 1, int, 1, 10, errors
        ),
        allowed_origins=tuple(o.strip() for o in values.get("ALLOWED_ORIGINS", "").split(",") if o.strip()),
        log_dir=_resolve_path(values.get("LOG_DIR", "logs")),
        runs_dir=_resolve_path(values.get("RUNS_DIR", "runs")),
        criteria_path=_resolve_path(values.get("CRITERIA_PATH", "evaluation/screening_criteria.md")),
        llm_daily_limits=_parse_limits(values.get("LLM_DAILY_LIMITS"), errors),
        rate_limit_research_per_hour=_parse_number(
            "RATE_LIMIT_RESEARCH_PER_HOUR", values.get("RATE_LIMIT_RESEARCH_PER_HOUR"), 6, int, 1, 10000, errors
        ),
        rate_limit_messages_per_hour=_parse_number(
            "RATE_LIMIT_MESSAGES_PER_HOUR", values.get("RATE_LIMIT_MESSAGES_PER_HOUR"), 60, int, 1, 100000, errors
        ),
        cache_ttl_hours=_parse_number("CACHE_TTL_HOURS", values.get("CACHE_TTL_HOURS"), 24.0, float, 0.0, 720.0, errors),
        max_clarify_turns=_parse_number("MAX_CLARIFY_TURNS", values.get("MAX_CLARIFY_TURNS"), 3, int, 0, 10, errors),
        session_ttl_minutes=_parse_number("SESSION_TTL_MINUTES", values.get("SESSION_TTL_MINUTES"), 120, int, 1, 10080, errors),
        scimago_path=_resolve_path(values.get("SCIMAGO_PATH", "data/scimago/scimago_journals.csv")),
        extract_model=values.get("EXTRACT_MODEL") or None,
        gap_model=values.get("GAP_MODEL") or None,
        fulltext_enabled=_parse_bool("FULLTEXT_ENABLED", values.get("FULLTEXT_ENABLED"), False, errors),
        max_fulltext_per_run=_parse_number("MAX_FULLTEXT_PER_RUN", values.get("MAX_FULLTEXT_PER_RUN"), 30, int, 0, 30, errors),
        fulltext_daily_limit=_parse_number(
            "FULLTEXT_DAILY_LIMIT", values.get("FULLTEXT_DAILY_LIMIT"), 50, int, 0, 100000, errors
        ),
        fulltext_chars_per_paper=_parse_number(
            "FULLTEXT_CHARS_PER_PAPER", values.get("FULLTEXT_CHARS_PER_PAPER"), 12000, int, 1000, 50000, errors
        ),
        max_gap_verifications=_parse_number(
            "MAX_GAP_VERIFICATIONS", values.get("MAX_GAP_VERIFICATIONS"), 3, int, 0, 10, errors
        ),
        gap_verify_searches=_parse_number("GAP_VERIFY_SEARCHES", values.get("GAP_VERIFY_SEARCHES"), 2, int, 1, 5, errors),
        max_paper_questions=_parse_number("MAX_PAPER_QUESTIONS", values.get("MAX_PAPER_QUESTIONS"), 5, int, 0, 50, errors),
        openalex_daily_credits=_parse_number(
            "OPENALEX_DAILY_CREDITS", values.get("OPENALEX_DAILY_CREDITS"), 10000, int, 0, 100_000_000, errors
        ),
        openalex_reserve_credits=_parse_number(
            "OPENALEX_RESERVE_CREDITS", values.get("OPENALEX_RESERVE_CREDITS"), 4000, int, 0, 100_000_000, errors
        ),
    )
    if errors:
        raise ConfigError("Invalid configuration:\n- " + "\n- ".join(errors))
    settings = Settings(**settings_kwargs)
    if strict:
        settings.require_ready()
    elif settings.missing_required():
        logger.warning("Configuration incomplete, missing: %s", ", ".join(settings.missing_required()))
    return settings
