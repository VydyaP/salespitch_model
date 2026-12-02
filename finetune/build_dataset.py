"""Turn collected teacher outputs into train / validation / test JSONL files.

Each example is one chat turn:
  user      = the exact extraction prompt the pipeline sends (Tavily results
              embedded), i.e. the student sees the same input as the teacher
  assistant = the teacher's parsed JSON, re-serialised compactly (so the
              target is always valid JSON, without fences or preamble)

Only records whose teacher reply parsed as JSON are used as examples; the
teacher's JSON-validity rate over *all* collected records is reported
separately in dataset_stats.json so it isn't inflated by this filter.

Split (deterministic):
  test  = every gold-set company (the 28 in raw_data/) that was collected,
          held out entirely so test results are on unseen companies
  val   = VAL_FRACTION of the remaining companies, chosen by a stable hash
  train = the rest

Outputs: finetune/data/{train,val,test}.jsonl and finetune/data/dataset_stats.json

Usage:
    python finetune/build_dataset.py
"""

import hashlib
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import retrieve  # noqa: E402

FINETUNE_DIR = Path(__file__).resolve().parent
RAW_DIR = FINETUNE_DIR / "data" / "raw"
OUT_DIR = FINETUNE_DIR / "data"
GOLD_RAW_DIR = ROOT / "raw_data"
VAL_FRACTION = 0.1


def stable_bucket(slug: str) -> float:
    """Deterministic value in [0, 1) from a slug (same on every machine)."""
    return int(hashlib.sha256(slug.encode("utf-8")).hexdigest()[:8], 16) / 0x100000000


def to_example(record: dict) -> dict:
    slug = retrieve.slugify(record["company"])
    target = json.dumps(record["teacher_json"], ensure_ascii=False, separators=(",", ":"))
    return {
        "id": slug,
        "company": record["company"],
        "messages": [
            {"role": "user", "content": record["prompt"]},
            {"role": "assistant", "content": target},
        ],
    }


def split_name(slug: str, gold_slugs: set[str]) -> str:
    if slug in gold_slugs:
        return "test"
    return "val" if stable_bucket(slug) < VAL_FRACTION else "train"


def build(records: list[dict], gold_slugs: set[str]) -> tuple[dict[str, list[dict]], dict]:
    """Return ({split: examples}, stats). Pure function, used by tests."""
    with_output = [r for r in records if r.get("teacher_raw") is not None]
    valid = [r for r in with_output if r.get("json_valid")]
    splits: dict[str, list[dict]] = {"train": [], "val": [], "test": []}
    for r in sorted(valid, key=lambda r: retrieve.slugify(r["company"])):
        example = to_example(r)
        splits[split_name(example["id"], gold_slugs)].append(example)

    def chars(examples, role):
        return [len(m["content"]) for e in examples for m in e["messages"] if m["role"] == role]

    all_examples = [e for split in splits.values() for e in split]
    stats = {
        "records_with_teacher_output": len(with_output),
        "teacher_json_valid": len(valid),
        "teacher_json_validity_rate": round(len(valid) / len(with_output), 3) if with_output else None,
        "examples": {name: len(ex) for name, ex in splits.items()},
        "gold_companies_in_test": sum(1 for e in splits["test"] if e["id"] in gold_slugs),
        "prompt_chars_median": statistics.median(chars(all_examples, "user")) if all_examples else None,
        "target_chars_median": statistics.median(chars(all_examples, "assistant")) if all_examples else None,
        "target_chars_max": max(chars(all_examples, "assistant"), default=None),
        "teacher_facts_per_example_median": statistics.median(
            [len(r["teacher_json"].get("facts", [])) for r in valid]) if valid else None,
    }
    return splits, stats


def main() -> None:
    records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(RAW_DIR.glob("*.json"))]
    gold_slugs = {p.stem for p in GOLD_RAW_DIR.glob("*.json")}
    splits, stats = build(records, gold_slugs)
    for name, examples in splits.items():
        with (OUT_DIR / f"{name}.jsonl").open("w", encoding="utf-8") as f:
            for e in examples:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    (OUT_DIR / "dataset_stats.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
