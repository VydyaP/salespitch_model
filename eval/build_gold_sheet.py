"""Build the hand-labelling sheets for the evaluation gold set.

Reads every company that has both raw_data/<slug>.json and
analysis/<slug>.json and writes:

  eval/gold/facts.csv   one row per fact  -> label `supported`
  eval/gold/gaps.csv    one row per gap   -> label `citation_supported`, `real_gap`
  eval/gold/packet.md   read-only reference: each company's facts (with ids)
                        next to its gaps, so a gap's citation can be checked

The verifier's own VERIFIED/WEAK/UNVERIFIED result is deliberately NOT in
the sheets, so it cannot bias the human labels.

Row ids are stable (`<slug>:F<n>` / `<slug>:G<n>`, 1-based, in file order),
so labels can be joined back to the data by eval/evaluate.py.

CSVs are written as UTF-8 with a BOM so Excel on Windows shows symbols such
as ₹ and ° correctly. Re-running refuses to overwrite a sheet that already
contains labels unless --force is given.

Usage:
    python eval/build_gold_sheet.py [--force]
"""

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW_DATA_DIR = ROOT / "raw_data"
ANALYSIS_DIR = ROOT / "analysis"
GOLD_DIR = Path(__file__).resolve().parent / "gold"

FACT_FIELDS = [
    "fact_id", "company", "claim", "source_snippet", "source_url",
    "supported", "error_source", "labelled_by", "notes",
]
GAP_FIELDS = [
    "gap_id", "company", "title", "detail", "gnd_service", "based_on",
    "citation_supported", "real_gap", "labelled_by", "notes",
]
LABEL_FIELDS = {"facts.csv": ["supported"], "gaps.csv": ["citation_supported", "real_gap"]}


def load_companies(raw_dir: Path = RAW_DATA_DIR, analysis_dir: Path = ANALYSIS_DIR) -> list[tuple[str, dict, dict]]:
    """Return [(slug, raw, analysis)] for every slug with both files, sorted by slug."""
    companies = []
    for raw_path in sorted(raw_dir.glob("*.json")):
        analysis_path = analysis_dir / raw_path.name
        if not analysis_path.exists():
            continue
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        companies.append((raw_path.stem, raw, analysis))
    return companies


def fact_rows(slug: str, raw: dict) -> list[dict]:
    return [
        {
            "fact_id": f"{slug}:F{i}",
            "company": raw.get("company_name", slug),
            "claim": f.get("claim", ""),
            "source_snippet": f.get("source_snippet", ""),
            "source_url": f.get("source_url", ""),
            "supported": "",
            "error_source": "",
            "labelled_by": "",
            "notes": "",
        }
        for i, f in enumerate(raw.get("facts", []), start=1)
    ]


def gap_rows(slug: str, raw: dict, analysis: dict) -> list[dict]:
    return [
        {
            "gap_id": f"{slug}:G{i}",
            "company": raw.get("company_name", slug),
            "title": g.get("title", ""),
            "detail": g.get("detail", ""),
            "gnd_service": g.get("gnd_service", ""),
            "based_on": g.get("based_on", ""),
            "citation_supported": "",
            "real_gap": "",
            "labelled_by": "",
            "notes": "",
        }
        for i, g in enumerate(analysis.get("gaps", []), start=1)
    ]


def render_packet(companies: list[tuple[str, dict, dict]]) -> str:
    """Markdown reference: per company, its profile, numbered facts and gaps."""
    lines = [
        "# Labelling packet (read-only reference)",
        "",
        "Fill in `facts.csv` and `gaps.csv`; use this file to see each company's",
        "facts next to its gaps. Ids match the CSV rows.",
        "",
    ]
    for slug, raw, analysis in companies:
        lines += [
            f"## {raw.get('company_name', slug)} (`{slug}`)",
            "",
            f"Industry: {raw.get('industry', 'Unknown')} | HQ: {raw.get('hq', 'Unknown')} | "
            f"Size: {raw.get('size', 'Unknown')}",
            "",
            "### Facts",
            "",
        ]
        for row in fact_rows(slug, raw):
            lines += [
                f"- **{row['fact_id']}** {row['claim']}",
                f"  - snippet: {row['source_snippet']}",
                f"  - source: {row['source_url']}",
            ]
        lines += ["", "### Gaps", ""]
        for row in gap_rows(slug, raw, analysis):
            lines += [
                f"- **{row['gap_id']} {row['title']}** ({row['gnd_service']})",
                f"  - detail: {row['detail']}",
                f"  - based_on: {row['based_on']}",
            ]
        lines.append("")
    return "\n".join(lines)


def has_labels(path: Path, label_fields: list[str]) -> bool:
    """True if an existing sheet has any non-empty label cell."""
    if not path.exists():
        return False
    with path.open(newline="", encoding="utf-8-sig") as f:
        return any(row.get(field, "").strip() for row in csv.DictReader(f) for field in label_fields)


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def build(gold_dir: Path, companies: list[tuple[str, dict, dict]], force: bool = False) -> dict:
    """Write the sheets and packet. Returns counts. Raises FileExistsError
    rather than overwrite labels, unless force=True."""
    if not force:
        for name, fields in LABEL_FIELDS.items():
            if has_labels(gold_dir / name, fields):
                raise FileExistsError(f"{gold_dir / name} already has labels; pass --force to overwrite them")

    facts = [row for slug, raw, _ in companies for row in fact_rows(slug, raw)]
    gaps = [row for slug, raw, analysis in companies for row in gap_rows(slug, raw, analysis)]

    gold_dir.mkdir(parents=True, exist_ok=True)
    write_csv(gold_dir / "facts.csv", FACT_FIELDS, facts)
    write_csv(gold_dir / "gaps.csv", GAP_FIELDS, gaps)
    (gold_dir / "packet.md").write_text(render_packet(companies), encoding="utf-8")
    return {"companies": len(companies), "facts": len(facts), "gaps": len(gaps)}


def main() -> None:
    force = "--force" in sys.argv[1:]
    try:
        counts = build(GOLD_DIR, load_companies(), force=force)
    except FileExistsError as e:
        print(e)
        sys.exit(1)
    print(f"Wrote {GOLD_DIR}: {counts['companies']} companies, {counts['facts']} fact rows, {counts['gaps']} gap rows")


if __name__ == "__main__":
    main()
