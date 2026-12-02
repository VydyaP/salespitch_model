"""Collect distillation data: Tavily search results (input) -> gpt-oss-120b's
structured fact extraction (target), using the pipeline's own code.

For each company in finetune/companies.txt, runs exactly what
`retrieve.py --tavily` runs (retrieve.tavily_search, then
retrieve.build_tavily_extraction_prompt + call_tavily_extraction, paced by
rate_limiter), but keeps everything:

  finetune/data/raw/<slug>.json
    company, collected_at, search_results (the model input),
    prompt (exact text sent), teacher_model, teacher_raw (exact reply),
    teacher_json (parsed, or null), json_valid, finish_reason,
    usage {prompt_tokens, completion_tokens, total_tokens},
    tavily_seconds, teacher_seconds (includes rate-limiter wait),
    teacher_api_seconds (API call only), tavily_calls

It never touches raw_data/ (the app's cache).

Resumable: a company with search results but no teacher output (e.g. Groq's
daily limit hit) only re-runs the extraction, so Tavily credits are never
spent twice. Stops after MAX_CONSECUTIVE_FAILURES extraction failures in a
row, which on the free tier almost always means a daily limit.

--retry-invalid re-runs only the teacher step for records whose reply did
not parse (e.g. truncated at the token cap). The failed attempt is kept in
the record's "previous_attempts" so the failure rate stays measurable.

Usage:
    python finetune/collect.py --limit 1      # one company, to measure cost
    python finetune/collect.py --retry-invalid
    python finetune/collect.py                # everything not yet collected
    python finetune/collect.py --status       # counts only, no API calls
"""

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import retrieve  # noqa: E402

FINETUNE_DIR = Path(__file__).resolve().parent
COMPANIES_TXT = FINETUNE_DIR / "companies.txt"
RAW_DIR = FINETUNE_DIR / "data" / "raw"
MAX_CONSECUTIVE_FAILURES = 3


def read_companies(path: Path = COMPANIES_TXT) -> list[str]:
    """One company per line; blank lines and '#' comments ignored; de-duplicated by slug."""
    seen, companies = set(), []
    for line in path.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip()
        if name and retrieve.slugify(name) not in seen:
            seen.add(retrieve.slugify(name))
            companies.append(name)
    return companies


def load_record(slug: str) -> dict | None:
    path = RAW_DIR / f"{slug}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save_record(record: dict) -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"{retrieve.slugify(record['company'])}.json"
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def search_step(company: str) -> dict:
    """Run the Tavily searches and start a record."""
    start = time.perf_counter()
    results = retrieve.tavily_search(company)
    return {
        "company": company,
        "collected_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "search_results": results,
        "tavily_calls": len(retrieve.TAVILY_SEARCH_ANGLES),
        "tavily_seconds": round(time.perf_counter() - start, 2),
        "teacher_model": retrieve.TAVILY_EXTRACT_MODEL,
        "teacher_raw": None,
    }


def teacher_step(record: dict) -> bool:
    """Run the extraction call on a record's saved search results. Returns
    False if the API call itself failed (record left without teacher output)."""
    prompt = retrieve.build_tavily_extraction_prompt(record["company"], record["search_results"])
    start = time.perf_counter()
    timings: dict = {}
    response = retrieve.call_tavily_extraction(prompt, timings=timings)
    if response is None:
        return False
    raw = (response.choices[0].message.content or "").strip()
    parsed = retrieve.parse_extraction(raw)
    usage = response.usage
    if record.get("teacher_raw") is not None:  # retrying: keep the failed attempt
        keep = ("teacher_raw", "json_valid", "finish_reason", "usage", "teacher_seconds", "teacher_api_seconds",
                "max_tokens")
        record.setdefault("previous_attempts", []).append({k: record.get(k) for k in keep})
    record.update({
        "prompt": prompt,
        "max_tokens": retrieve.TAVILY_EXTRACT_MAX_TOKENS,
        "teacher_raw": raw,
        "teacher_json": parsed,
        "json_valid": parsed is not None,
        "finish_reason": response.choices[0].finish_reason,
        "teacher_seconds": round(time.perf_counter() - start, 2),  # includes any rate-limiter wait
        "teacher_api_seconds": timings.get("api_seconds"),  # the API call alone (latency metric)
        "usage": {
            "prompt_tokens": getattr(usage, "prompt_tokens", None),
            "completion_tokens": getattr(usage, "completion_tokens", None),
            "total_tokens": getattr(usage, "total_tokens", None),
        },
    })
    return True


def status(companies: list[str]) -> dict:
    """Counts of collected / pending / valid records, from disk only."""
    records = [load_record(retrieve.slugify(c)) for c in companies]
    done = [r for r in records if r and r.get("teacher_raw") is not None]
    return {
        "companies_listed": len(companies),
        "searched": sum(1 for r in records if r),
        "with_teacher_output": len(done),
        "json_valid": sum(1 for r in done if r.get("json_valid")),
        "no_search_results": sum(1 for r in records if r and not r["search_results"]),
        "tavily_calls_spent": sum(r.get("tavily_calls", 0) for r in records if r),
        "teacher_tokens_spent": sum((r.get("usage") or {}).get("total_tokens") or 0 for r in done),
        "invalid_due_to_token_cap": sum(
            1 for r in done if not r.get("json_valid") and r.get("finish_reason") == "length"),
        "retried_after_failure": sum(1 for r in done if r.get("previous_attempts")),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--limit", type=int, default=None, help="process at most N companies this run")
    parser.add_argument("--status", action="store_true", help="print counts and exit (no API calls)")
    parser.add_argument("--retry-invalid", action="store_true",
                        help="re-run the teacher on records whose reply was not valid JSON (no new Tavily calls)")
    args = parser.parse_args()

    companies = read_companies()
    if args.status:
        print(json.dumps(status(companies), indent=2))
        return

    processed, failures = 0, 0
    for company in companies:
        if args.limit is not None and processed >= args.limit:
            break
        slug = retrieve.slugify(company)
        record = load_record(slug)
        if record and record.get("teacher_raw") is not None:
            if not (args.retry_invalid and not record.get("json_valid")):
                continue  # already complete (or invalid and not retrying)

        print(f"\n=== {company} ===")
        if record is None:
            record = search_step(company)
            save_record(record)  # save before the LLM call so credits are never re-spent
        if not record["search_results"]:
            print("  no search results; skipping extraction")
            processed += 1
            continue

        if teacher_step(record):
            save_record(record)
            failures = 0
            print(f"  teacher: json_valid={record['json_valid']} tokens={record['usage']['total_tokens']} "
                  f"{record['teacher_seconds']}s")
        else:
            failures += 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                print(f"\n{failures} extraction failures in a row -- probably a daily limit. "
                      "Stopping; re-run later to resume (search results are kept).")
                break
        processed += 1

    print("\n" + json.dumps(status(companies), indent=2))


if __name__ == "__main__":
    main()
