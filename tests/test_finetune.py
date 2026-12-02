"""Tests for finetune/: company list parsing, collection bookkeeping, the
dataset split, and the fine-tune metrics. No network, no models."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "finetune"))
import build_dataset  # noqa: E402
import collect  # noqa: E402
import evaluate_finetune as ef  # noqa: E402

TEACHER = {
    "company_name": "Acme Cold", "founded": "1999", "hq": "Pune, India", "industry": "Cold storage",
    "size": "200 employees", "website": "https://acme.com", "linkedin_url": "Unknown", "phone": "Unknown",
    "facts": [
        {"claim": "Acme runs five cold warehouses in Pune", "source_snippet": "five cold warehouses in Pune",
         "source_url": "https://acme.com/ops"},
        {"claim": "Acme raised a Series A round in 2024", "source_snippet": "raised a Series A round in 2024",
         "source_url": "https://news.com/acme"},
    ],
}
SEARCH = [
    {"angle": "operations", "title": "Ops", "url": "https://acme.com/ops",
     "content": "Acme runs five cold warehouses in Pune."},
    {"angle": "signals", "title": "News", "url": "https://news.com/acme",
     "content": "Acme raised a Series A round in 2024."},
]


def record(company: str, valid: bool = True, raw: str | None = "x") -> dict:
    return {"company": company, "prompt": f"PROMPT {company}", "teacher_raw": raw,
            "teacher_json": TEACHER if valid else None, "json_valid": valid, "search_results": SEARCH}


# ---------- collect.py ----------


def test_read_companies_skips_comments_blanks_and_duplicates(tmp_path):
    path = tmp_path / "companies.txt"
    path.write_text("# header\nAcme Cold\n\nBeta Foods  # trailing comment\nacme cold\n", encoding="utf-8")
    assert collect.read_companies(path) == ["Acme Cold", "Beta Foods"]


def test_real_company_list_starts_with_all_gold_companies():
    gold = {p.stem for p in (Path(__file__).resolve().parent.parent / "raw_data").glob("*.json")}
    first = [collect.retrieve.slugify(c) for c in collect.read_companies()[: len(gold)]]
    assert set(first) == gold


def test_teacher_step_records_output_usage_and_validity(monkeypatch):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(TEACHER)), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
    )
    monkeypatch.setattr(collect.retrieve, "call_tavily_extraction", lambda prompt, timings=None: response)
    rec = {"company": "Acme Cold", "search_results": SEARCH}
    assert collect.teacher_step(rec) is True
    assert rec["json_valid"] is True and rec["teacher_json"] == TEACHER
    assert rec["usage"] == {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    assert "Acme Cold" in rec["prompt"] and "https://acme.com/ops" in rec["prompt"]


def test_retry_keeps_the_failed_attempt(monkeypatch):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(TEACHER)), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
    )
    monkeypatch.setattr(collect.retrieve, "call_tavily_extraction", lambda prompt, timings=None: response)
    rec = {"company": "Acme Cold", "search_results": SEARCH, "teacher_raw": '{"cut off', "json_valid": False,
           "finish_reason": "length", "usage": {"total_tokens": 5000}, "teacher_seconds": 9.0, "max_tokens": 3000}
    assert collect.teacher_step(rec) is True
    assert rec["json_valid"] is True and rec["max_tokens"] == collect.retrieve.TAVILY_EXTRACT_MAX_TOKENS
    [old] = rec["previous_attempts"]
    assert old["finish_reason"] == "length" and old["max_tokens"] == 3000


def test_teacher_step_failure_leaves_record_resumable(monkeypatch):
    monkeypatch.setattr(collect.retrieve, "call_tavily_extraction", lambda prompt, timings=None: None)
    rec = {"company": "Acme Cold", "search_results": SEARCH, "teacher_raw": None}
    assert collect.teacher_step(rec) is False
    assert rec["teacher_raw"] is None


# ---------- build_dataset.py ----------


def test_split_puts_gold_in_test_and_is_deterministic():
    records = [record("Acme Cold"), *[record(f"Company {i}") for i in range(40)], record("Bad Co", valid=False),
               record("Pending Co", raw=None)]
    splits, stats = build_dataset.build(records, gold_slugs={"acme_cold"})
    assert [e["id"] for e in splits["test"]] == ["acme_cold"]
    assert stats["records_with_teacher_output"] == 42  # pending one excluded
    assert stats["teacher_json_valid"] == 41
    assert stats["examples"]["train"] + stats["examples"]["val"] == 40
    again, _ = build_dataset.build(list(reversed(records)), gold_slugs={"acme_cold"})
    assert again == splits


def test_example_target_is_compact_valid_json():
    ex = build_dataset.to_example(record("Acme Cold"))
    assert ex["messages"][0] == {"role": "user", "content": "PROMPT Acme Cold"}
    assert json.loads(ex["messages"][1]["content"]) == TEACHER
    assert "\n" not in ex["messages"][1]["content"]


def test_stable_bucket_is_in_unit_interval_and_stable():
    assert build_dataset.stable_bucket("acme") == build_dataset.stable_bucket("acme")
    assert 0 <= build_dataset.stable_bucket("anything") < 1


# ---------- evaluate_finetune.py ----------


def test_token_f1():
    assert ef.token_f1("Pune, India", "pune india") == 1.0
    assert ef.token_f1("", "") == 1.0
    assert ef.token_f1("Mumbai", "Pune") == 0.0
    assert ef.token_f1("Pune Maharashtra India", "Pune India") == pytest.approx(0.8)


@pytest.mark.parametrize(
    ("text", "ok"),
    [('{"a": 1}', True), ('```json\n{"a": 1}\n```', True), ("[1, 2]", False), ("Here: {}", False), ("", False)],
)
def test_parse_prediction(text, ok):
    assert (ef.parse_prediction(text) is not None) is ok


def test_match_facts_is_one_to_one_and_thresholded():
    gold = TEACHER["facts"]
    pred = [{"claim": "Acme runs five cold warehouses in Pune"}, {"claim": "Acme runs five cold warehouses in Pune"},
            {"claim": "Something unrelated entirely"}]
    assert ef.match_facts(pred, gold) == 1


def test_grounding_checks_urls_and_snippets_against_input():
    facts = [
        TEACHER["facts"][0],
        {"claim": "x", "source_snippet": "an invented quote that is nowhere at all", "source_url": "https://fake.com"},
    ]
    assert ef.grounding(facts, SEARCH) == (1, 1)


def test_score_model_perfect_vs_invalid():
    ex = {"id": "acme_cold", "messages": [{"role": "user", "content": "p"},
                                          {"role": "assistant", "content": json.dumps(TEACHER)}]}
    records = {"acme_cold": {"search_results": SEARCH}}
    perfect = ef.score_model({"acme_cold": json.dumps(TEACHER)}, [ex], records)
    assert perfect["json_valid_rate"] == 1.0 and perfect["field_f1"] == 1.0 and perfect["facts_f1"] == 1.0
    assert perfect["url_grounded_rate"] == 1.0 and perfect["snippet_grounded_rate"] == 1.0

    broken = ef.score_model({"acme_cold": "Sure! Here is the JSON:"}, [ex], records)
    assert broken["json_valid_rate"] == 0.0 and broken["facts_f1"] == 0.0 and broken["facts_predicted"] == 0
    assert broken["url_grounded_rate"] is None


def test_latency_summary():
    assert ef.latency([]) is None
    assert ef.latency([1.0, 2.0, 3.0]) == {"median_s": 2.0, "p95_s": 3.0}
