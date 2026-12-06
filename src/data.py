"""Load the raw Suryaa pack, clean it in code, and expose it as an in-memory SQLite DB.

Every fix is counted in a data-quality report so the Reconciliation Report can quote
rows affected. Source files are never edited by hand. Rule ids (R1..R8) refer to
data/data_dictionary.md.
"""
from __future__ import annotations

import csv
import re
import sqlite3
from collections import Counter
from datetime import date, datetime
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
MATERIAL_STOCKOUT_DAYS = 3  # R7
SENTINEL_QTY = -999  # R5
CANARY_PREFIX = "ZZ"  # R3


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _read(name: str) -> list[dict]:
    with open(DATA_DIR / "raw" / name, newline="", encoding="utf-8") as f:
        return [{_norm(k): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def parse_date(s: str) -> date:
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%b-%Y"):  # dictionary: DD/MM, never MM/DD
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    if re.fullmatch(r"[A-Za-z]{3}-\d{4}", s):
        return datetime.strptime("1-" + s, "%d-%b-%Y").date()
    if re.fullmatch(r"\d{4}-\d{2}", s):
        return datetime.strptime(s + "-01", "%Y-%m-%d").date()
    raise ValueError(f"unparseable date: {s!r}")


def parse_inr(s: str) -> float:
    """'₹4,50,000' / 'Rs. 4,50,000.00' / '4.50 L' / '450000' -> 450000.0"""
    t = s.replace("₹", "").replace("Rs.", "").replace("Rs", "").replace(",", "").strip()
    if t.upper().endswith("L"):
        return round(float(t[:-1].strip()) * 100_000, 2)
    return float(t)


class TerritoryResolver:
    def __init__(self, geo_rows: list[dict], extra_aliases: dict[str, str]):
        self.by_key: dict[str, str] = {}
        for r in geo_rows:
            tid = r["territory_id"]
            self.by_key[_norm(r["territory_name"])] = tid
            for a in filter(None, r["known_aliases"].split("|")):
                self.by_key[_norm(a)] = tid
        name_to_id = {_norm(r["territory_name"]): r["territory_id"] for r in geo_rows}
        for alias, canon in extra_aliases.items():
            self.by_key[_norm(alias)] = name_to_id[_norm(canon)]

    def resolve(self, raw: str) -> str | None:
        return self.by_key.get(_norm(raw))


# Aliases listed in the data dictionary ("Known messiness"). The geography master's
# known_aliases column misses some of them (Poona), and an unmapped spelling silently drops
# the row, so the dictionary list is applied on top of the master.
FIELD_ALIASES: dict[str, str] = {
    "Bombay": "Mumbai", "Poona": "Pune", "New Delhi": "Delhi", "Delhi NCR": "Delhi", "LKO": "Lucknow",
}


def territory_aliases() -> dict[str, str]:
    """normalised alias -> canonical territory name (for resolving names in questions)."""
    geo = _read("geography.csv")
    resolver = TerritoryResolver(geo, FIELD_ALIASES)
    names = {r["territory_id"]: r["territory_name"] for r in geo}
    return {k: names[v] for k, v in resolver.by_key.items()}


def build_db() -> tuple[sqlite3.Connection, dict]:
    dq: Counter = Counter()
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.executescript(SCHEMA)

    products = {}
    for r in _read("products.csv"):
        price = parse_inr(r["ptd price"])
        if not re.fullmatch(r"\d+(\.\d+)?", r["ptd price"]):
            dq["currency_string_parsed"] += 1
        products[r["sku_code"]] = r | {"upc": int(r["units/case"]), "price": price}
        con.execute("INSERT INTO products VALUES (?,?,?,?,?,?)",
                    (r["sku_code"], r["sku name"], r["brand"], r["category"], int(r["units/case"]), price))

    geo = _read("geography.csv")
    terr = TerritoryResolver(geo, FIELD_ALIASES)
    for r in geo:
        con.execute("INSERT INTO territories VALUES (?,?,?)", (r["territory_id"], r["territory_name"], r["region"]))
    for r in _read("distributors.csv"):  # contact_phone is PII: never loaded
        con.execute("INSERT INTO distributors VALUES (?,?,?)",
                    (r["distributor_id"], r["distributor_name"], r["territory_id"]))
    for r in _read("salesforce.csv"):  # mobile / email are PII: never loaded
        con.execute("INSERT INTO salesforce VALUES (?,?)", (r["asm_name"], r["territory_id"]))

    def territory(raw: str) -> str | None:
        tid = terr.resolve(raw)
        if tid is None:
            dq["unmapped_territory_dropped"] += 1
        elif raw != raw.strip() or raw.strip() not in {g["territory_name"] for g in geo}:
            dq["territory_alias_canonicalised"] += 1
        return tid

    seen: set[str] = set()
    for r in _read("primary_sales.csv"):
        inv, sku = r["invoice no"], r["sku code"]
        if inv in seen:
            dq["duplicate_invoice_removed"] += 1
            continue
        seen.add(inv)
        if r["distributor_id"].upper().startswith(CANARY_PREFIX):
            dq["canary_excluded"] += 1
            continue
        qty = int(float(r["qty"]))
        if qty == SENTINEL_QTY:
            dq["sentinel_qty_dropped"] += 1
            continue
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["wk start"]):
            dq["date_format_normalised"] += 1
        wk = parse_date(r["wk start"])
        tid = territory(r["territory"])
        if tid is None:
            continue
        uom = r["uom"].upper()
        eaches = qty * products[sku]["upc"] if uom in ("CS", "CASES", "CASE") else qty  # R1
        if uom in ("CS", "CASES", "CASE"):
            dq["cases_converted_to_eaches"] += 1
        is_return = r["txn type"].upper().startswith("RET")  # R2
        table = "returns" if is_return else "sales"
        con.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)",
                    (inv, wk.isoformat(), wk.strftime("%Y-%m"), tid, r["distributor_id"], sku,
                     eaches, round(eaches * products[sku]["price"], 2)))
        if is_return:
            dq["returns_kept_separate"] += 1

    for r in _read("targets.csv"):
        tid = territory(r["territory"])
        if tid is None:
            continue
        raw = r["target (inr)"]
        if not re.fullmatch(r"\d+(\.\d+)?", raw):
            dq["currency_string_parsed"] += 1
        con.execute("INSERT INTO targets VALUES (?,?,?,?)",
                    (parse_date(r["month"]).strftime("%Y-%m"), tid, r["category"], parse_inr(raw)))

    for r in _read("stockouts.csv"):
        tid = territory(r["territory"])
        if tid is None:
            continue
        if r["days_out_of_stock"].upper() in ("NA", ""):
            dq["missing_stockout_days_dropped"] += 1
            continue
        days = int(r["days_out_of_stock"])
        con.execute("INSERT INTO stockouts VALUES (?,?,?,?,?)",
                    (parse_date(r["week_start"]).isoformat(), r["sku_code"], tid, days,
                     int(days >= MATERIAL_STOCKOUT_DAYS)))

    for r in _read("promotions.csv"):
        tid = territory(r["territory"])
        if tid is None:
            continue
        con.execute("INSERT INTO promotions VALUES (?,?,?,?,?,?)",
                    (r["promo_id"], r["brand"], tid, parse_date(r["start_date"]).isoformat(),
                     parse_date(r["end_date"]).isoformat(), r["mechanic"]))
    con.commit()
    return con, dict(dq)


