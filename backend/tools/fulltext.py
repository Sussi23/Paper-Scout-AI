"""Full text of papers from the OpenAlex content API (TEI XML produced by GROBID), with safe parsing.

Documented endpoint: `https://content.openalex.org/works/{work_id}.grobid-xml`. The docs only show the
`api_key` query parameter for this host (the Bearer header is documented for api.openalex.org only), so the
key goes in the query string. Because of that:
  * httpx exceptions are never converted to text (their message contains the URL); only a code is kept;
  * the `httpx` logger is raised to WARNING so its INFO "HTTP Request: GET <url>" lines are never written;
  * every message is additionally passed through `_redact`.
Each download is billed against the OpenAlex daily budget, hence the per-run and per-day limits.
Any failure falls back to the abstract with a reason; nothing here raises to the caller.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import httpx
from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from backend.agent.schemas import FulltextStats, PaperMetadata
from backend.tools import credits

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include the request URL (with the key)

CONTENT_BASE_URL = "https://content.openalex.org"
MAX_XML_BYTES = 8 * 1024 * 1024
_PAPER_ID = re.compile(r"^W\d{1,12}$")

# share of the per-paper character budget for each kind of section (unused budget is redistributed)
SECTION_SHARES = {"abstract": 0.10, "introduction": 0.15, "method": 0.25, "results": 0.25, "discussion": 0.20, "other": 0.05}
_SECTION_WORDS = (
    ("introduction", ("introduction", "background", "motivation", "related work")),
    ("method", ("method", "approach", "material", "design", "setup", "implementation", "framework", "proposed",
                "model", "procedure", "participants", "data collection")),
    ("results", ("result", "experiment", "evaluation", "finding", "performance", "analysis")),
    ("discussion", ("discussion", "conclusion", "limitation", "future work", "summary", "implication")),
)


class FulltextError(Exception):
    """Download/parse failure with a short code (never contains a URL or key)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class Section:
    head: str
    kind: str
    text: str


@dataclass
class PaperText:
    """The text the extractor and paper chat read for one paper."""

    paper_id: str
    source: str  # "fulltext" | "abstract" | "none"
    text: str
    reason: Optional[str] = None  # why full text was not used
    sections: List[str] = field(default_factory=list)  # section heads (full text only)

    def to_dict(self) -> Dict[str, object]:
        return {"paper_id": self.paper_id, "source": self.source, "text": self.text, "reason": self.reason,
                "sections": list(self.sections)}

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "PaperText":
        return cls(paper_id=str(data["paper_id"]), source=str(data["source"]), text=str(data.get("text") or ""),
                   reason=data.get("reason") if isinstance(data.get("reason"), str) else None,
                   sections=[str(s) for s in data.get("sections") or []])


# --- parsing ----------------------------------------------------------------------------------------
def _section_kind(head: str) -> str:
    low = head.lower()
    for kind, words in _SECTION_WORDS:
        if any(w in low for w in words):
            return kind
    return "other"


def _text_of(element) -> str:
    return " ".join("".join(element.itertext()).split())


def parse_tei(data: bytes) -> List[Section]:
    """TEI XML -> sections (abstract first, then body divs in order). Raises FulltextError("parse_error")."""
    try:
        root = SafeET.fromstring(data)
    except (SafeET.ParseError, DefusedXmlException, ValueError):
        raise FulltextError("parse_error") from None
    for element in root.iter():  # drop namespaces: GROBID uses the TEI namespace, some files do not
        if isinstance(element.tag, str) and "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]
    sections: List[Section] = []
    abstract = root.find(".//profileDesc/abstract")
    if abstract is not None:
        text = _text_of(abstract)
        if text:
            sections.append(Section("Abstract", "abstract", text))
    body = root.find(".//text/body")
    if body is not None:
        for div in body.iter("div"):
            head_el = div.find("head")
            head = _text_of(head_el) if head_el is not None else ""
            paragraphs = [_text_of(p) for p in div.findall("p")]
            text = " ".join(p for p in paragraphs if p)
            if text:
                sections.append(Section(head or "Section", _section_kind(head) if head else "other", text))
    return sections


