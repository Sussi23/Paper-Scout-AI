"""End-to-end demo of the chat pipeline with REAL APIs (spends Gemini + OpenAlex quota). Not run by tests.

Flow: chat session -> planner messages -> confirm plan -> research job (+ venues, full text, cards, gaps)
-> verify gap G1 -> one question about the first selected paper. Prints a short summary and the number
of model calls per role. Runs the FastAPI app in-process (no server needed).

Usage (from repo root, inside the venv):
    python scripts/live_chat_demo.py --yes
    python scripts/live_chat_demo.py --yes --message "Tôi muốn tìm bài về học tập thích ứng cho học sinh THPT"

Rough cost per run: planner 1-4 calls, searcher 3-8, extractor ~4, gap_analyst 1, gap_verifier 1,
paper_chat 1-4 (+ OpenAlex: 3 searches, 2 verify searches, up to 2 chat lookups, full-text downloads if enabled).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from backend.config import ConfigError, load_settings  # noqa: E402
from backend.main import create_app  # noqa: E402

DEFAULT_MESSAGES = [
    "I want papers on adaptive learning systems for secondary school mathematics, 2019-2025.",
    "Empirical studies with students are most important; about 6 papers is enough.",
]


def wait_job(client: TestClient, job_id: str, timeout: float = 900.0) -> dict:
    after, deadline = 0, time.time() + timeout
    while time.time() < deadline:
        state = client.get(f"/api/jobs/{job_id}", params={"after": after}).json()
        for event in state.get("events", []):
            if event["type"] in ("stage", "tool_result", "model_fallback"):
                data = event.get("data", {})
                print(f"  [{event['type']}] {data.get('name', '')} {data.get('status', '')} {data.get('summary', '')}"[:160])
        after = state.get("next_event_index", after)
        if state["status"] in ("done", "error"):
            return state
        time.sleep(2)
    raise SystemExit("job timed out")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--yes", action="store_true", help="confirm that real quota may be spent")
    parser.add_argument("--message", action="append", help="user message(s) for the planner")
    parser.add_argument("--question", default="What is the main result and how was it measured?",
                        help="question asked about the first selected paper")
    args = parser.parse_args()
    if not args.yes:
        print("This demo calls real Gemini and OpenAlex APIs. Re-run with --yes to continue.")
        return 2
    try:
        settings = load_settings(strict=True)
    except ConfigError as exc:
        print(exc)
        return 1
    client = TestClient(create_app(settings))
    print("health:", json.dumps(client.get("/health").json()["features"], ensure_ascii=False))

    sid = client.post("/api/chat/sessions").json()["session_id"]
    reply = {}
    for text in args.message or DEFAULT_MESSAGES:
        print(f"\nUSER: {text}")
        reply = client.post(f"/api/chat/sessions/{sid}/messages", json={"text": text}).json()
        msg = reply.get("assistant_message", {})
        print(f"ASSISTANT ({msg.get('kind')}): {json.dumps(msg.get('content'), ensure_ascii=False)[:600]}")
        if reply.get("state") == "plan_proposed":
            break
    if reply.get("state") != "plan_proposed":
        print("No plan proposed; add more --message values.")
        return 1

    job = client.post(f"/api/chat/sessions/{sid}/confirm", json={"plan_version": reply["plan_version"]}).json()
    print(f"\nresearch job {job['job_id']} started")
    state = wait_job(client, job["job_id"])
    if state["status"] != "done":
        print("job failed:", state.get("error"))
        return 1
    run_id = state["result_run_id"]
    result = client.get(f"/api/runs/{run_id}").json()
    print(f"\nrun {run_id}: {result['status']} - {result['message']}")
    print("stages:", [(s["name"], s["status"]) for s in result.get("stages", [])])
    print("groups:", json.dumps(result.get("groups"), ensure_ascii=False))
    sources = {}
    for card in result.get("cards", []):
        sources[card["source"]] = sources.get(card["source"], 0) + 1
    print("cards:", len(result.get("cards", [])), "by source:", sources, "| fulltext:", json.dumps(result.get("fulltext_stats")))
    for gap in result.get("gaps", []):
        print(f"  {gap['gap_id']}: {gap['title']} (based on {', '.join(gap['based_on'])})")
    if result.get("gaps_disclaimer"):
        print("  note:", result["gaps_disclaimer"])

    if result.get("gaps"):
        verify = client.post(f"/api/runs/{run_id}/gaps/G1/verify").json()
        if verify.get("job_id"):
            vstate = wait_job(client, verify["job_id"])
            print("verify G1:", vstate["status"])
        verified = client.get(f"/api/runs/{run_id}").json()["gaps"][0].get("verification")
        print("verdict:", verified and verified["verdict"], "| evidence:", verified and len(verified["evidence"]))

    if result.get("selected_ids"):
        pid = result["selected_ids"][0]
        answer = client.post(f"/api/runs/{run_id}/papers/{pid}/chat",
                             json={"question": args.question, "session_id": sid}).json()
        print(f"\nQ about {pid}: {answer.get('answer', answer)}")
        print("refs:", [r["paper_id"] for r in answer.get("source_refs", [])], "| steps:", answer.get("steps"))

    print("\nLLM calls by role (research job):", result.get("llm_calls_by_role"))
    print("usage today:", json.dumps(client.get("/api/usage").json().get("by_role"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
