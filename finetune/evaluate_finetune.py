"""Score the base student, the fine-tuned student and the teacher on the
held-out test set. Metrics were fixed before any model was run.

Inputs:
  finetune/data/test.jsonl                     prompts + teacher targets
  finetune/data/raw/<slug>.json                teacher records (latency, raw reply)
  finetune/results/predictions_base.jsonl      from notebooks/finetune_lora.ipynb
  finetune/results/predictions_finetuned.jsonl from notebooks/finetune_lora.ipynb
  finetune/results/run_info.json               GPU, library versions, training log

Metrics (per model, over the test set):
  json_valid_rate     reply parses with the pipeline's own parser
                      (retrieve.parse_extraction: strip ``` fences, json.loads)
  field_f1            mean token-F1 vs the teacher over the 7 profile fields
                      (founded, hq, industry, size, website, linkedin_url, phone)
  facts_p / r / f1    a predicted fact matches a teacher fact if their claims
                      have token-F1 >= FACT_MATCH_F1 (greedy one-to-one)
  url_grounded        share of predicted facts whose source_url is one of the
                      URLs in the model's input (catches invented sources)
  snippet_grounded    share whose source_snippet (each '...'-separated segment
                      of 4+ words) occurs verbatim in the input search results
  latency             seconds per example (median, p95); hardware differs per
                      model and is recorded alongside

Invalid JSON counts as an empty prediction (zero facts, empty fields).

Output: eval/finetune_results.json, then docs/EVALUATION.md is regenerated
(eval/evaluate.py renders the distillation section from that JSON).
Usage:
    python finetune/evaluate_finetune.py
"""

import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))
import check_sources  # noqa: E402

import retrieve  # noqa: E402

FINETUNE_DIR = Path(__file__).resolve().parent
TEST_JSONL = FINETUNE_DIR / "data" / "test.jsonl"
RAW_DIR = FINETUNE_DIR / "data" / "raw"
RESULTS_DIR = FINETUNE_DIR / "results"
OUT_JSON = ROOT / "eval" / "finetune_results.json"

PROFILE_FIELDS = ["founded", "hq", "industry", "size", "website", "linkedin_url", "phone"]
FACT_MATCH_F1 = 0.5


# ---------- pure metric helpers (unit-tested) ----------


def tokens(text) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(text or "").lower())


def token_f1(pred, gold) -> float:
    """SQuAD-style token F1. Two empty strings count as a perfect match."""
    p, g = tokens(pred), tokens(gold)
    if not p and not g:
        return 1.0
    common = sum((Counter(p) & Counter(g)).values())
    if common == 0:
        return 0.0
    precision, recall = common / len(p), common / len(g)
    return 2 * precision * recall / (precision + recall)


def parse_prediction(text: str) -> dict | None:
    """The pipeline's parser; None unless the result is a JSON object."""
    try:
        parsed = json.loads(retrieve.strip_markdown_fences(text or ""))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def facts_of(obj: dict | None) -> list[dict]:
    facts = (obj or {}).get("facts", [])
    return [f for f in facts if isinstance(f, dict)] if isinstance(facts, list) else []


def match_facts(pred: list[dict], gold: list[dict], threshold: float = FACT_MATCH_F1) -> int:
    """Greedy one-to-one matching on claim token-F1; returns the number matched."""
    pairs = sorted(
        ((token_f1(p.get("claim"), g.get("claim")), i, j) for i, p in enumerate(pred) for j, g in enumerate(gold)),
        reverse=True,
    )
    used_p, used_g, matched = set(), set(), 0
    for score, i, j in pairs:
        if score < threshold:
            break
        if i not in used_p and j not in used_g:
            used_p.add(i)
            used_g.add(j)
            matched += 1
    return matched


def grounding(facts: list[dict], search_results: list[dict]) -> tuple[int, int]:
    """(facts with an input URL, facts whose snippet segments all occur in the input)."""
    urls = {r["url"] for r in search_results}
    corpus = check_sources.normalise(" ".join(f"{r['title']} {r['content']}" for r in search_results))
    url_ok = sum(1 for f in facts if f.get("source_url") in urls)
    snippet_ok = 0
    for f in facts:
        segments = check_sources.snippet_segments(str(f.get("source_snippet", "")))
        if segments and all(s in corpus for s in segments):
            snippet_ok += 1
    return url_ok, snippet_ok