def budget_text(sections: Sequence[Section], max_chars: int) -> str:
    """Join sections within `max_chars`, giving each kind of section its share; leftovers go to the rest."""
    if not sections:
        return ""
    budgets = {kind: int(max_chars * share) for kind, share in SECTION_SHARES.items()}
    alloc = [0] * len(sections)
    for i, sec in enumerate(sections):  # pass 1: each kind spends its own share, in document order
        take = min(len(sec.text), budgets[sec.kind])
        alloc[i], budgets[sec.kind] = take, budgets[sec.kind] - take
    spare = max_chars - sum(alloc) - sum(len(s.head) + 4 for s in sections)
    for i, sec in enumerate(sections):  # pass 2: leftover budget to whatever text is still cut
        if spare <= 0:
            break
        extra = min(spare, len(sec.text) - alloc[i])
        alloc[i] += extra
        spare -= extra
    parts = [f"[{sec.head}]\n{sec.text[:n]}" for sec, n in zip(sections, alloc) if n > 0]
    return "\n\n".join(parts)[:max_chars]


# --- download -------------------------------------------------------------------------------------
class FulltextClient:
    """Downloads TEI XML from the OpenAlex content API. Never raises anything but FulltextError."""

    def __init__(self, api_key: str, *, base_url: str = CONTENT_BASE_URL, timeout: float = 30.0,
                 transport: Optional[httpx.BaseTransport] = None,
                 ledger: Optional["credits.CreditLedger"] = None) -> None:
        self._key = api_key
        self._ledger = ledger  # None = the process-wide ledger
        self._http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport, follow_redirects=True,
                                  headers={"Accept": "application/xml"})

    def close(self) -> None:
        self._http.close()

    def _redact(self, text: str) -> str:
        return text.replace(self._key, "***") if self._key else text

    def fetch_tei(self, paper_id: str) -> bytes:
        if not _PAPER_ID.match(paper_id or ""):
            raise FulltextError("invalid_id")
        try:
            with self._http.stream("GET", f"/works/{paper_id}.grobid-xml", params={"api_key": self._key}) as resp:
                status = resp.status_code
                if status == 200:
                    chunks, size = [], 0
                    for chunk in resp.iter_bytes():
                        size += len(chunk)
                        if size > MAX_XML_BYTES:
                            raise FulltextError("too_large")
                        chunks.append(chunk)
                    (self._ledger or credits.shared_ledger()).spend("content")
                    return b"".join(chunks)
        except FulltextError:
            raise
        except httpx.TimeoutException:
            raise FulltextError("timeout") from None  # `from None`: the httpx exception (with URL) is dropped
        except httpx.HTTPError:
            raise FulltextError("network") from None
        if status == 404:
            raise FulltextError("not_found")
        if status in (401, 403):
            raise FulltextError("auth")
        if status == 429:
            raise FulltextError("rate_limited")
        raise FulltextError(f"http_{status}")


# --- cache and limits -----------------------------------------------------------------------------
class FulltextCache:
    """In-memory LRU cache by paper_id (successes and permanent failures such as not_found)."""

    def __init__(self, max_items: int = 300) -> None:
        self._items: "OrderedDict[str, PaperText]" = OrderedDict()
        self._max = max_items
        self._lock = threading.Lock()

    def get(self, paper_id: str) -> Optional[PaperText]:
        with self._lock:
            item = self._items.get(paper_id)
            if item is not None:
                self._items.move_to_end(paper_id)
            return item

    def put(self, item: PaperText) -> None:
        with self._lock:
            self._items[item.paper_id] = item
            self._items.move_to_end(item.paper_id)
            while len(self._items) > self._max:
                self._items.popitem(last=False)


