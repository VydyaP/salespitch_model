"""Tests for verify.py: tokenisation, overlap scoring, the VERIFIED / WEAK /
UNVERIFIED thresholds, per-company summaries, the CLI, and a regression
check that the committed verification/ files still match what the code
produces today."""

import json
import sys
from pathlib import Path

import pytest

import verify

ROOT = Path(__file__).resolve().parent.parent


def fact(claim: str, snippet: str = "") -> dict:
    return {"claim": claim, "source_snippet": snippet, "source_url": "https://example.com"}


def gap(based_on, title: str = "A gap") -> dict:
    return {"title": title, "based_on": based_on}


def corpus(*facts: dict) -> set:
    text = " ".join(f"{f['claim']} {f['source_snippet']}" for f in facts)
    return verify.significant_words(text)


# Ten distinct significant words, so each word is worth 0.1 of the score.
TEN_WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet".split()


def facts_covering(n: int) -> list:
    """A fact list containing exactly the first n of TEN_WORDS."""
    return [fact(" ".join(TEN_WORDS[:n]))]


# ---------- significant_words ----------


def test_significant_words_lowercases_and_drops_stopwords_and_short_tokens():
    words = verify.significant_words("The Company has 3 big Warehouses in Pune")
    assert words == {"company", "big", "warehouses", "pune"}


def test_significant_words_keeps_numbers_units_and_currency():
    words = verify.significant_words("Holds 2-8°C, 95% uptime, ₹500 crore, $10m")
    assert {"2-8°c", "95%", "₹500", "crore", "$10m", "uptime", "holds"} <= words


def test_significant_words_of_empty_or_punctuation_only_text_is_empty():
    assert verify.significant_words("") == set()
    assert verify.significant_words("!!! ,,, ??") == set()


def test_trailing_period_stays_attached_to_token_known_limitation():
    """Documents current behaviour: '.' is a token character (for decimals
    like 4.5), so 'pune.' at a sentence end does not match 'pune'."""
    assert "pune." in verify.significant_words("based in Pune.")
    assert "pune" not in verify.significant_words("based in Pune.")


# ---------- overlap_score ----------


def test_overlap_score_full_partial_and_none():
    words = verify.significant_words("cold storage warehouse mumbai")
    assert verify.overlap_score("cold storage warehouse", words) == (1.0, set())

    score, unmatched = verify.overlap_score("cold storage drones", words)
    assert score == pytest.approx(2 / 3)
    assert unmatched == {"drones"}

    assert verify.overlap_score("quantum blockchain", words)[0] == 0.0


def test_overlap_score_with_no_significant_words_is_zero():
    assert verify.overlap_score("the and of", {"anything"}) == (0.0, set())


def test_overlap_score_ignores_case_and_word_order():
    words = verify.significant_words("Snowman operates REEFER trucks")
    assert verify.overlap_score("trucks reefer snowman", words)[0] == 1.0


# ---------- verify_gap thresholds ----------


@pytest.mark.parametrize(
    ("covered", "expected"),
    [
        (10, "VERIFIED"),
        (5, "VERIFIED"),  # exactly 0.5 -> VERIFIED (>=)
        (4, "WEAK"),
        (3, "WEAK"),  # exactly 0.3 -> WEAK (>=)
        (2, "UNVERIFIED"),
        (0, "UNVERIFIED"),
    ],
)
def test_verify_gap_status_thresholds(covered, expected):
    facts = facts_covering(covered) if covered else [fact("unrelated zulu")]
    result = verify.verify_gap(gap(" ".join(TEN_WORDS)), facts, corpus(*facts))
    assert result["status"] == expected
    assert result["overlap_score"] == round(covered / 10, 2)
    assert len(result["unmatched_words"]) == 10 - covered


def test_verify_gap_reports_closest_fact_and_sorted_unmatched_words():
    facts = [fact("alpha bravo"), fact("alpha bravo charlie delta")]
    result = verify.verify_gap(gap("alpha bravo charlie delta zulu yankee"), facts, corpus(*facts))
    assert result["closest_fact_claim"] == "alpha bravo charlie delta"
    assert result["closest_fact_score"] == pytest.approx(0.67)
    assert result["unmatched_words"] == ["yankee", "zulu"]


def test_verify_gap_matches_words_found_only_in_source_snippet():
    facts = [fact("Company runs warehouses", snippet="temperature controlled pharma storage")]
    result = verify.verify_gap(gap("pharma storage temperature controlled"), facts, corpus(*facts))
    assert result["status"] == "VERIFIED"


def test_verify_gap_can_verify_by_combining_words_from_several_facts():
    """The corpus is all facts pooled, so a citation stitched from two
    different facts still scores 1.0 -- the closest single fact is lower."""
    facts = [fact("alpha bravo"), fact("charlie delta")]
    result = verify.verify_gap(gap("alpha bravo charlie delta"), facts, corpus(*facts))
    assert result["overlap_score"] == 1.0
    assert result["closest_fact_score"] == 0.5


def test_verify_gap_with_missing_fields_is_unverified():
    result = verify.verify_gap({}, [fact("alpha")], corpus(fact("alpha")))
    assert result["title"] == "Untitled gap"
    assert result["status"] == "UNVERIFIED"
    assert result["overlap_score"] == 0.0


