"""Direct REST API client for ClassDojo."""

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://home.classdojo.com"
LOGIN_URL = f"{BASE_URL}/api/session"
FEED_URL = f"{BASE_URL}/api/storyFeed?includePrivate=true"
MESSAGES_URL = f"{BASE_URL}/api/conversations"
EVENTS_URL = f"{BASE_URL}/api/calendar-event"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": BASE_URL,
    "Referer": f"{BASE_URL}/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


# What the last session check learned. UNKNOWN covers timeouts, 5xx, rate limits and unreadable answers:
# those say nothing about whether the sign-in is still good.
SIGNED_IN = "signed_in"
SIGNED_OUT = "signed_out"
UNKNOWN = "unknown"


class TwoFactorRequiredError(Exception):
    """Raised when ClassDojo requires a One-Time Code (OTC) 2FA verification."""
    def __init__(self, message: str = "Two-factor verification code required."):
        super().__init__(message)


class DojoClient:
    """HTTP Client for communicating directly with ClassDojo internal REST APIs."""

    def __init__(self, session_file: Optional[Path] = None):
        self.session_file = Path(session_file) if session_file else None
        self.client = httpx.Client(
            headers=DEFAULT_HEADERS,
            timeout=30.0,
            follow_redirects=True,
        )
        self.session_status = UNKNOWN  # set by is_authenticated()
        self._session_load_failed = False
        # Load cookies from Firestore (if in cloud) or local session file
        self.load_session()

    def save_session(self) -> None:
        """Persist session cookies to local JSON file and/or Firestore."""
        cookie_data = {}
        for cookie in self.client.cookies.jar:
            cookie_data[cookie.name] = cookie.value

        if self.session_file:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            self.session_file.write_text(json.dumps(cookie_data, indent=2))
            logger.debug(f"Saved {len(cookie_data)} cookies to {self.session_file}")

        try:
            from dojo.config import settings
            if settings.use_firestore:
                from dojo.firestore_db import FirestoreDojoDatabase
                fdb = FirestoreDojoDatabase(project=settings.google_cloud_project)
                fdb.save_session(cookie_data)
                logger.debug(f"Saved {len(cookie_data)} cookies to Firestore")
        except Exception as e:
            logger.warning(f"Could not persist session to Firestore: {e}")

    def load_session(self) -> bool:
        """Load session cookies from Firestore and/or local JSON file."""
        cookie_dict = None

        try:
            from dojo.config import settings
            if settings.use_firestore:
                from dojo.firestore_db import FirestoreDojoDatabase
                fdb = FirestoreDojoDatabase(project=settings.google_cloud_project)
                cookie_dict = fdb.load_session()
                if cookie_dict:
                    logger.debug(f"Loaded {len(cookie_dict)} cookies from Firestore")
        except Exception as e:
            self._session_load_failed = True
            logger.warning(f"Could not check Firestore for session: {e}")

        if not cookie_dict and self.session_file and self.session_file.exists():
            try:
                cookie_dict = json.loads(self.session_file.read_text())
                logger.debug(f"Loaded {len(cookie_dict)} cookies from {self.session_file}")
            except Exception as e:
                logger.warning(f"Could not load session cookies from file: {e}")

        if cookie_dict:
            for name, value in cookie_dict.items():
                self.client.cookies.set(name, value, domain="home.classdojo.com")
            return True

        return False

    def is_authenticated(self) -> bool:
        """Check if current cookies provide a valid session; ``session_status`` says why if not."""
        self.session_status = self._check_session()
        return self.session_status == SIGNED_IN

    def _check_session(self) -> str:
        try:
            resp = self.client.get(LOGIN_URL)
            if resp.status_code == 401:
                # Without the saved cookies any check is refused, so that isn't an expired sign-in.
                return UNKNOWN if self._session_load_failed else SIGNED_OUT
            if resp.status_code != 200:
                return UNKNOWN
            data = resp.json()
            signed_in = (
                data.get("id")
                or data.get("user")
                or data.get("currentUserId")
                or data.get("parent")
                or data.get("type") == "parent"
            )
            return SIGNED_IN if signed_in else UNKNOWN
        except Exception:
            return UNKNOWN

    def login(
        self,
        email: str,
        password: str,
        code_prompt: Optional[Callable[[], str]] = None,
        max_attempts: int = 3
    ) -> Dict[str, Any]:
        """
        Log in with email and password, handling 2FA OTC verification if required.
        """
        payload: Dict[str, Any] = {
            "login": email,
            "password": password,
            "resumeAddClassFlow": False,
        }

        for attempt in range(max_attempts):
            response = self.client.post(LOGIN_URL, json=payload)
            if response.status_code in (200, 201):
                self.save_session()
                return response.json()

            if response.status_code == 401:
                try:
                    err_data = response.json().get("error", {})
                    err_code = err_data.get("code")
                except Exception:
                    err_code = None

                # Check if ClassDojo requires a one-time verification code
                if err_code in ("ERR_MUST_USE_OTC_USER_OPTED_IN", "ERR_MUST_USE_OTC_ANOMALOUS_LOGIN"):
                    if not code_prompt:
                        raise TwoFactorRequiredError(
                            "ClassDojo sent a one-time verification code to your email. Code prompt required."
                        )
                    code = code_prompt().strip()
                    payload["code"] = code
                    continue

                error_msg = response.text
                try:
                    error_msg = response.json().get("error", {}).get("message", error_msg)
                except Exception:
                    pass
                raise ValueError(f"Login failed (401 Unauthorized): {error_msg}")

            response.raise_for_status()

        raise RuntimeError("Exceeded maximum login attempts.")

    def get_session_info(self) -> Dict[str, Any]:
        """Fetch current user profile, children, and enrolled classrooms."""
        resp = self.client.get(LOGIN_URL)
        resp.raise_for_status()
        data = resp.json()

        # ClassDojo stores students under /api/parent/{parentId}/student
        if "children" not in data or not data["children"]:
            parent = data.get("parent") or {}
            parent_id = parent.get("_id")
            if parent_id:
                try:
                    s_resp = self.client.get(f"{BASE_URL}/api/parent/{parent_id}/student")
                    if s_resp.status_code == 200:
                        students = s_resp.json().get("_items", [])
                        data["children"] = students
                        classes = []
                        for s in students:
                            for cl in s.get("classes", []):
                                classes.append(cl)
                        data["classes"] = classes
                except Exception as e:
                    logger.debug(f"Could not populate students into session info: {e}")
        return data

    def get_students(self) -> List[Dict[str, Any]]:
        """Fetch enrolled children and their classes for the parent."""
        try:
            session = self.get_session_info()
            parent = session.get("parent") or {}
            parent_id = parent.get("_id")
            if not parent_id:
                return []
            url = f"{BASE_URL}/api/parent/{parent_id}/student"
            resp = self.client.get(url)
            if resp.status_code == 200:
                data = resp.json()
                return data.get("_items") or []
        except Exception as e:
            logger.warning(f"Failed to fetch students from ClassDojo: {e}")
        return []



    def get_story_feed(self, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Fetch story feed items (announcements, posts, photos).
        Iterates backwards through pages if necessary up to `limit` items.
        """
        all_items: List[Dict[str, Any]] = []
        next_url: Optional[str] = FEED_URL

        while next_url and len(all_items) < limit:
            resp = self.client.get(next_url)
            if resp.status_code != 200:
                logger.warning(f"Feed request failed ({resp.status_code}): {resp.text[:200]}")
                break

            data = resp.json()
            items = data.get("_items", [])
            if not items:
                break

            all_items.extend(items)

            # Pagination handling
            links = data.get("_links", {})
            prev_link = links.get("prev", {}).get("href")
            if prev_link and prev_link != next_url:
                next_url = prev_link if prev_link.startswith("http") else f"{BASE_URL}{prev_link}"
            else:
                next_url = None

        return all_items[:limit]

    def get_messages(self) -> List[Dict[str, Any]]:
        """Fetch messages across all parent threads (Class Updates, Direct Teacher, Class Chat, School Updates)."""
        all_messages: List[Dict[str, Any]] = []
        seen_ids = set()

        # 1. Modern ClassDojo message-thread API (/api/parent/{parent_id}/message-thread)
        try:
            session = self.get_session_info()
            parent = session.get("parent") or {}
            parent_id = parent.get("_id")
            if parent_id:
                threads_resp = self.client.get(f"{BASE_URL}/api/parent/{parent_id}/message-thread")
                if threads_resp.status_code == 200:
                    threads = threads_resp.json().get("_items") or []
                    for thread in threads:
                        thread_id = thread.get("_id")
                        if not thread_id:
                            continue
                        thread_name = thread.get("name") or "Class Thread"
                        thread_type = thread.get("type") or ""
                        msg_resp = self.client.get(f"{BASE_URL}/api/message-thread/{thread_id}/message")
                        if msg_resp.status_code != 200:
                            continue
                        raw_msgs = msg_resp.json().get("_items") or []
                        for m in raw_msgs:
                            msg_id = str(m.get("_id") or m.get("id") or "")
                            body = (m.get("body") or m.get("text") or "").strip()
                            attachments = m.get("attachments") or []
                            # Skip system join placeholder messages or empty system events
                            if (
                                not msg_id
                                or msg_id == "000000000000000000000000"
                                or body == "You joined the class"
                                or (not body and not attachments)
                            ):
                                continue
                            if msg_id in seen_ids:
                                continue
                            seen_ids.add(msg_id)

                            sender = m.get("sender") or {}
                            sender_id = sender.get("_id") or sender.get("id") or ""
                            base_sender = (
                                sender.get("formattedName")
                                or sender.get("name")
                                or f"{sender.get('title', '')} {sender.get('lastName', '')}".strip()
                                or f"{sender.get('firstName', '')} {sender.get('lastName', '')}".strip()
                                or "Teacher"
                            )

                            if thread_type == "b":
                                sender_label = f"{base_sender} — Class Updates ({thread_name})"
                            elif thread_name and base_sender.lower() not in thread_name.lower():
                                sender_label = f"{base_sender} ({thread_name})"
                            else:
                                sender_label = base_sender

                            enriched = dict(m)
                            enriched["id"] = msg_id
                            enriched["conversation_id"] = str(thread_id)
                            enriched["thread_name"] = thread_name
                            enriched["thread_type"] = thread_type
                            enriched["sender_id"] = str(sender_id)
                            enriched["sender_name"] = sender_label
                            enriched["body"] = body
                            enriched["message_timestamp"] = m.get("createdAt") or m.get("time") or m.get("message_timestamp")
                            all_messages.append(enriched)
        except Exception as e:
            logger.debug(f"Could not fetch message threads: {e}")

        # 2. Fallback to legacy /api/conversations if no threads returned
        if not all_messages:
            try:
                resp = self.client.get(MESSAGES_URL)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        return data
                    return data.get("_items") or data.get("conversations") or []
            except Exception as e:
                logger.debug(f"Could not fetch direct conversations: {e}")

        return all_messages

    def get_events(self) -> List[Dict[str, Any]]:
        """Fetch upcoming calendar events from /api/calendar-event."""
        try:
            resp = self.client.get(EVENTS_URL)
            if resp.status_code == 200:
                data = resp.json()
                raw_items = data if isinstance(data, list) else (data.get("_items") or data.get("events") or [])
                normalized: List[Dict[str, Any]] = []
                for ev in raw_items:
                    contents = ev.get("contents") or {}
                    target = ev.get("target") or {}
                    hosts = ev.get("hosts") or []
                    host_name = hosts[0].get("displayName") if hosts and isinstance(hosts[0], dict) else None
                    enriched = dict(ev)
                    enriched["id"] = str(ev.get("_id") or ev.get("id") or "")
                    enriched["class_id"] = ev.get("class_id") or target.get("_id")
                    enriched["title"] = (
                        ev.get("title")
                        or ev.get("name")
                        or contents.get("title")
                        or "School Event"
                    )
                    enriched["description"] = (
                        ev.get("description")
                        or contents.get("description")
                        or ""
                    )
                    enriched["start_time"] = (
                        ev.get("start_time")
                        or ev.get("start")
                        or ev.get("startsAt")
                        or ev.get("date")
                    )
                    enriched["end_time"] = (
                        ev.get("end_time")
                        or ev.get("end")
                        or ev.get("endsAt")
                    )
                    enriched["location"] = (
                        ev.get("location")
                        or target.get("name")
                        or host_name
                        or ""
                    )
                    normalized.append(enriched)
                return normalized
        except Exception as e:
            logger.debug(f"Could not fetch events endpoint: {e}")
        return []

    def get_awards(self, student_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch behavior / skill points awarded to the student."""
        try:
            if not student_id:
                students = self.get_students()
                if students:
                    student_id = str(students[0].get("_id") or students[0].get("id"))
            if not student_id:
                return []
            resp = self.client.get(f"{BASE_URL}/api/award?studentId={student_id}")
            if resp.status_code == 200:
                data = resp.json()
                return data.get("_items") or []
        except Exception as e:
            logger.debug(f"Could not fetch student awards: {e}")
        return []

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


def sync_roster(client: DojoClient, db: Any) -> Tuple[int, int]:
    """Sync children and classrooms from ClassDojo into the database.

    Returns: (children_count, classes_count)
    """
    students = client.get_students()
    ch_count = 0
    cl_count = 0
    for s in students:
        ch_id = str(s.get("_id") or s.get("id"))
        first = s.get("firstName", "")
        last = s.get("lastName", "")
        name = f"{first} {last}".strip() or s.get("name") or "Child"
        grade = "Kindergarten" if s.get("year") == 0 else str(s.get("year", ""))
        avatar_url = s.get("avatar")
        db.upsert_child(ch_id, name, grade=grade, avatar_url=avatar_url)
        ch_count += 1

        for cl in s.get("classes", []):
            cl_id = str(cl.get("_id") or cl.get("id"))
            cl_name = cl.get("name", "Class")
            t = cl.get("teacher", {})
            t_title = t.get("title", "")
            t_last = t.get("lastName", "")
            t_first = t.get("firstName", "")
            t_name = f"{t_title} {t_last}".strip() if (t_title or t_last) else f"{t_first} {t_last}".strip() or t.get("name")
            db.upsert_class(cl_id, cl_name, teacher_name=t_name, child_id=ch_id)
            cl_count += 1
    return ch_count, cl_count

