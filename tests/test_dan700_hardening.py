"""Tests for DAN-700 hardening items 1, 2, and 4."""

import importlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from dojo import analytics, server
from dojo.analytics import new_email_id
from dojo.config import settings
from dojo.db import DojoDatabase
from dojo.firestore_db import FirestoreDojoDatabase


@pytest.fixture
def db(tmp_path):
    return DojoDatabase(db_path=str(tmp_path / "dan700.db"))


# --- Item 1: Public API map (/docs, /redoc, /openapi.json) ---

def test_docs_endpoints_require_auth_when_signed_out(db, monkeypatch):
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "dojo_access_token", "secret-tok")
    client = TestClient(server.app)

    for path in ("/docs", "/redoc", "/openapi.json"):
        res = client.get(path)
        assert res.status_code in (401, 404), f"{path} returned {res.status_code} when signed out"

    # When signed in locally (no K_SERVICE), OpenAPI/docs still work behind auth
    res_auth = client.get("/openapi.json", headers={"Authorization": "Bearer secret-tok"})
    assert res_auth.status_code == 200


def test_docs_endpoints_disabled_on_cloud_run(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "dojo-zen")
    monkeypatch.setattr(settings, "require_auth", False)
    try:
        reloaded = importlib.reload(server)
        client = TestClient(reloaded.app)
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404, f"{path} should be 404 under K_SERVICE"
    finally:
        monkeypatch.delenv("K_SERVICE", raising=False)
        importlib.reload(server)


# --- Item 2: Duplicate IP logging (--no-access-log in Dockerfile) ---

def test_dockerfile_disables_uvicorn_access_log():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    cmd_lines = [line.strip() for line in dockerfile.splitlines() if line.strip().startswith("CMD")]
    assert cmd_lines, "Dockerfile must define a CMD"
    assert any("--no-access-log" in line and "uvicorn" in line for line in cmd_lines)


# --- Item 4: Tracking-pixel writes only for known dojo_email_sends IDs ---

def test_unknown_email_id_writes_nothing_but_returns_gif_and_redirect(db, monkeypatch):
    monkeypatch.setattr(server, "db", db)
    server._EMAIL_SEND_CACHE.clear()
    client = TestClient(server.app)

    unknown_id = new_email_id()
    res_open = client.get(f"/t/o/{unknown_id}.gif")
    assert res_open.status_code == 200
    assert res_open.headers["content-type"] == "image/gif"
    assert res_open.content == analytics.PIXEL_GIF

    res_click = client.get(f"/t/c/{unknown_id}", params={"u": "/?item=abc"}, follow_redirects=False)
    assert res_click.status_code == 302
    assert res_click.headers["location"] == "/?item=abc"

    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM email_events").fetchone()[0] == 0


def test_known_email_id_is_cached_in_memory(db, monkeypatch):
    monkeypatch.setattr(server, "db", db)
    server._EMAIL_SEND_CACHE.clear()
    client = TestClient(server.app)

    known_id = new_email_id()
    db.record_email_send(known_id, "digest", "subj", 1, 1, datetime.now(timezone.utc).isoformat())

    calls = 0
    real_exists = db.email_send_exists

    def counting_exists(eid: str) -> bool:
        nonlocal calls
        calls += 1
        return real_exists(eid)

    monkeypatch.setattr(db, "email_send_exists", counting_exists)

    assert client.get(f"/t/o/{known_id}.gif").status_code == 200
    assert client.get(f"/t/o/{known_id}.gif").status_code == 200
    assert calls == 1  # second hit served from in-memory cache

    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM email_events WHERE email_id = ?", (known_id,)).fetchone()[0] == 2


def test_unknown_email_id_miss_is_cached_in_memory(db, monkeypatch):
    monkeypatch.setattr(server, "db", db)
    server._EMAIL_SEND_CACHE.clear()
    client = TestClient(server.app)

    unknown_id = new_email_id()
    calls = 0

    def counting_exists(_eid: str) -> bool:
        nonlocal calls
        calls += 1
        return False

    monkeypatch.setattr(db, "email_send_exists", counting_exists)

    assert client.get(f"/t/o/{unknown_id}.gif").status_code == 200
    assert client.get(f"/t/c/{unknown_id}", params={"u": "/"}, follow_redirects=False).status_code == 302
    assert calls == 1  # negative lookup cached to avoid repeated Firestore reads


def test_firestore_email_send_exists_checks_dojo_email_sends():
    fdb = FirestoreDojoDatabase.__new__(FirestoreDojoDatabase)
    mock_client = MagicMock()
    fdb._client = mock_client

    snap = MagicMock()
    snap.exists = True
    mock_client.collection.return_value.document.return_value.get.return_value = snap

    assert fdb.email_send_exists("a" * 32) is True
    mock_client.collection.assert_called_with("dojo_email_sends")
    mock_client.collection.return_value.document.assert_called_with("a" * 32)

    snap.exists = False
    assert fdb.email_send_exists("b" * 32) is False
