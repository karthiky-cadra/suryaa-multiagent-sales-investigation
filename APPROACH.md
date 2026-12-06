# Approach

## Problem Summary

Suryaa's sales team (Regional Managers, ASMs, Sales Ops) needs one assistant that answers three
different kinds of question over messy sales data and a document corpus: what happened, why it
happened, and what to do. The brief weights correctness, grounding and honest uncertainty above
feature coverage. A wrong number delivered confidently is worse than "I can't answer that".

Constraints I designed around:

- **The numbers depend on rules that are easy to miss.** Returns are not netted, cases must be
  converted to eaches before valuation, canary distributors must be excluded, and aliases must be
  folded. Each one shifts totals by a few percent to 30%, so these live in code, not in a prompt.
- **Causes often sit only in documents**, and some documents are wrong (an email blaming a price
  increase that the pricing circular says never happened).
- **Recommendations are not decisions.** A plan for an ASM must wait for approval.
- **It has to run with no API key**, both for the grader and for reproducible evals.

## Technical Approach

### Section A: Problem decomposition

| Question type | Example | How it is answered | Output |
|---|---|---|---|
| **WHAT** (reporting) | "Monthly primary sales vs target for Personal Care in West?" | Text2SQL over cleaned tables. Targets are monthly at territory x category grain, so sales are aggregated to that grain first. | `status=OK`, figures in INR from the SQL result, `citations=[]` (the data is the source), confidence 0.9 (lower after an SQL repair retry or when a target is missing) |
| **WHY** (investigation) | "Why did Glow drop in Pune in February?" | Compute the change (weekly averages, so a 4-week Jan and a 3-week Feb compare fairly). Split it by territory/brand when the question is broad. Collect structured causes (material stockouts per R7, promotions starting or ending) and document causes (RAG claims). Verify each claim and reject the ones a document contradicts. | `status=OK` with every cause tied to a table or `[DOC-xxx]`, rejected claims named with both doc ids, confidence derived from the evidence. `ABSTAINED` when the evidence stays too weak after a retry |
| **WHAT_TO_DO** (recommendation) | "What should an ASM do to recover an underperforming SKU?" | Diagnose first (same investigator). If no scope is given, pick the worst Feb achievement vs target, then the brand driving it. Map each verified cause to a playbook action, citing the SOP where it applies. | Always `status=PENDING_APPROVAL` with an `approval_id`; `POST /approve` turns it into `OK` (approved) or `ABSTAINED` (rejected) |
| **OUT_OF_DOMAIN / unanswerable** | "Profit margin on Glow?", "Sales in Kolkata?", "Phone number of the Pune ASM?" | Guards run before any data access: unknown entities, periods outside the data, metrics the data doesn't hold, PII requests, injection attempts. | `status=ABSTAINED`, confidence 0, a one-line reason, no figure |

False premises are a cross-cutting case. "Why did Zesty collapse in Mumbai?" (it moved +0.3%) and
"Was the Glow drop due to the price increase?" (contradicted by DOC-002) get the premise rejected
explicitly, with the computed figure or contradicting document, instead of an explanation.

### Section B: Agentic construct and orchestration

The full diagram is in [docs/architecture.md](docs/architecture.md). Nodes, inputs and outputs:

| Node | Receives | Produces | Failure path |
|---|---|---|---|
| `input_guard` | raw question | entities (brands, categories, SKUs, territories incl. aliases, regions, months, weeks), unknown names, out-of-range periods, unsupported metrics | >500 chars or empty -> ABSTAINED |
| `router` | question + entities | intent (JSON, validated against the enum) | PII/injection regexes run **before** the model and cannot be overridden. Invalid model JSON -> heuristic router |
| `scope_check` | entities | pass, or a reason | ABSTAINED with that reason |
| `text2sql` (WHAT) | question, schema + rules prompt | SQL + rows | model SQL goes through `run_sql` (single SELECT, SQLite authorizer denies writes). On error: one repair retry with the error message, then the deterministic planner. `UNANSWERABLE` from the model -> ABSTAINED |
| `investigator` (WHY, WHAT_TO_DO) | entities, retrieval mode | change %, driver slice, structured causes, doc claims, rejected claims, citations | no rows -> ABSTAINED |
| `reflection` | investigator output | confidence + decision: accept / retry with expanded retrieval / abstain | see below |
| `synthesis` | evidence pack | answer text | live answers must cite only doc ids in the pack and pass a small-model grounding check; WHAT answers must contain only numbers from the result rows. Otherwise the deterministic template answer is used |
| `recommender` + `approval_gate` | verified causes, target gap | draft plan, `approval_id`, `PENDING_APPROVAL` | no verified cause -> ABSTAINED (no generic advice) |
| `output_guard` | final answer | phone/email redacted | always runs |

