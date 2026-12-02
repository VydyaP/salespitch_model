"""Tests for semantic_verify.py, verify.py --semantic, and the ranking
metrics in eval/evaluate.py. Models are faked (no download, no torch)."""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import semantic_verify as sv
import verify

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
import evaluate  # noqa: E402


class FakeNLI:
    """Cross-encoder stand-in. P(entailment) = share of the hypothesis's words
    found in the premise; output columns ordered like the real model
    (contradiction, entailment, neutral)."""

    def __init__(self):
        labels = {0: "contradiction", 1: "entailment", 2: "neutral"}
        self.model = SimpleNamespace(config=SimpleNamespace(id2label=labels))
        self.calls = 0

    def predict(self, pairs, **_kwargs):
        self.calls += 1
        rows = []
        for premise, hypothesis in pairs:
            words = set(re.findall(r"\w+", hypothesis.lower()))
            p = len(words & set(re.findall(r"\w+", premise.lower()))) / len(words) if words else 0.0
            rows.append([(1 - p) / 2, p, (1 - p) / 2])
        return np.array(rows)


class FakeEmbedder:
    """Bag-of-letters embedding: enough to make cosine similarity meaningful."""

    def encode(self, texts, normalize_embeddings=True, **_kwargs):
        vecs = []
        for t in texts:
            v = np.array([t.lower().count(c) for c in "abcdefghijklmnopqrstuvwxyz"], dtype=float)
            vecs.append(v / (np.linalg.norm(v) or 1.0))
        return np.array(vecs)


# ---------- helpers ----------


def test_entailment_index_reads_label_order_from_config():
    assert sv.entailment_index({0: "contradiction", 1: "entailment", 2: "neutral"}) == 1
    assert sv.entailment_index({"0": "ENTAILMENT", "1": "neutral"}) == 0
    with pytest.raises(ValueError):
        sv.entailment_index({0: "positive", 1: "negative"})


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("Founded in 1983 in Mumbai.", ["Founded in 1983 in Mumbai."]),
        ("Runs 12 warehouses. Serves over 300 customers.", ["Runs 12 warehouses.", "Serves over 300 customers."]),
        ("Has 5 plants; exports to 70 countries", ["Has 5 plants;", "exports to 70 countries"]),
        ("Three ranges -- frozen, chilled and ambient", ["Three ranges", "frozen, chilled and ambient"]),
        ("Big fleet. Yes.", ["Big fleet. Yes."]),  # short tail merged into previous part
    ],
)
def test_split_sentences(text, parts):
    assert sv.split_sentences(text) == parts


def test_split_sentences_never_returns_empty():
    assert sv.split_sentences("") == [""]


# ---------- scorers ----------


def test_nli_entailment_uses_entailment_column():
    scores = sv.nli_entailment([("a b c", "a b"), ("a b c", "x y")], model=FakeNLI())
    assert scores == [1.0, 0.0]
    assert sv.nli_entailment([], model=FakeNLI()) == []


def test_nli_min_sentence_is_only_as_strong_as_the_weakest_part():
    premise = "the company runs twelve cold warehouses"
    claim = "The company runs twelve cold warehouses. It also raised Series B funding."
    whole = sv.nli_entailment([(premise, claim)], model=FakeNLI())[0]
    weakest = sv.nli_min_sentence(premise, claim, model=FakeNLI())
    assert weakest < whole


def test_embedding_similarity_identical_texts_score_one():
    pairs = [("cold storage", "cold storage"), ("aaa", "zzz")]
    [same, different] = sv.embedding_similarity(pairs, model=FakeEmbedder())
    assert same == pytest.approx(1.0)
    assert different == pytest.approx(0.0)


def test_citation_support_lets_each_part_use_a_different_fact():
    evidence = ["twelve cold warehouses in pune", "raised series b funding in 2024"]
    per_part = sv.citation_support("twelve cold warehouses in pune. raised series b funding in 2024", evidence,
                                   model=FakeNLI())
    assert [idx for _, idx in per_part] == [0, 1]
    assert min(score for score, _ in per_part) == pytest.approx(1.0)


def test_verify_gap_semantic_flags_a_citation_with_an_unsupported_part():
    facts = [{"claim": "Runs twelve cold warehouses", "source_snippet": "twelve cold warehouses in Pune"}]
    good = sv.verify_gap_semantic({"based_on": "Runs twelve cold warehouses"}, facts, model=FakeNLI())
    bad = sv.verify_gap_semantic(
        {"based_on": "Runs twelve cold warehouses. Lost its FDA licence in 2025."}, facts, model=FakeNLI()
    )
    assert good["nli_supported"] is True
    assert bad["nli_supported"] is False and bad["nli_entailment"] < 0.5
    assert bad["weakest_part_best_fact"] == "Runs twelve cold warehouses"


