"""Compute evaluation metrics from the labelled gold set.

Inputs (all committed):
  eval/gold/facts.csv          one row per fact, label `supported` (y/n/?)
  eval/gold/gaps.csv           one row per gap, labels `citation_supported`, `real_gap`
  eval/gold/source_check.csv   deterministic snippet-vs-page check (eval/check_sources.py)
  raw_data/, analysis/, verification/   the pipeline's cached outputs

Outputs:
  eval/results.json    every metric, with the counts behind it
  docs/EVALUATION.md   the same numbers as readable tables

Metrics:
  fact precision         share of labelled facts that are correct and supported
                         by their source (`?` rows excluded and counted)
  gap precision          share of labelled gaps that are real, relevant gaps
  citation support rate  share of gaps whose `based_on` evidence is in the facts
  verifier agreement     verify.py (as deployed: gap citation vs pooled facts)
                         against `citation_supported`. Positive class =
                         "unsupported claim"; the verifier "flags" a gap when
                         its status is WEAK or UNVERIFIED.
  fact-level verifier    verify.py's word-overlap scoring applied to each
                         fact's claim vs its own snippet, against `supported`.
                         This is NOT how the pipeline uses verify.py today; it
                         is the baseline Phase 3's semantic verifier is
                         compared with.
  error propagation      gaps whose closest supporting fact (per verify.py)
                         was labelled unsupported
  tokens / latency       reported as not logged: the pipeline does not record
                         them yet (added in Phase 5)

Proportions come with a Wilson 95% confidence interval because the sample
sizes are small.

Usage:
    python eval/evaluate.py
"""

import csv
import json
import math
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import verify  # noqa: E402

GOLD_DIR = ROOT / "eval" / "gold"
RESULTS_JSON = ROOT / "eval" / "results.json"
EVALUATION_MD = ROOT / "docs" / "EVALUATION.md"


# ---------- small, pure helpers (unit-tested) ----------


def wilson_interval(successes: int, total: int, z: float = 1.96) -> list[float] | None:
    """Wilson score interval for a proportion; None when total is 0."""
    if total == 0:
        return None
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return [round(centre - half, 3), round(centre + half, 3)]


def proportion(labels: list[str]) -> dict:
    """Share of 'y' among y/n labels. '?' and blanks are counted, not scored."""
    counts = Counter(labels)
    yes, no = counts.get("y", 0), counts.get("n", 0)
    scored = yes + no
    return {
        "value": round(yes / scored, 3) if scored else None,
        "ci95": wilson_interval(yes, scored),
        "y": yes,
        "n": no,
        "unsure": counts.get("?", 0),
        "unlabelled": counts.get("", 0),
        "scored": scored,
    }


def binary_metrics(gold_positive: list[bool], predicted_positive: list[bool]) -> dict:
    """Confusion counts plus precision/recall/F1/agreement. Undefined -> None."""
    pairs = list(zip(gold_positive, predicted_positive, strict=True))
    tp = sum(g and p for g, p in pairs)
    fp = sum(p and not g for g, p in pairs)
    fn = sum(g and not p for g, p in pairs)
    tn = sum(not g and not p for g, p in pairs)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else None
    return {
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": round(precision, 3) if precision is not None else None,
        "recall": round(recall, 3) if recall is not None else None,
        "f1": round(f1, 3) if f1 is not None else None,
        "agreement": round((tp + tn) / len(pairs), 3) if pairs else None,
        "support_positive": tp + fn,
        "support_total": len(pairs),
    }


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def slug_of(row_id: str) -> str:
    return row_id.split(":")[0]


# ---------- metric sections ----------


def fact_metrics(facts: list[dict]) -> dict:
    snippet_only = [f for f in facts if "snippet-only" in f.get("notes", "")]
    page_checked = [f for f in facts if "snippet-only" not in f.get("notes", "")]
    return {
        "all": proportion([f["supported"].strip() for f in facts]),
        "page_checked": proportion([f["supported"].strip() for f in page_checked]),
        "snippet_only": proportion([f["supported"].strip() for f in snippet_only]),
        "labelled_by": dict(Counter(f.get("labelled_by", "") for f in facts)),
    }


def gap_metrics(gaps: list[dict]) -> dict:
    return {
        "real_gap": proportion([g["real_gap"].strip() for g in gaps]),
        "citation_supported": proportion([g["citation_supported"].strip() for g in gaps]),
        "labelled_by": dict(Counter(g.get("labelled_by", "") for g in gaps)),
    }


def gap_verifier_agreement(gaps: list[dict], verification_dir: Path) -> dict:
    """Deployed verifier (verification/<slug>.json) vs citation_supported labels."""
    status_by_id = {}
    for slug in {slug_of(g["gap_id"]) for g in gaps}:
        results = json.loads((verification_dir / f"{slug}.json").read_text(encoding="utf-8"))["results"]
        for i, r in enumerate(results, start=1):
            status_by_id[f"{slug}:G{i}"] = r["status"]

    labelled = [g for g in gaps if g["citation_supported"].strip() in ("y", "n")]
    gold = [g["citation_supported"].strip() == "n" for g in labelled]
    flagged = [status_by_id[g["gap_id"]] != "VERIFIED" for g in labelled]
    metrics = binary_metrics(gold, flagged)
    metrics["status_counts"] = dict(Counter(status_by_id[g["gap_id"]] for g in gaps))
    return metrics


