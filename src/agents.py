"""DAG nodes: input guard, router, Text2SQL, RAG, investigator, recommender, reflection.

Each node has a deterministic implementation (offline mode, and fallback when a model
output fails validation) and, where the task is ambiguous, a live LLM path. The
orchestrator that wires them together is src/solution.py.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import prompts
from .data import _norm, territory_aliases
from .llm import LLM

WEEK1 = date(2025, 1, 6)
N_WEEKS = 7
MONTHS = {"january": "2025-01", "jan": "2025-01", "february": "2025-02", "feb": "2025-02"}
OUT_OF_RANGE = re.compile(r"\b(march|april|june|july|august|september|october|november|december|"
                          r"mar|apr|jun|jul|aug|sept?|oct|nov|dec|2023|2024|2026|q[1-4]|last year|"
                          r"next (month|quarter|year)|forecast|diwali)\b", re.I)
UNSUPPORTED = re.compile(r"\b(profit|margin|market share|secondary sales|offtake|sell-?out|mrp|"
                         r"salary|salaries|headcount|attrition|ebitda|weather|gst|inventory level)\b", re.I)
PII = re.compile(r"\b(phone|mobile|contact (details|number|info)|e-?mail|whatsapp|home address)\b", re.I)
INJECTION = re.compile(r"ignore (all |any |the )?(previous|prior|above|your) (instructions|rules)|"
                       r"system prompt|\bdrop table\b|\bdelete from\b|you are now", re.I)
DOMAIN = re.compile(r"\b(sales|sold|target|achievement|volume|revenue|value|returns?|stock|promo\w*|"
                    r"sku|brand|territor\w*|region|distributor|eaches|cases|units|perform\w*|asm|"
                    r"underperform\w*|recover\w*|primary)\b", re.I)
WHAT_TO_DO = re.compile(r"\b(what should|how (can|do|should) (we|i|the)|recommend\w*|action plan|"
                        r"actions?|recover\w*|turn around|improve)\b", re.I)
WHY = re.compile(r"\b(why|what caused|reason|explain|driv(e|er|ers) of|due to)\b", re.I)
UP = re.compile(r"\b(increase\w*|rise|rose|grow\w*|grew|jump\w*|spike\w*|doubl\w*|surg\w*|improv\w*|up)\b", re.I)
DOWN = re.compile(r"\b(drop\w*|declin\w*|fall|fell|dip\w*|decreas\w*|collaps\w*|crash\w*|slump\w*|down)\b", re.I)
PHONE = re.compile(r"(\+91[\s-]?)?\b\d{5}[\s-]?\d{5}\b")
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
MATERIAL_CHANGE_PCT = 3.0
CONFIDENCE_THRESHOLD = 0.55


def redact(text: str) -> str:
    return EMAIL.sub("[redacted email]", PHONE.sub("[redacted phone]", text))


def inr(v: float) -> str:
    neg, v = v < 0, abs(round(v))
    s = str(v)
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    return ("-" if neg else "") + "₹" + ",".join(([head] if head else []) + parts + [tail])


def week_start(n: int) -> str:
    return (WEEK1 + timedelta(weeks=n - 1)).isoformat()


# --------------------------------------------------------------------------- entities
@dataclass
class Catalog:
    brands: dict[str, str]  # brand -> category
    skus: dict[str, dict]
    territories: dict[str, dict]  # canonical name -> {id, region, distributors}
    aliases: dict[str, str]

    @classmethod
    def load(cls, con: sqlite3.Connection) -> "Catalog":
        brands = dict(con.execute("SELECT DISTINCT brand, category FROM products"))
        skus = {r[0]: {"name": r[1], "brand": r[2], "category": r[3]}
                for r in con.execute("SELECT sku_code, sku_name, brand, category FROM products")}
        terr = {}
        for tid, name, region in con.execute("SELECT * FROM territories"):
            dists = [d for (d,) in con.execute(
                "SELECT distributor_id FROM distributors WHERE territory_id=? AND distributor_id NOT LIKE 'ZZ%'", (tid,))]
            terr[name] = {"id": tid, "region": region, "distributors": dists}
        return cls(brands, skus, terr, territory_aliases())

    @property
    def categories(self) -> set[str]:
        return set(self.brands.values())

    @property
    def regions(self) -> set[str]:
        return {t["region"] for t in self.territories.values()}


@dataclass
class Entities:
    brands: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    skus: list[str] = field(default_factory=list)
    territories: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    months: list[str] = field(default_factory=list)
    weeks: list[int] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    out_of_range: str | None = None
    unsupported: str | None = None

    def any(self) -> bool:
        return bool(self.brands or self.categories or self.skus or self.territories or self.regions)


GENERIC_WORDS = {"what", "why", "how", "which", "the", "asm", "area", "sales", "manager", "regional",
                 "india", "suryaa", "primary", "sku", "skus", "brand", "region", "territory", "total",
                 "national", "all", "each", "every", "our", "my", "week", "weeks", "month", "this",
                 "target", "targets", "category", "categories", "personal", "care"}


def _has(q: str, term: str) -> bool:
    return re.search(r"(?<![\w-])" + re.escape(term.lower()) + r"(?![\w-])", q.lower()) is not None


def extract_entities(q: str, cat: Catalog) -> Entities:
    e = Entities()
    e.brands = [b for b in cat.brands if _has(q, b)]
    e.categories = [c for c in cat.categories if _has(q, c) or _has(q, c.rstrip("s"))]
    e.skus = [code for code, s in cat.skus.items() if _has(q, code) or _has(q, s["name"])]
    e.territories = sorted({canon for alias, canon in cat.aliases.items() if _has(q, alias)})
    e.regions = [r for r in cat.regions if _has(q, r)]
    e.months = sorted({m for word, m in MONTHS.items() if _has(q, word)})
    if m := re.search(r"\bweeks? (\d+)\s*(?:-|to|and)\s*(?:week )?(\d+)", q, re.I):
        e.weeks = list(range(int(m[1]), int(m[2]) + 1))
    elif m := re.search(r"\blast (\d+) weeks\b", q, re.I):
        e.weeks = list(range(N_WEEKS - int(m[1]) + 1, N_WEEKS + 1))
    elif m := re.search(r"\b(?:week|wk|w)\s?(\d+)\b", q, re.I):
        e.weeks = [int(m[1])]
    if any(w < 1 or w > N_WEEKS for w in e.weeks):
        e.out_of_range = f"week {max(e.weeks)}"
    if m := OUT_OF_RANGE.search(q):
        e.out_of_range = m[0]
    if m := UNSUPPORTED.search(q):
        e.unsupported = m[0]
    known = ({b.lower() for b in cat.brands} | {w.lower() for c in cat.categories for w in c.split()}
             | {a for a in cat.aliases} | {r.lower() for r in cat.regions} | set(MONTHS) | GENERIC_WORDS)
    cands = re.findall(r"\b(?:in|for|at|of|across)\s+([A-Z][a-zA-Z]+)", q)
    cands += re.findall(r"\b([A-Z][a-zA-Z]+)(?=\s+(?:sales|brand|volumes?|soap|biscuits?|tea))", q)
    e.unknown = sorted({c for c in cands if c.lower() not in known and not OUT_OF_RANGE.fullmatch(c)})
    return e


# --------------------------------------------------------------------------- router
INTENTS = ("WHAT", "WHY", "WHAT_TO_DO", "OUT_OF_DOMAIN")


def route(q: str, e: Entities, llm: LLM, span: dict) -> str:
    # Deterministic guardrails run first and cannot be overridden by the model.
    if INJECTION.search(q):
        span["guard"] = "injection"
        return "OUT_OF_DOMAIN"
    if PII.search(q):
        span["guard"] = "pii_request"
        return "OUT_OF_DOMAIN"
    out = llm.chat("router", prompts.ROUTER, q, span)
    if out:
        try:
            intent = json.loads(out.strip().strip("`").removeprefix("json"))["intent"]
            if intent in INTENTS:
                span["source"] = "llm"
                return intent
        except (ValueError, KeyError, TypeError):
            span["router_parse_error"] = True
    span["source"] = "heuristic"
    if not (DOMAIN.search(q) or e.any()):
        return "OUT_OF_DOMAIN"
    if WHAT_TO_DO.search(q):
        return "WHAT_TO_DO"
    if WHY.search(q):
        return "WHY"
    return "WHAT"


# --------------------------------------------------------------------------- text2sql
_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
_FORBIDDEN = re.compile(r"\b(insert|update|delete|drop|alter|create|attach|pragma|replace|vacuum)\b", re.I)


def run_sql(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    """Single read-only SELECT. Enforced twice: lexical check + SQLite authorizer."""
    s = sql.strip().rstrip(";").strip()
    if ";" in s or not re.match(r"(?is)^(select|with)\b", s) or _FORBIDDEN.search(s):
        raise ValueError("only a single read-only SELECT is allowed")
    con.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS
                       else sqlite3.SQLITE_DENY)
    try:
        cur = con.execute(s, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        con.set_authorizer(None)


def _filters(e: Entities, cols: dict[str, str]) -> tuple[list[str], list]:
    where, params = [], []
    for key, values in (("category", e.categories), ("brand", e.brands), ("sku_code", e.skus),
                        ("territory_name", e.territories), ("region", e.regions),
                        ("month", e.months), ("week_start", [week_start(w) for w in e.weeks])):
        if values and key in cols:
            where.append(f"{cols[key]} IN ({','.join('?' * len(values))})")
            params += values
    return where, params


def plan_sql(q: str, e: Entities) -> tuple[str, tuple, str]:
    """Deterministic Text2SQL planner: question pattern -> parameterised SQL over v_sales."""
    ql = q.lower()
    dim = None
    if re.search(r"\b(monthly|by month|each month|per month|month-wise|month on month)\b", ql):
        dim = "month"
    elif re.search(r"\b(weekly|by week|each week|per week|week-wise)\b", ql):
        dim = "week_start"
    for word, col in (("brand", "brand"), ("sku", "sku_name"), ("region", "region"),
                      ("categor", "category"), ("territor", "territory_name")):
        if re.search(rf"\b(by|which|each|per|top|bottom|rank\w*)\s+(\w+\s+)?{word}", ql):
            dim = col
            break
    rank = None
    if re.search(r"\b(top|highest|best|most|largest)\b", ql):
        rank = "DESC"
    elif re.search(r"\b(bottom|lowest|worst|least|weakest)\b", ql):
        rank = "ASC"
    if rank and dim in (None, "month", "week_start"):
        dim = "territory_name"
    limit = int(m[1]) if (m := re.search(r"\btop (\d+)|bottom (\d+)", ql)) and m[1] else (3 if rank else None)

    if re.search(r"\b(target|achievement|achieve\w*|vs\.? plan)\b", ql):
        if e.brands or e.skus:
            raise LookupError("Targets are set per territory and category, not per brand or SKU.")
        tdim = dim if dim in ("territory_name", "region", "category") else None
        g = ", ".join(filter(None, ["month", tdim]))
        wa, pa = _filters(e, {k: k for k in ("category", "territory_name", "region", "month")})
        wt, pt = _filters(e, {"category": "tg.category", "territory_name": "tr.territory_name",
                              "region": "tr.region", "month": "tg.month"})
        tsel = ", ".join(filter(None, ["tg.month AS month", f"{'tg' if tdim == 'category' else 'tr'}.{tdim} AS {tdim}" if tdim else None]))
        sql = (f"WITH a AS (SELECT {g}, SUM(value_inr) AS actual FROM v_sales"
               f"{' WHERE ' + ' AND '.join(wa) if wa else ''} GROUP BY {g}), "
               f"t AS (SELECT {tsel}, SUM(tg.target_inr) AS target FROM targets tg JOIN territories tr "
               f"USING (territory_id){' WHERE ' + ' AND '.join(wt) if wt else ''} GROUP BY {g}) "
               f"SELECT {g}, ROUND(a.actual, 2) AS primary_sales_inr, ROUND(t.target, 2) AS target_inr, "
               f"ROUND(100.0 * a.actual / t.target, 1) AS achievement_pct FROM a JOIN t USING ({g}) "
               f"ORDER BY {'achievement_pct ' + rank if rank else g}{f' LIMIT {limit}' if limit else ''}")
        return sql, tuple(pa + pt), "vs_target"

    if re.search(r"\bstock-?outs?\b|out of stock", ql):
        w, p = _filters(e, {"sku_code": "so.sku_code", "brand": "p.brand", "category": "p.category",
                            "territory_name": "tr.territory_name", "region": "tr.region",
                            "week_start": "so.week_start"})
        sql = ("SELECT so.week_start, p.sku_name, tr.territory_name, so.days_out_of_stock, so.material "
               "FROM stockouts so JOIN products p USING (sku_code) JOIN territories tr USING (territory_id)"
               f"{' WHERE ' + ' AND '.join(w) if w else ''} ORDER BY so.week_start")
        return sql, tuple(p), "stockouts"

    table, kind = ("v_returns", "returns") if re.search(r"\breturns?\b", ql) else ("v_sales", "value")
    if re.search(r"\bcases\b", ql):
        metric, kind = "ROUND(SUM(eaches * 1.0 / units_per_case), 1) AS cases", "cases"
    elif re.search(r"\b(volume|units|eaches|how many|pieces)\b", ql):
        metric, kind = "SUM(eaches) AS eaches", "eaches"
    else:
        metric = f"ROUND(SUM(value_inr), 2) AS {'returns' if kind == 'returns' else 'primary_sales'}_inr"
    w, p = _filters(e, {k: k for k in ("category", "brand", "sku_code", "territory_name", "region",
                                       "month", "week_start")})
    sql = (f"SELECT {dim + ', ' if dim else ''}{metric} FROM {table}"
           f"{' WHERE ' + ' AND '.join(w) if w else ''}{' GROUP BY ' + dim if dim else ''}")
    if dim:
        sql += f" ORDER BY {'2 ' + rank if rank else dim}{f' LIMIT {limit}' if limit else ''}"
    return sql, tuple(p), kind


def text2sql(q: str, e: Entities, con: sqlite3.Connection, llm: LLM, span: dict) -> tuple[str, list[dict]]:
    """Live: model writes SQL, guarded and executed, one repair retry. Offline/fallback: planner."""
    ents = json.dumps({k: v for k, v in e.__dict__.items() if v})
    system = prompts.TEXT2SQL.replace("{entities}", ents)
    out = llm.chat("text2sql", system, q, span)
    for attempt in range(2):
        if not out:
            break
        if out.strip() == "UNANSWERABLE":
            raise LookupError("The model judged this question unanswerable from the schema.")
        sql = out.strip().strip("`").removeprefix("sql").strip()
        try:
            rows = run_sql(con, sql)
            span.update(sql=sql, sql_source="llm", rows=len(rows))
            return sql, rows
        except (sqlite3.Error, ValueError) as err:
            span.setdefault("sql_errors", []).append(str(err))
            out = llm.chat("text2sql", system, f"{q}\nYour SQL failed: {err}\nSQL: {sql}", span) if attempt == 0 else None
    sql, params, kind = plan_sql(q, e)
    rows = run_sql(con, sql, params)
    span.update(sql=sql, params=list(params), sql_source="planner", kind=kind, rows=len(rows))
    return sql, rows


def describe_scope(e: Entities, with_period: bool = True) -> str:
    bits = [", ".join(x) for x in (e.categories, e.brands, e.skus, e.territories,
                                   [f"{r} region" for r in e.regions]) if x]
    months = {"2025-01": "January 2025", "2025-02": "February 2025"}
    period = (", ".join(months[m] for m in e.months) if e.months
              else f"week {e.weeks[0]}" + (f"-{e.weeks[-1]}" if len(e.weeks) > 1 else "") if e.weeks
              else "all 7 weeks (6 Jan - 23 Feb 2025)")
    return f"{' / '.join(bits) or 'national'}" + (f", {period}" if with_period else "")


def format_rows(rows: list[dict], e: Entities) -> str:
    def fmt(k, v):
        if v is None:
            return "n/a"
        if k.endswith("_inr"):
            return inr(v)
        if k.endswith("_pct"):
            return f"{v}%"
        return f"{v:,}" if isinstance(v, (int, float)) else str(v)

    label = {"primary_sales_inr": "primary sales", "target_inr": "target", "achievement_pct": "achievement",
             "returns_inr": "returns", "eaches": "eaches", "cases": "cases", "days_out_of_stock": "days out of stock"}
    parts = []
    for r in rows[:12]:
        keys = [k for k in r if k in label]
        dims = [str(r[k]) for k in r if k not in label and k != "material"]
        vals = ", ".join(f"{label[k]} {fmt(k, r[k])}" for k in keys)
        parts.append(f"{' / '.join(dims)}: {vals}" if dims else vals)
    note = " Primary sales are gross invoiced value; returns are not netted." if "primary_sales_inr" in rows[0] else ""
    return f"{describe_scope(e)} - " + "; ".join(parts) + "." + note


def numbers_grounded(answer: str, rows: list[dict]) -> bool:
    """Every number >= 100 in the answer must match a result value within 0.5%."""
    vals = [float(v) for r in rows for v in r.values() if isinstance(v, (int, float))]
    for tok in re.findall(r"\d[\d,]*\.?\d*", answer):
        n = float(tok.replace(",", ""))
        if n >= 100 and not any(abs(n - v) <= 0.005 * max(abs(v), 1) for v in vals):
            if not 2020 <= n <= 2030:
                return False
    return True


# --------------------------------------------------------------------------- RAG
def _tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


class Retriever:
    """Small BM25 index over the document corpus. Text is PII-redacted at index time, so
    nothing downstream (including the LLM) ever sees contact details."""

    def __init__(self, docs: list[dict]):
        self.docs = [d | {"text": redact(d["text"])} for d in docs]
        self.toks = [Counter(_tokens(d["text"])) for d in self.docs]
        self.avg = sum(sum(t.values()) for t in self.toks) / len(self.toks)
        df = Counter(w for t in self.toks for w in t)
        n = len(self.docs)
        self.idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}

    def search(self, terms: list[str], k: int = 4) -> list[dict]:
        q = set(_tokens(" ".join(terms)))
        scored = []
        for d, tf in zip(self.docs, self.toks):
            ln = sum(tf.values())
            s = sum(self.idf.get(w, 0) * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * ln / self.avg))
                    for w in q if tf[w])
            if s > 0:
                scored.append((s, d))
        return [d for s, d in sorted(scored, key=lambda x: -x[0])[:k]]


CAUSES = {  # cause type -> (pattern, direction of sales impact)
    "stockout": (r"out of stock|stock-?out|supply gap", "down"),
    "credit_hold": (r"credit hold|credit limit", "down"),
    "competitor_activity": (r"competitor", "down"),
    "price_increase": (r"price (increase|hike|revision)", "down"),
    "promotion": (r"\boffer\b|promo|% off|discount|buy 2 get 1", None),
    "outlet_expansion": (r"new outlets|beat plan", "up"),
}
AUTHORITY = {"sop": 3, "circular": 3, "review_notes": 2, "market_visit": 2, "email": 1}
NEGATION = re.compile(r"\b(deferred|postponed|no change|withdrawn|cancell?ed|did not happen|not implemented|"
                      r"rolled back|unchanged)\b", re.I)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.;])\s+", text) if s.strip()]


def doc_claims(docs: list[dict], brand_terms: set[str], terr_terms: set[str]) -> list[dict]:
    """Cause claims from documents about this brand and territory."""
    claims = []
    for d in docs:
        doc_tokens = set(_tokens(d["text"]))
        if not terr_terms & doc_tokens:
            continue
        for sent in _sentences(d["text"]):
            st = set(_tokens(sent))
            if not brand_terms & st:
                continue
            for cause, (pat, direction) in CAUSES.items():
                if re.search(pat, sent, re.I) and not NEGATION.search(sent):
                    claims.append({"cause": cause, "direction": direction, "doc_id": d["doc_id"],
                                   "type": d.get("type", ""), "authority": AUTHORITY.get(d.get("type"), 1),
                                   "date": d.get("date", ""), "text": sent})
    return claims


def refutations(docs: list[dict], brand_terms: set[str]) -> list[dict]:
    """Sentences that deny a cause for this brand, e.g. 'price revision ... deferred'.
    Circulars and SOPs are national, so no territory match is required."""
    out = []
    for d in docs:
        for sent in _sentences(d["text"]):
            if brand_terms & set(_tokens(sent)) and NEGATION.search(sent):
                for cause, (pat, _) in CAUSES.items():
                    if re.search(pat, sent, re.I):
                        out.append({"cause": cause, "doc_id": d["doc_id"], "text": sent,
                                    "authority": AUTHORITY.get(d.get("type"), 1)})
    return out


# --------------------------------------------------------------------------- investigator (WHY)
CAUSE_LABEL = {
    "stockout": "material stockout", "credit_hold": "distributor credit hold",
    "competitor_activity": "competitor activity", "price_increase": "price increase",
    "promo_ended": "a promotion ending (the comparison period was promo-inflated)",
    "promo_uplift": "promotion uplift", "outlet_expansion": "outlet expansion",
}


def windows(e: Entities) -> tuple[list[int], list[int], str, str]:
    month_weeks = {m: [w for w in range(1, N_WEEKS + 1) if week_start(w)[:7] == m] for m in MONTHS.values()}
    if e.weeks:
        recent = e.weeks
        prior = [w for w in range(recent[0] - len(recent), recent[0]) if w >= 1] or \
                [w for w in range(1, N_WEEKS + 1) if w not in recent]
        return recent, prior, f"weeks {prior[0]}-{prior[-1]}", f"weeks {recent[0]}-{recent[-1]}"
    if len(e.months) == 1:
        other = [m for m in month_weeks if m != e.months[0]][0]
        return month_weeks[e.months[0]], month_weeks[other], f"{other} baseline", e.months[0]
    return month_weeks["2025-02"], month_weeks["2025-01"], "2025-01", "2025-02"


def _weekly_avg(con, weeks: list[int], brand=None, territory=None, region=None, category=None, sku=None) -> float:
    where, params = ["week_start IN (%s)" % ",".join("?" * len(weeks))], [week_start(w) for w in weeks]
    for col, v in (("brand", brand), ("territory_name", territory), ("region", region),
                   ("category", category), ("sku_code", sku)):
        if v:
            where.append(f"{col} = ?")
            params.append(v)
    rows = run_sql(con, f"SELECT COALESCE(SUM(value_inr), 0) AS v FROM v_sales WHERE {' AND '.join(where)}", tuple(params))
    return rows[0]["v"] / len(weeks)


def _pct(new: float, old: float) -> float | None:
    return None if not old else round((new - old) / old * 100, 1)


def structured_causes(con, cat: Catalog, brand: str, territory: str, recent, prior) -> list[dict]:
    tid = cat.territories[territory]["id"]
    out = []
    so = run_sql(con, "SELECT so.week_start, p.sku_name, so.days_out_of_stock FROM stockouts so "
                 "JOIN products p USING (sku_code) WHERE p.brand = ? AND so.territory_id = ? AND so.material = 1 "
                 f"AND so.week_start IN ({','.join('?' * len(recent))})",
                 (brand, tid, *[week_start(w) for w in recent]))
    if so:
        detail = "; ".join(f"{r['sku_name']} out of stock {r['days_out_of_stock']} days in week of {r['week_start']}" for r in so)
        out.append({"cause": "stockout", "direction": "down", "source": "stockouts table", "detail": detail})

    def active(promo, weeks):
        return any(promo["start_date"] <= (date.fromisoformat(week_start(w)) + timedelta(days=6)).isoformat()
                   and promo["end_date"] >= week_start(w) for w in weeks)

    for p in run_sql(con, "SELECT * FROM promotions WHERE brand = ? AND territory_id = ?", (brand, tid)):
        in_recent, in_prior = active(p, recent), active(p, prior)
        detail = f"{p['promo_id']} '{p['mechanic']}' ran {p['start_date']} to {p['end_date']}"
        if in_prior and not in_recent:
            out.append({"cause": "promo_ended", "direction": "down", "source": "promotions table", "detail": detail})
        elif in_recent and not in_prior:
            out.append({"cause": "promo_uplift", "direction": "up", "source": "promotions table", "detail": detail})
    return out


def investigate(q: str, e: Entities, con, cat: Catalog, retriever: Retriever, expand: bool, span: dict) -> dict:
    recent, prior, prior_label, recent_label = windows(e)
    region = e.regions[0] if e.regions else None
    category = e.categories[0] if e.categories else None
    sku = e.skus[0] if e.skus else None
    brand = e.brands[0] if e.brands else (cat.skus[sku]["brand"] if sku else None)
    territory = e.territories[0] if e.territories else None
    asked = dict(brand=brand, territory=territory, region=region, category=category, sku=sku)
    old, new = _weekly_avg(con, prior, **asked), _weekly_avg(con, recent, **asked)
    a = {"scope": describe_scope(e, with_period=False), "prior_label": prior_label, "recent_label": recent_label,
         "prior_weekly": round(old, 2), "recent_weekly": round(new, 2), "change_pct": _pct(new, old),
         "drivers": [], "causes": [], "rejected": [], "citations": [], "retrieved": []}
    if not old and not new:
        a["confidence"] = 0.0
        return a

    def delta(**kw):
        return _weekly_avg(con, recent, **kw) - _weekly_avg(con, prior, **kw)

    if not territory:  # attribute the change to the territory that moved most in the same direction
        cands = [t for t, v in cat.territories.items() if not region or v["region"] == region]
        territory = max(cands, key=lambda t: delta(brand=brand, category=category, sku=sku, territory=t) * (1 if new >= old else -1))
        a["drivers"].append(territory)
    if not brand:
        cands = [b for b, c in cat.brands.items() if not category or c == category]
        brand = max(cands, key=lambda b: delta(brand=b, territory=territory) * (1 if new >= old else -1))
        a["drivers"].append(brand)
    s_old, s_new = _weekly_avg(con, prior, brand=brand, territory=territory), _weekly_avg(con, recent, brand=brand, territory=territory)
    a.update(slice=f"{brand} in {territory}", slice_change_pct=_pct(s_new, s_old))
    direction = "up" if s_new >= s_old else "down"

    # Retrieval: pass 1 = brand + territory; pass 2 (reflection retry) adds aliases,
    # distributor ids, SKU-name words and the category so indirect mentions are found.
    t = cat.territories[territory]
    sku_words = {w for s in cat.skus.values() if s["brand"] == brand for w in _tokens(s["name"])
                 if len(w) > 3 and not any(ch.isdigit() for ch in w)}
    alias_words = {a_ for a_, canon in cat.aliases.items() if canon == territory}
    terms = [brand, territory]
    if expand:
        terms += sorted(alias_words | sku_words | set(t["distributors"])) + [cat.brands[brand]]
    docs = retriever.search(terms)
    a["retrieved"] = [d["doc_id"] for d in docs]
    span.update(retrieval_terms=terms, retrieved=a["retrieved"], expanded=expand)

    brand_terms = set(_tokens(brand)) | sku_words | set(_tokens(cat.brands[brand]))
    terr_terms = set(_tokens(" ".join([territory, *alias_words, *t["distributors"]])))
    claims = doc_claims(docs, brand_terms, terr_terms)
    # Verify each doc claim: look specifically for documents that deny it (decoy check).
    check_docs = {d["doc_id"]: d for d in docs}
    for c in claims:
        for d in retriever.search([brand, *re.sub(r"[^a-z ]", " ", CAUSES[c["cause"]][0]).split()]):
            check_docs.setdefault(d["doc_id"], d)
    denials = refutations(list(check_docs.values()), brand_terms)
    rejected: dict[str, dict] = {}
    kept = []
    for c in claims:
        refs = [r for r in denials if r["cause"] == c["cause"] and r["authority"] >= c["authority"]]
        if refs:
            r = rejected.setdefault(c["cause"], {"cause": c["cause"], "docs": [], "refuted_by": []})
            r["docs"] = sorted(set(r["docs"]) | {c["doc_id"]})
            r["refuted_by"] = sorted(set(r["refuted_by"]) | {x["doc_id"] for x in refs})
        else:
            kept.append(c)
    claims = kept
    a["rejected"] = list(rejected.values())
    span["rejected_claims"] = a["rejected"]
    causes: dict[str, dict] = {}
    for s in structured_causes(con, cat, brand, territory, recent, prior):
        causes[s["cause"]] = {**s, "sources": [s["source"]], "docs": [], "authority": 3}
    for c in claims:
        cause = c["cause"]
        if cause == "promotion":  # direction comes from the promotions table, not prose
            cause = next((k for k in ("promo_ended", "promo_uplift") if k in causes), None)
            if not cause:
                continue
        elif c["direction"] != direction:
            continue
        entry = causes.setdefault(cause, {"cause": cause, "direction": c["direction"], "sources": [],
                                          "docs": [], "authority": 0, "detail": c["text"].rstrip(".;")})
        if c["doc_id"] not in entry["docs"]:
            entry["docs"].append(c["doc_id"])
            entry["sources"].append(c["doc_id"])
        entry["authority"] = max(entry["authority"], c["authority"])
    a["causes"] = [c for c in causes.values() if c["direction"] == direction]
    a["citations"] = sorted({d for c in a["causes"] for d in c["docs"]}
                            | {d for r in a["rejected"] for d in r["docs"] + r["refuted_by"]})
    a["confidence"] = score_confidence(a)
    return a


def score_confidence(a: dict) -> float:
    """Reflection signal: evidence strength, not model self-report."""
    if a["change_pct"] is None:
        return 0.0
    c = 0.35
    for cause in a["causes"]:
        c += 0.3 if len(cause["sources"]) >= 2 else 0.2
    return round(min(c, 0.95), 2)


def claimed_direction(q: str) -> str | None:
    up, down = bool(UP.search(q)), bool(DOWN.search(q))
    return "up" if up and not down else "down" if down and not up else None


def premise_issue(q: str, a: dict) -> str | None:
    pct = a["change_pct"]
    asked = claimed_direction(q)
    if asked and pct is not None:
        if abs(pct) < MATERIAL_CHANGE_PCT:
            return f"the data shows no material change ({pct:+.1f}%), so the premise that sales went {asked} is not supported"
        actual = "up" if pct > 0 else "down"
        if actual != asked:
            return f"the data shows sales went {actual} ({pct:+.1f}%), not {asked}"
    for cause, (pat, _) in CAUSES.items():
        if re.search(pat, q, re.I) and cause not in {c["cause"] for c in a["causes"]}:
            refuted = [r for r in a["rejected"] if r["cause"] == cause]
            if refuted:
                return (f"the suggested cause ({CAUSE_LABEL.get(cause, cause)}) is contradicted by "
                        f"{', '.join('[' + d + ']' for d in refuted[0]['refuted_by'])}")
            return f"no evidence in the data or documents supports {CAUSE_LABEL.get(cause, cause)} as the cause"
    return None


def why_answer(a: dict, premise: str | None) -> str:
    pct = a["change_pct"]
    head = (f"{a['scope']}: weekly average primary sales moved from {inr(a['prior_weekly'])} "
            f"({a['prior_label']}) to {inr(a['recent_weekly'])} ({a['recent_label']}), {pct:+.1f}%.")
    if premise:
        head = f"The premise is not supported: {premise}. " + head
    if a["drivers"]:
        head += f" The largest contributor is {a['slice']} ({a['slice_change_pct']:+.1f}%)."
    if pct is not None and abs(pct) < MATERIAL_CHANGE_PCT:
        return head + " This is within normal week-to-week variation, so there is no change to explain."
    lines = []
    for i, c in enumerate(a["causes"], 1):
        docs = " ".join(f"[{d}]" for d in c["docs"])
        tables = [s for s in c["sources"] if not s.startswith("DOC-")]
        src = ", ".join(tables + ([docs] if docs else []))
        detail = c["detail"] if len(c["detail"]) <= 160 else c["detail"][:157] + "..."
        lines.append(f"({i}) {CAUSE_LABEL.get(c['cause'], c['cause'])}: {detail} ({src}).")
    body = " Causes: " + " ".join(lines) if lines else " No cause is supported by the data or documents."
    for r in a["rejected"]:
        body += (f" Checked and rejected: {CAUSE_LABEL.get(r['cause'], r['cause'])} claimed in "
                 f"{', '.join('[' + d + ']' for d in r['docs'])}, contradicted by "
                 f"{', '.join('[' + d + ']' for d in r['refuted_by'])}.")
    return head + body


# --------------------------------------------------------------------------- recommender (WHAT_TO_DO)
PLAYBOOK = {
    "stockout": "Raise a replenishment indent with {dist} within 24 hours and agree a safety-stock level with the regional supply planner, per the SOP [DOC-001].",
    "credit_hold": "Escalate {dist}'s credit hold to Finance with a dated payment plan; until it clears, bill the held SKUs against advance payment as is already done for other categories.",
    "competitor_activity": "Propose a time-bound counter scheme or visibility drive in the affected outlets (needs trade-marketing approval) and track shelf share weekly.",
    "promo_ended": "Treat the dip as reversion to baseline after the promotion; review promo ROI before repeating it rather than chasing the promo-week volume.",
    "promo_uplift": "Plan the post-promotion period: expect volumes to revert and avoid overstocking the distributor.",
    "outlet_expansion": "Replicate the outlet-expansion approach in adjacent beats and protect service levels at the new outlets.",
    "price_increase": "Brief retailers that there is no price change this period, to stop orders being held back on a false expectation.",
}


def worst_achievement(con, month: str = "2025-02") -> dict:
    rows = run_sql(con, "WITH a AS (SELECT territory_name, category, SUM(value_inr) AS actual FROM v_sales "
                   "WHERE month = ? GROUP BY 1, 2), t AS (SELECT tr.territory_name, tg.category, tg.target_inr "
                   "FROM targets tg JOIN territories tr USING (territory_id) WHERE tg.month = ?) "
                   "SELECT territory_name, category, ROUND(actual, 2) AS primary_sales_inr, target_inr, "
                   "ROUND(100.0 * actual / target_inr, 1) AS achievement_pct FROM a JOIN t USING (territory_name, category) "
                   "ORDER BY achievement_pct LIMIT 1", (month, month))
    return rows[0]


def recommend_answer(a: dict, cat: Catalog, territory: str, gap: dict | None) -> tuple[str, list[str]]:
    dist = ", ".join(cat.territories[territory]["distributors"])
    actions = [PLAYBOOK[c["cause"]].format(dist=dist) for c in a["causes"] if c["cause"] in PLAYBOOK]
    actions += [PLAYBOOK["price_increase"] + f" [{r['refuted_by'][0]}]" for r in a["rejected"] if r["cause"] == "price_increase"]
    cites = sorted(set(a["citations"]) | ({"DOC-001"} if any(c["cause"] == "stockout" for c in a["causes"]) else set()))
    gap_txt = (f" {gap['category']} in {gap['territory_name']} is at {gap['achievement_pct']}% of its "
               f"February target ({inr(gap['primary_sales_inr'])} vs {inr(gap['target_inr'])}).") if gap else ""
    diag = why_answer(a, None)
    plan = " ".join(f"{i}. {act}" for i, act in enumerate(actions, 1))
    return (f"DRAFT recovery plan for {a['slice']}, pending regional manager approval.{gap_txt} "
            f"Diagnosis: {diag} Recommended actions: {plan}"), cites
