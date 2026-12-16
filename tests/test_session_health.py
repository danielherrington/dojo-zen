"""DAN-747: tell the owner once when the ClassDojo sign-in expires, once when it works again."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from dojo import server
from dojo.client import SIGNED_IN, SIGNED_OUT, UNKNOWN, DojoClient
from dojo.config import Settings
from dojo.db import DojoDatabase
from dojo.digest import Briefing, DigestEngine, saved_items_note
from dojo.mailer import Mailer, dispatch_daily_briefing
from dojo.session_health import EXPIRED_SUBJECT, RESTORED_SUBJECT, report_session

OWNER = "owner@example.com"
DIGEST_LIST = "a@example.com, b@example.com"
T0 = datetime(2026, 12, 15, 18, 50, tzinfo=timezone.utc)  # 1:50 PM ET


class FakeSMTP:
    """Records (recipients, message); raises on send while ``down``."""

    sent: list = []
    down = False

    def __init__(self, *args, **kwargs): pass
    def starttls(self): pass
    def login(self, *args): pass
    def close(self): pass
    def quit(self): pass

    def sendmail(self, sender, recipients, message):
        if FakeSMTP.down:
            raise OSError("smtp down")
        import email
        FakeSMTP.sent.append((recipients, email.message_from_string(message)))


@pytest.fixture(autouse=True)
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.down = [], False
    monkeypatch.setattr("dojo.mailer.smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr("dojo.mailer.smtplib.SMTP_SSL", FakeSMTP)
    return FakeSMTP


@pytest.fixture
def settings():
    return Settings(dojo_email=OWNER, email_to=DIGEST_LIST, smtp_host="smtp.test", smtp_user="x@example.com",
                    smtp_pass="p", gemini_api_key="")


@pytest.fixture
def path(tmp_path):
    return tmp_path / "health.db"


def subjects():
    return [str(m["Subject"]) for _, m in FakeSMTP.sent]


def body(message):
    return message.get_payload(decode=True).decode()


def test_one_message_per_outage_and_one_on_recovery(path, settings):
    for n in range(5):
        # A new database object each time: the next check may run on a fresh Cloud Run instance.
        report_session(DojoDatabase(path), settings, SIGNED_OUT, now=T0 + timedelta(minutes=10 * n))
    assert subjects() == [EXPIRED_SUBJECT]
    for _ in range(3):
        report_session(DojoDatabase(path), settings, SIGNED_IN)
    assert subjects() == [EXPIRED_SUBJECT, RESTORED_SUBJECT]
    # A later outage is a new one.
    report_session(DojoDatabase(path), settings, SIGNED_OUT)
    assert subjects() == [EXPIRED_SUBJECT, RESTORED_SUBJECT, EXPIRED_SUBJECT]


def test_messages_go_to_the_owner_only_and_say_how_to_sign_in(path, settings):
    db = DojoDatabase(path)
    report_session(db, settings, SIGNED_OUT, now=T0)
    report_session(db, settings, SIGNED_IN)
    assert [recipients for recipients, _ in FakeSMTP.sent] == [[OWNER], [OWNER]]
    assert all(m["To"] == OWNER and not m["Cc"] for _, m in FakeSMTP.sent)
    expired, restored = (body(m) for _, m in FakeSMTP.sent)
    assert "python -m dojo login" in expired and "USE_FIRESTORE=true" in expired and "6-digit code" in expired
    assert "Tuesday, Dec 15 at 1:50 PM" in expired and "Tuesday, Dec 15 at 1:50 PM" in restored


def test_never_falls_back_to_the_digest_recipients(path, settings):
    settings.dojo_email = ""
    report_session(DojoDatabase(path), settings, SIGNED_OUT)
    assert FakeSMTP.sent == []


def test_unclear_checks_change_nothing(path, settings):
    db = DojoDatabase(path)
    report_session(db, settings, UNKNOWN)
    assert db.get_session_outage() is None and FakeSMTP.sent == []
    report_session(db, settings, SIGNED_OUT)
    report_session(db, settings, UNKNOWN)
    report_session(db, settings, SIGNED_OUT)
    assert subjects() == [EXPIRED_SUBJECT]


def test_a_failed_send_is_retried_until_it_goes_out(path, settings, caplog):
    db = DojoDatabase(path)
    FakeSMTP.down = True
    report_session(db, settings, SIGNED_OUT, now=T0)
    assert db.get_session_outage() == {"since": T0.isoformat(), "notified": False}
    FakeSMTP.down = False
    report_session(db, settings, SIGNED_OUT, now=T0 + timedelta(minutes=10))
    assert subjects() == [EXPIRED_SUBJECT] and "1:50 PM" in body(FakeSMTP.sent[0][1])
    FakeSMTP.down = True
    report_session(db, settings, SIGNED_IN)
    FakeSMTP.down = False
    report_session(db, settings, SIGNED_IN)
    assert subjects() == [EXPIRED_SUBJECT, RESTORED_SUBJECT]
    assert OWNER not in caplog.text


def test_no_recovery_message_for_an_outage_nobody_heard_about(path, settings):
    db = DojoDatabase(path)
    FakeSMTP.down = True
    report_session(db, settings, SIGNED_OUT)
    FakeSMTP.down = False
    report_session(db, settings, SIGNED_IN)
    assert FakeSMTP.sent == [] and db.get_session_outage() is None


def test_storage_failure_sends_nothing_and_does_not_raise(settings):
    db = MagicMock()
    db.get_session_outage.return_value = None
    db.save_session_outage.side_effect = RuntimeError("firestore down")
    report_session(db, settings, SIGNED_OUT)
    assert FakeSMTP.sent == []


def test_firestore_keeps_the_outage_apart_from_the_cookies():
    from test_firestore_db import MockCollection
    from dojo.firestore_db import FirestoreDojoDatabase
    col = MockCollection("dojo_config")
    db = FirestoreDojoDatabase(client=MagicMock(collection=lambda name: col))
    db.save_session({"sid": "cookie"})
    assert db.get_session_outage() is None
    db.save_session_outage({"since": "2026-12-15T18:50:00+00:00", "notified": True})
    assert db.get_session_outage() == {"since": "2026-12-15T18:50:00+00:00", "notified": True}
    db.save_session_outage(None)
    assert db.get_session_outage() is None
    assert db.load_session() == {"sid": "cookie"}


# --- What counts as an expired sign-in ---

def _timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


def _dojo_client(handler):
    c = DojoClient()
    c.client = httpx.Client(transport=httpx.MockTransport(handler))
    return c


@pytest.mark.parametrize("handler, expected", [
    (lambda r: httpx.Response(200, json={"parent": {"_id": "p"}}), SIGNED_IN),
    (lambda r: httpx.Response(401, json={"error": {}}), SIGNED_OUT),
    (lambda r: httpx.Response(500), UNKNOWN),
    (lambda r: httpx.Response(503), UNKNOWN),
    (lambda r: httpx.Response(429), UNKNOWN),
    (lambda r: httpx.Response(403), UNKNOWN),
    (lambda r: httpx.Response(200, text="<html>maintenance</html>"), UNKNOWN),
    (_timeout, UNKNOWN),
])
def test_only_a_401_means_signed_out(handler, expected):
    c = _dojo_client(handler)
    assert c.is_authenticated() is (expected == SIGNED_IN)
    assert c.session_status == expected


def test_a_401_without_our_cookies_is_not_an_expired_sign_in():
    """If Firestore couldn't return the saved cookies, ClassDojo refuses us whatever their state."""
    c = _dojo_client(lambda r: httpx.Response(401))
    c._session_load_failed = True
    assert c.is_authenticated() is False and c.session_status == UNKNOWN


