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
