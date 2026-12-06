# F1 Capstone Template

Starter repository for the Cadra F1 walking-skeleton capstone. Build your solution in OpenCode, document your approach, and submit a public GitHub repo for evaluation.

> Keep this file under 40 non-trivial lines (`test_starter_template_files_stay_below_foreign_read_threshold`).

## Setup

Requires Python 3.11+ and [OpenCode](https://opencode.ai) ≥ 1.17.0.

1. Clone this repo (or use it as a GitHub template).
2. Export the Cadra token from your F1 Setup page:
   ```bash
   export CADRA_TOKEN=<your-cadra-token>          # PowerShell: $env:CADRA_TOKEN="<token>"
   ```
   **Do not paste the token into `opencode.json`.** You will push this repo publicly.
   If your Setup page shows a runtime token, use it for your deployed service's inference. If it does not, bring your own provider key — a free tier or a self-hosted open-source model is fine, and you are not assessed on which provider you choose. Never use CADRA_TOKEN for your deployed service — it is for OpenCode only and stops working when your window closes.
3. **Do not edit `opencode.json`** — the proxy URL is preset. Changes to the provider URL, model, or enabled provider are recorded and reviewed.
4. Run `opencode` in this directory.
5. Fill in `APPROACH.md` and `ARTEFACT.md`, and implement your solution in `src/`.
6. Push to a **public** GitHub repo and submit the URL on the workspace page.

## Deadline

Register your repository on the workspace page as soon as it exists. If the window closes before you submit, only a registered repository is submitted automatically; otherwise you lose the attempt.

## What gets graded

- `APPROACH.md` — problem framing, architecture, AI-tool usage, trade-offs. Required.
- `ARTEFACT.md` — the written deliverable at **this exact path**; do not rename or move it.
- `src/` — your implementation.

## Session budget

Requests, tokens, cost and elapsed time are capped. The live counter is on the Cadra workspace page — **not** inside OpenCode. At the cap the next request fails with `Cadra session budget exhausted`.

## Optional: Python environment

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## How to run

Stdlib only, no key needed (offline deterministic mode). Set `LLM_API_KEY` (and optionally `LLM_BASE_URL`, `LLM_SMALL_MODEL`, `LLM_LARGE_MODEL`) for live model routing.

```bash
python -m src.solution ask "Why did Glow primary sales drop in Pune in February?"
python -m src.solution serve --port 8000   # POST /ask {"question": ...}, POST /approve, GET /health
python -m src.solution reconcile           # Reconciliation Report figures
python -m pytest -q && python -m eval.run_eval --name local
```
