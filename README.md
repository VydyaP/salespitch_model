# Prospect Scan

[![CI](https://github.com/VydyaP/salespitch_model/actions/workflows/ci.yml/badge.svg)](https://github.com/VydyaP/salespitch_model/actions/workflows/ci.yml)

AI research tool for sales teams. Type a company name and get back three things a
salesperson can use: a **source-traceable profile** (every fact links to where it
came from), a **gap analysis** mapped to the seller's service lines, and a specific
**pitch angle**.

The rule behind every design choice: **no claim without a source.** Research (web
search) and reasoning (judgment) are separate stages that never share one model call.
Research is saved first; reasoning only ever runs over that saved, sourced data, and a
deterministic fact-check traces every gap back to a fact before a human reviews it.

Scope: cold-chain, logistics and pharma companies.

## Results

All numbers are produced by scripts in this repo and committed with their inputs
(details and confidence intervals in [docs/EVALUATION.md](docs/EVALUATION.md)).

| What | Result | Source |
|---|---|---|
| Fact precision (facts correct *and* supported by their cited source) | **85.2%** (127/149; 95% CI 78.7–90.0%) | `eval/results.json` |
| Gap precision (gaps that are real, relevant gaps) | **50.0%** (32/64; 95% CI 38.1–61.9%) | `eval/results.json` |
| Gaps whose cited evidence exists in the facts | **64/64** | `eval/results.json` |
| Unsupported-fact detection, NLI verifier vs word overlap (ROC-AUC) | **0.693** vs 0.622 | `eval/results.json` |
| Distilled 1.5B model vs base, fact F1 against the 120B teacher | **0.347** vs 0.175 | `eval/finetune_results.json` |
| Distilled model: cited URLs that exist in its input | **98.0%** (base 87.0%, teacher 99.7%) | `eval/finetune_results.json` |
| Live pipeline per company (median of 5) | **62.4 s**, 9,278 tokens, $0.0275 at list prices | `eval/results.json` |

The gold set is 28 companies (158 facts, 64 gaps), labelled by an LLM against the fetched
source pages, not by a human. The gap precision is the honest weak spot.

## How it works

```mermaid
flowchart LR
    Q[Company name] --> S["Stage 1a: Tavily search<br/>3 angled queries"]
    S --> X["Stage 1b: fact extraction<br/>gpt-oss-120b on Groq"]
    X --> R[(raw_data/)]
    R --> A["Stage 2: gaps + pitch<br/>reasons over saved facts only"]
    A --> N[(analysis/)]
    R --> V["Stage 2.5: fact-check<br/>no model; optional NLI"]
    N --> V
    V --> F[(verification/)]
    F --> H{"Human review<br/>Save / Discard"}
    H --> W[Website + JSON API]
    R -. history + audit log .-> P[(Postgres)]
    N -.-> P
    F -.-> P
    X -. tokens, latency, cost .-> T[telemetry.jsonl]
    A -.-> T
```

- **Retrieval and reasoning are separate stages**, cached to disk between them, so the
  reasoning model can't invent sources.
- **Fact-check** (`verify.py`) traces each gap to its closest supporting fact by word
  overlap. `--semantic` adds an NLI cross-encoder (DeBERTa-v3); Phase 3 measured it as a
  better fact-level detector, but it raised false alarms at the gap level, so overlap
  stays the default.
- **Storage** (`storage.py`): with `DATABASE_URL` set, the app reads from Postgres and
  keeps every research run as history plus an audit log; if the database goes away it
  falls back to the JSON files without failing requests.
- **Telemetry** (`telemetry.py`): every stage logs tokens, latency, rate-limit wait and a
  list-price cost estimate.
- **Distillation** (`finetune/`, `notebooks/`): QLoRA fine-tune of Qwen2.5-1.5B-Instruct
  on 113 teacher outputs, training 1.18% of the weights in 48.8 minutes on a free T4.

## Run it

**Docker (app + Postgres):**

```bash
cp .env.example .env        # add GROQ_API_KEY and TAVILY_API_KEY (both free tiers)
docker compose up --build   # → http://localhost:8000
```

The first start imports the committed corpus into Postgres. Without API keys the app
still serves the existing companies; only new research needs them.

**Local (Python 3.12):**

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
PORT=8000 python server.py  # → http://localhost:8000 (JSON storage unless DATABASE_URL is set)
```

**Command line, one stage at a time:**

```bash
python retrieve.py "Company Name" --tavily
python analyze.py "Company Name" --groq
python verify.py "Company Name" [--semantic]
python report.py "Company Name"
```

**Tests and evaluation:**

```bash
pip install -r requirements-dev.txt
ruff check . && pytest                   # Postgres tests also run with TEST_DATABASE_URL set
python eval/evaluate.py                  # → eval/results.json, docs/EVALUATION.md
python finetune/evaluate_finetune.py     # → eval/finetune_results.json
python eval/telemetry_sample.py --n 5    # live run; uses real API quota
```

CI runs lint, the test suite on Linux, macOS and Windows, the Postgres tests against a
real database, and a `docker compose` build with a smoke test.

## Repository map

| Path | What it is |
|---|---|
| `retrieve.py`, `analyze.py`, `verify.py` | The pipeline stages (search + extraction, reasoning, fact-check) |
| `semantic_verify.py` | Optional NLI / embedding verifier (`verify.py --semantic`) |
| `server.py` | Web app and JSON API: live research, review, save/discard, history |
| `storage.py`, `db/` | Postgres store with JSON fallback; schema and one-time import |
| `telemetry.py` | Per-stage token, latency and cost logging |
| `rate_limiter.py` | Rolling 60-second token budget for Groq's free tier |
| `eval/` | Gold set, source checker, metrics, verifier comparison, telemetry sample |
| `finetune/`, `notebooks/` | Distillation: data collection, dataset, QLoRA notebook, evaluation |
| `prompts/` | Prompt text sent to the models (edit these, not the Python) |
| `raw_data/`, `analysis/`, `verification/` | Cached results, one JSON file per company per stage |
| `site/`, `html_report.py`, `build_site.py` | Static report site |
| `frontend/` | React frontend (separate stack, reads the JSON API) |

## Cost

$0 spent. Groq (gpt-oss-120b) and Tavily free tiers cover everything; the distillation
ran on a free Kaggle T4. At published pay-as-you-go prices a research run would cost
about $0.03 per company, most of it Tavily search credits.

## Known gotchas

- **macOS: port 5000 is taken by AirPlay Receiver.** `localhost:5000` returns 403 from
  AirPlay, which is why the examples use port 8000 (`PORT` for the local server,
  `APP_PORT` for Docker).
- **The Groq free tier allows 8K tokens per minute**, shared by both gpt-oss-120b stages,
  so a fresh research run spends most of its ~1 minute waiting for the rate limiter
  (`docs/EVALUATION.md`, Tokens and latency).
- **The local server runs in the foreground.** Keep its terminal open while using the site.
