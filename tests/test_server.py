"""server.py's read API over the committed corpus (JSON store): the routes the
React frontend and the Docker smoke test rely on. No network, no research."""

import pytest

flask = pytest.importorskip("flask")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import server
    import storage

    monkeypatch.setattr(server, "STORE", storage.JsonStore())
    return server.app.test_client()


def test_health_reports_the_store(client):
    assert client.get("/api/health").json == {"ok": True, "store": "json"}


def test_companies_lists_every_complete_company(client):
    import storage

    companies = client.get("/api/companies").json["companies"]
    assert [c["slug"] for c in companies] == storage.JsonStore().list_slugs()
    assert companies, "the committed corpus should not be empty"
    first = companies[0]
    for key in ("company_name", "hq", "country", "facts", "gaps", "pitch", "scanned_at"):
        assert key in first
    assert all("verification_status" in g for g in first["gaps"])


def test_single_company_and_404(client):
    slug = client.get("/api/companies").json["companies"][0]["slug"]
    assert client.get(f"/api/companies/{slug}").json["slug"] == slug
    assert client.get("/api/companies/not-a-company").status_code == 404


def test_history_without_postgres_is_the_current_scan(client):
    slug = client.get("/api/companies").json["companies"][0]["slug"]
    body = client.get(f"/api/companies/{slug}/history").json
    assert body["store"] == "json" and len(body["scans"]) == 1
