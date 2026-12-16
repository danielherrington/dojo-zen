"""Tell the account owner once when the ClassDojo sign-in expires, and once when it works again (DAN-747).

The outage is stored in the database because Cloud Run instances come and go. Only an explicit
"signed out" answer from ClassDojo opens an outage, and only a working session closes it; a check
that couldn't get an answer changes nothing. Nothing here ever signs in: that triggers ClassDojo's 2FA.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from dojo.client import SIGNED_IN, SIGNED_OUT
from dojo.digest import parse_raw_datetime
from dojo.mailer import Mailer

logger = logging.getLogger(__name__)

EXPIRED_SUBJECT = "DojoZen: ClassDojo needs you to sign in again"
RESTORED_SUBJECT = "DojoZen: the ClassDojo sign-in works again"


def _when(iso: Optional[str]) -> str:
    dt = parse_raw_datetime(iso)
    return dt.strftime("%A, %b %-d at %-I:%M %p") if dt else "an unknown time"


def expired_text(since: str) -> str:
    return (
        f"ClassDojo stopped accepting DojoZen's saved sign-in. The first refused check was {_when(since)}.\n\n"
        "Until you sign in again, DojoZen can't see new posts or messages, so it can't send urgent alerts "
        "about them, and the daily briefing uses saved items.\n\n"
        "To sign in again, run this in the dojo-zen folder on your Mac:\n\n"
        "USE_FIRESTORE=true GOOGLE_CLOUD_PROJECT=herrington-ai-site uv run python -m dojo login\n\n"
        "ClassDojo emails you a 6-digit code; type it when asked. DojoZen never signs in by itself, "
        "because each try sends a new code. HANDOFF.md section 6 has more.\n\n"
        "You'll get one more email when it works again, and no reminders before then.\n"
    )


def restored_text(since: str) -> str:
    return (
        "DojoZen can read ClassDojo again. Checks for urgent alerts are back on.\n\n"
        f"It had been signed out since {_when(since)}. Posts and messages from that time are being "
        "picked up now.\n"
    )


def report_session(db: Any, settings: Any, status: str, now: Optional[datetime] = None) -> None:
    """Record one check's result and email the owner if an outage began or ended.

    A message counts as sent only once SMTP accepts it; otherwise the next check tries again.
    Never raises: a problem here must not stop the alert check itself.
    """
    try:
        _report(db, settings, status, now or datetime.now(timezone.utc))
    except Exception as e:
        # Type only: SMTP errors can quote the recipient's address.
        logger.error(f"Could not report the ClassDojo sign-in status: {type(e).__name__}")


def _report(db: Any, settings: Any, status: str, now: datetime) -> None:
    if status not in (SIGNED_IN, SIGNED_OUT):
        return
    outage = db.get_session_outage()

    if status == SIGNED_OUT:
        if not outage:
            outage = {"since": now.isoformat(), "notified": False}
            db.save_session_outage(outage)  # before sending, so a storage failure can't cause repeats
        if not outage.get("notified"):
            Mailer(settings).send_owner_notice(EXPIRED_SUBJECT, expired_text(outage["since"]))
            db.save_session_outage({**outage, "notified": True})
            logger.info("Told the owner that the ClassDojo sign-in expired.")
    elif outage:
        if outage.get("notified"):  # never announce a recovery from an outage nobody heard about
            Mailer(settings).send_owner_notice(RESTORED_SUBJECT, restored_text(outage["since"]))
            logger.info("Told the owner that the ClassDojo sign-in works again.")
        db.save_session_outage(None)
