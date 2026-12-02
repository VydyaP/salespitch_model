"""Compute evaluation metrics from the labelled gold set.

Inputs (all committed):
  eval/gold/facts.csv          one row per fact, label `supported` (y/n/?)
  eval/gold/gaps.csv           one row per gap, labels `citation_supported`, `real_gap`
  eval/gold/source_check.csv   deterministic snippet-vs-page check (eval/check_sources.py)
  raw_data/, analysis/, verification/   the pipeline's cached outputs

Outputs:
  eval/results.json    every metric, with the counts behind it
  docs/EVALUATION.md   the same numbers as readable tables, plus the Phase 4
                       distillation section from eval/finetune_results.json
                       (written by finetune/evaluate_finetune.py) when it exists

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
  tokens / latency       per-stage summary of eval/telemetry/sample.jsonl, a live
                         run of the pipeline on fresh companies
                         (eval/telemetry_sample.py; logging in telemetry.py)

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
import telemetry as telemetry_log  # noqa: E402
import verify  # noqa: E402

GOLD_DIR = ROOT / "eval" / "gold"
RESULTS_JSON = ROOT / "eval" / "results.json"
EVALUATION_MD = ROOT / "docs" / "EVALUATION.md"
FINETUNE_JSON = ROOT / "eval" / "finetune_results.json"
TELEMETRY_SAMPLE = ROOT / "eval" / "telemetry" / "sample.jsonl"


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


def roc_auc(positive: list[bool], risk: list[float]) -> float | None:
    """P(random positive ranks above random negative); ties count half."""
    pos = [r for r, p in zip(risk, positive, strict=True) if p]
    neg = [r for r, p in zip(risk, positive, strict=True) if not p]
    if not pos or not neg:
        return None
    wins = sum((a > b) + 0.5 * (a == b) for a in pos for b in neg)
    return round(wins / (len(pos) * len(neg)), 3)


def average_precision(positive: list[bool], risk: list[float]) -> float | None:
    """Mean precision at each positive, ranking by risk (highest first).
    Tied scores are ranked together (precision taken after the whole tie)."""
    total_pos = sum(positive)
    if not total_pos:
        return None
    pairs = sorted(zip(risk, positive, strict=True), key=lambda x: -x[0])
    ap, seen, hits, i = 0.0, 0, 0, 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        group_hits = sum(p for _, p in pairs[i:j])
        seen, hits = seen + (j - i), hits + group_hits
        ap += group_hits * hits / seen
        i = j
    return round(ap / total_pos, 3)


def best_f1_threshold(positive: list[bool], support: list[float]) -> float:
    """Support-score cut-off (flag when score < t) that maximises F1."""
    candidates = sorted(set(support)) + [max(support) + 1e-9]
    best_t, best_f1 = candidates[0], -1.0
    for t in candidates:
        f1 = binary_metrics(positive, [s < t for s in support])["f1"] or 0.0
        if f1 > best_f1:
            best_t, best_f1 = t, f1
    return best_t


def cross_validated_flags(ids: list[str], positive: list[bool], support: list[float], folds: int = 5) -> list[bool]:
    """Pick the threshold on 4 folds, apply it to the 5th. Folds are by
    company (sorted slug index mod `folds`) so no company is in both."""
    slugs = sorted({slug_of(i) for i in ids})
    fold_of = {slug: n % folds for n, slug in enumerate(slugs)}
    flags = [False] * len(ids)
    for k in range(folds):
        train = [n for n, i in enumerate(ids) if fold_of[slug_of(i)] != k]
        test = [n for n, i in enumerate(ids) if fold_of[slug_of(i)] == k]
        t = best_f1_threshold([positive[n] for n in train], [support[n] for n in train])
        for n in test:
            flags[n] = support[n] < t
    return flags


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


SCORER_LABELS = {
    "overlap": "Word overlap (verify.py, default)",
    "embed_cos": "Embedding cosine (all-MiniLM-L6-v2)",
    "nli_whole": "NLI xsmall, whole claim (nli-deberta-v3-xsmall)",
    "nli_min_sentence": "NLI xsmall, weakest sentence of claim",
    "nli_base_whole": "NLI base, whole claim (nli-deberta-v3-base)",
    "nli_base_min_sentence": "NLI base, weakest sentence of claim",
}
FIXED_THRESHOLDS = {"overlap": [0.5, 0.3], "nli_whole": [0.5], "nli_min_sentence": [0.5],
                    "nli_base_whole": [0.5], "nli_base_min_sentence": [0.5]}


def verifier_comparison(scores: list[dict], timing: dict | None) -> dict:
    """Compare verifiers at catching unsupported facts (label n), using the
    saved per-fact scores from eval/score_verifiers.py."""
    ids = [r["fact_id"] for r in scores]
    positive = [r["supported"] == "n" for r in scores]
    out = {"facts": len(scores), "unsupported": sum(positive), "scorers": {}}
    for name in SCORER_LABELS:
        support = [float(r[name]) for r in scores]
        risk = [-s for s in support]
        entry = {
            "roc_auc": roc_auc(positive, risk),
            "average_precision": average_precision(positive, risk),
            "fixed_threshold": {
                str(t): binary_metrics(positive, [s < t for s in support]) for t in FIXED_THRESHOLDS.get(name, [])
            },
            "cv5_by_company": binary_metrics(positive, cross_validated_flags(ids, positive, support)),
        }
        if timing:
            entry["per_fact_ms"] = timing["per_fact_ms"][name]
        out["scorers"][name] = entry
    out["positive_rate_baseline_ap"] = round(sum(positive) / len(positive), 3) if positive else None
    if timing:
        out["timing"] = {k: timing[k] for k in ("hardware", "model_load_s", "models")}
    return out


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


def telemetry(path: Path = TELEMETRY_SAMPLE) -> dict:
    """Per-stage tokens/latency/cost from a live sample run. The cached corpus
    predates logging, so only the sample has these numbers."""
    entries = telemetry_log.read(path)
    if not entries:
        return {"source": None, "reason": "no telemetry sample: run python eval/telemetry_sample.py"}
    prices = json.loads(json.dumps(telemetry_log.PRICES))  # tuples -> lists, as stored in results.json
    return {"source": path.relative_to(ROOT).as_posix(), "prices": prices,
            **telemetry_log.summarise(entries)}


def render_telemetry(t: dict) -> str:
    """Markdown for the Tokens and latency section."""
    if not t.get("source"):
        return f"Not available: {t['reason']}."
    labels = [("retrieve.search", "Stage 1a: Tavily search (3 queries)"),
              ("retrieve.extract", "Stage 1b: fact extraction (gpt-oss-120b)"),
              ("analyze", "Stage 2: gap analysis + pitch (gpt-oss-120b)"),
              ("verify", "Stage 2.5: fact-check (no model)"),
              (telemetry_log.TOTAL_STAGE, "End to end, wall clock")]

    def cell(v, fmt):
        return "–" if v is None else fmt.format(v)

    def seconds(v):
        return "–" if v is None else ("< 0.01 s" if v < 0.01 else f"{v:.2f} s")

    rows = []
    for stage, label in labels:
        st = t["stages"].get(stage)
        if st is None:
            continue
        cost = None if stage == telemetry_log.TOTAL_STAGE else st["median_est_cost_usd"]  # summed per company below
        rows.append(f"| {label} | {st['ok']}/{st['runs']} | {seconds(st['median_seconds'])} | "
                    f"{cell(st['median_wait_seconds'], '{:.1f} s')} | {cell(st['median_total_tokens'], '{:,.0f}')} | "
                    f"{cell(cost, '${:.4f}')} |")
    price_in, price_out = t["prices"]["openai/gpt-oss-120b"]
    pc = t["per_company_median"]
    return f"""Measured by `python eval/telemetry_sample.py`: the live pipeline (the same scripts the
web app runs) on {t['companies']} fresh companies, logged per stage by `telemetry.py`
([`{t['source']}`](../{t['source']})). Values are medians over the companies.

