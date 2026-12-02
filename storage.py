"""Where the web app reads companies from and records research history.

The pipeline stages (retrieve.py -> analyze.py -> verify.py) always hand off
through JSON files in raw_data/, analysis/ and verification/. This module
decides what the *app* treats as the system of record:

  PostgresStore   when DATABASE_URL is set and the database answers.
                  Uses db/schema.sql: `companies` (current scan per slug),
                  `scans` (every research run, never overwritten) and
                  `audit_log` (research/rescan/save/discard).
  JsonStore       otherwise: the JSON files, exactly as before Phase 5.
                  History is the single current scan; actions are appended
                  to logs/audit.jsonl.

get_store() wraps Postgres in FallbackStore, so a database that goes away
mid-run degrades to the JSON files instead of failing the request.

Every store returns a company as
  {"slug", "company_name", "raw", "analysis", "verification", "scanned_at"}.
"""

import datetime as dt
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _read_json(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


class JsonStore:
    """The JSON files the pipeline writes."""

    name = "json"

    def __init__(self, root: Path = ROOT, audit_path: Path | None = None):
        data_root = Path(os.environ.get("PROSPECT_DATA_DIR", root))
        self.raw_dir = data_root / "raw_data"
        self.analysis_dir = data_root / "analysis"
        self.verification_dir = data_root / "verification"
        self.audit_path = audit_path or (root / "logs" / "audit.jsonl")

    def current(self, slug: str) -> dict | None:
        """Raw + analysis (+ verification if present) for one slug, or None."""
        raw_path = self.raw_dir / f"{slug}.json"
        raw, analysis = _read_json(raw_path), _read_json(self.analysis_dir / f"{slug}.json")
        if raw is None or analysis is None:
            return None
        return {
            "slug": slug,
            "company_name": raw.get("company_name", slug),
            "raw": raw,
            "analysis": analysis,
            "verification": _read_json(self.verification_dir / f"{slug}.json"),
            # raw_data's mtime changes whenever retrieve.py rewrites it.
            "scanned_at": dt.datetime.fromtimestamp(raw_path.stat().st_mtime).isoformat(),
        }

    def list_slugs(self) -> list[str]:
        return [p.stem for p in sorted(self.raw_dir.glob("*.json")) if (self.analysis_dir / p.name).exists()]

    def history(self, slug: str) -> list[dict]:
        """JSON keeps no history: just the current scan, if any."""
        current = self.current(slug)
        return [] if current is None else [{"scan_id": None, "scanned_at": current["scanned_at"],
                                            "is_rescan": None, "gaps": len(current["analysis"].get("gaps", []))}]

    def record_scan(self, slug: str, is_rescan: bool = False) -> int | None:
        """The files already are the record; just log the action."""
        self.record_action(slug, "rescan" if is_rescan else "research")
        return None

    def record_action(self, slug: str, action: str, details: dict | None = None) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), "slug": slug,
                 "action": action, "details": details}
        with self.audit_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def discard(self, slug: str) -> None:
        self.record_action(slug, "discard")


