"""Score agent and baseline against human labels (offline).

Usage (from repo root):
    python scripts/score_labels.py <name>

Joins evaluation/pools/<name>_to_label.csv (filled in by annotators: human_label) with
evaluation/pools/<name>_key.csv and writes evaluation/pools/<name>_scores.md.

Definitions (rows without a valid human_label are skipped and counted):
  precision of the selected set = selected papers the human marked positive / selected papers (human-labelled)
  recall in pool                = human-positive papers the system labelled positive / all human-positive papers
  Cohen's kappa                 = agreement on the 4 labels, over papers both the human and the system labelled
Two variants: strict (positive = "Relevant") and lenient (positive = "Relevant" or "Possibly Relevant",
applied to both the human and the system label). Recall is relative to the pooled set, not the whole literature.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
LABELS = ["Relevant", "Possibly Relevant", "Not Relevant", "Insufficient Information"]
VARIANTS = {"strict": {"Relevant"}, "lenient": {"Relevant", "Possibly Relevant"}}
SYSTEMS = ("agent", "baseline")


def normalize_label(value: Any) -> Optional[str]:
    """Case-insensitive match to one of the four labels; anything else is None."""
    if not isinstance(value, str):
        return None
    lookup = {label.lower(): label for label in LABELS}
    return lookup.get(" ".join(value.split()).lower())


def cohen_kappa(a: Sequence[str], b: Sequence[str]) -> Optional[float]:
    """Cohen's kappa for two equal-length label sequences (None when empty)."""
    n = len(a)
    if n == 0 or n != len(b):
        return None
    observed = sum(x == y for x, y in zip(a, b)) / n
    expected = sum((a.count(label) / n) * (b.count(label) / n) for label in set(a) | set(b))
    if expected == 1:
        return 1.0 if observed == 1 else 0.0
    return (observed - expected) / (1 - expected)


def _ratio(num: int, den: int) -> Optional[float]:
    return num / den if den else None


def score(to_label_rows: List[Dict[str, str]], key_rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Compute precision, recall, kappa and confusion matrices for both systems."""
    key = {r["paper_id"]: r for r in key_rows}
    rows, skipped = [], 0
    for r in to_label_rows:
        human = normalize_label(r.get("human_label"))
        if human is None or r["paper_id"] not in key:
            skipped += 1
            continue
        rows.append({**key[r["paper_id"]], "human": human})

    out: Dict[str, Any] = {"labelled": len(rows), "skipped": skipped, "systems": {}}
    for system in SYSTEMS:
        sys_label = lambda r: normalize_label(r.get(f"{system}_label"))  # noqa: E731
        selected = [r for r in rows if r.get(f"{system}_selected", "").lower() == "true"]
        metrics: Dict[str, Any] = {"selected": len(selected)}
        for variant, positive in VARIANTS.items():
            human_pos = [r for r in rows if r["human"] in positive]
            metrics[variant] = {
                "precision": _ratio(sum(r["human"] in positive for r in selected), len(selected)),
                "precision_counts": (sum(r["human"] in positive for r in selected), len(selected)),
                "recall": _ratio(sum(sys_label(r) in positive for r in human_pos), len(human_pos)),
                "recall_counts": (sum(sys_label(r) in positive for r in human_pos), len(human_pos)),
            }
        pairs = [(r["human"], sys_label(r)) for r in rows if sys_label(r) is not None]
        metrics["kappa"] = cohen_kappa([h for h, _ in pairs], [s for _, s in pairs])
        metrics["kappa_n"] = len(pairs)
        confusion = {h: {s: 0 for s in LABELS} for h in LABELS}
        for h, s in pairs:
            confusion[h][s] += 1
        metrics["confusion"] = confusion
        out["systems"][system] = metrics
    return out


def _fmt(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def render_markdown(name: str, scores: Dict[str, Any]) -> str:
    lines = [f"# Scores: {name}", "",
             f"Human-labelled papers used: {scores['labelled']} (skipped without a valid label: {scores['skipped']}).",
             "", "**Recall is relative to the pooled set (papers found by either system), not the whole literature.**",
             "Precision uses the selected papers that the human labelled.", "",
             "| system | variant | precision of selected | recall in pool | kappa (4 labels) |", "|---|---|---|---|---|"]
    for system, m in scores["systems"].items():
        for variant in VARIANTS:
            v = m[variant]
            p_num, p_den = v["precision_counts"]
            r_num, r_den = v["recall_counts"]
            lines.append(f"| {system} | {variant} | {_fmt(v['precision'])} ({p_num}/{p_den}) | "
                         f"{_fmt(v['recall'])} ({r_num}/{r_den}) | {_fmt(m['kappa'])} (n={m['kappa_n']}) |")
    lines += ["", "strict: positive = Relevant. lenient: positive = Relevant or Possibly Relevant "
              "(applied to both the human and the system label).", ""]
    for system, m in scores["systems"].items():
        lines += [f"## Confusion matrix: {system} (rows = human, columns = {system})", "",
                  "| human \\ system | " + " | ".join(LABELS) + " |", "|---" * (len(LABELS) + 1) + "|"]
        for h in LABELS:
            lines.append(f"| {h} | " + " | ".join(str(m["confusion"][h][s]) for s in LABELS) + " |")
        lines.append("")
    return "\n".join(lines)


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def run(name: str, pools_dir: Path) -> Path:
    scores = score(read_csv(pools_dir / f"{name}_to_label.csv"), read_csv(pools_dir / f"{name}_key.csv"))
    out = pools_dir / f"{name}_scores.md"
    out.write_text(render_markdown(name, scores), encoding="utf-8")
    return out


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__)
        return 2
    try:
        out = run(args[0], ROOT / "evaluation" / "pools")
    except FileNotFoundError as exc:
        print(f"Missing file: {exc.filename}")
        return 2
    print(f"scores written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