| Stage | OK | Model/API time | Rate-limit wait | Tokens | Est. cost |
|---|---|---|---|---|---|
{chr(10).join(rows)}

**Per company (median):** {pc['seconds']:.1f} s end to end, {pc['total_tokens']:,.0f} Groq tokens,
${pc['est_cost_usd']:.4f} at list prices. Actual spend is $0 (free tiers).

- Cost uses published pay-as-you-go prices (`telemetry.PRICES`, with sources):
  gpt-oss-120b ${price_in:.2f}/M input and ${price_out:.2f}/M output tokens,
  Tavily ${t['prices']['tavily:search']:.3f} per search credit.
- "Model/API time" excludes rate-limiter waits. The Groq free tier allows 8K tokens per
  minute, shared by both gpt-oss-120b stages, so most of the end-to-end time is waiting.
- The cached corpus in `raw_data/` predates this logging, so these numbers come from the
  sample run only."""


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


def fmt_num(value) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def fmt_prf(m: dict | None) -> str:
    if not m:
        return "–"
    return f"{fmt_pct(m['precision'])} / {fmt_pct(m['recall'])} / {fmt_pct(m['f1'])}"


def render_comparison_table(c: dict) -> str:
    """Markdown table: one row per verifier."""
    lines = [
        "| Verifier | ROC-AUC | Avg precision | P / R / F1 at fixed cut-off | P / R / F1, CV cut-off | ms per fact |",
        "|---|---|---|---|---|---|",
    ]
    for name, label in SCORER_LABELS.items():
        e = c["scorers"][name]
        fixed = e["fixed_threshold"]
        fixed_txt = "; ".join(f"<{t}: {fmt_prf(m)}" for t, m in fixed.items()) or "no a-priori cut-off"
        ms = e.get("per_fact_ms", {}).get("median")
        lines.append(
            f"| {label} | {fmt_num(e['roc_auc'])} | {fmt_num(e['average_precision'])} | {fixed_txt} | "
            f"{fmt_prf(e['cv5_by_company'])} | {'n/a' if ms is None else ms} |"
        )
    return "\n".join(lines)


def render_comparison(vc: dict | None) -> str:
    if vc is None:
        return "Not run yet: `python eval/score_verifiers.py` writes the scores this section needs.\n"
    full, det = vc["all_labelled_facts"], vc["snippet_detectable"]
    t = full.get("timing", {})
    full_desc, det_desc = (
        f"{c['facts']} facts, {c['unsupported']} unsupported; random AP = {c['positive_rate_baseline_ap']}"
        for c in (full, det)
    )
    loads = ", ".join(f"{k} {v}s" for k, v in t.get("model_load_s", {}).items())
    ov, nb = det["scorers"]["overlap"], det["scorers"]["nli_base_min_sentence"]
    conclusion = (
        f"**Conclusion.** On the facts a snippet-only verifier can judge, the best semantic verifier "
        f"(NLI base, weakest sentence) ranks unsupported claims above supported ones better than word overlap: "
        f"ROC-AUC {fmt_num(nb['roc_auc'])} vs {fmt_num(ov['roc_auc'])}, average precision "
        f"{fmt_num(nb['average_precision'])} vs {fmt_num(ov['average_precision'])}. Precision stays low at every "
        f"cut-off tested (CV: {fmt_pct(nb['cv5_by_company']['precision'])}), so it's a reviewer aid that points at "
        f"facts worth a second look, not an automatic filter."
    )
    gl = vc.get("gap_level")
    if gl:
        conclusion += (
            f" At the gap level, gap citations are near-verbatim quotes of facts, and the NLI check raised "
            f"{gl['nli_base_citation']['fp']} false alarms on gaps whose citations are all supported, against "
            f"{gl['overlap']['fp']} for word overlap. That's why word overlap stays the default verifier."
        )
    gl_desc = "not run" if not gl else (
        f"{gl['overlap']['tp'] + gl['overlap']['fp'] + gl['overlap']['fn'] + gl['overlap']['tn']} gaps, "
        f"{gl['overlap']['tp'] + gl['overlap']['fn']} with an unsupported citation"
    )
    gl_table = "" if not gl else "\n".join([
        "| Verifier | Gaps flagged | False alarms | False-alarm rate | Recall |",
        "|---|---|---|---|---|",
        *(f"| {label} | {gl[k]['flagged']} | {gl[k]['fp']} | {fmt_pct(gl[k]['false_alarm_rate'])} | "
          f"{fmt_pct(gl[k]['recall'])} |"
          for k, label in (("overlap", "Word overlap (flag = WEAK/UNVERIFIED)"),
                           ("nli_base_citation", "NLI base, every citation part entailed (flag < 0.5)"))),
    ])
    return f"""Each verifier scores how well a fact's `source_snippet` supports its `claim`. The