# --- Through the cron endpoints ---

@pytest.fixture
def cron(monkeypatch, path, settings):
    """Run a cron endpoint against a scripted ClassDojo; returns (run, requests ClassDojo received)."""
    settings.cron_secret = "cron-test"
    monkeypatch.setattr(server, "settings", settings)
    monkeypatch.setattr("dojo.config.settings", settings)
    monkeypatch.setattr(server, "db", DojoDatabase(path))
    requests = []

    def run(endpoint, handler):
        def record(request):
            requests.append((request.method, request.url.path))
            return handler(request)
        monkeypatch.setattr(server, "DojoClient", lambda **kwargs: _dojo_client(record))
        return TestClient(server.app).post(f"/api/cron/{endpoint}", headers={"Authorization": "Bearer cron-test"})

    return run, requests


def _signed_in(request):
    if request.url.path == "/api/session":
        return httpx.Response(200, json={"parent": {"_id": "p"}})
    return httpx.Response(200, json={"_items": []})


def test_check_alerts_reports_an_outage_once_and_never_logs_in(cron):
    run, requests = cron
    assert run("check-alerts", lambda r: httpx.Response(503)).json()["reason"] == "ClassDojo session could not be checked"
    assert FakeSMTP.sent == []
    for _ in range(3):
        res = run("check-alerts", lambda r: httpx.Response(401))
        assert res.status_code == 200 and res.json()["reason"] == "ClassDojo session not authenticated"
    assert subjects() == [EXPIRED_SUBJECT]
    assert run("check-alerts", _signed_in).json()["status"] == "ok"
    assert subjects() == [EXPIRED_SUBJECT, RESTORED_SUBJECT]
    assert {method for method, _ in requests} == {"GET"}  # signing in is a POST


