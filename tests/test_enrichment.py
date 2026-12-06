"""Phase 3: paper type, venue enrichment from OpenAlex, SCImago rankings and code-computed groups. Offline."""
from __future__ import annotations

import copy
import csv
import logging

from backend.agent.research_agent import build_groups, run_research
from backend.agent.schemas import PaperMetadata, RelevanceLabel, ResearchRequest, SelectedPaper, VenueRanking
from backend.agent.screening_rules import normalize_paper_type
from backend.agent.tool_registry import _declarations
from backend.tools import rankings as rankings_mod
from backend.tools.export import export_csv
from backend.tools.processing import normalize_issn, normalize_openalex_work, venue_fields
from backend.tools.rankings import Rankings, issn_key, load_rankings
from backend.tools.search import WORK_FIELDS
from tests.fakes import FakeLLM, FakeOpenAlex, fc, last_progress, turn

W = "W90000000{:02d}".format


def req(**kw):
    base = dict(topic="adaptive learning", year_from=2019, year_to=2024, num_papers=5)
    base.update(kw)
    return ResearchRequest(**base)


def paper(pid="W1", venue_type="journal", issn_l="1542-4863", **kw):
    return PaperMetadata(paper_id=pid, title="T " + pid, source_url="https://openalex.org/" + pid,
                         venue_type=venue_type, issn_l=issn_l, **kw)


def write_scimago(path, rows=None):
    header = ["Rank", "Sourceid", "Title", "Type", "Issn", "SJR", "SJR Best Quartile", "H index"]
    rows = rows if rows is not None else [
        ["1", "28773", "CA: A Cancer Journal for Clinicians", "journal", "15424863, 00079235", "86,091", "Q1", "223"],
        ["2", "123", "Computers & Education", "journal", "03601315", "3,1", "Q1", "200"],
        ["3", "456", "Some Conference", "conference and proceedings", "11112222", "0,5", "-", "10"],
        ["4", "789", "Journal of Things", "journal", "2222333X", "0,4", "Q3", "12"],
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(header)
        writer.writerows(rows)
    return path


# ----- paper_type ----------------------------------------------------------------------------------
def test_normalize_paper_type_defaults_to_other():
    assert normalize_paper_type("review") == "review"
    assert normalize_paper_type(" Dataset Benchmark ") == "dataset_benchmark"
    assert normalize_paper_type("dataset-benchmark") == "dataset_benchmark"
    for bad in (None, "", "survey", 3, ["review"]):
        assert normalize_paper_type(bad) == "other"


def test_record_screening_declares_paper_type_required():
    decl = next(d for d in _declarations() if d.name == "record_screening")
    item = decl.parameters_json_schema["properties"]["assessments"]["items"]
    assert "paper_type" in item["required"]
    assert item["properties"]["paper_type"]["enum"] == ["review", "method", "empirical", "dataset_benchmark", "other"]


def _screen_with_types(types_by_index):
    """Record every unscreened paper Relevant; paper_type taken from types_by_index (missing -> key absent)."""

    def build(contents):
        ids = last_progress(contents).get("unscreened_ids", [])
        items = []
        for n, pid in enumerate(ids):
            item = {"paper_id": pid, "label": "Relevant", "reason": "Matches the topic well.", "confidence": "high"}
            if n in types_by_index:
                item["paper_type"] = types_by_index[n]
            items.append(item)
        return turn(fc("record_screening", assessments=items, rationale="Screening."))

    return build


def test_paper_type_stored_and_invalid_or_missing_becomes_other(settings, tmp_path):
    script = [
        turn(fc("search_papers", query="adaptive learning", rationale="Start broad.")),
        _screen_with_types({0: "review", 1: "method", 2: "nonsense", 4: "dataset_benchmark"}),
        turn(fc("finish_research", reason="Done.")),
        turn(fc("finish_research", reason="Confirmed: enough for this test.")),
    ]
    result = run_research(req(), llm=FakeLLM(script), search_backend=FakeOpenAlex(), settings=settings)
    types = {e.metadata.paper_id: e.paper_type for e in result.screened}
    assert types[W(1)] == "review" and types[W(2)] == "method"
    assert types[W(3)] == "other"  # invalid value: stored as other, item not rejected
    assert types[W(4)] == "other"  # missing
    assert types[W(5)] == "dataset_benchmark"
    assert all(s.paper_type == types[s.metadata.paper_id] for s in result.selected)
    assert all(e.label is not None for e in result.screened)  # nothing was rejected for the type

    path = export_csv(result, tmp_path / "r.csv")
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][-1] == "Paper Type" and rows[0][-2] == "Confidence"
    assert [r[-1] for r in rows[1:]] == [s.paper_type for s in result.selected]

    groups = result.groups
    assert sorted(groups.by_type) == ["dataset_benchmark", "method", "other", "review"]
    assert sum(len(v) for v in groups.by_type.values()) == len(result.selected)
    assert groups.by_venue_type == {"unknown": result.selected_ids}  # fixtures carry no source data
    assert groups.by_quartile == {"Unranked": result.selected_ids}