class PostgresStore:
    """db/schema.sql tables. Scans are only ever inserted, never updated."""

    name = "postgres"

    def __init__(self, dsn: str, files: JsonStore | None = None):
        import psycopg  # optional dependency: only needed with DATABASE_URL

        self._psycopg = psycopg
        self.dsn = dsn
        self.files = files or JsonStore()
        with self._connect() as conn:  # fail fast if the database isn't there
            conn.execute("SELECT 1")

    def _connect(self):
        return self._psycopg.connect(self.dsn, connect_timeout=3)

    def current(self, slug: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT c.company_name, s.raw_data, s.analysis, s.verification, s.created_at
                   FROM companies c JOIN scans s ON s.id = c.current_scan_id
                   WHERE c.slug = %s AND s.analysis IS NOT NULL""", (slug,)).fetchone()
        if row is None:
            return None
        name, raw, analysis, verification, created = row
        return {"slug": slug, "company_name": name, "raw": raw, "analysis": analysis,
                "verification": verification, "scanned_at": created.isoformat()}

    def list_slugs(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT c.slug FROM companies c JOIN scans s ON s.id = c.current_scan_id
                   WHERE s.analysis IS NOT NULL ORDER BY c.slug""").fetchall()
        return [r[0] for r in rows]

    def history(self, slug: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, created_at, is_rescan, jsonb_array_length(COALESCE(analysis->'gaps', '[]'))
                   FROM scans WHERE company_slug = %s ORDER BY created_at DESC, id DESC""", (slug,)).fetchall()
        return [{"scan_id": i, "scanned_at": t.isoformat(), "is_rescan": r, "gaps": g} for i, t, r, g in rows]

    def record_scan(self, slug: str, is_rescan: bool = False) -> int | None:
        """Copy the pipeline's current files for `slug` into a new scan row,
        point the company at it, and log the action. Returns the scan id."""
        current = self.files.current(slug)
        if current is None:
            return None
        Jsonb = self._psycopg.types.json.Jsonb
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO companies (slug, company_name) VALUES (%s, %s)
                   ON CONFLICT (slug) DO UPDATE SET company_name = EXCLUDED.company_name, updated_at = now()""",
                (slug, current["company_name"]))
            scan_id = conn.execute(
                """INSERT INTO scans (company_slug, raw_data, analysis, verification, is_rescan)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                (slug, Jsonb(current["raw"]), Jsonb(current["analysis"]),
                 Jsonb(current["verification"]) if current["verification"] is not None else None,
                 is_rescan)).fetchone()[0]
            conn.execute("UPDATE companies SET current_scan_id = %s, updated_at = now() WHERE slug = %s",
                         (scan_id, slug))
            conn.execute("INSERT INTO audit_log (company_slug, action, scan_id) VALUES (%s, %s, %s)",
                         (slug, "rescan" if is_rescan else "research", scan_id))
        return scan_id

    def record_action(self, slug: str, action: str, details: dict | None = None) -> None:
        Jsonb = self._psycopg.types.json.Jsonb
        with self._connect() as conn:
            conn.execute("INSERT INTO audit_log (company_slug, action, details) VALUES (%s, %s, %s)",
                         (slug, action, Jsonb(details) if details is not None else None))

    def discard(self, slug: str) -> None:
        """Hide the company from the app; its scans stay as history."""
        with self._connect() as conn:
            conn.execute("UPDATE companies SET current_scan_id = NULL, updated_at = now() WHERE slug = %s", (slug,))
            conn.execute("INSERT INTO audit_log (company_slug, action) VALUES (%s, 'discard')", (slug,))


class FallbackStore:
    """Try the primary store; on any error, print it and use the fallback."""

    def __init__(self, primary, fallback):
        self.primary, self.fallback = primary, fallback
        self.name = f"{primary.name} (fallback: {fallback.name})"

    def __getattr__(self, method):
        def call(*args, **kwargs):
            try:
                return getattr(self.primary, method)(*args, **kwargs)
            except Exception as e:  # noqa: BLE001 -- any database failure degrades to JSON
                print(f"[storage] {self.primary.name}.{method} failed ({type(e).__name__}: {e}); "
                      f"using {self.fallback.name}")
                return getattr(self.fallback, method)(*args, **kwargs)
        return call


def get_store():
    """Postgres (with JSON fallback) if DATABASE_URL is set and reachable, else JSON."""
    files = JsonStore()
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return files
    try:
        return FallbackStore(PostgresStore(dsn, files), files)
    except Exception as e:  # noqa: BLE001 -- unreachable DB or psycopg missing
        print(f"[storage] DATABASE_URL set but Postgres unavailable ({type(e).__name__}: {e}); using JSON files")
        return files