positive class is "fact labelled unsupported". Scores come from
`eval/score_verifiers.py` (saved in `eval/gold/verifier_scores.csv`), and the metrics
are computed here.

- **ROC-AUC and average precision** need no threshold. A random scorer gets ROC-AUC
  0.5, and average precision equal to the positive rate.
- **Fixed cut-offs** were chosen in advance, not tuned: 0.5 and 0.3 are verify.py's
  thresholds, and 0.5 for NLI means "entailment more likely than not".
- **CV cut-off:** the F1-maximising threshold is picked on 4 folds and applied to the
  5th. Folds are split by company, so no company appears in both.
- **ms per fact** is the median wall-clock time on CPU ({t.get('hardware', 'n/a')}),
  one fact at a time, after a warm-up. Model load times: {loads or 'n/a'}.

### All labelled facts ({full_desc})

{render_comparison_table(full)}

### Errors a snippet-only verifier can see ({det_desc})

{vc['excluded_snippet_vs_page_errors']} unsupported facts are excluded here because their
snippet already contains the wrong detail (`error_source = snippet_vs_page` in
`facts.csv`). No verifier that reads only the snippet can catch those. The
`error_source` tag was added by the same LLM labeller after the first comparison run;
both tables are reported.

{render_comparison_table(det)}

