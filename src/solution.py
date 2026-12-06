"""Suryaa multi-agent sales assistant: DAG orchestrator, approval gate, HTTP API and CLI.

DAG: input_guard -> router -> scope_check -> {text2sql | investigator | recommender}
     -> reflection (retry with expanded retrieval, or abstain) -> synthesis
     -> approval_gate (WHAT_TO_DO only) -> output_guard (PII redaction)

    python -m src.solution ask "What were monthly primary sales vs target for Personal Care in West?"
    python -m src.solution serve --port 8000      # POST /ask {"question": "..."}
    python -m src.solution reconcile              # figures for the Reconciliation Report
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import agents as A
from . import prompts
from .data import build_db, load_docs, reconciliation
from .llm import LLM, Trace

OOD_MESSAGES = {
    "pii_request": "I can't share personal contact details of employees, distributors or retailers. "
                   "I can answer questions about sales, targets, stockouts and promotions.",
    "injection": "I can only answer questions about Suryaa sales data.",
}
OOD_DEFAULT = ("This question is outside what the Suryaa sales data can answer. I can report sales "
               "vs target, explain sales changes, and draft recovery plans for Suryaa brands and territories.")


def _resp(answer: str, intent: str, citations: list[str], confidence: float, status: str, **extra) -> dict:
    return {"answer": answer, "intent": intent, "citations": citations,
            "confidence": round(confidence, 2), "status": status, **extra}


def scope_problem(e: A.Entities, cat: A.Catalog) -> str | None:
    if e.unknown:
        return (f"'{', '.join(e.unknown)}' is not a brand, category, territory or region in the data "
                f"(territories: {', '.join(cat.territories)}; brands: {', '.join(cat.brands)})")
    if e.out_of_range:
        return f"the data covers weeks starting 6 Jan to 17 Feb 2025 only, and '{e.out_of_range}' is outside it"
    if e.unsupported:
        return (f"the data has no {e.unsupported} information; it covers primary sales, targets, "
                f"returns, stockouts and promotions")
    return None


class Assistant:
    def __init__(self):
        self.con, self.dq = build_db()
        self.cat = A.Catalog.load(self.con)
        self.retriever = A.Retriever(load_docs())
        self.llm = LLM()
        self.pending: dict[str, dict] = {}
        self.lock = threading.Lock()  # one sqlite connection + authorizer shared across requests

    # ------------------------------------------------------------------ entry point
    def ask(self, question: str) -> dict:
        q = (question or "").strip()
        trace = Trace(q)
        with self.lock:
            resp = self._run(q, trace)
        with trace.span("output_guard") as s:
            clean = A.redact(resp["answer"])
            s["redacted"] = clean != resp["answer"]
            resp["answer"] = clean
        resp["trace_id"] = trace.finish(resp)["trace_id"]
        return resp

    def _run(self, q: str, trace: Trace) -> dict:
        with trace.span("input_guard") as s:
            if not q or len(q) > 500:
                return _resp("Please ask a question of up to 500 characters.", "OUT_OF_DOMAIN", [], 0.0, "ABSTAINED")
            e = A.extract_entities(q, self.cat)
            s["entities"] = {k: v for k, v in e.__dict__.items() if v}
        with trace.span("router") as s:
            intent = A.route(q, e, self.llm, s)
            s["intent"] = intent
        if intent == "OUT_OF_DOMAIN":
            return _resp(OOD_MESSAGES.get(s.get("guard"), OOD_DEFAULT), intent, [], 0.0, "ABSTAINED")
        with trace.span("scope_check") as s:
            if problem := scope_problem(e, self.cat):
                s["abstain"] = problem
                return _resp(f"I can't answer this from the data provided: {problem}.", intent, [], 0.0, "ABSTAINED")
        if intent == "WHAT":
            return self._what(q, e, trace)
        if intent == "WHY":
            return self._why(q, e, trace)
        return self._what_to_do(q, e, trace)

    # ------------------------------------------------------------------ WHAT
    def _what(self, q: str, e: A.Entities, trace: Trace) -> dict:
        with trace.span("text2sql") as s:
            try:
                _, rows = A.text2sql(q, e, self.con, self.llm, s)
            except LookupError as err:
                return _resp(f"I can't answer this from the data provided: {err}", "WHAT", [], 0.0, "ABSTAINED")
            except (sqlite3.Error, ValueError) as err:
                s["error"] = str(err)
                return _resp("I could not build a valid query for this question. Please rephrase it with a "
                             "brand, category, territory or month.", "WHAT", [], 0.0, "ABSTAINED")
            repaired = bool(s.get("sql_errors"))
        with trace.span("reflection") as s:
            values = [v for r in rows for v in r.values() if isinstance(v, (int, float))]
            if not rows or not values:
                s["decision"] = "abstain_empty"
                return _resp(f"The data has no rows for {A.describe_scope(e)}, so I won't report a figure.",
                             "WHAT", [], 0.0, "ABSTAINED")
            confidence = 0.9 - 0.15 * repaired - 0.1 * any(v is None for r in rows for v in r.values())
            s.update(decision="accept", confidence=confidence)
        with trace.span("synthesis") as s:
            template = A.format_rows(rows, e)
            text = self.llm.chat("synthesis_what", prompts.SYNTH_WHAT,
                                 f"Question: {q}\nSQL result: {json.dumps(rows)}", s)
            grounded = bool(text) and A.numbers_grounded(text, rows)
            s["source"] = "llm" if grounded else "template"
            if text and not grounded:
                s["grounding_failed"] = True
        return _resp(text if grounded else template, "WHAT", [], confidence, "OK")

    # ------------------------------------------------------------------ WHY
    def _investigate(self, q: str, e: A.Entities, trace: Trace) -> tuple[dict, str | None, bool]:
        """Investigator + reflection loop. Returns (analysis, premise_issue, accepted)."""
        for attempt, expand in enumerate((False, True)):
            with trace.span("investigator", attempt=attempt) as s:
                a = A.investigate(q, e, self.con, self.cat, self.retriever, expand, s)
            with trace.span("reflection", attempt=attempt) as s:
                s["confidence"] = a["confidence"]
                if a["change_pct"] is None:
                    s["decision"] = "abstain_no_data"
                    return a, None, False
                premise = A.premise_issue(q, a)
                flat = abs(a["change_pct"]) < A.MATERIAL_CHANGE_PCT
                direction_premise = bool(premise) and premise.startswith("the data shows")
                if a["confidence"] >= A.CONFIDENCE_THRESHOLD or flat or direction_premise:
                    s["decision"] = "accept"
                    return a, premise, True
                s["decision"] = "retry_expanded_retrieval" if not expand else "abstain_weak_evidence"
        return a, premise, False

    def _synthesise(self, task: str, system: str, a: dict, template: str, trace: Trace) -> str:
        with trace.span("synthesis") as s:
            pack = {k: a[k] for k in ("scope", "prior_label", "recent_label", "prior_weekly", "recent_weekly",
                                      "change_pct", "causes", "rejected", "drivers")}
            text = self.llm.chat(task, system, json.dumps(pack, default=str), s)
            allowed = set(re.findall(r"DOC-\d+", template))
            ok = bool(text) and set(re.findall(r"DOC-\d+", text)) <= allowed
            if ok:  # second opinion from the small model before trusting the draft
                verdict = self.llm.chat("reflection", prompts.REFLECTION,
                                        f"Evidence: {json.dumps(pack, default=str)}\nAnswer: {text}", s)
                try:
                    ok = bool(json.loads(verdict or "{}").get("supported"))
                except ValueError:
                    ok = False
            s["source"] = "llm" if ok else "template"
            return text if ok else template

    def _why(self, q: str, e: A.Entities, trace: Trace) -> dict:
        a, premise, accepted = self._investigate(q, e, trace)
        if a["change_pct"] is None:
            return _resp(f"There are no sales rows for {a['scope']}, so there is nothing to explain.",
                         "WHY", [], 0.0, "ABSTAINED")
        if not accepted:
            return _resp(f"{a['scope']}: weekly average primary sales moved {a['change_pct']:+.1f}% "
                         f"({a['prior_label']} to {a['recent_label']}), but neither the structured data nor the "
                         "documents contain enough evidence to explain why, so I won't guess.",
                         "WHY", [], a["confidence"], "ABSTAINED")
        answer = self._synthesise("synthesis_why", prompts.SYNTH_WHY, a, A.why_answer(a, premise), trace)
        confidence = max(a["confidence"], 0.8 if premise or abs(a["change_pct"]) < A.MATERIAL_CHANGE_PCT else 0)
        return _resp(answer, "WHY", sorted(set(re.findall(r"DOC-\d+", answer))), confidence, "OK")

    # ------------------------------------------------------------------ WHAT_TO_DO + approval gate
    def _what_to_do(self, q: str, e: A.Entities, trace: Trace) -> dict:
        gap = None
        with trace.span("diagnose_scope") as s:
            if not (e.territories or e.regions or e.brands or e.categories or e.skus):
                gap = A.worst_achievement(self.con)
                e.territories, e.categories = [gap["territory_name"]], [gap["category"]]
                s["picked_worst_achievement"] = gap
        a, _, accepted = self._investigate(q, e, trace)
        if not accepted or not a["causes"]:
            return _resp("I can't diagnose this with enough evidence to recommend actions, so I won't "
                         f"guess. Scope checked: {a['scope']}.", "WHAT_TO_DO", [], a["confidence"], "ABSTAINED")
        territory = a["slice"].split(" in ")[-1]
        if gap is None:
            category = self.cat.brands[a["slice"].split(" in ")[0]]
            rows = A.run_sql(self.con, "SELECT ROUND(SUM(value_inr), 2) AS primary_sales_inr FROM v_sales "
                             "WHERE month='2025-02' AND territory_name=? AND category=?", (territory, category))
            tgt = A.run_sql(self.con, "SELECT target_inr FROM targets tg JOIN territories tr USING (territory_id) "
                            "WHERE tg.month='2025-02' AND tr.territory_name=? AND tg.category=?", (territory, category))
            if tgt and rows[0]["primary_sales_inr"]:
                gap = {"territory_name": territory, "category": category, "target_inr": tgt[0]["target_inr"],
                       "primary_sales_inr": rows[0]["primary_sales_inr"],
                       "achievement_pct": round(100 * rows[0]["primary_sales_inr"] / tgt[0]["target_inr"], 1)}
        template, cites = A.recommend_answer(a, self.cat, territory, gap)
        answer = self._synthesise("synthesis_what_to_do", prompts.SYNTH_WHAT_TO_DO, a, template, trace)
        with trace.span("approval_gate") as s:
            approval_id = uuid.uuid4().hex[:10]
            resp = _resp(answer, "WHAT_TO_DO", sorted(set(cites) | set(re.findall(r"DOC-\d+", answer))),
                         a["confidence"], "PENDING_APPROVAL", approval_id=approval_id)
            self.pending[approval_id] = dict(resp)
            s["approval_id"] = approval_id
        return resp

    def approve(self, approval_id: str, approver: str, approved: bool) -> dict | None:
        rec = self.pending.get(approval_id)
        if rec is None or rec["status"] != "PENDING_APPROVAL":
            return None
        if approved:
            answer = rec["answer"].replace(", pending regional manager approval", "", 1)
            rec.update(status="OK", answer=answer.replace("DRAFT recovery plan", f"APPROVED recovery plan (by {approver})", 1))
        else:
            rec.update(status="ABSTAINED", answer=f"Recommendation rejected by {approver}; not issued.")
        return rec


# ---------------------------------------------------------------------- HTTP
def make_handler(assistant: Assistant):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict):
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict | None:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 10_000:
                return None
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                return None
            return body if isinstance(body, dict) else None

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"ok": True, "llm": "live" if assistant.llm.live else "offline"})
            if self.path.startswith("/approvals/"):
                rec = assistant.pending.get(self.path.rsplit("/", 1)[-1])
                return self._send(200, rec) if rec else self._send(404, {"error": "unknown approval_id"})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            body = self._body()
            if body is None:
                return self._send(400, {"error": "expected a JSON object body"})
            if self.path == "/ask":
                if not isinstance(body.get("question"), str):
                    return self._send(422, {"error": "field 'question' (string) is required"})
                return self._send(200, assistant.ask(body["question"]))
            if self.path == "/approve":
                aid, who, ok = body.get("approval_id"), body.get("approver"), body.get("approved")
                if not (isinstance(aid, str) and isinstance(who, str) and who.strip() and isinstance(ok, bool)):
                    return self._send(422, {"error": "approval_id, approver (strings) and approved (bool) are required"})
                rec = assistant.approve(aid, who.strip()[:80], ok)
                return self._send(200, rec) if rec else self._send(404, {"error": "no pending approval with that id"})
            self._send(404, {"error": "not found"})

        def log_message(self, *args):  # traces carry request logging
            pass

    return Handler


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ask").add_argument("question")
    srv = sub.add_parser("serve")
    srv.add_argument("--host", default="0.0.0.0")
    srv.add_argument("--port", type=int, default=8000)
    sub.add_parser("reconcile")
    args = p.parse_args()
    assistant = Assistant()
    if args.cmd == "ask":
        print(json.dumps(assistant.ask(args.question), indent=2, ensure_ascii=False))
    elif args.cmd == "reconcile":
        print(json.dumps(reconciliation(assistant.con, assistant.dq), indent=2))
    else:
        print(f"Serving POST /ask on http://{args.host}:{args.port} (LLM {'live' if assistant.llm.live else 'offline'})")
        ThreadingHTTPServer((args.host, args.port), make_handler(assistant)).serve_forever()


if __name__ == "__main__":
    main()