class DailyCounter:
    """Downloads per UTC day (OpenAlex budgets reset at midnight UTC), shared by all runs of the process."""

    def __init__(self, clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)) -> None:
        self._clock = clock
        self._day: Optional[dt.date] = None
        self.used = 0
        self._lock = threading.Lock()

    def try_consume(self, limit: int) -> bool:
        with self._lock:
            today = self._clock().date()
            if today != self._day:
                self._day, self.used = today, 0
            if self.used >= limit:
                return False
            self.used += 1
            return True


SHARED_CACHE = FulltextCache()
SHARED_DAILY = DailyCounter()
PERMANENT_FAILURES = ("not_found", "parse_error", "empty", "too_large")


def fetch_texts(
    papers: Sequence[PaperMetadata],
    *,
    enabled: bool,
    client: Optional[FulltextClient],
    max_per_run: int,
    daily_limit: int,
    chars_per_paper: int,
    cache: Optional[FulltextCache] = None,
    daily: Optional[DailyCounter] = None,
    ledger: Optional["credits.CreditLedger"] = None,
    daily_credits: int = 10000,
    reserve_credits: int = 4000,
    priority: Optional[Sequence[str]] = None,
) -> Tuple[Dict[str, PaperText], FulltextStats]:
    """Text for every paper: budgeted full text when possible, else the abstract with a reason.

    Downloads are tried in `priority` order (paper ids; others after them, in input order). Cache hits cost
    nothing. A download is skipped ("credit_reserve") when it would take the day's OpenAlex credits below
    `reserve_credits`; searches are never affected by this check."""
    cache = cache if cache is not None else SHARED_CACHE
    daily = daily if daily is not None else SHARED_DAILY
    ledger = ledger if ledger is not None else credits.shared_ledger()
    rank = {pid: i for i, pid in enumerate(priority or [])}
    papers = sorted(papers, key=lambda p: rank.get(p.paper_id, len(rank)))  # stable: input order otherwise
    stats = FulltextStats(enabled=enabled)
    texts: Dict[str, PaperText] = {}

    def fallback(paper: PaperMetadata, reason: str) -> PaperText:
        stats.fallback += 1
        stats.reasons[reason] = stats.reasons.get(reason, 0) + 1
        abstract = (paper.abstract or "").strip()
        return PaperText(paper.paper_id, "abstract" if abstract else "none", abstract[:chars_per_paper], reason)

    for paper in papers:
        pid = paper.paper_id
        if not enabled:
            texts[pid] = fallback(paper, "disabled")
            continue
        cached = cache.get(pid)
        if cached is not None:
            if cached.source == "fulltext":
                stats.cached += 1
                texts[pid] = PaperText(pid, "fulltext", cached.text[:chars_per_paper], None, list(cached.sections))
            else:
                texts[pid] = fallback(paper, cached.reason or "cached_failure")
            continue
        if client is None:
            texts[pid] = fallback(paper, "no_client")
            continue
        if paper.has_fulltext is not True:
            texts[pid] = fallback(paper, "no_fulltext")
            continue
        if stats.attempted >= max_per_run:
            texts[pid] = fallback(paper, "run_limit")
            continue
        if not ledger.can_spend(credits.CREDIT_COSTS["content"], daily_credits, reserve_credits):
            texts[pid] = fallback(paper, "credit_reserve")
            continue
        if not daily.try_consume(daily_limit):
            texts[pid] = fallback(paper, "daily_limit")
            continue
        stats.attempted += 1
        try:
            sections = parse_tei(client.fetch_tei(pid))
            text = budget_text(sections, chars_per_paper)
            if not text.strip():
                raise FulltextError("empty")
        except FulltextError as exc:
            if exc.code in PERMANENT_FAILURES:
                cache.put(PaperText(pid, "none", "", exc.code))
            texts[pid] = fallback(paper, exc.code)
            continue
        except Exception as exc:  # defence in depth: never let a parser bug fail the run
            logger.warning("Full text for %s failed unexpectedly: %s", pid, type(exc).__name__)
            texts[pid] = fallback(paper, "internal_error")
            continue
        item = PaperText(pid, "fulltext", text, None, [s.head for s in sections])
        cache.put(item)
        stats.fetched += 1
        texts[pid] = item
    return texts, stats
