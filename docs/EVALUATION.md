# Evaluation

All numbers on this page are produced by `python eval/evaluate.py` from committed
inputs; the same values are in [`eval/results.json`](../eval/results.json).
Do not edit them by hand. Re-run the script.

## Gold set

- **Data:** the pipeline's cached output for 28 companies:
  158 facts and 64 gaps.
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
| Fact precision (all labelled facts) | 85.2% (127/149; 95% CI 78.7–90.0%) |
| Fact precision (source page checked) | 87.0% (107/123; 95% CI 79.9–91.8%) |
| Fact precision (snippet-only) | 76.9% (20/26; 95% CI 57.9–89.0%) |
| Facts excluded as `?` | 9 |
| Gap precision (real, relevant gap) | 50.0% (32/64; 95% CI 38.1–61.9%) |
| Gap citation support rate | 100.0% (64/64; 95% CI 94.3–100.0%) |
| Gaps built on a fact labelled unsupported | 11/64 |

## Verifier agreement (verify.py as deployed)

`verify.py` checks each gap's `based_on` against the pooled facts. The positive class
is "unsupported citation"; the verifier flags a gap when its status is WEAK or
UNVERIFIED.

| | Count |
|---|---|
| Verifier status | VERIFIED: 64 |
| Gold unsupported citations | 0 of 64 |
| TP / FP / FN / TN | 0 / 0 / 0 / 64 |
| Precision | n/a |
| Recall | n/a |
| Agreement | 100.0% |

With no unsupported citations in the gold set, the verifier's recall at the gap level
is **undefined**, not 0% or 100%. The gaps faithfully quote their facts. The errors
sit one stage earlier, in the facts themselves, which `verify.py` never checks:
11 gaps rest on a fact that was labelled
unsupported.

## Fact-level baseline (verify.py's scoring applied to claim vs its own snippet)

This is not how the pipeline uses `verify.py` today. It's the baseline for the Phase 3
semantic verifier. The positive class is "fact labelled unsupported"
(22 of 149 labelled facts).

| Flag when overlap < | Precision | Recall | F1 | TP / FP / FN / TN |
|---|---|---|---|---|
| 0.5 (VERIFIED threshold) | 19.1% | 40.9% | 26.1% | 9 / 38 / 13 / 89 |
| 0.3 (WEAK threshold) | 16.7% | 9.1% | 11.8% | 2 / 10 / 20 / 117 |

## Semantic verifiers vs word overlap (Phase 3)

Each verifier scores how well a fact's `source_snippet` supports its `claim`. The
positive class is "fact labelled unsupported". Scores come from
`eval/score_verifiers.py` (saved in `eval/gold/verifier_scores.csv`), and the metrics
are computed here.

- **ROC-AUC and average precision** need no threshold. A random scorer gets ROC-AUC
  0.5, and average precision equal to the positive rate.
- **Fixed cut-offs** were chosen in advance, not tuned: 0.5 and 0.3 are verify.py's
  thresholds, and 0.5 for NLI means "entailment more likely than not".
- **CV cut-off:** the F1-maximising threshold is picked on 4 folds and applied to the
  5th. Folds are split by company, so no company appears in both.
- **ms per fact** is the median wall-clock time on CPU (arm64 CPU, Darwin (no GPU)),
  one fact at a time, after a warm-up. Model load times: embed_cos 3.53s, nli 1.67s, nli_base 1.58s.

### All labelled facts (149 facts, 22 unsupported; random AP = 0.148)

| Verifier | ROC-AUC | Avg precision | P / R / F1 at fixed cut-off | P / R / F1, CV cut-off | ms per fact |
|---|---|---|---|---|---|
| Word overlap (verify.py, default) | 0.617 | 0.194 | <0.5: 19.1% / 40.9% / 26.1%; <0.3: 16.7% / 9.1% / 11.8% | 22.1% / 68.2% / 33.3% | 0.02 |
| Embedding cosine (all-MiniLM-L6-v2) | 0.477 | 0.141 | no a-priori cut-off | 16.4% / 90.9% / 27.8% | 13.02 |
| NLI xsmall, whole claim (nli-deberta-v3-xsmall) | 0.545 | 0.202 | <0.5: 15.6% / 54.5% / 24.2% | 13.6% / 36.4% / 19.8% | 26.02 |
| NLI xsmall, weakest sentence of claim | 0.628 | 0.234 | <0.5: 19.0% / 72.7% / 30.2% | 25.6% / 45.5% / 32.8% | 26.77 |
| NLI base, whole claim (nli-deberta-v3-base) | 0.591 | 0.256 | <0.5: 16.7% / 59.1% / 26.0% | 30.4% / 31.8% / 31.1% | 71.91 |
| NLI base, weakest sentence of claim | 0.652 | 0.274 | <0.5: 19.3% / 72.7% / 30.5% | 25.0% / 36.4% / 29.6% | 71.09 |