SCHEMA = """
CREATE TABLE products (sku_code TEXT PRIMARY KEY, sku_name TEXT, brand TEXT, category TEXT,
                       units_per_case INTEGER, ptd_price REAL);
CREATE TABLE territories (territory_id TEXT PRIMARY KEY, territory_name TEXT, region TEXT);
CREATE TABLE distributors (distributor_id TEXT PRIMARY KEY, distributor_name TEXT, territory_id TEXT);
CREATE TABLE salesforce (asm_name TEXT, territory_id TEXT);
CREATE TABLE sales (invoice_no TEXT, week_start TEXT, month TEXT, territory_id TEXT,
                    distributor_id TEXT, sku_code TEXT, eaches INTEGER, value_inr REAL);
CREATE TABLE returns (invoice_no TEXT, week_start TEXT, month TEXT, territory_id TEXT,
                      distributor_id TEXT, sku_code TEXT, eaches INTEGER, value_inr REAL);
CREATE TABLE targets (month TEXT, territory_id TEXT, category TEXT, target_inr REAL);
CREATE TABLE stockouts (week_start TEXT, sku_code TEXT, territory_id TEXT,
                        days_out_of_stock INTEGER, material INTEGER);
CREATE TABLE promotions (promo_id TEXT, brand TEXT, territory_id TEXT, start_date TEXT,
                         end_date TEXT, mechanic TEXT);
CREATE VIEW v_sales AS
  SELECT s.week_start, s.month, t.region, t.territory_name, p.category, p.brand, p.sku_code,
         p.sku_name, s.distributor_id, s.eaches, s.value_inr, p.units_per_case
  FROM sales s JOIN products p USING (sku_code) JOIN territories t USING (territory_id);
CREATE VIEW v_returns AS
  SELECT r.week_start, r.month, t.region, t.territory_name, p.category, p.brand, p.sku_code,
         p.sku_name, r.distributor_id, r.eaches, r.value_inr
  FROM returns r JOIN products p USING (sku_code) JOIN territories t USING (territory_id);
"""


def load_docs() -> list[dict]:
    docs = []
    for p in sorted((DATA_DIR / "docs").glob("DOC-*.md")):
        head, _, body = p.read_text(encoding="utf-8").partition("\n\n")
        meta = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
        docs.append(meta | {"text": " ".join(body.split())})
    return docs


def reconciliation(con: sqlite3.Connection, dq: dict) -> dict:
    q = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "national_primary_sales_inr": round(q("SELECT SUM(value_inr) FROM sales"), 2),
        "returns_inr_not_netted": round(q("SELECT COALESCE(SUM(value_inr),0) FROM returns"), 2),
        "weeks": q("SELECT COUNT(DISTINCT week_start) FROM sales"),
        "invoice_lines": q("SELECT COUNT(*) FROM sales"),
        "dq_fixes": dict(sorted(dq.items(), key=lambda kv: -kv[1])),
    }
