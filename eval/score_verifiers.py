"""Score every labelled fact with each verifier and save the raw scores.

For each fact in eval/gold/facts.csv labelled y or n, computes how strongly
its source_snippet supports its claim, four ways:

  overlap           verify.py's word-overlap score (the current default)
  embed_cos         cosine similarity, all-MiniLM-L6-v2
  nli_whole         P(snippet entails the whole claim), nli-deberta-v3-xsmall
  nli_min_sentence  lowest P(entailment) over the claim's sentence-parts
  nli_base_*        the same two NLI scores with nli-deberta-v3-base (184M)

Higher = more supported for all four. The metrics are computed from these
scores by eval/evaluate.py (pure Python, so CI never needs PyTorch).

Also measures wall-clock CPU cost: model load time and per-fact scoring
time (run each scorer one fact at a time; median and p95 reported).

It also runs the gap-level NLI check that `verify.py --semantic` uses
(semantic_verify.verify_gap_semantic, base model) on every labelled gap.

Outputs:
  eval/gold/verifier_scores.csv        per-fact scores
  eval/gold/gap_semantic_scores.csv    per-gap NLI citation scores
  eval/gold/verifier_timing.json

Needs: pip install -r requirements-semantic.txt
Usage:
    python eval/score_verifiers.py
"""

import csv
import json
import platform
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import semantic_verify as sv  # noqa: E402
import verify  # noqa: E402

GOLD_DIR = ROOT / "eval" / "gold"
SCORES_CSV = GOLD_DIR / "verifier_scores.csv"
GAP_SCORES_CSV = GOLD_DIR / "gap_semantic_scores.csv"
TIMING_JSON = GOLD_DIR / "verifier_timing.json"
SCORERS = ["overlap", "embed_cos", "nli_whole", "nli_min_sentence", "nli_base_whole", "nli_base_min_sentence"]


def labelled_facts() -> list[dict]:
    with (GOLD_DIR / "facts.csv").open(newline="", encoding="utf-8-sig") as f:
        return [r for r in csv.DictReader(f) if r["supported"].strip() in ("y", "n")]


def score_gaps(nli_base) -> tuple[list[dict], list[float]]:
    """Gap-level NLI citation check for every gap in eval/gold/gaps.csv.
    Returns (rows, per-gap seconds)."""
    with (GOLD_DIR / "gaps.csv").open(newline="", encoding="utf-8-sig") as f:
        gaps = list(csv.DictReader(f))
    rows, seconds = [], []
    for g in gaps:
        slug, index = g["gap_id"].split(":G")
        raw = json.loads((ROOT / "raw_data" / f"{slug}.json").read_text(encoding="utf-8"))
        gap = json.loads((ROOT / "analysis" / f"{slug}.json").read_text(encoding="utf-8"))["gaps"][int(index) - 1]
        start = time.perf_counter()
        result = sv.verify_gap_semantic(gap, raw.get("facts", []), model=nli_base)
        seconds.append(time.perf_counter() - start)
        rows.append({"gap_id": g["gap_id"], "citation_supported": g["citation_supported"].strip(),
                     "nli_base_citation": result["nli_entailment"]})
    return rows, seconds


def overlap(claim: str, snippet: str) -> float:
    return verify.overlap_score(claim, verify.significant_words(snippet))[0]


def timed(fn) -> tuple[float, object]:
    start = time.perf_counter()
    result = fn()
    return time.perf_counter() - start, result


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1)))]


def main() -> None:
    facts = labelled_facts()
    load_embed_s, embed_model = timed(sv._embed_model)
    load_nli_s, nli_model = timed(sv._nli_model)
    load_nli_base_s, nli_base = timed(lambda: sv._nli_model(sv.NLI_MODEL_BASE))

    # Warm-up so first-call overhead doesn't land on one fact's timing.
    sv.nli_entailment([("warm up", "warm up")], model=nli_model)
    sv.embedding_similarity([("warm up", "warm up")], model=embed_model)
    sv.nli_entailment([("warm up", "warm up")], model=nli_base)

    # scorer name -> fn(claim, snippet) -> support score (higher = more supported)
    scorers = {
        "overlap": overlap,
        "embed_cos": lambda c, s: sv.embedding_similarity([(s, c)], model=embed_model)[0],
        "nli_whole": lambda c, s: sv.nli_entailment([(s, c)], model=nli_model)[0],
        "nli_min_sentence": lambda c, s: sv.nli_min_sentence(s, c, model=nli_model),
        "nli_base_whole": lambda c, s: sv.nli_entailment([(s, c)], model=nli_base)[0],
        "nli_base_min_sentence": lambda c, s: sv.nli_min_sentence(s, c, model=nli_base),
    }
    assert list(scorers) == SCORERS

    rows, times = [], {name: [] for name in SCORERS}
    for i, fact in enumerate(facts, start=1):
        row = {"fact_id": fact["fact_id"], "supported": fact["supported"].strip()}
        for name, fn in scorers.items():
            start = time.perf_counter()
            row[name] = round(fn(fact["claim"], fact["source_snippet"]), 4)
            times[name].append(time.perf_counter() - start)
        rows.append(row)
        print(f"[{i}/{len(facts)}] {fact['fact_id']}")

    gap_rows, gap_seconds = score_gaps(nli_base)
    with GAP_SCORES_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["gap_id", "citation_supported", "nli_base_citation"])
        writer.writeheader()
        writer.writerows(gap_rows)

    with SCORES_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["fact_id", "supported", *SCORERS])
        writer.writeheader()
        writer.writerows(rows)

    timing = {
        "facts_scored": len(rows),
        "hardware": f"{platform.machine()} CPU, {platform.system()} (no GPU)",
        "models": {"embed_cos": sv.EMBED_MODEL, "nli_whole": sv.NLI_MODEL, "nli_min_sentence": sv.NLI_MODEL,
                   "nli_base_whole": sv.NLI_MODEL_BASE, "nli_base_min_sentence": sv.NLI_MODEL_BASE},
        "model_load_s": {"embed_cos": round(load_embed_s, 2), "nli": round(load_nli_s, 2),
                         "nli_base": round(load_nli_base_s, 2)},
        "per_fact_ms": {
            name: {"median": round(statistics.median(t) * 1000, 2), "p95": round(percentile(t, 95) * 1000, 2)}
            for name, t in times.items()
        },
        "per_gap_ms_semantic_citation_check": {
            "median": round(statistics.median(gap_seconds) * 1000, 2),
            "p95": round(percentile(gap_seconds, 95) * 1000, 2),
        },
        "note": "model_load_s includes reading cached weights from disk (first-ever run also downloads them)",
    }
    TIMING_JSON.write_text(json.dumps(timing, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {SCORES_CSV}, {GAP_SCORES_CSV} and {TIMING_JSON}")


if __name__ == "__main__":
    main()
