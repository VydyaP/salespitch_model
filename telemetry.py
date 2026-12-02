"""Per-stage token, latency and cost logging.

Every pipeline stage appends one JSON line to TELEMETRY_PATH
(default logs/telemetry.jsonl; override with the TELEMETRY_PATH env var):

  {"ts", "run_id", "stage", "company", "model", "prompt_tokens",
   "completion_tokens", "total_tokens", "search_credits", "seconds",
   "wait_seconds", "ok", "est_cost_usd"}

Stages: retrieve.search (Tavily), retrieve.extract (Groq), analyze (Groq),
verify (no model).

est_cost_usd is what the call would cost at the providers' published
pay-as-you-go prices (PRICES below, with sources). On the free tiers this
project runs on, the actual spend is $0.

Logging never breaks the pipeline: any error while writing is printed and
swallowed.

Usage:
    python telemetry.py [path]    # per-stage summary of a telemetry file
"""

import datetime as dt
import json
import os
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_PATH = ROOT / "logs" / "telemetry.jsonl"
TOTAL_STAGE = "pipeline.total"  # end-to-end wall time per company (eval/telemetry_sample.py)

# Published pay-as-you-go prices, retrieved 2026-12-03. Update with the date
# when they change; the cost column is only as current as this table.
PRICES = {
    # USD per million tokens (input, output). Source: GroqCloud model pricing,
    # as listed at https://www.morphllm.com/groq-pricing (check https://groq.com/pricing).
    "openai/gpt-oss-120b": (0.15, 0.60),
    # USD per credit; a basic search is 1 credit.
    # Source: https://docs.tavily.com/documentation/api-credits
    "tavily:search": 0.008,
}


def telemetry_path() -> Path:
    return Path(os.environ.get("TELEMETRY_PATH", DEFAULT_PATH))


def estimate_cost(model: str | None, prompt_tokens: int | None, completion_tokens: int | None,
                  search_credits: int = 0) -> float | None:
    """List-price cost of one stage; None when the model has no known price
    or the token split is missing."""
    cost = search_credits * PRICES["tavily:search"]
    if model is None or model == "tavily:search":  # no tokens: search credits only
        return round(cost, 6)
    if model not in PRICES or prompt_tokens is None or completion_tokens is None:
        return None
    price_in, price_out = PRICES[model]
    return round(cost + (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000, 6)


def usage_tokens(usage) -> tuple[int | None, int | None, int | None]:
    """(prompt, completion, total) from an OpenAI/Groq-style usage object."""
    if usage is None:
        return None, None, None
    return (getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None),
            getattr(usage, "total_tokens", None))


def record(stage: str, company: str, seconds: float, *, model: str | None = None, usage=None,
           search_credits: int = 0, wait_seconds: float | None = None, ok: bool = True) -> dict | None:
    """Append one stage record; returns it (None if the write failed)."""
    prompt, completion, total = usage_tokens(usage)
    entry = {
        "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "run_id": os.environ.get("TELEMETRY_RUN_ID"),
        "stage": stage,
        "company": company,
        "model": model,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "search_credits": search_credits,
        "seconds": round(seconds, 3),
        "wait_seconds": None if wait_seconds is None else round(wait_seconds, 3),
        "ok": ok,
        "est_cost_usd": estimate_cost(model, prompt, completion, search_credits),
    }
    try:
        path = telemetry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        print(f"  [telemetry] not recorded: {e}")
        return None
    return entry


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _median(values: list, digits: int = 3) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.median(values), digits) if values else None


def summarise(entries: list[dict]) -> dict:
    """Per-stage medians and totals, plus a per-company total over successful runs."""
    stages = {}
    for stage in sorted({e["stage"] for e in entries}):
        rows = [e for e in entries if e["stage"] == stage]
        ok = [e for e in rows if e["ok"]]
        stages[stage] = {
            "runs": len(rows),
            "ok": len(ok),
            "median_seconds": _median([e["seconds"] for e in ok]),
            "median_wait_seconds": _median([e.get("wait_seconds") for e in ok]),
            "median_total_tokens": _median([e["total_tokens"] for e in ok]),
            "median_prompt_tokens": _median([e["prompt_tokens"] for e in ok]),
            "median_completion_tokens": _median([e["completion_tokens"] for e in ok]),
            "median_est_cost_usd": _median([e["est_cost_usd"] for e in ok], digits=6),
            "total_tokens": sum(e["total_tokens"] or 0 for e in ok),
            "total_search_credits": sum(e["search_credits"] for e in ok),
        }
    # Per company: tokens and cost summed over the stages; seconds is the
    # end-to-end "pipeline.total" wall time when recorded, else the stage sum.
    per_company: dict[str, dict] = {}
    for e in entries:
        if not e["ok"]:
            continue
        c = per_company.setdefault(e["company"], {"seconds": 0.0, "tokens": 0, "cost": 0.0, "wall": None})
        if e["stage"] == TOTAL_STAGE:
            c["wall"] = e["seconds"]
            continue
        c["seconds"] += e["seconds"]
        c["tokens"] += e["total_tokens"] or 0
        c["cost"] += e["est_cost_usd"] or 0.0
    for c in per_company.values():
        if c["wall"] is not None:
            c["seconds"] = c["wall"]
    return {
        "records": len(entries),
        "companies": len(per_company),
        "stages": stages,
        "per_company_median": {
            "seconds": _median([c["seconds"] for c in per_company.values()]),
            "total_tokens": _median([c["tokens"] for c in per_company.values()]),
            "est_cost_usd": _median([c["cost"] for c in per_company.values()], digits=6),
        },
    }


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else telemetry_path()
    print(json.dumps(summarise(read(path)), indent=2))


if __name__ == "__main__":
    main()
