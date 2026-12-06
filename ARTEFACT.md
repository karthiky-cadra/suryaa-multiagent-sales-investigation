# Reconciliation Report — Suryaa primary sales (sample pack)

Every figure below comes from `python -m src.solution reconcile`, which runs the same cleaning
code the `/ask` endpoint uses (`src/data.py`). Nothing was hand-edited in `data/raw/`.
The sample pack covers **7 weeks** (weeks starting 6 Jan to 17 Feb 2025), not 52, so the
"national total" is a 7-week total.

## 1. National primary sales

| Measure | Value |
|---|---|
| **National primary sales, 7 weeks (gross, INR)** | **₹1,43,52,252** (14,352,252.00) |
| January 2025 (4 weeks) / February 2025 (3 weeks) | ₹83,39,004 / ₹60,13,248 |
| North / West | ₹73,76,484 / ₹69,75,768 |
| Invoice lines counted / eaches | 168 / 288,840 |
| Returns, reported separately (not netted) | ₹13,800 (5 lines) |

The live endpoint gives the same number: "What is the national primary sales total for the
whole period?" returns ₹1,43,52,252.

## 2. Top 3 data-quality fixes by rows affected

| # | Fix | Rows | Rule / reason |
|---|---|---|---|
| 1 | Dates normalised to ISO (`DD/MM/YYYY`, `D-Mon-YYYY` parsed day-first) | 125 | Dictionary: never MM/DD |
| 2 | Quantities in cases converted to eaches (`CS`/`Cases`/`cs` x Units/Case) | 91 | R1 |
| 3 | Territory spellings folded to canonical (Bombay, Poona, LKO, New Delhi, case/space variants) | 73 | Dictionary alias list |

Others: 18 money strings parsed (`₹`, `Rs.`, lakh `L`), 6 duplicate invoices removed, 3 sentinel
rows dropped, 1 stockout row with `NA` days dropped.

## 3. Units, cases and returns

- **Units.** Value = eaches x price-to-distributor (R1). 91 lines were billed in cases and were
  multiplied by the SKU's units per case (12-48) before valuation. Valuing case counts at a
  per-each price would understate those lines by a factor of 12-48.
- **Returns are not netted** (R2, SOP DOC-001). Primary sales measures what was invoiced to
  distributors. 5 return lines (₹13,800) sit in a separate `returns` table and answer
  "returns" questions. Netting them would give ₹1,43,38,452, which is wrong for this report.

## 4. Records deliberately excluded

| Records | Count | Rule | Effect if kept |
|---|---|---|---|
| Canary rows, distributor `ZZ999` | 3 | R3: IDs starting `ZZ` are IT pipeline canaries | +₹43,20,000 (+30%) to Mumbai Chaiwala |
| Duplicate `Invoice No` (re-sent by DMS) | 6 | R4: keep one row per invoice | double-counted invoices |
| `Qty = -999` sentinel | 3 | R5: DMS re-sends these under a new invoice | negative quantities |
| Stockout row with `days_out_of_stock = NA` | 1 | missing value, cannot test the R7 threshold | none on sales |

No row is dropped silently. The `unmapped_territory_dropped` counter is 0. In eval run 1 it was
9, which is how the Poona bug was found (see [eval/ITERATION_LOG.md](eval/ITERATION_LOG.md)).