**Reflection.** Confidence comes from evidence, not from the model's opinion of itself: 0.35 for
a computed change, +0.3 for each cause with two independent sources (e.g. the stockouts table
plus a market-visit report), +0.2 for a single-source cause. The threshold is 0.55, so at least
one sourced cause is needed. Below it, the first pass retries with expanded retrieval: territory
aliases, distributor ids, SKU-name words and the category. This is what finds the Crunchy/Mumbai
cause. DOC-003 never says "Crunchy" or "Mumbai"; it says "Bombay", "D101" and "Marie biscuit
range". The test `test_hidden_cause_found_only_after_reflection_retry` asserts the trace shows
`retry_expanded_retrieval -> accept`. If confidence is still low after the retry, the answer is
ABSTAINED and states the change it could see. A change under 3% is reported as "no material
change" and is not explained.

**Approval gate.** The gate is in the response path, not the UI. Every WHAT_TO_DO response is
stored as pending and returned as `PENDING_APPROVAL`. Only `POST /approve {approval_id, approver,
approved}` changes the status, and a decision can be made once.

**Ambiguity.** "Why did sales drop in Pune?" names no brand, so the investigator attributes the
change to the brand that moved most in that direction and says so ("largest contributor is Glow
in Pune, -39.3%"). A question naming one month compares it with the rest of the data. A
recovery question with no scope picks the worst target gap. Each of these choices is written into
the answer, so the user can see what was assumed.

**SLM/LLM routing** (`MODEL_ROUTES` in `src/llm.py`): router, reflection check and WHAT phrasing
go to the small model. Text2SQL, WHY and WHAT_TO_DO synthesis go to the large model. With no key
everything runs on the deterministic path, and the trace records `model=offline`.

### Section C: Data interaction and cleaning

**Structured (Text2SQL).** Cleaned data is loaded into in-memory SQLite: `sales`, `returns`,
`products`, `territories`, `distributors`, `targets`, `stockouts`, `promotions`, and the views
`v_sales`/`v_returns` (joined to products and geography, at invoice-line grain). The Text2SQL
prompt embeds the schema, grain and rules R1-R8. Offline, a planner maps the question pattern
(metric, grouping, filters, ranking) to parameterised SQL over the same views. Filter values are
always canonical names from the catalog, never raw user text.

**Documents (RAG).** A BM25 index over `data/docs`, redacted for PII when indexed. Claims are
pulled per sentence with a cause lexicon (stockout, credit hold, competitor, price increase,
promotion, outlet expansion). A claim counts only if it mentions the brand, its SKU words or its
category, in a document about the territory, an alias or its distributor. Each claim then
triggers a targeted search for **denials** ("deferred", "no change", "withdrawn"...). A denial
from an equal-or-higher authority document (SOP/circular > review notes/market visit > email)
rejects it.

**How the dictionary's rules are applied**: as code at load time (R1 cases -> eaches, R2 returns
to a separate table, R3 canary exclusion, R4 dedupe, R5 sentinel drop, R6 week-to-month), as
columns (R7 `material` flag on stockouts), and in prompts (all of them, for live Text2SQL). The
reflection and premise checks use the R7 threshold too: a 1-day stockout is never cited.

**Cleaning classes**, all counted (see [ARTEFACT.md](ARTEFACT.md)): mixed date formats parsed
day-first (125 rows); UOM variants with cases converted (91); territory aliases (73), using the
master's alias column **plus** the dictionary's list, because the master misses "Poona"; INR
strings with `₹`, `Rs.`, Indian grouping and lakh `L` (18); duplicate invoices (6); `-999`
sentinels (3); canary rows (3); `NA` stockout days (1). Messy column names (`Territory ` with a
trailing space, `Units/Case`) are normalised on read.

### Section D: Guardrails, risks and trade-offs

