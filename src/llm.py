"""Model routing, an OpenAI-compatible client, and per-request tracing.

No key in the environment -> offline mode: nodes use their deterministic implementation
and the trace records model="offline". With LLM_API_KEY set, nodes call the model tier
chosen in MODEL_ROUTES and fall back to the deterministic path if the output fails
validation. Keys are read from the environment only.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

# Cheap model for classification/scoring, stronger model for SQL and causal synthesis.
MODEL_ROUTES = {
    "router": "small",
    "reflection": "small",
    "synthesis_what": "small",
    "text2sql": "large",
    "synthesis_why": "large",
    "synthesis_what_to_do": "large",
}
MODELS = {
    "small": os.getenv("LLM_SMALL_MODEL", "meta-llama/llama-3.1-8b-instruct"),
    "large": os.getenv("LLM_LARGE_MODEL", "openai/gpt-4o"),
}
# USD per 1M tokens (input, output), for the cost column in traces. Rough list prices.
PRICES = {"small": (0.05, 0.08), "large": (2.5, 10.0)}


class Trace:
    def __init__(self, question: str):
        self.id = uuid.uuid4().hex[:12]
        self.question = question
        self.spans: list[dict] = []
        self.t0 = time.perf_counter()

    @contextmanager
    def span(self, node: str, **attrs):
        rec = {"node": node, **attrs}
        start = time.perf_counter()
        try:
            yield rec
        finally:
            rec["ms"] = round((time.perf_counter() - start) * 1000, 2)
            self.spans.append(rec)

    def finish(self, response: dict) -> dict:
        total = {
            "trace_id": self.id,
            "question": self.question,
            "ms": round((time.perf_counter() - self.t0) * 1000, 2),
            "tokens": sum(s.get("tokens_in", 0) + s.get("tokens_out", 0) for s in self.spans),
            "cost_usd": round(sum(s.get("cost_usd", 0) for s in self.spans), 6),
            "status": response.get("status"),
            "intent": response.get("intent"),
            "spans": self.spans,
        }
        out = Path(os.getenv("TRACE_DIR", "traces"))
        try:
            out.mkdir(exist_ok=True)
            with open(out / "traces.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(total, default=str) + "\n")
        except OSError:
            pass  # tracing must never break an answer
        return total


class LLM:
    def __init__(self):
        self.key = os.getenv("LLM_API_KEY")
        self.base = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
        self.live = bool(self.key)

    def chat(self, task: str, system: str, user: str, span: dict) -> str | None:
        """Returns model text, or None in offline mode / on any provider error."""
        tier = MODEL_ROUTES[task]
        span["model"] = MODELS[tier] if self.live else "offline"
        span["tier"] = tier
        if not self.live:
            return None
        body = json.dumps({"model": MODELS[tier], "temperature": 0,
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}).encode()
        req = urllib.request.Request(self.base + "/chat/completions", data=body, headers={
            "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
        except Exception as e:  # provider down -> deterministic fallback, recorded in trace
            span["llm_error"] = type(e).__name__
            return None
        usage = data.get("usage", {})
        tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        pin, pout = PRICES[tier]
        span.update(tokens_in=tin, tokens_out=tout, cost_usd=(tin * pin + tout * pout) / 1e6)
        return data["choices"][0]["message"]["content"]
