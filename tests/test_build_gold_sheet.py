"""Tests for eval/build_gold_sheet.py: stable ids, no verifier leakage, and
never overwriting existing labels."""

import csv
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
import build_gold_sheet as bgs  # noqa: E402

RAW = {
    "company_name": "Acme Cold",
    "facts": [
        {"claim": "Runs 5 warehouses at -18°C", "source_snippet": "5 warehouses", "source_url": "https://a"},
        {"claim": "Raised ₹50 crore", "source_snippet": "₹50 crore", "source_url": "https://b"},
    ],
}
ANALYSIS = {
    "gaps": [{"title": "No monitoring", "detail": "d", "gnd_service": "ThinxFresh", "based_on": "5 warehouses"}]
}


def read(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def companies():
    return [("acme_cold", RAW, ANALYSIS)]


def test_builds_rows_with_stable_ids_and_blank_labels(tmp_path, companies):
    counts = bgs.build(tmp_path, companies)
    assert counts == {"companies": 1, "facts": 2, "gaps": 1}

    facts = read(tmp_path / "facts.csv")
    assert [r["fact_id"] for r in facts] == ["acme_cold:F1", "acme_cold:F2"]
    assert facts[1]["claim"] == "Raised ₹50 crore"  # unicode round-trips
    assert all(r["supported"] == "" for r in facts)

    [gap] = read(tmp_path / "gaps.csv")
    assert gap["gap_id"] == "acme_cold:G1"
    assert gap["citation_supported"] == gap["real_gap"] == ""


def test_sheets_do_not_contain_verifier_output(tmp_path, companies):
    bgs.build(tmp_path, companies)
    text = (tmp_path / "gaps.csv").read_text(encoding="utf-8-sig") + (tmp_path / "packet.md").read_text()
    assert "VERIFIED" not in text and "overlap" not in text


def test_csv_has_bom_for_excel(tmp_path, companies):
    bgs.build(tmp_path, companies)
    assert (tmp_path / "facts.csv").read_bytes().startswith(b"\xef\xbb\xbf")


def test_refuses_to_overwrite_labels_unless_forced(tmp_path, companies):
    bgs.build(tmp_path, companies)
    rows = read(tmp_path / "gaps.csv")
    rows[0]["real_gap"] = "y"
    bgs.write_csv(tmp_path / "gaps.csv", bgs.GAP_FIELDS, rows)

    with pytest.raises(FileExistsError):
        bgs.build(tmp_path, companies)
    assert read(tmp_path / "gaps.csv")[0]["real_gap"] == "y"

    bgs.build(tmp_path, companies, force=True)
    assert read(tmp_path / "gaps.csv")[0]["real_gap"] == ""


def test_unlabelled_sheet_can_be_rebuilt(tmp_path, companies):
    bgs.build(tmp_path, companies)
    bgs.build(tmp_path, companies)  # no labels yet -> no error


def test_load_companies_skips_slugs_without_analysis(tmp_path):
    raw_dir, analysis_dir = tmp_path / "raw", tmp_path / "analysis"
    raw_dir.mkdir()
    analysis_dir.mkdir()
    (raw_dir / "a.json").write_text(json.dumps(RAW), encoding="utf-8")
    (raw_dir / "b.json").write_text(json.dumps(RAW), encoding="utf-8")
    (analysis_dir / "a.json").write_text(json.dumps(ANALYSIS), encoding="utf-8")
    assert [slug for slug, _, _ in bgs.load_companies(raw_dir, analysis_dir)] == ["a"]