def test_verify_gap_with_no_facts():
    result = verify.verify_gap(gap("alpha bravo"), [], set())
    assert result["status"] == "UNVERIFIED"
    assert result["closest_fact_claim"] is None
    assert result["closest_fact_score"] == 0.0


def test_closest_fact_skips_facts_without_significant_words():
    best, score = verify.closest_fact("alpha bravo", [fact("the and of"), fact("bravo")])
    assert best["claim"] == "bravo"
    assert score == 0.5


# ---------- verify_company ----------


def test_verify_company_counts_each_status():
    raw = {"company_name": "Acme Cold", "facts": facts_covering(5)}
    analysis = {
        "gaps": [
            gap("alpha bravo charlie", "verified"),
            gap("alpha zulu yankee", "weak"),  # 1/3 = 0.33
            gap("zulu yankee xray", "unverified"),
        ]
    }
    result = verify.verify_company(raw, analysis)
    assert result["company_name"] == "Acme Cold"
    assert result["gaps_checked"] == 3
    assert result["summary"] == {"VERIFIED": 1, "WEAK": 1, "UNVERIFIED": 1}
    assert [r["status"] for r in result["results"]] == ["VERIFIED", "WEAK", "UNVERIFIED"]


def test_verify_company_with_empty_inputs():
    result = verify.verify_company({}, {})
    assert result == {
        "company_name": "Unknown",
        "gaps_checked": 0,
        "summary": {"VERIFIED": 0, "WEAK": 0, "UNVERIFIED": 0},
        "results": [],
    }


def test_verify_company_output_is_json_serialisable():
    raw = {"company_name": "X", "facts": facts_covering(3)}
    json.dumps(verify.verify_company(raw, {"gaps": [gap("alpha zulu")]}))


# ---------- CLI ----------


@pytest.fixture
def data_dirs(tmp_path, monkeypatch):
    dirs = {name: tmp_path / name for name in ("raw_data", "analysis", "verification")}
    dirs["raw_data"].mkdir()
    dirs["analysis"].mkdir()
    monkeypatch.setattr(verify, "RAW_DATA_DIR", dirs["raw_data"])
    monkeypatch.setattr(verify, "ANALYSIS_DIR", dirs["analysis"])
    monkeypatch.setattr(verify, "VERIFICATION_DIR", dirs["verification"])
    return dirs


def write_company(dirs, slug: str, raw: dict, analysis: dict) -> None:
    (dirs["raw_data"] / f"{slug}.json").write_text(json.dumps(raw), encoding="utf-8")
    (dirs["analysis"] / f"{slug}.json").write_text(json.dumps(analysis), encoding="utf-8")


def run_cli(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["verify.py", *args])
    verify.main()


def test_cli_writes_verification_file_and_exits_zero_when_clean(data_dirs, monkeypatch, capsys):
    write_company(data_dirs, "acme_cold", {"company_name": "Acme Cold", "facts": facts_covering(10)},
                  {"gaps": [gap("alpha bravo")]})
    run_cli(monkeypatch, "Acme Cold")  # no SystemExit -> exit code 0

    out = json.loads((data_dirs["verification"] / "acme_cold.json").read_text(encoding="utf-8"))
    assert out["summary"]["VERIFIED"] == 1
    assert "1 verified" in capsys.readouterr().out


def test_cli_exits_one_when_any_gap_is_unverified(data_dirs, monkeypatch):
    write_company(data_dirs, "acme_cold", {"facts": facts_covering(1)}, {"gaps": [gap("zulu yankee")]})
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, "Acme Cold")
    assert exc.value.code == 1
    assert (data_dirs["verification"] / "acme_cold.json").exists()  # still written


def test_cli_weak_gap_does_not_fail_the_run(data_dirs, monkeypatch):
    write_company(data_dirs, "acme_cold", {"facts": facts_covering(3)}, {"gaps": [gap(" ".join(TEN_WORDS))]})
    run_cli(monkeypatch, "Acme Cold")


def test_cli_exits_one_when_cached_data_is_missing(data_dirs, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, "Nobody Inc")
    assert exc.value.code == 1
    assert "Missing cached data" in capsys.readouterr().out


def test_cli_usage_error_without_company(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch)
    assert exc.value.code == 1


def test_slugify():
    assert verify.slugify("  Snowman Logistics ") == "snowman_logistics"


# ---------- regression against the committed corpus ----------

CACHED_SLUGS = sorted(p.stem for p in (ROOT / "verification").glob("*.json"))


@pytest.mark.parametrize("slug", CACHED_SLUGS)
def test_committed_verification_matches_current_code(slug):
    """Recompute every committed verification/<slug>.json from its raw_data
    and analysis files. Fails if verify.py's logic changes the outcome.

    company_name is excluded: it is copied from raw_data for display, and two
    raw files (medanta, medanta_labs) had their name re-cased after their
    verification files were written."""
    raw = json.loads((ROOT / "raw_data" / f"{slug}.json").read_text(encoding="utf-8"))
    analysis = json.loads((ROOT / "analysis" / f"{slug}.json").read_text(encoding="utf-8"))
    committed = json.loads((ROOT / "verification" / f"{slug}.json").read_text(encoding="utf-8"))
    recomputed = verify.verify_company(raw, analysis)
    for key in ("gaps_checked", "summary", "results"):
        assert recomputed[key] == committed[key]