def score_model(outputs: dict[str, str], examples: list[dict], records: dict[str, dict]) -> dict:
    """All metrics for one model. `outputs` maps example id -> raw reply text."""
    valid, field_scores = 0, []
    tp = n_pred = n_gold = url_ok = snippet_ok = 0
    for ex in examples:
        teacher = json.loads(ex["messages"][1]["content"])
        pred = parse_prediction(outputs.get(ex["id"], ""))
        valid += pred is not None
        field_scores.extend(token_f1((pred or {}).get(k, ""), teacher.get(k, "")) for k in PROFILE_FIELDS)
        p_facts, g_facts = facts_of(pred), facts_of(teacher)
        tp += match_facts(p_facts, g_facts)
        n_pred, n_gold = n_pred + len(p_facts), n_gold + len(g_facts)
        u, s = grounding(p_facts, records[ex["id"]]["search_results"])
        url_ok, snippet_ok = url_ok + u, snippet_ok + s

    precision = tp / n_pred if n_pred else None
    recall = tp / n_gold if n_gold else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else 0.0
    rnd = lambda x: None if x is None else round(x, 3)  # noqa: E731
    return {
        "examples": len(examples),
        "json_valid": valid,
        "json_valid_rate": rnd(valid / len(examples)) if examples else None,
        "field_f1": rnd(statistics.mean(field_scores)) if field_scores else None,
        "facts_predicted": n_pred,
        "facts_teacher": n_gold,
        "facts_matched": tp,
        "facts_precision": rnd(precision),
        "facts_recall": rnd(recall),
        "facts_f1": rnd(f1),
        "url_grounded_rate": rnd(url_ok / n_pred) if n_pred else None,
        "snippet_grounded_rate": rnd(snippet_ok / n_pred) if n_pred else None,
    }


def latency(seconds: list[float]) -> dict | None:
    if not seconds:
        return None
    ordered = sorted(seconds)
    return {
        "median_s": round(statistics.median(ordered), 2),
        "p95_s": round(ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))], 2),
    }


# ---------- IO ----------


def teacher_api_seconds() -> list[float]:
    """Clean teacher latencies (API call only) from all collected records."""
    out = []
    for path in RAW_DIR.glob("*.json"):
        value = json.loads(path.read_text(encoding="utf-8")).get("teacher_api_seconds")
        if value is not None:
            out.append(value)
    return out


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> None:
    examples = read_jsonl(TEST_JSONL)
    records = {ex["id"]: json.loads((RAW_DIR / f"{ex['id']}.json").read_text(encoding="utf-8")) for ex in examples}
    run_info = json.loads((RESULTS_DIR / "run_info.json").read_text(encoding="utf-8"))

    results = {"test_examples": len(examples), "models": {}}
    teacher_outputs = {i: r["teacher_raw"] for i, r in records.items()}
    results["models"]["teacher"] = {
        "model": records[examples[0]["id"]]["teacher_model"] if examples else None,
        **score_model(teacher_outputs, examples, records),
        "latency": latency(teacher_api_seconds()),
        "latency_basis": "API call only (excludes rate-limiter waits), over every collected record that has "
                         "teacher_api_seconds; the per-example cost doesn't depend on the split",
        "hardware": "Groq API (hosted), measured from the client during collection",
    }
    for name in ("base", "finetuned"):
        preds = read_jsonl(RESULTS_DIR / f"predictions_{name}.jsonl")
        results["models"][name] = {
            "model": run_info["base_model"] + (" + LoRA adapter" if name == "finetuned" else ""),
            **score_model({p["id"]: p["output"] for p in preds}, examples, records),
            "latency": latency([p["seconds"] for p in preds]),
            "hardware": run_info.get("gpu", "unknown"),
        }
    results["training"] = {k: run_info[k] for k in run_info if k not in ("base_model",)}
    results["dataset"] = json.loads((FINETUNE_DIR / "data" / "dataset_stats.json").read_text(encoding="utf-8"))
    OUT_JSON.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results["models"], indent=2))

    sys.path.insert(0, str(ROOT / "eval"))
    import evaluate  # noqa: PLC0415 -- only needed to refresh docs/EVALUATION.md

    evaluate.main()


if __name__ == "__main__":
    main()