| Risk | Concrete example | Mitigation in code |
|---|---|---|
| **Incorrect query generation** | Model SQL nets returns, compares weekly sales with monthly targets, or filters on "Bombay" and gets nothing | Rules and grain in the Text2SQL prompt. `run_sql` allows one SELECT and the authorizer denies writes. One repair retry, then the planner. Empty result -> ABSTAINED, never a zero. Eval items O1/O2/M2 pin the rule-sensitive totals |
| **Hallucinated responses** | Synthesis states a figure or cause not in the evidence | WHAT: every number >=100 must match a result value within 0.5% or the template answer is used. WHY: doc ids in the answer must be in the evidence pack, then a small-model grounding check. A cause with no table or document source is not emitted |
| **Data misinterpretation** | Endorsing the DOC-006 email that blames a February price increase. Treating a 1-day stockout as a cause. Calling a +0.3% move a "collapse" | Denial check against higher-authority docs (rejected claims are named, with citations). R7 threshold on stockouts. Material-change threshold (3%) and explicit premise rejection |
| **PII** | DOC-003/004/006 contain phone numbers and an email; salesforce/distributor masters hold contacts | PII columns are never loaded into SQL. Docs are redacted at index time. PII requests are refused at the router. Output redaction runs on every answer |

**Trade-off: deterministic causal reasoning over model reasoning.** Cause extraction, claim
verification and confidence scoring are code (lexicon + rules), and the LLM only phrases the
verified evidence pack. I gave up recall. A cause phrased in words outside the lexicon ("the
distributor's vans were impounded") will be missed, and the system will abstain where a strong
model might have found it. In return, a decoy can't talk its way into an answer, the confidence
number means something, and the eval is reproducible. I'd revisit this once there is a larger
labelled set to measure model-based extraction against.

A second, smaller trade-off is the small model for routing and WHAT phrasing: cheaper and faster
for the most common questions, but an odd multi-intent question can be misrouted. The PII and
injection checks don't depend on it.

## Design Artefacts

- [Architecture diagram (Mermaid)](docs/architecture.md)
- [Reconciliation Report](ARTEFACT.md)
- [Evaluation Iteration Log](eval/ITERATION_LOG.md): [run 1](eval/results/run1_baseline.json), [run 2](eval/results/run2_after_fix.json)
- [Data dictionary](data/data_dictionary.md)
- [Agent instructions](AGENTS.md)

## AI Tool Usage

I used OpenCode (Cadra) throughout, mostly as a reviewer and for boilerplate. The analytical
decisions were mine.

- **Design.** I wrote the node list and asked the model to attack it. Its useful pushback was
  that the reflection step needed a computed signal rather than "ask the model how confident it
  is". That became the evidence-weighted score. I rejected its suggestion to put LangGraph
  around the nodes: with seven nodes and one retry loop, a plain function is easier to trace.
- **Cleaning.** I gave it the dictionary's rules and the column list and had it draft
  `parse_inr` and `parse_date`. I then fixed the date order myself: it defaulted to MM/DD, and
  the dictionary says day-first.
- **Debugging.** After eval run 1 I pasted the failing items and the `dq` counters. The model
  suggested raising the alias fuzzy-match tolerance. The real cause was a dictionary alias
  missing from the master, which the `unmapped_territory_dropped=9` counter showed. For the decoy,
  I designed the authority-ranked denial check, and the model wrote the first version of
  `refutations()`, which I trimmed.
- **What didn't work.** Model-drafted SQL for target questions joined weekly sales straight to
  monthly targets (multiplying the target by the number of weeks). That is why the prompt now
  states the grain explicitly and why the planner aggregates first.

## Trade-offs & Limitations

- **Sample data.** The repo ships a trimmed synthetic pack (6 SKUs, 4 territories, 7 weeks), so
  "52-week" figures in the brief map to the 7-week totals here. The loader is pack-size agnostic.
- **Lexicon-based claim extraction** (see Section D) limits recall on unseen phrasings.
- **Deployment.** The service is stdlib-only (`python -m src.solution serve`) and runs on any
  Python 3.11+ host. A public URL is not part of this repository snapshot.
- **Approvals are in memory.** A restart loses pending approvals. Next step: a SQLite/Postgres
  table with approver identity from auth, not a free-text field.
- **The eval set is mine** (23 items). Next: grow it with real manager questions, add a live-LLM
  run with cost/latency columns from the traces, and track the trace token totals per intent.
- **Next with more time:** model-based claim extraction measured against the lexicon on a labelled
  set, entity disambiguation for SKU names, per-user authorisation (an ASM sees only their
  territory), and a cost budget per request in the router.
