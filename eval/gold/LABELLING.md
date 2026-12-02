# Labelling guide: Prospect Scan gold set

> **Status:** every row in `facts.csv` and `gaps.csv` is currently labelled by
> an LLM (Claude, `claude-opus-5-5`), as recorded in the `labelled_by`
> column. It followed the rules below, with one addition: each fact's source
> page was fetched and compared with the snippet by `eval/check_sources.py`
> (results in `source_check.csv`), and specific details were then searched
> for in the page text. A human can re-label any row: set `labelled_by` to
> your name and `eval/evaluate.py` will report the counts per labeller.

You are labelling the pipeline's cached output for 28 companies:

| File | Rows | Fill in |
|---|---|---|
| `facts.csv` | 158 (one per fact) | `supported` |
| `gaps.csv` | 64 (one per gap) | `citation_supported`, `real_gap` |
| `packet.md` | – | Nothing. It's a read-only reference that shows each company's facts (with ids) next to its gaps. |

`eval/evaluate.py` reads your labels and computes fact precision, gap
precision and how well `verify.py` agrees with you.

## Ground rules

1. **Values:** `y`, `n` or `?` (lower case). Use `?` only when you really
   can't decide; `?` rows are left out of the metrics and counted
   separately.
2. **Don't look at the verifier first.** Don't open `verification/` or the
   website's VERIFIED badges while labelling. The point is to measure the
   verifier against *your* independent judgement.
3. **Be strict.** If any part of a row is wrong, the answer is `n`. Write a
   few words in `notes` saying what's wrong (e.g. `wrong year: 2019 not
   2017`). Notes are what make the `n` labels useful later.
4. **Only edit the label and `notes` columns.** Don't change ids or text.
   Sorting or filtering the sheet is fine, because rows are joined by id.

## Facts: `facts.csv` → `supported`

Question: **Is this claim correct and supported by its source?**

Open `source_url`.

- `y`: the page states everything the claim says. Paraphrasing is fine;
  numbers, dates, names, places and units must match. A claim that was
  true as of the source's date is still `y`.
- `n`: any of these:
  - a number, date or name is wrong;
  - part of the claim isn't on the page;
  - the page is about a different company (e.g. a same-name company in
    another country);
  - the claim overstates the source (e.g. source says "plans to open",
    claim says "operates").
- **Page won't load** (dead, paywalled, blocked): judge the claim against
  `source_snippet` instead and write `snippet-only` in `notes`. The
  evaluation reports how many labels were snippet-only.
- `?`: you can't tell even with the page/snippet.

## Gaps: `gaps.csv` → two labels

Keep `packet.md` open at the same company: every gap's `based_on` should
come from that company's facts.

### `citation_supported`: is the gap's evidence real?

Question: **Is everything stated in `based_on` actually present in this
company's facts (in `packet.md`)?**

- `y`: every factual statement in `based_on` can be found in one or more
  of the company's facts. Quoting with `...` and light rewording are fine.
- `n`: `based_on` contains a number, name, event or detail that isn't in
  any of the company's facts, changes its meaning, or mixes up companies.

This label is what the verifier is scored against, so judge only "is the
cited evidence in the facts". Whether the gap is a good idea doesn't
matter here.

### `real_gap`: is it a real, relevant gap?

Question: **Would a knowledgeable salesperson agree this is a real,
relevant problem for this company?** All three must hold for `y`:

1. It follows from the company's facts (not invented or contradicted by them).
2. It's specific to this company. A generic "every company could use
   better monitoring" gap with no company-specific reason is `n`.
3. The `gnd_service` named would plausibly address it. The service list
   is the "GND Solutions" section of `prompts/analyze_v1.md`.

## Doing it in Excel / Google Sheets

- **Excel (Windows):** open the CSV directly. Save with
  **File → Save As → "CSV UTF-8 (Comma delimited)"** (not plain "CSV"),
  or symbols like ₹ and ° get mangled.
- **Google Sheets:** File → Import → upload, then
  File → Download → Comma-separated values. Save it back over the same
  file name in `eval/gold/`.
- Turning on text wrapping for the long columns and freezing the header row
  helps.

Suggested order: all facts first (one company at a time), then all gaps.
You can stop and come back; blank rows count as "not labelled yet".

## When you're done

Leave the files at `eval/gold/facts.csv` and `eval/gold/gaps.csv` and tell
me. If you didn't label everything, that's fine too: the evaluation only
uses labelled rows and reports how many it used.
