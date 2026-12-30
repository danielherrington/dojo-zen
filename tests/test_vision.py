"""Unit tests for multimodal image analysis, OCR, and downstream integrations."""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from dojo.vision import analyze_image_bytes, analyze_feed_attachments
from dojo.db import DojoDatabase
from dojo.qa import DojoQA
from dojo.digest import DigestEngine


def test_analyze_image_bytes_no_key():
    """Ensure graceful fallback when no API key is set."""
    res = analyze_image_bytes(b"dummy_bytes", api_key="")
    assert res["has_text"] is False
    assert res["full_text"] == ""
    assert res["dates"] == []
    assert res["action_items"] == []
    assert "OCR skipped" in res["summary"]


def test_analyze_image_bytes_success():
    """Ensure Gemini response parsing works with markdown code blocks."""
    mock_payload = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": "```json\n" + json.dumps({
                        "has_text": True,
                        "full_text": "DONUTS WITH DUDES\nDate: Sept 16 at 8:30 AM\nRoom 6-017",
                        "dates": ["Sept 16 at 8:30 AM"],
                        "action_items": ["RSVP in room 6-017"],
                        "summary": "Donuts with Dudes event on Sept 16 at 8:30 AM"
                    }) + "\n```"
                }]
            }
        }]
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = mock_payload

    with patch("httpx.post", return_value=mock_resp):
        res = analyze_image_bytes(b"image_content", api_key="fake_key")
        assert res["has_text"] is True
        assert "DONUTS WITH DUDES" in res["full_text"]
        assert "Sept 16 at 8:30 AM" in res["dates"]
        assert "RSVP in room 6-017" in res["action_items"]
        assert "Donuts with Dudes" in res["summary"]


def test_analyze_image_bytes_error_handling():
    """Ensure HTTP errors return fallback without raising exceptions."""
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "Internal Server Error"

    with patch("httpx.post", return_value=mock_resp):
        res = analyze_image_bytes(b"image_content", api_key="fake_key")
        assert res["has_text"] is False
        assert "OCR failed" in res["summary"]


def test_analyze_feed_attachments_flow():
    """Test analyzing attachments on a feed item with downloaded bytes."""
    item = {
        "id": "post_123",
        "attachments": [
            {
                "id": "att_1",
                "path": "https://sphotos.classdojo.com/flyer.png",
                "metadata": {"filename": "flyer.png"}
            }
        ]
    }

    mock_download = MagicMock(return_value=b"fake_png_bytes")
    mock_ocr = {
        "has_text": True,
        "full_text": "PICTURE DAY TOMORROW",
        "dates": ["Tomorrow"],
        "action_items": ["Wear uniforms"],
        "summary": "Picture day notice"
    }

    with patch("dojo.vision.download_image", mock_download), \
         patch("dojo.vision.analyze_image_bytes", return_value=mock_ocr):
        results = analyze_feed_attachments(item, api_key="fake_key")
        assert len(results) == 1
        assert results[0]["has_text"] is True
        assert results[0]["attachment_id"] == "att_1"
        assert results[0]["image_url"] == "https://sphotos.classdojo.com/flyer.png"
        assert "PICTURE DAY" in results[0]["full_text"]


def test_database_ocr_persistence():
    """Test saving and retrieving OCR data in DojoDatabase."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db = DojoDatabase(Path(tmpdir) / "test.db")
        db.upsert_feed_items([{
            "id": "item_flyer",
            "senderName": "Principal",
            "content_text": "Attached is this week's flyer.",
            "item_timestamp": "2026-09-15T09:00:00Z"
        }])

        ocr_sample = [{
            "has_text": True,
            "full_text": "SCHOLASTIC BOOK FAIR\nSept 20-24",
            "dates": ["Sept 20-24"],
            "action_items": ["Send eWallet money"],
            "summary": "Scholastic Book Fair flyer"
        }]

        db.update_item_ocr("item_flyer", ocr_sample)
        retrieved = db.get_feed_item("item_flyer")
        assert retrieved is not None
        assert retrieved["ocr_json"] is not None
        parsed = json.loads(retrieved["ocr_json"])
        assert parsed[0]["summary"] == "Scholastic Book Fair flyer"


def test_qa_indexes_ocr_transcript():
    """Test that DojoQA indexes and searches OCR image transcript content."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db = DojoDatabase(Path(tmpdir) / "test.db")
        db.upsert_feed_items([{
            "id": "item_donuts",
            "senderName": "Ms. Garcia",
            "content_text": "See flyer for details!",
            "item_timestamp": "2026-09-15T09:00:00Z"
        }])

        ocr_sample = [{
            "has_text": True,
            "full_text": "DONUTS WITH DUDES\nJoin us in Room 6-017 at 8:30 AM",
            "dates": ["September 16th @ 8:30 AM"],
            "action_items": ["RSVP via parent chat"],
            "summary": "Donuts with Dudes breakfast"
        }]
        db.update_item_ocr("item_donuts", ocr_sample)

        qa = DojoQA(db)
        ans = qa.answer_question("When is Donuts with Dudes?")
        assert ans.confidence in ("high", "medium")
        assert len(ans.sources) >= 1
        assert any("donuts with dudes" in s.snippet.lower() for s in ans.sources)