def _with_feed(request):
    if request.url.path == "/api/storyFeed":
        return httpx.Response(200, json={"_items": [{"_id": "f1", "time": "2026-12-15T12:00:00Z"}]})
    return _signed_in(request)


def _feed_down(request):
    return httpx.Response(502) if request.url.path == "/api/storyFeed" else _signed_in(request)


@pytest.mark.parametrize("handler, saved", [
    (_with_feed, False),
    (lambda r: httpx.Response(401), True),
    (_timeout, True),
    (_feed_down, True),
])
def test_daily_digest_knows_whether_it_synced(cron, monkeypatch, handler, saved):
    seen = {}
    monkeypatch.setattr("dojo.mailer.dispatch_daily_briefing", lambda **kw: seen.update(kw) or {"status": "sent"})
    assert cron[0]("daily-digest", handler).status_code == 200
    assert seen["from_saved_items"] is saved
    assert FakeSMTP.sent == []  # only check-alerts writes to the owner


# --- The digest line ---

def test_digest_says_it_used_saved_items_and_how_old_they_are(path, settings):
    ref = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)  # 7:00 AM ET
    db = DojoDatabase(path)
    db.upsert_messages([{"id": "m1", "sender_name": "T", "body": "Bring a book tomorrow.",
                         "message_timestamp": "2026-12-15T17:00:00Z"}])
    db.upsert_events([{"id": "e1", "title": "Concert", "start_time": "2026-12-16T15:00:00Z"}])
    line = "built from saved items. The newest one is from Tuesday, Dec 15 at 12:00 PM (19 hours old)."

    fresh = dispatch_daily_briefing(db, settings=settings, force=True, dry_run=True, ref_dt=ref)
    assert "saved items" not in fresh["preview_html"]

    assert dispatch_daily_briefing(db, settings=settings, force=True, ref_dt=ref, from_saved_items=True)["status"] == "sent"
    _, message = FakeSMTP.sent[0]
    text, html = (body(part) for part in message.get_payload())
    assert line in text and line in html


@pytest.mark.parametrize("age, expected", [
    (timedelta(minutes=20), "less than an hour old"),
    (timedelta(hours=1), "1 hour old"),
    (timedelta(hours=47), "47 hours old"),
    (timedelta(days=5, hours=3), "5 days old"),
])
def test_saved_items_age(age, expected):
    feed = [{"item_timestamp": (T0 - age).isoformat()}, {"item_timestamp": (T0 - age * 3).isoformat()}]
    assert f"({expected})" in saved_items_note(feed, [], T0)


def test_saved_items_line_without_dated_items_and_on_a_quiet_day():
    note = saved_items_note([{"item_timestamp": None}], [], T0)
    assert note.endswith("built from saved items.")
    briefing = Briefing(saved_items_note=note)
    assert note in DigestEngine().format_plain_text(briefing)
    assert "built from saved items" in Mailer(Settings()).render_html(briefing)