def fact_level_verifier(facts: list[dict], thresholds=(verify.VERIFIED_THRESHOLD, verify.WEAK_THRESHOLD)) -> dict:
    """verify.py's overlap score of each claim against its own snippet.
    Reported at both thresholds: flag below VERIFIED (0.5) and below WEAK (0.3)."""
    labelled = [f for f in facts if f["supported"].strip() in ("y", "n")]
    gold = [f["supported"].strip() == "n" for f in labelled]
    scores = [verify.overlap_score(f["claim"], verify.significant_words(f["source_snippet"]))[0] for f in labelled]
    return {
        f"flag_below_{t}": binary_metrics(gold, [s < t for s in scores]) for t in thresholds
    }


def error_propagation(facts: list[dict], gaps: list[dict], raw_dir: Path) -> dict:
    """Gaps whose closest fact (verify.closest_fact) is labelled unsupported."""
    label_by_claim = {(slug_of(f["fact_id"]), f["claim"]): f["supported"].strip() for f in facts}
    analysis_gaps = {}
    for g in gaps:
        analysis_gaps.setdefault(slug_of(g["gap_id"]), []).append(g)

    affected = []
    for slug, slug_gaps in analysis_gaps.items():
        raw_facts = json.loads((raw_dir / f"{slug}.json").read_text(encoding="utf-8")).get("facts", [])
        for g in slug_gaps:
            closest, _ = verify.closest_fact(g["based_on"], raw_facts)
            if closest and label_by_claim.get((slug, closest.get("claim", ""))) == "n":
                affected.append(g["gap_id"])
    return {"gaps_built_on_unsupported_fact": len(affected), "gaps_total": len(gaps), "gap_ids": sorted(affected)}


def source_check_summary(rows: list[dict]) -> dict:
    ok = [r for r in rows if r["fetch_status"] == "ok"]
    all_found = [r for r in ok if r["segments_total"] not in ("", "0") and r["segments_found"] == r["segments_total"]]
    high_cov = [r for r in ok if float(r["word_coverage"] or 0) >= 0.8]
    return {
        "facts": len(rows),
        "pages_fetched_with_text": len(ok),
        "fetch_status_counts": dict(Counter(r["fetch_status"] for r in rows)),
        "snippet_fully_verbatim_on_page": len(all_found),
        "snippet_word_coverage_ge_0.8": len(high_cov),
    }


def telemetry() -> dict:
    reason = "not logged: raw_data/analysis JSON files carry no token or timing fields (logging is added in Phase 5)"
    return {"tokens_per_stage": None, "latency_per_stage": None, "reason": reason}


# ---------- report ----------


def fmt_pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def fmt_prop(p: dict) -> str:
    if p["value"] is None:
        return "n/a (nothing scored)"
    lo, hi = p["ci95"]
    return f"{fmt_pct(p['value'])} ({p['y']}/{p['scored']}; 95% CI {lo * 100:.1f}–{hi * 100:.1f}%)"


def fmt_verifier_row(label: str, m: dict) -> str:
    """One markdown table row: label | precision | recall | F1 | confusion counts."""
    counts = f"{m['tp']} / {m['fp']} / {m['fn']} / {m['tn']}"
    return f"| {label} | {fmt_pct(m['precision'])} | {fmt_pct(m['recall'])} | {fmt_pct(m['f1'])} | {counts} |"