### Errors a snippet-only verifier can see (145 facts, 18 unsupported; random AP = 0.124)

4 unsupported facts are excluded here because their
snippet already contains the wrong detail (`error_source = snippet_vs_page` in
`facts.csv`). No verifier that reads only the snippet can catch those. The
`error_source` tag was added by the same LLM labeller after the first comparison run;
both tables are reported.

| Verifier | ROC-AUC | Avg precision | P / R / F1 at fixed cut-off | P / R / F1, CV cut-off | ms per fact |
|---|---|---|---|---|---|
| Word overlap (verify.py, default) | 0.622 | 0.159 | <0.5: 17.4% / 44.4% / 25.0%; <0.3: 9.1% / 5.6% / 6.9% | 19.6% / 61.1% / 29.7% | 0.02 |
| Embedding cosine (all-MiniLM-L6-v2) | 0.456 | 0.114 | no a-priori cut-off | 14.2% / 94.4% / 24.6% | 13.02 |
| NLI xsmall, whole claim (nli-deberta-v3-xsmall) | 0.596 | 0.204 | <0.5: 14.5% / 61.1% / 23.4% | 16.2% / 33.3% / 21.8% | 26.02 |
| NLI xsmall, weakest sentence of claim | 0.634 | 0.205 | <0.5: 16.0% / 72.2% / 26.3% | 19.0% / 44.4% / 26.7% | 26.77 |
| NLI base, whole claim (nli-deberta-v3-base) | 0.653 | 0.269 | <0.5: 15.6% / 66.7% / 25.3% | 38.5% / 27.8% / 32.3% | 71.91 |
| NLI base, weakest sentence of claim | 0.693 | 0.279 | <0.5: 17.3% / 77.8% / 28.3% | 27.3% / 33.3% / 30.0% | 71.09 |

### Gap level: the `verify.py --semantic` citation check (64 gaps, 0 with an unsupported citation)

| Verifier | Gaps flagged | False alarms | False-alarm rate | Recall |
|---|---|---|---|---|
| Word overlap (flag = WEAK/UNVERIFIED) | 0 | 0 | 0.0% | n/a |
| NLI base, every citation part entailed (flag < 0.5) | 14 | 14 | 21.9% | n/a |

**Conclusion.** On the facts a snippet-only verifier can judge, the best semantic verifier (NLI base, weakest sentence) ranks unsupported claims above supported ones better than word overlap: ROC-AUC 0.693 vs 0.622, average precision 0.279 vs 0.159. Precision stays low at every cut-off tested (CV: 27.3%), so it's a reviewer aid that points at facts worth a second look, not an automatic filter. At the gap level, gap citations are near-verbatim quotes of facts, and the NLI check raised 14 false alarms on gaps whose citations are all supported, against 0 for word overlap. That's why word overlap stays the default verifier.

**Models tried, all reported above:** all-MiniLM-L6-v2 (embeddings),
nli-deberta-v3-xsmall, and nli-deberta-v3-base. "Weakest sentence" splits a claim into
sentence-like parts and keeps the lowest entailment score. Word overlap stays the
pipeline's default. `python verify.py "<company>" --semantic` adds an NLI second
opinion for each gap without changing the default status or exit code.

## Source check (deterministic, `eval/check_sources.py`)

| | Count |
|---|---|
| Facts | 158 |
| Source pages fetched with text | 134 |
| Fetch status | error:URLError: 4, http_403: 13, http_429: 2, http_502: 3, ok: 134, pdf_not_parsed: 2 |
| Snippet found verbatim on page (all segments) | 50 |
| Snippet word coverage on page ≥ 0.8 | 102 |

## Tokens and latency

Not available: not logged: raw_data/analysis JSON files carry no token or timing fields (logging is added in Phase 5).

## Limitations

- **The labels are from an LLM, not a human.** A human spot-check would measure how
  much to trust them.
- **The sample is small** (28 companies), so the confidence
  intervals are wide.
- **Pages change.** Several sources have changed since retrieval. Those facts are
  `?` (excluded), not counted against the pipeline.
- **The pipeline isn't uniform across companies.** The 28 companies were researched
  over time with different engines and prompt versions, so the metrics describe the
  cached corpus as a whole, not any single configuration.