def test_digest_ocr_action_item_integration():
    """Test that DigestEngine incorporates OCR action items into daily briefing."""
    digest = DigestEngine()

    action_items = []
    upcoming_dates = []
    ocr_data = {
        "has_text": True,
        "full_text": "PIZZA FRIDAY - Return envelope by Thursday",
        "dates": [{"title": "Pizza Friday", "date_str": "Friday", "time": "12:00 PM"}],
        "action_items": ["Return money envelope by Thursday"],
        "summary": "Pizza Friday ordering details"
    }

    digest._integrate_ocr_into_briefing(
        ocr=ocr_data,
        author="Ms. Alonso",
        posted_str="Today at 10:00 AM",
        is_stale_post=False,
        action_items=action_items,
        upcoming_dates=upcoming_dates
    )

    assert len(action_items) == 1
    assert "[Flyer Note]" in action_items[0].summary
    assert "Return money envelope by Thursday" in action_items[0].summary
    assert len(upcoming_dates) == 1
    assert "Pizza Friday" in upcoming_dates[0].title


def test_analyze_feed_attachments_handles_videos_and_files():
    """Ensure analyze_feed_attachments downloads video thumbnailPath instead of .mp4 stream and skips bare PDFs."""
    item = {
        "id": "post_media",
        "attachments": [
            {
                "id": "vid_1",
                "type": "video",
                "path": "https://svideos.classdojo.com/movie.mp4",
                "thumbnailPath": "https://svideos.classdojo.com/movie_poster.jpg",
                "metadata": {"filename": "movie.mp4"}
            },
            {
                "id": "pdf_1",
                "type": "file",
                "path": "https://sfiles.classdojo.com/handbook.pdf",
                "metadata": {"filename": "handbook.pdf"}
            }
        ]
    }

    mock_download = MagicMock(return_value=b"fake_jpeg_bytes")
    mock_ocr = {
        "has_text": True,
        "full_text": "SCIENCE FAIR POSTER",
        "dates": ["Nov 1"],
        "action_items": ["Register online"],
        "summary": "Science Fair"
    }

    with patch("dojo.vision.download_image", mock_download) as mock_dl, \
         patch("dojo.vision.analyze_image_bytes", return_value=mock_ocr) as mock_analyze:
        results = analyze_feed_attachments(item, api_key="fake_key")

        # Only 1 result for video thumbnail; bare PDF without thumbnail is skipped
        assert len(results) == 1
        assert results[0]["attachment_id"] == "vid_1"
        assert results[0]["image_url"] == "https://svideos.classdojo.com/movie_poster.jpg"

        # Verify download was called with the JPEG thumbnail, NOT the .mp4 video!
        mock_dl.assert_called_once_with("https://svideos.classdojo.com/movie_poster.jpg")
        mock_analyze.assert_called_once()
        assert mock_analyze.call_args[1]["mime_type"] == "image/jpeg"



# --- DAN-698: no ClassDojo session on media fetches, ClassDojo CDN hosts only, no off-host redirects ---

import inspect

import httpx
import pytest

from dojo import vision

CDN = "https://sphotos.classdojo.com/dojophotos-final/a/flyer.jpg?Policy=p&Signature=s"


class FakeNet:
    """Stands in for httpx.get: answers from a {url: (status, headers, body)} map and records calls."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        status, headers, body = self.routes[url]
        return httpx.Response(status, headers=headers, content=body, request=httpx.Request("GET", url))


@pytest.fixture
def net(monkeypatch):
    def install(routes):
        fake = FakeNet(routes)
        monkeypatch.setattr(vision.httpx, "get", fake)
        return fake
    return install


@pytest.mark.parametrize("url", [
    "https://evil.example.test/x.jpg",
    "http://sphotos.classdojo.com/x.jpg",          # not https
    "https://classdojo.com.evil.example.test/x.jpg",
    "https://evilclassdojo.com/x.jpg",
    "file:///etc/passwd",
    "not a url",
])
def test_download_refuses_hosts_outside_the_classdojo_cdn(net, url):
    fake = net({})
    assert vision.download_image(url) is None
    assert fake.calls == []  # never even requested


def test_download_sends_no_cookies_and_returns_cdn_bytes(net):
    fake = net({CDN: (200, {}, b"\xff\xd8jpeg")})
    assert vision.download_image(CDN) == b"\xff\xd8jpeg"
    (url, kwargs), = fake.calls
    assert "cookies" not in kwargs and "cookie" not in {k.lower() for k in kwargs.get("headers", {})}
    assert kwargs["follow_redirects"] is False


def test_download_follows_redirects_only_within_classdojo(net):
    other = "https://cdn2.classdojo.com/flyer.jpg"
    fake = net({CDN: (302, {"location": other}, b""), other: (200, {}, b"img")})
    assert vision.download_image(CDN) == b"img"
    assert [u for u, _ in fake.calls] == [CDN, other]


def test_download_stops_at_a_redirect_off_classdojo(net):
    fake = net({CDN: (302, {"location": "https://collector.example.test/steal"}, b"")})
    assert vision.download_image(CDN) is None
    assert [u for u, _ in fake.calls] == [CDN]


def test_download_gives_up_on_redirect_loops(net):
    fake = net({CDN: (302, {"location": CDN}, b"")})
    assert vision.download_image(CDN) is None
    assert len(fake.calls) == vision.MAX_REDIRECTS + 1


def test_ocr_entry_points_no_longer_take_session_cookies():
    assert "cookies" not in inspect.signature(vision.download_image).parameters
    assert "cookies" not in inspect.signature(vision.analyze_feed_attachments).parameters
