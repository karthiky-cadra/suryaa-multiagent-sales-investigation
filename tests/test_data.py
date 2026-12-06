from datetime import date

import pytest

from src.data import build_db, parse_date, parse_inr


@pytest.fixture(scope="module")
def db():
    return build_db()


@pytest.mark.parametrize("raw,expected", [
    ("₹4,50,000", 450000.0), ("Rs. 4,50,000.00", 450000.0), ("4.50 L", 450000.0), ("450000", 450000.0),
    ("Rs 18", 18.0),
])
def test_parse_inr(raw, expected):
    assert parse_inr(raw) == expected


@pytest.mark.parametrize("raw", ["2025-02-03", "03/02/2025", "3-Feb-2025"])
def test_parse_date_is_day_first(raw):
    assert parse_date(raw) == date(2025, 2, 3)


def test_canary_and_returns_never_in_primary_sales(db):
    con, dq = db
    assert con.execute("SELECT COUNT(*) FROM sales WHERE distributor_id LIKE 'ZZ%'").fetchone()[0] == 0
    assert dq["canary_excluded"] == 3
    assert con.execute("SELECT COUNT(*) FROM returns").fetchone()[0] == dq["returns_kept_separate"] == 5


def test_duplicates_and_sentinels_dropped(db):
    con, dq = db
    n, distinct = con.execute("SELECT COUNT(*), COUNT(DISTINCT invoice_no) FROM sales").fetchone()
    assert n == distinct
    assert dq["duplicate_invoice_removed"] == 6 and dq["sentinel_qty_dropped"] == 3
    assert con.execute("SELECT MIN(eaches) FROM sales").fetchone()[0] > 0


def test_cases_converted_to_eaches(db):
    con, _ = db
    # every Glow soap line must be a whole number of 48-unit cases
    bad = con.execute("SELECT COUNT(*) FROM sales WHERE sku_code='GLW-SOAP-100' AND eaches % 48 != 0").fetchone()[0]
    assert bad == 0


def test_dictionary_aliases_fold_into_canonical_territory(db):
    # Regression (eval run 1): 'Poona' is not in the geography master's known_aliases, so its
    # rows were dropped and Pune was under-counted. Every row must now map to a territory.
    con, dq = db
    assert dq.get("unmapped_territory_dropped", 0) == 0
    pune = con.execute("SELECT SUM(value_inr) FROM v_sales WHERE territory_name='Pune'").fetchone()[0]
    assert pune == 3626940.0
    assert con.execute("SELECT SUM(value_inr) FROM sales").fetchone()[0] == 14352252.0