# ----- venue normalisation ---------------------------------------------------------------------------
def _raw_with_venue(raw):
    raw = copy.deepcopy(raw)
    raw["primary_location"] = {
        "is_oa": False,
        "landing_page_url": "https://example.org/a",
        "source": {
            "display_name": "  Computers   &  Education ",
            "type": "Journal",
            "issn_l": "0360-1315",
            "issn": ["0360-1315", "1873-782X"],
            "host_organization": "https://openalex.org/P4310320990",
            "host_organization_name": "Elsevier BV",
        },
    }
    raw.update({
        "type": "article",
        "open_access": {"is_oa": True, "oa_status": "green"},
        "cited_by_count": 42,
        "has_content": {"pdf": True, "grobid_xml": True},
        "content_urls": {"pdf": "https://content.openalex.org/works/W1.pdf",
                         "grobid_xml": "https://content.openalex.org/works/W1.grobid-xml"},
    })
    return raw


def test_venue_fields_from_openalex(raw_works):
    meta = normalize_openalex_work(_raw_with_venue(raw_works[0]))
    assert meta.venue_name == "Computers & Education"
    assert meta.venue_type == "journal"
    assert meta.publisher == "Elsevier BV"  # name, never the host_organization id
    assert meta.issn_l == "0360-1315"
    assert meta.work_type == "article" and meta.is_oa is True and meta.cited_by_count == 42
    assert meta.has_fulltext is True


def test_venue_fields_absent_or_malformed_stay_none(raw_works):
    meta = normalize_openalex_work(raw_works[0])
    assert (meta.venue_name, meta.venue_type, meta.publisher, meta.issn_l) == (None, None, None, None)
    assert (meta.work_type, meta.cited_by_count, meta.has_fulltext) == (None, None, None)
    bad = venue_fields({"primary_location": {"source": "x"}, "cited_by_count": -3, "open_access": [],
                        "has_content": {"grobid_xml": False}, "type": 5})
    assert bad["venue_name"] is None and bad["cited_by_count"] is None and bad["is_oa"] is None
    assert bad["has_fulltext"] is False and bad["work_type"] is None
    # pdf only (no TEI) does not count as usable full text
    assert venue_fields({"has_content": {"pdf": True, "grobid_xml": False}})["has_fulltext"] is False


def test_issn_normalisation():
    assert normalize_issn("15424863") == "1542-4863"
    assert normalize_issn("1873-782x") == "1873-782X"
    assert normalize_issn("ISSN 123") is None and normalize_issn(None) is None
    assert issn_key("1542-4863") == issn_key("15424863") == "15424863"


def test_select_fields_are_root_level_only():
    fields = WORK_FIELDS.split(",")
    assert all("." not in f for f in fields)
    for name in ("type", "open_access", "cited_by_count", "has_content", "content_urls", "primary_location"):
        assert name in fields


# ----- SCImago ---------------------------------------------------------------------------------------
def test_scimago_match_by_issn_with_and_without_hyphen(tmp_path):
    ranks = Rankings.from_file(write_scimago(tmp_path / "scimago_journals_2024.csv"))
    assert ranks.loaded and len(ranks) == 4  # 2 ISSNs + 1 + 1 (conference row skipped)
    hit = ranks.lookup(paper(issn_l="1542-4863"))
    assert hit == VenueRanking(sjr_quartile="Q1", sjr_year=2024, sjr_title="CA: A Cancer Journal for Clinicians")
    assert ranks.lookup(paper(issn_l="15424863")) == hit  # without hyphen
    assert ranks.lookup(paper(issn_l="0007-9235")) == hit  # second ISSN of the same row
    assert ranks.lookup(paper(issn_l="2222-333x")).sjr_quartile == "Q3"
    assert ranks.lookup(paper(issn_l="9999-9999")) is None
    assert ranks.lookup(paper(venue_type="conference", issn_l="1542-4863")) is None  # journals only
    assert ranks.lookup(paper(issn_l=None)) is None


def test_scimago_year_absent_when_not_in_name(tmp_path):
    ranks = Rankings.from_file(write_scimago(tmp_path / "scimago_journals.csv"))
    assert ranks.lookup(paper()).sjr_year is None


def test_missing_scimago_file_disables_and_logs_once(tmp_path, caplog):
    missing = tmp_path / "nope.csv"
    rankings_mod._WARNED.discard(str(missing))
    with caplog.at_level(logging.INFO, logger="backend.tools.rankings"):
        first, second = load_rankings(missing), load_rankings(missing)
    assert not first.loaded and not second.loaded and first.lookup(paper()) is None
    assert sum("rankings disabled" in r.getMessage() for r in caplog.records) == 1