### Gap level: the `verify.py --semantic` citation check ({gl_desc})

{gl_table}

{conclusion}

**Models tried, all reported above:** all-MiniLM-L6-v2 (embeddings),
nli-deberta-v3-xsmall, and nli-deberta-v3-base. "Weakest sentence" splits a claim into
sentence-like parts and keeps the lowest entailment score. Word overlap stays the
pipeline's default. `python verify.py "<company>" --semantic` adds an NLI second
opinion for each gap without changing the default status or exit code.
"""


def render_finetune(ft: dict) -> str:
    """Markdown section for the Phase 4 distillation results (eval/finetune_results.json)."""
    m, t, d = ft["models"], ft["training"], ft["dataset"]
    cols = ("base", "finetuned", "teacher")

    def row(label, cell):
        return f"| {label} | " + " | ".join(cell(m[c]) for c in cols) + " |"

    def lat(x):
        return f"{x['latency']['median_s']} s / {x['latency']['p95_s']} s"

    table = "\n".join([
        "| Metric | Base (no training) | Fine-tuned (QLoRA) | Teacher |",
        "|---|---|---|---|",
        row("Model", lambda x: x["model"]),
        row("JSON valid", lambda x: f"{x['json_valid_rate']:.1%} ({x['json_valid']}/{x['examples']})"),
        row("Field F1 vs teacher (7 profile fields)", lambda x: f"{x['field_f1']:.3f}"),
        row("Facts extracted", lambda x: str(x["facts_predicted"])),
        row("Fact precision vs teacher",
            lambda x: f"{x['facts_precision']:.3f} ({x['facts_matched']}/{x['facts_predicted']})"),
        row("Fact recall vs teacher",
            lambda x: f"{x['facts_recall']:.3f} ({x['facts_matched']}/{x['facts_teacher']})"),
        row("Fact F1 vs teacher", lambda x: f"{x['facts_f1']:.3f}"),
        row("Source URL is one of the input URLs", lambda x: f"{x['url_grounded_rate']:.1%}"),
        row("Source snippet found verbatim in input", lambda x: f"{x['snippet_grounded_rate']:.1%}"),
        row("Latency median / p95", lat),
        row("Hardware", lambda x: x["hardware"]),
    ])
    pct = 100 * t["trainable_params"] / t["total_params"]
    return f"""## Distillation: gpt-oss-120b → Qwen2.5-1.5B (Phase 4)

Produced by `python finetune/evaluate_finetune.py` from the notebook's predictions
([`eval/finetune_results.json`](../eval/finetune_results.json)).

**Data.** Tavily search results for {d['records_with_teacher_output']} companies, with
gpt-oss-120b's extraction JSON as the target ({d['teacher_json_validity_rate']:.0%} valid).
Split: {d['examples']['train']} train / {d['examples']['val']} val / {d['examples']['test']} test.
The test set is the {d['gold_companies_in_test']} gold-set companies, never trained on.

**Training** (`notebooks/finetune_lora.ipynb`). QLoRA on {t['gpu']}: 4-bit NF4 base,
LoRA r={t['lora_r']}, alpha={t['lora_alpha']} on all attention and MLP projections,
{t['trainable_params']:,} trainable of {t['total_params']:,} parameters ({pct:.2f}%).
{t['epochs']} epochs, batch {t['batch_size']} × grad-accum {t['grad_accum']},
{t.get('optimizer_steps', '?')} optimizer steps, {t['train_minutes']} min. Loss is on the answer
tokens only. Best validation loss {t['best_val_loss']:.4f} (last epoch kept).

{table}

**How to read it.**
- "vs teacher" metrics measure imitation of gpt-oss-120b, not truth. The teacher scores 1.0
  by definition. A predicted fact matches a teacher fact when their claims have token F1 ≥ 0.5
  (one-to-one). Invalid JSON counts as an empty answer.
- The grounding rows are not teacher-relative. They check whether each fact's source URL and
  quoted snippet actually occur in the search results the model was given.
