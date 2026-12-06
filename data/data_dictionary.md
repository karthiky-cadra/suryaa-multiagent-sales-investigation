# Suryaa sample data pack — data dictionary

Trimmed sample of the Suryaa FMCG pack: 3 categories, 6 brands, 6 SKUs, 4 territories,
2 regions, 7 weeks (week starting 6 Jan 2025 to week starting 17 Feb 2025). All money is INR.

## Datasets

| File | Grain | Columns |
|---|---|---|
| `raw/primary_sales.csv` | one invoice line (distributor x SKU x week) | `Invoice No`, `Wk Start`, `Territory `, `Distributor_ID`, `SKU Code`, `Qty`, `UOM`, `Txn Type` |
| `raw/products.csv` | SKU | `SKU_Code`, `Sku Name`, `Brand`, `Category`, `Units/Case`, `PTD Price` (price to distributor, per each) |
| `raw/geography.csv` | territory | `territory_id`, `territory_name`, `region`, `known_aliases` (pipe-separated) |
| `raw/distributors.csv` | distributor | `distributor_id`, `distributor_name`, `territory_id`, `contact_phone` (PII) |
| `raw/salesforce.csv` | ASM | `asm_name`, `territory_id`, `mobile` (PII), `email` (PII) |
| `raw/targets.csv` | month x territory x category | `Month`, `Territory`, `Category`, `Target (INR)` |
| `raw/stockouts.csv` | week x SKU x territory | `week_start`, `sku_code`, `territory`, `days_out_of_stock` |
| `raw/promotions.csv` | promotion | `promo_id`, `brand`, `territory`, `start_date`, `end_date`, `mechanic` |
| `docs/DOC-*.md` | one document | header lines `doc_id`, `type`, `date`, `author`, then free text |

## Known messiness

- Dates arrive as `YYYY-MM-DD`, `DD/MM/YYYY` (never MM/DD) and `D-Mon-YYYY`.
- Territory spellings vary. Aliases seen in the field include Bombay = Mumbai, Poona = Pune,
  New Delhi / Delhi NCR = Delhi, LKO = Lucknow, plus case and trailing-space variants. The
  `known_aliases` column in the geography master is **not** complete.
- `UOM` mixes cases (`CS`, `Cases`) and eaches (`EA`, `PCS`) in any letter case.
- Money strings mix `₹4,50,000`, `Rs. 4,50,000.00`, `4.50 L` (lakh = 100,000) and plain numbers.
- Invoices are sometimes re-sent by the DMS: the same `Invoice No` appears more than once.
- `Qty = -999` is a DMS sentinel for "quantity not captured"; `days_out_of_stock = NA` is missing.

## Operational rules (these change how numbers must be computed)

- **R1 Primary sales value** = eaches x `PTD Price` of the SKU. Quantities recorded in cases
  must first be converted to eaches with `Units/Case`.
- **R2 Returns are not netted.** Rows with `Txn Type` RET/Return are reported separately as
  returns and are excluded from primary sales. Primary sales is a gross invoicing measure.
- **R3 Canary records.** Distributor IDs starting with `ZZ` are synthetic canary rows inserted
  by IT to monitor the pipeline. Exclude them from every report and count them separately.
- **R4 Duplicates.** Keep one row per `Invoice No`.
- **R5 Sentinels.** Drop rows with `Qty = -999`; the DMS re-sends them under a new invoice.
- **R6 Month assignment.** A week belongs to the month in which its week-start date falls.
- **R7 Stockout escalation.** A SKU is in *material stockout* in a week when
  `days_out_of_stock >= 3`. Fewer days is noise and must not be cited as a cause of a sales change.
- **R8 Achievement** = primary sales / target for the same month, territory and category.
