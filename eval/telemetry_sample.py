"""Measure the live pipeline's per-stage tokens, latency and cost.

Runs retrieve.py --tavily -> analyze.py --groq -> verify.py for N companies
exactly as the web app does (same scripts, as subprocesses), but with
PROSPECT_DATA_DIR pointed at a temporary folder, so the committed corpus in
raw_data/, analysis/ and verification/ is never touched.

Every stage appends to eval/telemetry/sample.jsonl via telemetry.py; this
script adds one "pipeline.total" record per company with the end-to-end wall
time (including rate-limiter waits and process start-up). eval/evaluate.py
summarises the file into eval/results.json and docs/EVALUATION.md.

Uses real API quota: per company 3 Tavily credits and roughly 10K Groq tokens.

Usage:
    python eval/telemetry_sample.py [--n 5]
"""

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import telemetry  # noqa: E402

OUT = ROOT / "eval" / "telemetry" / "sample.jsonl"
COMPANIES = ROOT / "finetune" / "companies.txt"


def pick_companies(n: int) -> list[str]:
    """The first n companies in finetune/companies.txt that aren't already in
    the corpus (so every run is a fresh research, like a new search on the site)."""
    from retrieve import slugify

    names = [ln.strip() for ln in COMPANIES.read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.startswith("#")]
    fresh = [c for c in names if not (ROOT / "raw_data" / f"{slugify(c)}.json").exists()]
    return fresh[:n]


def run_company(company: str, data_dir: Path) -> bool:
    env = {**os.environ, "PROSPECT_DATA_DIR": str(data_dir), "TELEMETRY_PATH": str(OUT),
           "TELEMETRY_RUN_ID": company}
    start = time.perf_counter()
    for args in (["retrieve.py", company, "--tavily"], ["analyze.py", company, "--groq"], ["verify.py", company]):
        result = subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True)
        print(f"  {args[0]}: exit {result.returncode}")
    from retrieve import slugify

    slug = slugify(company)
    ok = all((data_dir / d / f"{slug}.json").exists() for d in ("raw_data", "analysis", "verification"))
    os.environ["TELEMETRY_PATH"], os.environ["TELEMETRY_RUN_ID"] = str(OUT), company
    telemetry.record("pipeline.total", company, time.perf_counter() - start, ok=ok)
    return ok


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=5)
    args = parser.parse_args()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    companies = pick_companies(args.n)
    with tempfile.TemporaryDirectory() as tmp:
        for company in companies:
            print(company)
            run_company(company, Path(tmp))
    print(f"Appended to {OUT}")
    print(telemetry.summarise(telemetry.read(OUT))["per_company_median"])


if __name__ == "__main__":
    main()
