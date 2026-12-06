"""Optional SCImago journal rankings, read from a local CSV (no network, no LLM).

The SCImago export (https://www.scimagojr.com/journalrank.php -> "Download data") is semicolon-separated,
with ISSNs listed comma-separated and without hyphens (e.g. `15424863, 00079235`). Only journals are
matched (venue_type == "journal"), by the paper's ISSN-L. When the file is missing or unreadable, rankings
are disabled and this is logged once; nothing else changes.

The year of the rankings is taken from a `Year` column if present, else from a 4-digit year in the file
name (e.g. `scimago_journals_2024.csv`), else left empty.
"""
from __future__ import annotations

import csv
import logging
import re
import threading
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

from backend.agent.schemas import PaperMetadata, VenueRanking

logger = logging.getLogger(__name__)

QUARTILES = ("Q1", "Q2", "Q3", "Q4")
UNRANKED = "Unranked"
_YEAR_IN_NAME = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")
_MAX_FILE_BYTES = 50 * 1024 * 1024


def issn_key(raw: object) -> Optional[str]:
    """`1234-567x` / `1234567X` -> `1234567X` (8 chars, no hyphen, upper case); None if not an ISSN."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper().replace("-", "")
    return text if re.fullmatch(r"\d{7}[\dX]", text) else None


def _column(header: Iterable[str], *names: str) -> Optional[int]:
    lowered = [h.strip().lower() for h in header]
    for name in names:
        if name.lower() in lowered:
            return lowered.index(name.lower())
    return None


class Rankings:
    """ISSN -> VenueRanking lookup. `loaded` is False when no file could be read."""

    def __init__(self, table: Optional[Dict[str, VenueRanking]] = None, source: str = "") -> None:
        self._table = table or {}
        self.loaded = table is not None
        self.source = source

    def __len__(self) -> int:
        return len(self._table)

    @classmethod
    def disabled(cls) -> "Rankings":
        return cls(None)

    @classmethod
    def from_file(cls, path: Path) -> "Rankings":
        """Parse a SCImago CSV. Raises OSError/ValueError on unreadable or malformed files."""
        if path.stat().st_size > _MAX_FILE_BYTES:
            raise ValueError("file too large")
        name_year = _YEAR_IN_NAME.search(path.name)
        default_year = int(name_year.group(0)) if name_year else None
        table: Dict[str, VenueRanking] = {}
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=";")
            header = next(reader, None)
            if not header:
                raise ValueError("empty file")
            i_issn = _column(header, "Issn", "ISSN")
            i_quart = _column(header, "SJR Best Quartile", "Quartile")
            i_title = _column(header, "Title")
            i_type = _column(header, "Type")
            i_year = _column(header, "Year")
            if i_issn is None or i_quart is None:
                raise ValueError("missing Issn or SJR Best Quartile column")
            for row in reader:
                if len(row) <= max(i_issn, i_quart):
                    continue
                if i_type is not None and len(row) > i_type and row[i_type].strip().lower() not in ("", "journal"):
                    continue
                quartile = row[i_quart].strip().upper()
                quartile = quartile if quartile in QUARTILES else None
                year = default_year
                if i_year is not None and len(row) > i_year and row[i_year].strip().isdigit():
                    year = int(row[i_year].strip())
                title = row[i_title].strip() if i_title is not None and len(row) > i_title else None
                entry = VenueRanking(sjr_quartile=quartile, sjr_year=year, sjr_title=title or None)
                for part in row[i_issn].split(","):
                    key = issn_key(part)
                    if key and key not in table:  # first (best-ranked) row wins
                        table[key] = entry
        return cls(table, source=path.name)

    def lookup(self, paper: PaperMetadata) -> Optional[VenueRanking]:
        """Ranking for a journal paper by ISSN-L; None for other venue types or when not found."""
        if not self.loaded or (paper.venue_type or "").lower() != "journal":
            return None
        key = issn_key(paper.issn_l)
        return self._table.get(key) if key else None


_CACHE: Dict[str, Tuple[float, Rankings]] = {}
_WARNED: set = set()
_LOCK = threading.Lock()


def load_rankings(path: Optional[Path]) -> Rankings:
    """Load (and cache by path + mtime) the SCImago file; a missing/broken file disables rankings, logged once."""
    if path is None:
        return Rankings.disabled()
    key = str(path)
    with _LOCK:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            if key not in _WARNED:
                _WARNED.add(key)
                logger.info("SCImago file not found (%s): journal rankings disabled.", path.name)
            return Rankings.disabled()
        cached = _CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            rankings = Rankings.from_file(path)
        except (OSError, ValueError, csv.Error, UnicodeDecodeError) as exc:
            if key not in _WARNED:
                _WARNED.add(key)
                logger.warning("SCImago file %s unreadable (%s): journal rankings disabled.", path.name, type(exc).__name__)
            return Rankings.disabled()
        _CACHE[key] = (mtime, rankings)
        logger.info("SCImago rankings loaded: %d ISSNs from %s.", len(rankings), path.name)
        return rankings
