"""Unit tests for the FastAPI web server."""

import pytest
from fastapi.testclient import TestClient

from dojo.server import app


@pytest.fixture
def client():
    return TestClient(app)


def test_index_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Dojo Zen" in response.text
    assert "Ask Dojo" in response.text


def test_api_status(client):
    response = client.get("/api/status")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "online"
    assert "stats" in data


def test_api_ask(client):
    response = client.post("/api/ask", json={"query": "homework"})
    assert response.status_code == 200
    data = response.json()
    assert "answer" in data
    assert "sources" in data


def test_api_feed(client):
    response = client.get("/api/feed?limit=5")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert isinstance(data["items"], list)


def test_api_briefing(client):
    response = client.get("/api/briefing")
    assert response.status_code == 200
    data = response.json()
    assert "briefing" in data
    assert "action_items" in data["briefing"]


def test_cron_unauthorized(client):
    response = client.post("/api/cron/check-alerts")
    assert response.status_code == 401

    response = client.post("/api/cron/daily-digest")
    assert response.status_code == 401


def test_cron_authorized_query_secret(client, monkeypatch):
    from dojo.config import settings
    monkeypatch.setattr(settings, "cron_secret", "test-secret-123")

    # Mock MessageMonitor and DojoClient to prevent real network calls
    class MockMonitor:
        def __init__(self, *args, **kwargs): pass
        def check_once(self, *args, **kwargs): return {"checked": 5, "urgent_alerts_sent": 0}

    monkeypatch.setattr("dojo.client.DojoClient.is_authenticated", lambda self: True)
    monkeypatch.setattr("dojo.monitor.MessageMonitor", MockMonitor)

    res = client.post("/api/cron/check-alerts", headers={"Authorization": "Bearer test-secret-123"})
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert "urgent_alerts_sent" in res.json()


def test_cron_authorized_bearer_header(client, monkeypatch):
    from dojo.config import settings
    monkeypatch.setattr(settings, "cron_secret", "test-secret-123")
    monkeypatch.setattr("dojo.mailer.dispatch_daily_briefing", lambda *args, **kwargs: {"status": "skipped"})

    res = client.post(
        "/api/cron/daily-digest",
        headers={"Authorization": "Bearer test-secret-123"}
    )
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_cron_check_alerts_reports_failed_sends(client, monkeypatch):
    """A failed emergency send is reported separately, not counted as sent (DAN-163)."""
    from dojo.config import settings
    from dojo.alert_evaluator import AlertDecision, UrgencyLevel
    monkeypatch.setattr(settings, "cron_secret", "test-secret-123")

    def decision(item_id, status):
        return AlertDecision(
            item_id=item_id, item_type="message", sender_or_author="Nurse", title="t",
            body="fever", urgency=UrgencyLevel.IMMEDIATE, reason="r", delivery_status=status,
        )

    class MockMonitor:
        def __init__(self, *args, **kwargs): pass
        def check_once(self, *args, **kwargs):
            return [decision("a", "sent"), decision("b", "failed: SMTP down")]

    monkeypatch.setattr("dojo.client.DojoClient.is_authenticated", lambda self: True)
    monkeypatch.setattr("dojo.monitor.MessageMonitor", MockMonitor)

    res = client.post("/api/cron/check-alerts", headers={"Authorization": "Bearer test-secret-123"})
    assert res.status_code == 200
    body = res.json()
    assert body["urgent_alerts_sent"] == 1
    assert body["urgent_alerts_failed"] == 1


def test_api_status_reuses_stats_for_a_few_minutes(client, monkeypatch):
    """DAN-600: an uptime monitor polling /api/status must not re-read every document each time."""
    from dojo import server

    calls = []
    monkeypatch.setattr(server.db, "get_stats", lambda: calls.append(1) or {"feed_total": len(calls)})
    monkeypatch.setattr(server, "_status_cache", {"at": None, "stats": None})
    clock = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])

    assert client.get("/api/status").json()["stats"] == {"feed_total": 1}
    clock[0] += server.STATUS_CACHE_SECONDS - 1
    assert client.get("/api/status").json()["stats"] == {"feed_total": 1}
    clock[0] += 1
    assert client.get("/api/status").json()["stats"] == {"feed_total": 2}
    assert len(calls) == 2


def test_sms_webhook_returns_404(client, monkeypatch):
    """DAN-700: the removed /api/sms/webhook route must return 404."""
    from dojo.config import settings

    assert client.post("/api/sms/webhook", data={"From": "+13015550100", "Body": "homework?"}).status_code == 404
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "dojo_access_token", "test-token")
    assert client.post("/api/sms/webhook", headers={"Authorization": "Bearer test-token"}).status_code == 404
