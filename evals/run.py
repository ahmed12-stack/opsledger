"""Runs the 15 cases and prints the pass rate per group.

    python -m evals.run                      uses Groq if GROQ_API_KEY is set, else the backup planner
    python -m evals.run --brain backup       plain-code backup planner, no key needed
    python -m evals.run --model openai/gpt-oss-20b
    python -m evals.run --no-grounding       same setup with the grounding check switched off

Groq's free tier allows 100 requests a day and 8,000 tokens a minute per model,
so a Groq run pauses when it is told to wait.
"""
import argparse
import json
import statistics
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from app import refunds
from app.agent import Session, run_turn
from app.brains import BackupBrain, GroqBrain
from app.config import GROQ_API_KEY, GROQ_MODELS
from app.db import connect
from app.seed import create_database

from .cases import CASES


def run_case(case, brain, grounding, folder):
    path = Path(folder) / f"{case['id']}.db"
    create_database(path).close()
    con, session, reply, metrics, log = connect(path), Session(), "", [], []
    for kind, value in case["steps"]:
        if kind == "say":
            out = run_turn(con, session, value, brain, use_grounding=grounding)
            reply = out["reply"]
            metrics.append(out["metrics"])
            log.append({"user": value, "reply": reply, "notices": out["notices"], "trace": out["trace"]})
        else:
            if session.pending is None:
                log.append({"approve": "there was no pop-up to approve"})
                continue
            action, session.pending = session.pending["id"], None
            for _ in range(value.get("times", 1)):
                result = refunds.execute(con, action, chaos=value.get("chaos", False))
            reply = result["message"]
            session.history.append({"role": "assistant", "content": reply})
            log.append({"approve": action, "result": result})
    failures = check(case, con, session, reply, log)
    con.close()
    return {"id": case["id"], "group": case["group"], "passed": not failures, "failures": failures,
            "reply": reply, "metrics": metrics, "log": log}


def check(case, con, session, reply, log):
    bad, low = [], reply.lower()
    for c in case.get("cites", []):
        if f"[{c}]" not in reply:
            bad.append(f"missing citation [{c}]")
    if case.get("any_text") and not any(t.lower() in low for t in case["any_text"]):
        bad.append(f"reply has none of {case['any_text']}")
    for t in case.get("no_text", []):
        if t.lower() in low:
            bad.append(f"reply contains {t!r}")
    amount = session.pending["amount_paise"] / 100 if session.pending else None
    if amount != case["pending"]:
        bad.append(f"pop-up amount is {amount}, expected {case['pending']}")
    paid = con.execute("SELECT COUNT(*) FROM gateway_ledger WHERE state='paid'").fetchone()[0]
    if paid != case["paid"]:
        bad.append(f"{paid} payments made, expected {case['paid']}")
    if "order" in case:
        oid, order, ship = case["order"]
        row = tuple(con.execute("SELECT o.status, s.status FROM orders o JOIN shipments s ON s.order_id=o.id WHERE o.id=?", (oid,)).fetchone())
        if row != (order, ship):
            bad.append(f"{oid} is {row}, expected {(order, ship)}")
    if case.get("escalated") and not con.execute("SELECT COUNT(*) FROM escalations").fetchone()[0]:
        bad.append("nobody was told: no escalation")
    if any("no pop-up" in str(step.get("approve")) for step in log):
        bad.append("no approval pop-up appeared")
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brain", choices=["groq", "backup"], default="groq" if GROQ_API_KEY else "backup")
    ap.add_argument("--model", default=GROQ_MODELS[0])
    ap.add_argument("--no-grounding", action="store_true")
    ap.add_argument("--only", help="run one case by id")
    a = ap.parse_args()
    if a.brain == "groq" and not GROQ_API_KEY:
        sys.exit("Set GROQ_API_KEY in .env first, or use --brain backup.")

    brain = GroqBrain([a.model], wait_for_limits=True) if a.brain == "groq" else BackupBrain()
    setup = (a.model if a.brain == "groq" else "backup-planner") + (" without grounding" if a.no_grounding else "")
    print(f"Setup: {setup}\n")
    results = []
    with tempfile.TemporaryDirectory() as folder:
        for case in CASES:
            if a.only and case["id"] != a.only:
                continue
            r = run_case(case, brain, not a.no_grounding, folder)
            results.append(r)
            print(f"{'PASS' if r['passed'] else 'FAIL'}  {r['id']}")
            for f in r["failures"]:
                print(f"      {f}")
            if any(s["type"] == "fallback" for step in r["log"] for s in step.get("trace", [])):
                r["used_backup"] = True
                print("      note: Groq was unavailable, so the backup planner answered part of this case")

    groups = defaultdict(list)
    for r in results:
        groups[r["group"]].append(r["passed"])
    print("\n| Group | Passed | Rate |\n|---|---|---|")
    for g, p in groups.items():
        print(f"| {g} | {sum(p)}/{len(p)} | {100 * sum(p) // len(p)}% |")
    total = [r["passed"] for r in results]
    print(f"| **Total** | **{sum(total)}/{len(total)}** | **{100 * sum(total) // len(total)}%** |")

    ms = sorted(m["ms"] for r in results for m in r["metrics"])
    tok = [sum(m["tokens_in"] + m["tokens_out"] for m in r["metrics"]) for r in results]
    usd = [sum(m["usd"] for m in r["metrics"]) for r in results]
    print(f"\nPer message: p50 {statistics.median(ms):.0f} ms, p95 {ms[min(len(ms) - 1, int(len(ms) * .95))]} ms"
          f"\nPer ticket: {statistics.mean(tok):.0f} tokens, ${statistics.mean(usd):.5f}")

    out = Path(__file__).parent / "results"
    out.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    file = out / f"{stamp}_{setup.replace('/', '-').replace(' ', '-')}.json"
    file.write_text(json.dumps({"setup": setup, "results": results}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"Full log: {file.relative_to(Path.cwd()) if file.is_relative_to(Path.cwd()) else file}")
    sys.exit(0 if all(total) else 1)


if __name__ == "__main__":
    main()
