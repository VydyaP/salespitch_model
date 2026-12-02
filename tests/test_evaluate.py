"""Tests for eval/evaluate.py and eval/check_sources.py's pure helpers:
metric arithmetic, undefined-metric handling, and joining labels to the
verifier's output."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
import check_sources  # noqa: E402
import evaluate  # noqa: E402

# ---------- wilson_interval / proportion ----------


def test_wilson_interval_known_values():
    assert evaluate.wilson_interval(0, 0) is None
    lo, hi = evaluate.wilson_interval(50, 100)
    assert lo == pytest.approx(0.404, abs=0.001) and hi == pytest.approx(0.596, abs=0.001)
    lo, hi = evaluate.wilson_interval(10, 10)
    assert hi == pytest.approx(1.0) and lo == pytest.approx(0.722, abs=0.001)


def test_proportion_excludes_unsure_and_blank():
    p = evaluate.proportion(["y", "y", "n", "?", ""])
    assert (p["value"], p["y"], p["n"], p["unsure"], p["unlabelled"], p["scored"]) == (0.667, 2, 1, 1, 1, 3)


def test_proportion_with_nothing_scored_is_none():
    p = evaluate.proportion(["?", ""])
    assert p["value"] is None and p["ci95"] is None


# ---------- binary_metrics ----------


def test_binary_metrics_confusion_and_scores():
    gold = [True, True, False, False, True]
    pred = [True, False, True, False, True]
    m = evaluate.binary_metrics(gold, pred)
    assert (m["tp"], m["fp"], m["fn"], m["tn"]) == (2, 1, 1, 1)
    assert m["precision"] == pytest.approx(0.667, abs=0.001)
    assert m["recall"] == pytest.approx(0.667, abs=0.001)
    assert m["agreement"] == 0.6


def test_binary_metrics_undefined_when_no_positives_or_flags():
    m = evaluate.binary_metrics([False, False], [False, False])
    assert m["precision"] is None and m["recall"] is None and m["f1"] is None
    assert m["agreement"] == 1.0


def test_binary_metrics_rejects_length_mismatch():
    with pytest.raises(ValueError):
        evaluate.binary_metrics([True], [True, False])


# ---------- joins against cached files ----------


def test_gap_verifier_agreement_joins_by_gap_index(tmp_path):
    (tmp_path / "acme.json").write_text(
        json.dumps({"results": [{"status": "VERIFIED"}, {"status": "UNVERIFIED"}, {"status": "WEAK"}]}),
        encoding="utf-8",
    )
    gaps = [
        {"gap_id": "acme:G1", "citation_supported": "y"},
        {"gap_id": "acme:G2", "citation_supported": "n"},  # caught
        {"gap_id": "acme:G3", "citation_supported": "y"},  # false alarm
    ]
    m = evaluate.gap_verifier_agreement(gaps, tmp_path)
    assert (m["tp"], m["fp"], m["fn"], m["tn"]) == (1, 1, 0, 1)
    assert m["status_counts"] == {"VERIFIED": 1, "UNVERIFIED": 1, "WEAK": 1}


def test_fact_level_verifier_flags_claims_not_in_their_snippet():
    snippet = "five cold warehouses in Pune"
    facts = [
        {"claim": "Runs five cold warehouses in Pune", "source_snippet": snippet, "supported": "y"},
        {"claim": "Raised Series B from Sequoia", "source_snippet": snippet, "supported": "n"},
    ]
    m = evaluate.fact_level_verifier(facts)["flag_below_0.5"]
    assert (m["tp"], m["fp"], m["fn"], m["tn"]) == (1, 0, 0, 1)


def test_error_propagation_uses_closest_fact(tmp_path):
    raw = {"facts": [{"claim": "Operates five warehouses in Pune"}, {"claim": "Raised Series B funding"}]}
    (tmp_path / "acme.json").write_text(json.dumps(raw), encoding="utf-8")
    facts = [
        {"fact_id": "acme:F1", "claim": "Operates five warehouses in Pune", "supported": "n"},
        {"fact_id": "acme:F2", "claim": "Raised Series B funding", "supported": "y"},
    ]
    gaps = [
        {"gap_id": "acme:G1", "based_on": "five warehouses in Pune"},
        {"gap_id": "acme:G2", "based_on": "Series B funding"},
    ]
    result = evaluate.error_propagation(facts, gaps, tmp_path)
    assert result["gap_ids"] == ["acme:G1"]


def test_committed_results_match_a_fresh_run():
    """eval/results.json must be exactly what evaluate.py produces today."""
    committed = json.loads((evaluate.RESULTS_JSON).read_text(encoding="utf-8"))
    assert evaluate.evaluate() == committed


# ---------- check_sources helpers ----------


def test_normalise_strips_case_punctuation_and_quotes():
    assert check_sources.normalise("It’s  2-8°C, “cold”!") == "its 2 8°c cold"


def test_snippet_segments_split_on_ellipsis_and_drop_short_pieces():
    segments = check_sources.snippet_segments("Founded in Pune in 1999... yes... Runs five large cold warehouses")
    assert segments == ["founded in pune in 1999", "runs five large cold warehouses"]


def test_score_counts_verbatim_segments_and_word_coverage():
    page = "<html>About us. Founded in Pune in 1999. We run 5 cold stores.</html>"
    result = check_sources.score("Founded in Pune in 1999... Runs five large cold warehouses", page)
    assert result["segments_found"] == 1 and result["segments_total"] == 2
    assert 0 < result["word_coverage"] < 1


def test_html_to_text_skips_scripts_and_styles():
    html = "<p>Visible</p><script>var hidden=1</script><style>.x{}</style><p>Text &amp; more</p>"
    text = check_sources.html_to_text(html)
    assert "Visible" in text and "Text & more" in text and "hidden" not in text


# ---------- Phase 4 section of docs/EVALUATION.md ----------


def test_render_finetune_section_uses_the_json_numbers():
    ft = json.loads((Path(__file__).resolve().parent.parent / "eval" / "finetune_results.json").read_text())
    md = evaluate.render_finetune(ft)
    fine = ft["models"]["finetuned"]
    assert f"{fine['facts_f1']:.3f}" in md
    assert f"({fine['facts_matched']}/{fine['facts_predicted']})" in md
    assert f"{ft['models']['base']['field_f1']:.3f}" in md
    assert md.count("\n| ") == 12  # header + 11 metric rows (the |---| separator excluded)


def test_render_markdown_without_finetune_has_no_phase4_section():
    r = json.loads((Path(__file__).resolve().parent.parent / "eval" / "results.json").read_text())
    assert "Phase 4" not in evaluate.render_markdown(r)
    assert "Phase 4" in evaluate.render_markdown(r, json.loads(
        (Path(__file__).resolve().parent.parent / "eval" / "finetune_results.json").read_text()))