def render_markdown(r: dict) -> str:
    f, g, v, fv = r["facts"], r["gaps"], r["verifier_gap_level"], r["verifier_fact_level"]
    sc, ep = r["source_check"], r["error_propagation"]
    fv5, fv3 = fv["flag_below_0.5"], fv["flag_below_0.3"]
    return f"""# Evaluation

All numbers on this page are produced by `python eval/evaluate.py` from committed
inputs; the same values are in [`eval/results.json`](../eval/results.json).
Do not edit them by hand. Re-run the script.

## Gold set

- **Data:** the pipeline's cached output for {r['gold_set']['companies']} companies:
  {r['gold_set']['facts']} facts and {r['gold_set']['gaps']} gaps.
- **Who labelled it:** every row was labelled by an LLM (Claude, `claude-opus-5-5`),
  **not by a human**. See `labelled_by` in `eval/gold/*.csv`; each `n`/`?` has a reason
  in `notes`. A human spot-check of these labels has not been done yet.
- **How facts were labelled:** each claim was checked against its source page. Pages
  were fetched and the snippet compared deterministically by `eval/check_sources.py`;
  specific details (numbers, dates, names, places) were then checked in the page text.
  - Unreachable pages were judged on the snippet alone (`snippet-only`).
  - Pages that loaded but didn't contain the snippet's content were marked `?`
    and excluded.
- **Strictness:** any specific detail not found in the source makes a fact `n`,
  even if it's true in the real world.
- **How gaps were labelled:** `citation_supported` asks whether the gap's `based_on`
  appears in the company's facts. `real_gap` requires a company-specific signal, not
  just "the research doesn't mention X", plus a service that fits.

## Headline metrics

| Metric | Result |
|---|---|
| Fact precision (all labelled facts) | {fmt_prop(f['all'])} |
| Fact precision (source page checked) | {fmt_prop(f['page_checked'])} |
| Fact precision (snippet-only) | {fmt_prop(f['snippet_only'])} |
| Facts excluded as `?` | {f['all']['unsure']} |
| Gap precision (real, relevant gap) | {fmt_prop(g['real_gap'])} |
| Gap citation support rate | {fmt_prop(g['citation_supported'])} |
| Gaps built on a fact labelled unsupported | {ep['gaps_built_on_unsupported_fact']}/{ep['gaps_total']} |

## Verifier agreement (verify.py as deployed)

`verify.py` checks each gap's `based_on` against the pooled facts. The positive class
is "unsupported citation"; the verifier flags a gap when its status is WEAK or
UNVERIFIED.

| | Count |
|---|---|
| Verifier status | {', '.join(f'{k}: {n}' for k, n in sorted(v['status_counts'].items()))} |
| Gold unsupported citations | {v['support_positive']} of {v['support_total']} |
| TP / FP / FN / TN | {v['tp']} / {v['fp']} / {v['fn']} / {v['tn']} |
| Precision | {fmt_pct(v['precision'])} |
| Recall | {fmt_pct(v['recall'])} |
| Agreement | {fmt_pct(v['agreement'])} |

With no unsupported citations in the gold set, the verifier's recall at the gap level
is **undefined**, not 0% or 100%. The gaps faithfully quote their facts. The errors
sit one stage earlier, in the facts themselves, which `verify.py` never checks:
{ep['gaps_built_on_unsupported_fact']} gaps rest on a fact that was labelled
unsupported.

## Fact-level baseline (verify.py's scoring applied to claim vs its own snippet)

This is not how the pipeline uses `verify.py` today. It's the baseline for the Phase 3
semantic verifier. The positive class is "fact labelled unsupported"
({fv5['support_positive']} of {fv5['support_total']} labelled facts).

| Flag when overlap < | Precision | Recall | F1 | TP / FP / FN / TN |
|---|---|---|---|---|
{fmt_verifier_row('0.5 (VERIFIED threshold)', fv5)}
{fmt_verifier_row('0.3 (WEAK threshold)', fv3)}

## Source check (deterministic, `eval/check_sources.py`)

| | Count |
|---|---|
| Facts | {sc['facts']} |
| Source pages fetched with text | {sc['pages_fetched_with_text']} |
| Fetch status | {', '.join(f'{k}: {n}' for k, n in sorted(sc['fetch_status_counts'].items()))} |
| Snippet found verbatim on page (all segments) | {sc['snippet_fully_verbatim_on_page']} |
| Snippet word coverage on page ≥ 0.8 | {sc['snippet_word_coverage_ge_0.8']} |

## Tokens and latency

Not available: {r['telemetry']['reason']}.

## Limitations

- **The labels are from an LLM, not a human.** A human spot-check would measure how
  much to trust them.
- **The sample is small** ({r['gold_set']['companies']} companies), so the confidence
  intervals are wide.
- **Pages change.** Several sources have changed since retrieval. Those facts are
  `?` (excluded), not counted against the pipeline.
- **The pipeline isn't uniform across companies.** The 28 companies were researched
  over time with different engines and prompt versions, so the metrics describe the
  cached corpus as a whole, not any single configuration.
"""


def evaluate(gold_dir: Path = GOLD_DIR, root: Path = ROOT) -> dict:
    facts = read_csv(gold_dir / "facts.csv")
    gaps = read_csv(gold_dir / "gaps.csv")
    return {
        "gold_set": {
            "companies": len({slug_of(f["fact_id"]) for f in facts} | {slug_of(g["gap_id"]) for g in gaps}),
            "facts": len(facts),
            "gaps": len(gaps),
        },
        "facts": fact_metrics(facts),
        "gaps": gap_metrics(gaps),
        "verifier_gap_level": gap_verifier_agreement(gaps, root / "verification"),
        "verifier_fact_level": fact_level_verifier(facts),
        "error_propagation": error_propagation(facts, gaps, root / "raw_data"),
        "source_check": source_check_summary(read_csv(gold_dir / "source_check.csv")),
        "telemetry": telemetry(),
    }


def main() -> None:
    results = evaluate()
    RESULTS_JSON.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    EVALUATION_MD.parent.mkdir(parents=True, exist_ok=True)
    EVALUATION_MD.write_text(render_markdown(results), encoding="utf-8")
    f, g = results["facts"], results["gaps"]
    print(f"Fact precision: {fmt_prop(f['all'])}")
    print(f"Gap precision:  {fmt_prop(g['real_gap'])}")
    print(f"Wrote {RESULTS_JSON} and {EVALUATION_MD}")


if __name__ == "__main__":
    main()