def test_malformed_scimago_file_disables(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("a;b;c\n1;2;3\n", encoding="utf-8")
    assert not load_rankings(bad).loaded


# ----- groups ----------------------------------------------------------------------------------------
def test_build_groups():
    def sel(pid, ptype, vtype, quartile):
        return SelectedPaper(
            metadata=paper(pid, venue_type=vtype), label=RelevanceLabel.RELEVANT, reason="Matches.",
            paper_type=ptype, ranking=VenueRanking(sjr_quartile=quartile) if quartile else None,
        )

    groups = build_groups([
        sel("W1", "review", "journal", "Q1"), sel("W2", "method", "conference", None),
        sel("W3", "review", "journal", "Q2"), sel("W4", "empirical", None, None),
    ])
    assert groups.by_type == {"review": ["W1", "W3"], "method": ["W2"], "empirical": ["W4"]}
    assert groups.by_venue_type == {"journal": ["W1", "W3"], "conference": ["W2"], "unknown": ["W4"]}
    assert groups.by_quartile == {"Q1": ["W1"], "Unranked": ["W2", "W4"], "Q2": ["W3"]}


class VenueFakeOpenAlex(FakeOpenAlex):
    """Fixture works plus journal venue data for W01 (Q1 ISSN) and W02 (unranked ISSN)."""

    VENUES = {W(1): "1542-4863", W(2): "9999-9999"}

    def search_works(self, query, *, year_from, year_to, limit):
        works = super().search_works(query, year_from=year_from, year_to=year_to, limit=limit)
        out = []
        for raw in works:
            raw = copy.deepcopy(raw)
            issn = self.VENUES.get(raw["id"].rsplit("/", 1)[-1])
            if issn:
                raw["primary_location"] = {"source": {"display_name": "J", "type": "journal", "issn_l": issn}}
            out.append(raw)
        return out


def test_run_attaches_rankings_and_groups(settings, tmp_path):
    settings = settings.model_copy(update={"scimago_path": write_scimago(tmp_path / "scimago_journals_2024.csv")})
    script = [
        turn(fc("search_papers", query="adaptive learning", rationale="Start broad.")),
        _screen_with_types({0: "review"}),
        turn(fc("finish_research", reason="Done.")),
        turn(fc("finish_research", reason="Confirmed: enough for this test.")),
    ]
    result = run_research(req(), llm=FakeLLM(script), search_backend=VenueFakeOpenAlex(), settings=settings)
    by_id = {s.metadata.paper_id: s for s in result.selected}
    assert by_id[W(1)].ranking.sjr_quartile == "Q1" and by_id[W(1)].ranking.sjr_year == 2024
    assert by_id[W(2)].ranking is None
    assert result.groups.by_quartile["Q1"] == [W(1)]
    assert W(2) in result.groups.by_quartile["Unranked"]
    assert result.groups.by_venue_type["journal"] == [W(1), W(2)]
    screened = {e.metadata.paper_id: e for e in result.screened}
    assert screened[W(1)].ranking.sjr_quartile == "Q1"


# ----- live finding: flash-lite wrote `paper_reason` instead of `reason` -------------------------------
def test_paper_reason_alias_accepted_and_model_told(settings):
    from tests.fakes import tool_responses

    def screen_with_alias(contents):
        ids = last_progress(contents).get("unscreened_ids", [])
        items = [{"paper_id": pid, "label": "Not Relevant", "paper_reason": "Off topic for this request.",
                  "confidence": "high", "paper_type": "method"} for pid in ids]
        return turn(fc("record_screening", assessments=items, rationale="Screening."))

    script = [
        turn(fc("search_papers", query="adaptive learning", rationale="Start broad.")),
        screen_with_alias,
        turn(fc("finish_research", reason="Done.")),
        turn(fc("finish_research", reason="Confirmed.")),
    ]
    llm = FakeLLM(script)
    result = run_research(req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings)
    assert all(e.label is not None for e in result.screened)
    assert {e.reason for e in result.screened} == {"Off topic for this request."}
    response = tool_responses(llm.requests[2])[0]
    assert response["status"] == "ok" and "`reason`" in response["note"] and "paper_reason" in response["note"]


def test_missing_reason_error_lists_received_fields(settings):
    from tests.fakes import tool_responses

    def bad(contents):
        ids = last_progress(contents).get("unscreened_ids", [])
        return turn(fc("record_screening", rationale="Screening.", assessments=[
            {"paper_id": ids[0], "label": "Relevant", "why": "Some text here."}]))

    llm = FakeLLM([turn(fc("search_papers", query="adaptive learning", rationale="Start.")), bad,
                   turn(fc("finish_research", reason="Done."))])
    run_research(req(), llm=llm, search_backend=FakeOpenAlex(), settings=settings.model_copy(update={"max_model_steps": 3}))
    message = tool_responses(llm.requests[2])[0]["rejected"][0]["message"]
    assert "Fields received: label, paper_id, why" in message and "Expected fields: paper_id, label, reason" in message
