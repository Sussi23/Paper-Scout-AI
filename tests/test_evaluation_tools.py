"""Offline evaluation tools: blind labelling pool and scoring against human labels."""
from __future__ import annotations

import csv

import pytest

from scripts.build_label_pool import KEY_COLUMNS, TO_LABEL_COLUMNS, build_pool, run as build_run
from scripts.score_labels import cohen_kappa, render_markdown, score


def entry(pid, label=None, doi=None, title=None, abstract="An abstract."):
    return {"metadata": {"paper_id": pid, "title": title or f"Title {pid}", "year": 2024, "doi": doi,
                         "source_url": f"https://openalex.org/{pid}", "abstract": abstract, "authors": []},
            "label": label}


def result(screened, selected, topic="adaptive learning"):
    return {"request": {"topic": topic}, "screened": screened, "selected_ids": selected}


AGENT = result([entry("W1", "Relevant", doi="https://doi.org/10.1/A"), entry("W2", "Not Relevant"),
                entry("W3", "Possibly Relevant", title="Same Paper Title")], ["W1", "W3"])
BASELINE = result([entry("W9", "Relevant", doi="https://doi.org/10.1/a"),  # same DOI as W1 (case differs)
                   entry("W8", "Relevant", title="same paper title!"),     # same normalised title as W3
                   entry("W4", "Insufficient Information", abstract=None)], ["W9"])


def test_pool_union_and_found_by():
    to_label, key, info = build_pool(AGENT, BASELINE, max_items=60, seed=1)
    by_id = {r["paper_id"]: r for r in key}
    assert set(by_id) == {"W1", "W2", "W3", "W4"}
    assert {pid: r["found_by"] for pid, r in by_id.items()} == {"W1": "both", "W2": "agent", "W3": "both", "W4": "baseline"}
    assert (by_id["W1"]["agent_label"], by_id["W1"]["baseline_label"]) == ("Relevant", "Relevant")
    assert (by_id["W1"]["agent_selected"], by_id["W1"]["baseline_selected"]) == ("true", "true")
    assert (by_id["W3"]["agent_selected"], by_id["W3"]["baseline_selected"]) == ("true", "false")
    assert info["sampled"] is False and all(r["sampled_from_total"] == "" for r in key)
    assert {r["topic"] for r in to_label} == {"adaptive learning"}


def test_blind_file_has_no_model_labels(tmp_path):
    results, baseline = tmp_path / "results", tmp_path / "baseline"
    results.mkdir(), baseline.mkdir()
    import json

    (results / "t.json").write_text(json.dumps(AGENT), encoding="utf-8")
    (baseline / "t.json").write_text(json.dumps(BASELINE), encoding="utf-8")
    to_label_path, key_path, _ = build_run("t", results, baseline, tmp_path / "pools", 60, 42)
    raw = to_label_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    with to_label_path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0].keys()) == TO_LABEL_COLUMNS
    text = raw.decode("utf-8-sig")
    for label in ("Not Relevant", "Possibly Relevant", "Insufficient Information"):
        assert label not in text
    assert all(r["human_label"] == r["human_note"] == r["annotator"] == "" for r in rows)
    with key_path.open(encoding="utf-8-sig", newline="") as fh:
        assert list(next(csv.reader(fh))) == KEY_COLUMNS


def test_seeded_sampling_keeps_every_selected_paper():
    agent = result([entry(f"A{i}", "Not Relevant") for i in range(30)] + [entry("S1", "Relevant")], ["S1"])
    base = result([entry(f"B{i}", "Not Relevant") for i in range(30)] + [entry("S2", "Relevant")], ["S2"])
    to_label, key, info = build_pool(agent, base, max_items=10, seed=7)
    ids = {r["paper_id"] for r in key}
    assert len(ids) == 10 and {"S1", "S2"} <= ids
    assert info == {"fallback": [], "total": 62, "kept": 10, "sampled": True}
    assert all(r["sampled_from_total"] == 62 for r in key)
    again, _, _ = build_pool(agent, base, max_items=10, seed=7)
    assert [r["paper_id"] for r in again] == [r["paper_id"] for r in to_label]  # deterministic with the seed


def test_fallback_to_screened_papers_for_old_results():
    old = {"request": {"topic": "t"}, "selected_ids": ["W1"],
           "selected": [{"metadata": {"paper_id": "W1", "abstract": "Kept abstract."}}],
           "screened_papers": [{"paper_id": "W1", "title": "One", "year": 2020, "doi": None,
                                "source_url": "u", "label": "Relevant"},
                               {"paper_id": "W2", "title": "Two", "year": 2020, "doi": None,
                                "source_url": "u", "label": None}]}
    to_label, key, info = build_pool(old, None)
    assert info["fallback"] == ["agent"]
    abstracts = {r["paper_id"]: r["abstract"] for r in to_label}
    assert abstracts == {"W1": "Kept abstract.", "W2": ""}


# ----- scoring: hand-computed example ---------------------------------------------------------------
def _rows():
    to_label = [{"paper_id": p, "human_label": h} for p, h in
                [("p1", "Relevant"), ("p2", "relevant"), ("p3", "Not Relevant"), ("p4", "Insufficient Information"),
                 ("p5", "")]]
    key = [
        {"paper_id": "p1", "agent_label": "Relevant", "agent_selected": "true", "baseline_label": "Relevant", "baseline_selected": "true"},
        {"paper_id": "p2", "agent_label": "Possibly Relevant", "agent_selected": "false", "baseline_label": "Relevant", "baseline_selected": "false"},
        {"paper_id": "p3", "agent_label": "Relevant", "agent_selected": "true", "baseline_label": "Not Relevant", "baseline_selected": "false"},
        {"paper_id": "p4", "agent_label": "Not Relevant", "agent_selected": "false", "baseline_label": "Insufficient Information", "baseline_selected": "false"},
        {"paper_id": "p5", "agent_label": "Relevant", "agent_selected": "true", "baseline_label": "", "baseline_selected": "false"},
    ]
    return to_label, key


def test_score_hand_computed_example():
    s = score(*_rows())
    assert s["labelled"] == 4 and s["skipped"] == 1  # p5 has no human label
    agent, base = s["systems"]["agent"], s["systems"]["baseline"]
    # agent: selected {p1, p3}; human Relevant {p1, p2}
    assert agent["strict"]["precision"] == 0.5 and agent["strict"]["recall"] == 0.5
    # human [R, R, N, I] vs agent [R, P, R, N]: po = 1/4, pe = .5*.5 + .25*.25 = .3125 -> kappa = -1/11
    assert agent["kappa"] == pytest.approx(-1 / 11)
    # lenient: agent labels p2 Possibly -> counts as positive -> recall 2/2
    assert agent["lenient"]["recall"] == 1.0
    assert base["strict"]["precision"] == 1.0 and base["strict"]["recall"] == 1.0 and base["kappa"] == pytest.approx(1.0)
    assert agent["confusion"]["Relevant"]["Possibly Relevant"] == 1 and agent["confusion"]["Not Relevant"]["Relevant"] == 1


def test_kappa_edge_cases_and_report_text():
    assert cohen_kappa([], []) is None
    assert cohen_kappa(["Relevant"] * 3, ["Relevant"] * 3) == 1.0
    md = render_markdown("t", score(*_rows()))
    assert "not the whole literature" in md and "| agent | strict | 0.500 (1/2) | 0.500 (1/2) |" in md
