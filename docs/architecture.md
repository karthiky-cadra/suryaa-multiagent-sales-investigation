# Architecture

```mermaid
flowchart TD
    Q["POST /ask {question}"] --> IG["input_guard<br/>length check, entity extraction"]
    IG --> R{"router<br/>small model / heuristic<br/>PII + injection guard first"}
    R -- OUT_OF_DOMAIN --> AB["ABSTAINED"]
    R --> SC{"scope_check<br/>unknown entity, period outside data,<br/>unsupported metric"}
    SC -- fails --> AB
    SC -- WHAT --> T2S["text2sql<br/>large model or planner<br/>read-only guard + 1 repair retry"]
    T2S --> RW{"reflection<br/>empty result?"}
    RW -- empty --> AB
    RW --> SW["synthesis<br/>numbers must match result rows"]
    SC -- WHY --> INV["investigator<br/>change calc + driver split (SQL)<br/>stockouts/promotions (SQL)<br/>RAG claims + denial check"]
    SC -- WHAT_TO_DO --> DS["diagnose_scope<br/>worst target gap if unspecified"] --> INV
    INV --> RF{"reflection<br/>evidence-based confidence"}
    RF -- "< 0.55, first pass" --> INV2["investigator retry<br/>expanded retrieval: aliases,<br/>distributor ids, SKU words"]
    INV2 --> RF
    RF -- "< 0.55 after retry" --> AB
    RF -- WHY ok --> SY["synthesis<br/>large model, cited DOC ids<br/>small-model grounding check"]
    RF -- WHAT_TO_DO ok --> REC["recommender<br/>cause -> action playbook"] --> GATE["approval_gate<br/>PENDING_APPROVAL + approval_id"]
    GATE -. "POST /approve" .-> OK2["OK (approved) / ABSTAINED (rejected)"]
    SW --> OG["output_guard<br/>phone/email redaction"]
    SY --> OG
    GATE --> OG
    OG --> RESP["{answer, intent, citations, confidence, status, trace_id}"]
    subgraph data["Data layer (src/data.py)"]
      RAW["data/raw/*.csv"] --> CLEAN["cleaning: dates, INR strings, UOM,<br/>aliases, dupes, sentinels, canary, returns"] --> DB[("SQLite in memory<br/>v_sales, v_returns, targets,<br/>stockouts, promotions")]
      DOCS["data/docs/DOC-*.md"] --> IDX["BM25 index<br/>PII redacted at index time"]
    end
    DB --- T2S
    DB --- INV
    IDX --- INV
```

Every node writes a span (latency, model, tier, tokens, cost, generated SQL, retrieved doc ids,
confidence, decision) to `traces/traces.jsonl`, one line per request.
