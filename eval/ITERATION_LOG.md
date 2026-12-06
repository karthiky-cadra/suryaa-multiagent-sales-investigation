# Iteration Log

Harness: `python -m eval.run_eval --name <run>` over [questions.jsonl](questions.jsonl) (23 items,
11 buckets). Expected figures come from an independent calculation over the raw CSVs, not from
pipeline output. Discriminating buckets count 2x in
`weighted_score`. Both runs are offline mode (deterministic path), so they are reproducible.

| Run | Code commit | Passed | Reporting | Discriminating | Weighted | Result file |
|---|---|---|---|---|---|---|
| run1_baseline | f588964 | 15/23 | 0.333 | 0.688 | 0.674 | [run1_baseline.json](results/run1_baseline.json) |
| run2_after_fix | 1efbc37 | 23/23 | 1.000 | 1.000 | 1.000 | [run2_after_fix.json](results/run2_after_fix.json) |
| **delta** | | **+8** | **+0.667** | **+0.312** | **+0.326** | |

## Run 1 -> Run 2: what changed and why

- **Alias fold (fixed R1, R2, M1, O1, O2, A2).** 'Poona' is in the data dictionary's alias list
  but not in the geography master's `known_aliases`, so 9 rows (6 invoice lines, 2 targets,
  1 stockout) were dropped. Pune was under-counted, the national total was ₹1,35,40,188 instead
  of ₹1,43,52,252 (-5.7%), and Pune Beverages looked like the worst target miss (70.9%), which
  sent the generic recovery question to a slice with no real problem. Fix: apply the
  dictionary alias list on top of the master (`FIELD_ALIASES` in `src/data.py`).
- **Decoy rejection (fixed D1, F2).** The investigator accepted any document claim whose
  direction matched the change, so the DOC-006 email ("down because of the February price
  increase") was listed as a cause. DOC-002 (pricing circular) says the revision was deferred.
  Fix: each doc claim triggers a targeted search for denials; a denial from an equal-or-higher
  authority document moves the claim to "rejected" and both doc ids are cited.

## Known gaps not caught by this set

- The set is mine, so it shares my blind spots. 23/23 means "no known regression", not "done".
- No live-LLM run is logged: the paid key was not used for the harness. Live mode needs its
  own run, because model-written SQL can fail in ways the planner cannot.
