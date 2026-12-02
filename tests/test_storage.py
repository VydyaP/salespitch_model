"""Tests for storage.py: the JSON store, the Postgres store (only when
TEST_DATABASE_URL points at a throwaway database -- CI provides one), the
fallback wrapper, and get_store()'s choice of backend."""

import json
import os
from pathlib import Path

import pytest

import storage

RAW = {"company_name": "Acme Cold", "hq": "Pune, India", "facts": []}
ANALYSIS = {"gaps": [{"title": "No cold-chain monitoring"}], "pitch": {"angle": "a", "opener": "o"}}
VERIFICATION = {"results": [{"title": "No cold-chain monitoring", "status": "VERIFIED"}]}


@pytest.fixture
def files(tmp_path, monkeypatch) -> storage.JsonStore:
    """A JsonStore over a temporary corpus with one complete company and one
    research-only draft (no analysis yet)."""
    monkeypatch.delenv("PROSPECT_DATA_DIR", raising=False)
    for sub in ("raw_data", "analysis", "verification"):
        (tmp_path / sub).mkdir()
    (tmp_path / "raw_data" / "acme_cold.json").write_text(json.dumps(RAW))
    (tmp_path / "analysis" / "acme_cold.json").write_text(json.dumps(ANALYSIS))
    (tmp_path / "verification" / "acme_cold.json").write_text(json.dumps(VERIFICATION))
    (tmp_path / "raw_data" / "draft_only.json").write_text(json.dumps({"company_name": "Draft"}))
    return storage.JsonStore(root=tmp_path, audit_path=tmp_path / "audit.jsonl")


# ---------- JsonStore ----------


def test_json_store_reads_complete_companies_only(files):
    assert files.list_slugs() == ["acme_cold"]
    current = files.current("acme_cold")
    assert current["company_name"] == "Acme Cold"
    assert current["analysis"] == ANALYSIS and current["verification"] == VERIFICATION
    assert files.current("draft_only") is None
    assert files.current("missing") is None


def test_json_store_history_is_just_the_current_scan(files):
    history = files.history("acme_cold")
    assert len(history) == 1 and history[0]["gaps"] == 1
    assert files.history("missing") == []


def test_json_store_logs_actions_to_the_audit_file(files):
    files.record_scan("acme_cold", is_rescan=True)
    files.discard("acme_cold")
    actions = [json.loads(line)["action"] for line in files.audit_path.read_text().splitlines()]
    assert actions == ["rescan", "discard"]
    assert files.current("acme_cold") is not None  # discard never deletes files itself (server.py does)


def test_json_store_honours_prospect_data_dir(files, tmp_path, monkeypatch):
    monkeypatch.setenv("PROSPECT_DATA_DIR", str(files.raw_dir.parent))
    assert storage.JsonStore(root=tmp_path / "elsewhere").list_slugs() == ["acme_cold"]


# ---------- FallbackStore / get_store ----------


class BrokenStore:
    name = "broken"

    def __getattr__(self, method):
        def fail(*_args, **_kwargs):
            raise ConnectionError("database went away")
        return fail


def test_fallback_store_uses_the_fallback_when_primary_fails(files, capsys):
    store = storage.FallbackStore(BrokenStore(), files)
    assert store.list_slugs() == ["acme_cold"]
    assert store.current("acme_cold")["company_name"] == "Acme Cold"
    assert "broken.list_slugs failed" in capsys.readouterr().out


def test_get_store_without_database_url_is_json(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert storage.get_store().name == "json"


def test_get_store_with_unreachable_database_falls_back_to_json(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:nothing@127.0.0.1:1/none")
    assert storage.get_store().name == "json"
    assert "Postgres unavailable" in capsys.readouterr().out


# ---------- PostgresStore (needs a throwaway database) ----------

TEST_DSN = os.environ.get("TEST_DATABASE_URL")
SCHEMA = (Path(__file__).resolve().parent.parent / "db" / "schema.sql").read_text()
needs_postgres = pytest.mark.skipif(not TEST_DSN, reason="set TEST_DATABASE_URL to a throwaway Postgres database")


@pytest.fixture
def pg(files):
    """A PostgresStore over a freshly created schema (drops the tables first)."""
    import psycopg

    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS audit_log, scans, companies CASCADE")
        conn.execute(SCHEMA)
    return storage.PostgresStore(TEST_DSN, files)


@needs_postgres
def test_postgres_record_scan_then_read_back(pg):
    assert pg.list_slugs() == []
    scan_id = pg.record_scan("acme_cold")
    assert isinstance(scan_id, int)
    assert pg.list_slugs() == ["acme_cold"]
    current = pg.current("acme_cold")
    assert current["raw"] == RAW and current["analysis"] == ANALYSIS and current["verification"] == VERIFICATION


@needs_postgres
def test_postgres_rescans_are_kept_as_history(pg):
    first = pg.record_scan("acme_cold")
    second = pg.record_scan("acme_cold", is_rescan=True)
    history = pg.history("acme_cold")
    assert [h["scan_id"] for h in history] == [second, first]  # newest first
    assert [h["is_rescan"] for h in history] == [True, False]
    assert history[0]["gaps"] == 1


@needs_postgres
def test_postgres_discard_hides_company_but_keeps_history_and_audit(pg):
    import psycopg

    pg.record_scan("acme_cold")
    pg.record_action("acme_cold", "save")
    pg.discard("acme_cold")
    assert pg.list_slugs() == [] and pg.current("acme_cold") is None
    assert len(pg.history("acme_cold")) == 1
    with psycopg.connect(TEST_DSN) as conn:
        actions = [r[0] for r in conn.execute("SELECT action FROM audit_log ORDER BY id").fetchall()]
    assert actions == ["research", "save", "discard"]


@needs_postgres
def test_postgres_record_scan_of_unknown_slug_is_a_noop(pg):
    assert pg.record_scan("draft_only") is None
    assert pg.list_slugs() == []
