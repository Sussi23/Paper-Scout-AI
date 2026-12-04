"""Build a BLIND labelling pool from the agent and baseline results of one request (offline, no API calls).

Usage (from repo root):
    python scripts/build_label_pool.py <name> [--max 60] [--seed 42]
    e.g.  python scripts/build_label_pool.py narrow_topic

Reads demo/results/<name>.json (agent) and demo/baseline/<name>.json (baseline), using their `screened`
lists (all papers each system found). Papers are merged by paper_id, then normalised DOI, then normalised
title, and tagged found_by = agent | baseline | both. If the pool is larger than --max, every paper selected
by either system is kept and the rest is filled by a seeded random sample.

Writes (UTF-8 with BOM, opens correctly in Excel):
  evaluation/pools/<name>_to_label.csv   BLIND file for annotators: no model labels, shuffled with the seed
  evaluation/pools/<name>_key.csv        which system found / labelled / selected each paper
Older results without `screened` fall back to `screened_papers` (abstracts then come only from `selected`).
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.tools.processing import doi_key, normalize_title  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TO_LABEL_COLUMNS = [
    "topic", "paper_id", "title", "year", "doi", "source_url", "abstract", "human_label", "human_note", "annotator",
]
KEY_COLUMNS = [
    "paper_id", "found_by", "agent_label", "agent_selected", "baseline_label", "baseline_selected",
    "sampled_from_total",
]


def entries_of(result: Optional[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    """Flatten a result into [{paper_id, title, year, doi, source_url, abstract, label}].

    Returns (entries, used_fallback). Uses `screened` when present (full metadata incl. abstract).
    """
    if not result:
        return [], False
    if result.get("screened"):
        return [{**e["metadata"], "label": e.get("label")} for e in result["screened"]], False
    abstracts = {s["metadata"]["paper_id"]: s["metadata"].get("abstract") for s in result.get("selected", [])}
    entries = [
        {**{k: p.get(k) for k in ("paper_id", "title", "year", "doi", "source_url")},
         "abstract": abstracts.get(p["paper_id"]), "label": p.get("label")}
        for p in result.get("screened_papers", [])
    ]
    return entries, True


def build_pool(
    agent: Optional[Dict[str, Any]], baseline: Optional[Dict[str, Any]], max_items: int = 60, seed: int = 42
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Merge both systems' papers into (to_label rows, key rows, info)."""
    pool: Dict[str, Dict[str, Any]] = {}
    by_doi: Dict[str, str] = {}
    by_title: Dict[str, str] = {}
    info: Dict[str, Any] = {"fallback": []}

    def find(entry: Dict[str, Any]) -> Optional[str]:
        if entry["paper_id"] in pool:
            return entry["paper_id"]
        key = doi_key(entry.get("doi"))
        if key and key in by_doi:
            return by_doi[key]
        title = normalize_title(entry.get("title") or "")
        return by_title.get(title) if title else None

    for system, result in (("agent", agent), ("baseline", baseline)):
        entries, fallback = entries_of(result)
        if fallback:
            info["fallback"].append(system)
        selected = set((result or {}).get("selected_ids", []))
        for entry in entries:
            pid = find(entry)
            if pid is None:
                pid = entry["paper_id"]
                pool[pid] = {"meta": entry, "found_by": set()}
                key = doi_key(entry.get("doi"))
                if key:
                    by_doi[key] = pid
                title = normalize_title(entry.get("title") or "")
                if title:
                    by_title[title] = pid
            item = pool[pid]
            if not item["meta"].get("abstract") and entry.get("abstract"):
                item["meta"] = {**item["meta"], "abstract": entry["abstract"]}
            item["found_by"].add(system)
            item[f"{system}_label"] = entry.get("label") or ""
            item[f"{system}_selected"] = item.get(f"{system}_selected", False) or entry["paper_id"] in selected

    items = list(pool.items())
    total = len(items)
    sampled = total > max_items
    if sampled:
        must = [kv for kv in items if kv[1].get("agent_selected") or kv[1].get("baseline_selected")]
        others = [kv for kv in items if kv not in must]
        fill = random.Random(seed).sample(others, max(0, min(len(others), max_items - len(must))))
        items = must + fill
    info.update(total=total, kept=len(items), sampled=sampled)

    topic = ((agent or baseline or {}).get("request") or {}).get("topic", "")
    to_label = [
        {"topic": topic, "paper_id": pid, "title": item["meta"].get("title") or "", "year": item["meta"].get("year") or "",
         "doi": item["meta"].get("doi") or "", "source_url": item["meta"].get("source_url") or "",
         "abstract": item["meta"].get("abstract") or "", "human_label": "", "human_note": "", "annotator": ""}
        for pid, item in items
    ]
    random.Random(seed).shuffle(to_label)
    found_by = lambda s: "both" if s == {"agent", "baseline"} else next(iter(s))  # noqa: E731
    key_rows = sorted(
        (
            {"paper_id": pid, "found_by": found_by(item["found_by"]),
             "agent_label": item.get("agent_label", ""), "agent_selected": str(bool(item.get("agent_selected"))).lower(),
             "baseline_label": item.get("baseline_label", ""),
             "baseline_selected": str(bool(item.get("baseline_selected"))).lower(),
             "sampled_from_total": total if sampled else ""}
            for pid, item in items
        ),
        key=lambda r: r["paper_id"],
    )
    return to_label, key_rows, info


def write_csv(path: Path, columns: List[str], rows: List[Dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    return path


def run(name: str, results_dir: Path, baseline_dir: Path, out_dir: Path, max_items: int = 60, seed: int = 42):
    """Build and write both CSV files. Returns (to_label_path, key_path, info)."""
    def load(path: Path) -> Optional[Dict[str, Any]]:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    agent, baseline = load(results_dir / f"{name}.json"), load(baseline_dir / f"{name}.json")
    if agent is None and baseline is None:
        raise FileNotFoundError(f"no result for '{name}' in {results_dir} or {baseline_dir}")
    to_label, key_rows, info = build_pool(agent, baseline, max_items, seed)
    info["missing"] = [s for s, r in (("agent", agent), ("baseline", baseline)) if r is None]
    return (
        write_csv(out_dir / f"{name}_to_label.csv", TO_LABEL_COLUMNS, to_label),
        write_csv(out_dir / f"{name}_key.csv", KEY_COLUMNS, key_rows),
        info,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("name")
    parser.add_argument("--max", type=int, default=60, dest="max_items")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    try:
        to_label, key, info = run(args.name, ROOT / "demo" / "results", ROOT / "demo" / "baseline",
                                  ROOT / "evaluation" / "pools", args.max_items, args.seed)
    except FileNotFoundError as exc:
        print(exc)
        return 2
    print(f"pool: {info['kept']} papers (from {info['total']}{', sampled' if info['sampled'] else ''})")
    for system in info["missing"]:
        print(f"WARNING: no {system} result found; the pool holds one system only")
    for system in info["fallback"]:
        print(f"WARNING: {system} result has no `screened` list; used screened_papers (abstracts may be missing)")
    print(f"blind file: {to_label}\nkey file:   {key}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