- Latency is measured on different hardware (a free T4 in 4-bit vs Groq's hosted API).
  It is context, not a like-for-like speed comparison.
- The Phase 2 gold labels judge facts from the pipeline's older cached retrievals, not these
  Tavily inputs, so fact precision against human-style labels is not computed here. Grounding
  is the substitute.
- One training run, one seed, {ft['test_examples']} test companies. Differences of a few points
  are within noise.

"""


def render_markdown(r: dict, finetune: dict | None = None) -> str:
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

## Semantic verifiers vs word overlap (Phase 3)

{render_comparison(r.get('verifier_comparison'))}
## Source check (deterministic, `eval/check_sources.py`)

| | Count |
|---|---|
| Facts | {sc['facts']} |
| Source pages fetched with text | {sc['pages_fetched_with_text']} |
| Fetch status | {', '.join(f'{k}: {n}' for k, n in sorted(sc['fetch_status_counts'].items()))} |
| Snippet found verbatim on page (all segments) | {sc['snippet_fully_verbatim_on_page']} |
| Snippet word coverage on page ≥ 0.8 | {sc['snippet_word_coverage_ge_0.8']} |

{render_finetune(finetune) if finetune else ""}## Tokens and latency

{render_telemetry(r['telemetry'])}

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
        "verifier_comparison": load_comparison(gold_dir),
    }


def gap_level_comparison(gap_scores: list[dict], verification_dir: Path, timing: dict | None) -> dict:
    """Word overlap (as deployed) vs the --semantic NLI citation check on every
    labelled gap. A flag on a gap whose citation is labelled supported is a
    false alarm."""
    gaps = [{"gap_id": r["gap_id"], "citation_supported": r["citation_supported"]} for r in gap_scores]
    overlap = gap_verifier_agreement(gaps, verification_dir)
    labelled = [r for r in gap_scores if r["citation_supported"] in ("y", "n")]
    nli = binary_metrics([r["citation_supported"] == "n" for r in labelled],
                         [float(r["nli_base_citation"]) < 0.5 for r in labelled])
    out = {}
    for name, m in (("overlap", overlap), ("nli_base_citation", nli)):
        negatives = m["fp"] + m["tn"]
        out[name] = {**{k: m[k] for k in ("tp", "fp", "fn", "tn", "precision", "recall")},
                     "flagged": m["tp"] + m["fp"],
                     "false_alarm_rate": round(m["fp"] / negatives, 3) if negatives else None}
    if timing and "per_gap_ms_semantic_citation_check" in timing:
        out["nli_base_citation"]["per_gap_ms"] = timing["per_gap_ms_semantic_citation_check"]
    return out


def load_comparison(gold_dir: Path) -> dict | None:
    """Verifier comparison from saved scores; None if score_verifiers.py hasn't run."""
    scores_path = gold_dir / "verifier_scores.csv"
    if not scores_path.exists():
        return None
    timing_path = gold_dir / "verifier_timing.json"
    timing = json.loads(timing_path.read_text(encoding="utf-8")) if timing_path.exists() else None
    scores = read_csv(scores_path)
    # Errors that already sit in the snippet (snippet doesn't match the page)
    # are invisible to any verifier that only reads the snippet.
    hidden = {f["fact_id"] for f in read_csv(gold_dir / "facts.csv") if f.get("error_source") == "snippet_vs_page"}
    gap_path = gold_dir / "gap_semantic_scores.csv"
    return {
        "gap_level": gap_level_comparison(read_csv(gap_path), gold_dir.parent.parent / "verification", timing)
        if gap_path.exists() else None,
        "all_labelled_facts": verifier_comparison(scores, timing),
        "snippet_detectable": verifier_comparison([r for r in scores if r["fact_id"] not in hidden], timing),
        "excluded_snippet_vs_page_errors": len(hidden),
    }


def main() -> None:
    results = evaluate()
    RESULTS_JSON.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    EVALUATION_MD.parent.mkdir(parents=True, exist_ok=True)
    finetune = json.loads(FINETUNE_JSON.read_text(encoding="utf-8")) if FINETUNE_JSON.exists() else None
    EVALUATION_MD.write_text(render_markdown(results, finetune), encoding="utf-8")
    f, g = results["facts"], results["gaps"]
    print(f"Fact precision: {fmt_prop(f['all'])}")
    print(f"Gap precision:  {fmt_prop(g['real_gap'])}")
    print(f"Wrote {RESULTS_JSON} and {EVALUATION_MD}")


if __name__ == "__main__":
    main()
