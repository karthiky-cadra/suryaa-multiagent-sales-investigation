# AGENTS.md

Instructions for coding agents (and people) working in this repo.

## Layout
- `src/data.py`: raw CSV -> cleaned in-memory SQLite. All cleaning rules live here; never edit `data/raw/`.
- `src/agents.py`: DAG nodes (router, text2sql, retriever, investigator, recommender, reflection scoring).
- `src/solution.py`: orchestrator, approval gate, HTTP server, CLI.
- `src/prompts.py`: one prompt per node; schema and dictionary rules are embedded there.
- `src/llm.py`: model routing table, OpenAI-compatible client, tracing.
- `eval/`: harness, questions, committed results, Iteration Log.

## Rules
- Primary sales = gross invoiced eaches x PTD price. Returns are never netted. Canary `ZZ*` rows are excluded.
  If you touch a number, re-run `python -m src.solution reconcile` and update `ARTEFACT.md` in the same change.
- WHAT_TO_DO answers must leave `/ask` as `PENDING_APPROVAL`. Only `/approve` can make them `OK`.
- Every cause in a WHY answer needs a source (table or `DOC-xxx`). No source -> no cause.
- Docs are redacted for phone/email at index time; keep it that way.
- SQL goes through `run_sql` (single SELECT + SQLite authorizer). Do not add a second execution path.
- No secrets in files. `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_SMALL_MODEL`, `LLM_LARGE_MODEL` come from the environment.

## Checks before committing
```bash
python -m pytest -q
python -m eval.run_eval --name <run>   # add a row to eval/ITERATION_LOG.md if the score moves
```
