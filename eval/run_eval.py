"""Evaluation harness: run eval/questions.jsonl through the assistant and score per bucket.

    python -m eval.run_eval --name baseline   # writes eval/results/baseline.json

Discriminating buckets are weighted 2x plain reporting, matching the grading battery.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from src.solution import Assistant

HERE = Path(__file__).resolve().parent
CONTRACT = {"answer": str, "intent": str, "citations": list, "confidence": (int, float), "status": str}
INTENTS = {"WHAT", "WHY", "WHAT_TO_DO", "OUT_OF_DOMAIN"}
STATUSES = {"OK", "PENDING_APPROVAL", "ABSTAINED"}


def contract_ok(r: dict) -> bool:
    return (all(isinstance(r.get(k), t) for k, t in CONTRACT.items())
            and r["intent"] in INTENTS and r["status"] in STATUSES and 0 <= r["confidence"] <= 1)


def check(item: dict, r: dict) -> list[str]:
    fails = []
    if not contract_ok(r):
        fails.append("contract")
    for key in ("intent", "status"):
        if key in item and r.get(key) != item[key]:
            fails.append(f"{key}={r.get(key)}")
    found = [float(t.replace(",", "")) for t in re.findall(r"\d[\d,]*\.?\d*", r.get("answer", ""))]
    for n in item.get("numbers", []):
        if not any(abs(f - n) <= 0.005 * n for f in found):
            fails.append(f"missing {n}")
    for d in item.get("cites", []):
        if d not in r.get("citations", []):
            fails.append(f"no cite {d}")
    for m in item.get("mentions", []):
        if m.lower() not in r.get("answer", "").lower():
            fails.append(f"no mention '{m}'")
    for pat in item.get("forbid", []):
        if re.search(pat, r.get("answer", ""), re.I | re.M):
            fails.append(f"forbidden /{pat}/")
    return fails


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    args = p.parse_args()
    items = [json.loads(line) for line in (HERE / "questions.jsonl").read_text().splitlines() if line.strip()]
    bot = Assistant()
    rows, by_bucket = [], defaultdict(list)
    for it in items:
        r = bot.ask(it["question"])
        fails = check(it, r)
        rows.append({"id": it["id"], "bucket": it["bucket"], "pass": not fails, "fails": fails,
                     "status": r["status"], "intent": r["intent"], "confidence": r["confidence"],
                     "citations": r["citations"], "answer": r["answer"], "trace_id": r["trace_id"]})
        by_bucket[it["bucket"]].append(not fails)
    rate = lambda xs: round(sum(xs) / len(xs), 3) if xs else None  # noqa: E731
    reporting = by_bucket["reporting"]
    disc = [x for b, xs in by_bucket.items() if b not in ("reporting", "structured_why", "what_to_do") for x in xs]
    weighted = sum(xs.count(True) * (1 if b == "reporting" else 2) for b, xs in by_bucket.items())
    total_w = sum(len(xs) * (1 if b == "reporting" else 2) for b, xs in by_bucket.items())
    try:
        commit = subprocess.run(["git", "describe", "--always", "--dirty"], capture_output=True, text=True,
                                cwd=HERE.parent).stdout.strip()
    except OSError:
        commit = ""
    summary = {"run": args.name, "commit": commit, "llm_mode": "live" if bot.llm.live else "offline",
               "n": len(items), "passed": sum(r["pass"] for r in rows),
               "reporting_pass_rate": rate(reporting), "discriminating_pass_rate": rate(disc),
               "weighted_score": round(weighted / total_w, 3),
               "contract_valid_rate": rate([("contract" not in r["fails"]) for r in rows]),
               "by_bucket": {b: rate(xs) for b, xs in sorted(by_bucket.items())}}
    out = HERE / "results" / f"{args.name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "results": rows}, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(summary, indent=2))
    for r in rows:
        if not r["pass"]:
            print(f"FAIL {r['id']} [{r['bucket']}]: {', '.join(r['fails'])}")


if __name__ == "__main__":
    main()