def test_verify_fact_semantic_checks_claim_against_its_own_snippet():
    good = {"claim": "Runs twelve cold warehouses", "source_snippet": "runs twelve cold warehouses in Pune"}
    bad = {"claim": "Runs twelve cold warehouses. Raised Series B funding.", "source_snippet": good["source_snippet"]}
    assert sv.verify_fact_semantic(good, model=FakeNLI())["nli_supported"] is True
    assert sv.verify_fact_semantic(bad, model=FakeNLI())["nli_supported"] is False
    assert sv.verify_fact_semantic({"claim": "x"}, model=FakeNLI())["nli_entailment"] == 0.0


def test_verify_gap_semantic_handles_empty_inputs():
    assert sv.verify_gap_semantic({}, [{"claim": "x"}], model=FakeNLI())["nli_supported"] is False
    assert sv.verify_gap_semantic({"based_on": "x"}, [], model=FakeNLI())["weakest_part_best_fact"] is None


# ---------- verify.py --semantic ----------


@pytest.fixture
def company_files(tmp_path, monkeypatch):
    for name in ("raw_data", "analysis", "verification"):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(verify, f"{'VERIFICATION' if name == 'verification' else name.upper()}_DIR",
                            tmp_path / name)
    raw = {"company_name": "Acme", "facts": [{"claim": "Runs twelve cold warehouses", "source_snippet": "in Pune"}]}
    analysis = {"gaps": [{"title": "Gap", "based_on": "Runs twelve cold warehouses"}]}
    (tmp_path / "raw_data" / "acme.json").write_text(json.dumps(raw), encoding="utf-8")
    (tmp_path / "analysis" / "acme.json").write_text(json.dumps(analysis), encoding="utf-8")
    return tmp_path


def run_verify(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["verify.py", *args])
    verify.main()


def test_default_verify_output_has_no_semantic_field(company_files, monkeypatch):
    run_verify(monkeypatch, "Acme")
    out = json.loads((company_files / "verification" / "acme.json").read_text(encoding="utf-8"))
    assert "semantic" not in out["results"][0]
    assert "semantic_fact_checks" not in out


def test_semantic_flag_adds_nli_result_without_changing_status(company_files, monkeypatch, capsys):
    fake = FakeNLI()
    monkeypatch.setattr(sv, "_nli_model", lambda *_a, **_k: fake)
    run_verify(monkeypatch, "Acme", "--semantic")

    [result] = json.loads((company_files / "verification" / "acme.json").read_text(encoding="utf-8"))["results"]
    assert result["status"] == "VERIFIED"
    assert result["semantic"]["nli_supported"] is True
    out = capsys.readouterr().out
    assert "Semantic (NLI): supported" in out
    assert "Semantic fact check: 0/1 facts entailed" in out  # snippet "in Pune" doesn't support the claim
    assert fake.calls == 2  # one batched call for the gap, one for the fact


# ---------- ranking metrics in evaluate.py ----------


def test_roc_auc_perfect_random_and_undefined():
    assert evaluate.roc_auc([True, True, False, False], [0.9, 0.8, 0.2, 0.1]) == 1.0
    assert evaluate.roc_auc([True, False], [0.5, 0.5]) == 0.5  # tie counts half
    assert evaluate.roc_auc([True, True], [0.1, 0.2]) is None


def test_average_precision_perfect_and_worst():
    assert evaluate.average_precision([True, False, False], [0.9, 0.5, 0.1]) == 1.0
    assert evaluate.average_precision([True, False, False], [0.1, 0.5, 0.9]) == pytest.approx(0.333, abs=0.001)
    assert evaluate.average_precision([False], [0.1]) is None


def test_average_precision_treats_ties_as_one_block():
    # All tied: precision at the block = positive rate.
    assert evaluate.average_precision([True, False, False, False], [0.5] * 4) == 0.25


def test_best_f1_threshold_separates_clean_data():
    positive = [True, True, False, False]
    support = [0.1, 0.2, 0.8, 0.9]
    t = evaluate.best_f1_threshold(positive, support)
    assert 0.2 < t <= 0.8


def test_cross_validated_flags_keep_each_company_in_one_fold():
    ids = [f"c{n}:F{k}" for n in range(5) for k in range(2)]
    positive = [k == 0 for n in range(5) for k in range(2)]
    support = [0.1 if p else 0.9 for p in positive]
    flags = evaluate.cross_validated_flags(ids, positive, support)
    assert flags == positive  # perfectly separable -> every held-out fold right


def test_verifier_comparison_shapes(tmp_path):
    scores = [
        {"fact_id": f"c{n}:F1", "supported": "n" if n % 2 else "y",
         **{name: str(0.2 if n % 2 else 0.8) for name in evaluate.SCORER_LABELS}}
        for n in range(6)
    ]
    out = evaluate.verifier_comparison(scores, None)
    assert out["facts"] == 6 and out["unsupported"] == 3
    assert set(out["scorers"]) == set(evaluate.SCORER_LABELS)
    assert out["scorers"]["overlap"]["roc_auc"] == 1.0
    assert "0.5" in out["scorers"]["nli_whole"]["fixed_threshold"]
