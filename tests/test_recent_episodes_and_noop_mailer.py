"""Tests for archive-only NoopMailer and POST /api/episodes/recent."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from podcast_digest.config import Settings
from podcast_digest.db import Database
from podcast_digest.delivery import Envelope, send_digest
from podcast_digest.mail import MailAttachment, NoopMailer, build_mailer
from podcast_digest_mcp.archive import get_episode_envelope, list_recent_episodes
from podcast_digest_mcp.server import build_app


def _seed_db(data_dir: Path) -> None:
    db = Database(data_dir / "state.db")
    db.upsert_feed(url="https://feeds.example/macroweekly.rss", name="Macro Weekly")
    db.upsert_feed(url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123", name="Tech Digest")
    db.insert_episode(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-1",
        title="How Freight Pricing Works",
        published_at="2026-11-27T01:00:00+00:00",
        duration_seconds=3000,
        audio_url="https://cdn.example/macroweekly-1.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-1",
        status="emailed",
        summary_html="<h3>Key Takeaways</h3><p>Freight volumes rose 12% in Q4.</p>",
        emailed_at="2026-11-27T06:00:00+00:00",
    )
    db.insert_episode(
        feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
        guid="yt:video:dQw4w9WgXcQ",
        title="Recursive Self Improvement",
        published_at="2026-11-26T12:00:00+00:00",
        duration_seconds=1800,
        audio_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=abc",
    )
    db.set_status(
        feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
        guid="yt:video:dQw4w9WgXcQ",
        status="emailed",
        summary_html="<p>New benchmark results on reasoning models.</p>",
        emailed_at="2026-11-26T15:00:00+00:00",
    )
    db.insert_episode(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-old",
        title="Old Episode",
        published_at="2026-11-10T01:00:00+00:00",
        duration_seconds=2400,
        audio_url="https://cdn.example/macroweekly-old.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-old",
        status="emailed",
        summary_html="<p>Old content.</p>",
        emailed_at="2026-11-10T06:00:00+00:00",
    )


def test_noop_mailer_requires_no_mail_credentials_and_completes_delivery(tmp_path: Path) -> None:
    settings = Settings(PODCAST_DIGEST_MAILER="none", PODCAST_DIGEST_DATA_DIR=str(tmp_path))
    assert settings.mailer_backend == "none"
    mailer = build_mailer(settings)
    assert isinstance(mailer, NoopMailer)
    assert mailer.delivery_target == "none:archive"

    db = Database(tmp_path / "state.db")
    db.upsert_feed(url="https://feeds.example/a.rss", name="Show A")
    db.insert_episode(
        feed_url="https://feeds.example/a.rss",
        guid="g1",
        title="Episode 1",
        published_at="2026-11-27T00:00:00+00:00",
        duration_seconds=1200,
        audio_url="https://cdn.example/1.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example/a.rss",
        guid="g1",
        status="summarized",
        summary_html="<p>hi</p>",
    )
    sent = asyncio.run(
        send_digest(
            db,
            mailer,
            "https://feeds.example/a.rss",
            "g1",
            Envelope(to="unused@example.com", subject="Ep 1", body_html="<p>hi</p>"),
            show="Show A",
        )
    )
    assert sent is True
    ep = db.get_episode("https://feeds.example/a.rss", "g1")
    assert ep is not None and ep.status == "emailed" and ep.emailed_at is not None


def test_list_recent_episodes_filters_window_shows_and_query(tmp_path: Path) -> None:
    _seed_db(tmp_path)
    res = list_recent_episodes(tmp_path, from_date="2026-11-26", to_date="2026-11-27")
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["episodes"][0]["guid"] == "ep-1"
    assert res["episodes"][0]["url"] == "https://cdn.example/macroweekly-1.mp3"
    assert "Freight volumes rose 12%" in res["episodes"][0]["summary"]
    assert res["episodes"][1]["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    by_show = list_recent_episodes(tmp_path, from_date="2026-11-26", shows=["macro weekly"])
    assert [e["guid"] for e in by_show["episodes"]] == ["ep-1"]

    by_query = list_recent_episodes(tmp_path, from_date="2026-11-26", query="reasoning benchmark")
    assert [e["guid"] for e in by_query["episodes"]] == ["yt:video:dQw4w9WgXcQ"]

    with pytest.raises(ValueError, match="from_date"):
        list_recent_episodes(tmp_path, from_date="not-a-date")


def test_recent_episodes_http_endpoint_auth_and_response(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_db(tmp_path)
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text('recipient = "a@example.com"\n', encoding="utf-8")
    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", "s" * 40)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(tmp_path))

    _mcp, app = build_app()
    client = TestClient(app)

    r_unauth = client.post("/api/episodes/recent", json={"from_date": "2026-11-26"})
    assert r_unauth.status_code == 401

    r_bad = client.post(
        "/api/episodes/recent",
        headers={"Authorization": f"Bearer {'s' * 40}"},
        json={"from_date": "bad"},
    )
    assert r_bad.status_code == 400

    r_ok = client.post(
        "/api/episodes/recent",
        headers={"Authorization": f"Bearer {'s' * 40}"},
        json={"from_date": "2026-11-26", "to_date": "2026-11-27"},
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["ok"] is True
    assert data["count"] == 2


def test_recent_episodes_delivered_only_and_include_summary_false(tmp_path: Path) -> None:
    _seed_db(tmp_path)
    db = Database(tmp_path / "state.db")
    # Summarized (not yet delivered) row
    db.insert_episode(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-summarized",
        title="In Progress Episode",
        published_at="2026-11-27T08:00:00+00:00",
        duration_seconds=1800,
        audio_url="https://cdn.example/macroweekly-inprog.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-summarized",
        status="summarized",
        summary_html="<p>Still being finalized.</p>",
    )
    # Suppressed row (status=emailed, emailed_at=NULL)
    db.insert_episode(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-suppressed",
        title="Duplicate Episode",
        published_at="2026-11-27T08:30:00+00:00",
        duration_seconds=1800,
        audio_url="https://cdn.example/macroweekly-dup.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-suppressed",
        status="emailed",
        summary_html="<p>Duplicate summary.</p>",
        emailed_at=None,
    )

    import sqlite3

    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute(
            "UPDATE episodes SET updated_at = ? WHERE guid IN ('ep-summarized', 'ep-suppressed')",
            ("2026-11-27T09:00:00+00:00",),
        )

    all_res = list_recent_episodes(
        tmp_path, from_date="2026-11-26", to_date="2026-11-27", delivered_only=False
    )
    all_guids = {e["guid"] for e in all_res["episodes"]}
    assert "ep-summarized" in all_guids
    assert "ep-suppressed" in all_guids

    delivered_res = list_recent_episodes(
        tmp_path,
        from_date="2026-11-26",
        to_date="2026-11-27",
        delivered_only=True,
        include_summary=False,
    )
    delivered_guids = {e["guid"] for e in delivered_res["episodes"]}
    assert delivered_guids == {"ep-1", "yt:video:dQw4w9WgXcQ"}
    assert all(e["summary"] == "" for e in delivered_res["episodes"])


def test_episode_envelope_prefers_saved_delivery_and_strips_legacy_recipients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_db(tmp_path)
    db = Database(tmp_path / "state.db")
    db.insert_episode(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-saved",
        title="How Freight Pricing Works",
        published_at="2026-11-27T01:00:00+00:00",
        duration_seconds=3000,
        audio_url="https://cdn.example/macroweekly-saved.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-saved",
        status="summarized",
        summary_html="<h3>Key Takeaways</h3><p>Freight volumes rose 12% in Q4.</p>",
    )
    private_rcpt = "private-family-list@example.com"
    att_bytes = b"# Cleaned Transcript\n\n[00:00:00] Speaker A: Hello.\n"
    asyncio.run(
        send_digest(
            db,
            NoopMailer(),
            "https://feeds.example/macroweekly.rss",
            "ep-saved",
            Envelope(
                to=private_rcpt,
                subject="[Podcast] Macro Weekly — How Freight Pricing Works (50m)",
                body_html="<!DOCTYPE html><html><body><div class='pd-wrap'>Saved HTML</div></body></html>",
                attachments=(
                    MailAttachment(
                        name="macro-weekly-freight.md",
                        content=att_bytes,
                        content_type="text/markdown; charset=utf-8",
                    ),
                ),
            ),
            show="Macro Weekly",
        )
    )

    # Also test fallback (no digest_deliveries row) with a transcript file on disk
    t_dir = tmp_path / "transcripts" / "tech-digest"
    t_dir.mkdir(parents=True)
    raw_t = t_dir / "ep2.txt"
    clean_t = t_dir / "ep2.clean.md"
    raw_t.write_text("[00:00:00] raw", encoding="utf-8")
    clean_t.write_text("# Clean YT Transcript\n", encoding="utf-8")
    db.set_status(
        feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
        guid="yt:video:dQw4w9WgXcQ",
        status="emailed",
        transcript_path=str(raw_t),
    )

    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text('recipient = "a@example.com"\n', encoding="utf-8")
    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", "t" * 40)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(tmp_path))

    _mcp, app = build_app()
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {'t' * 40}"}

    # Auth, validation, 404
    assert client.post("/api/episodes/envelope", json={"feed_url": "x", "guid": "y"}).status_code == 401
    assert client.post("/api/episodes/envelope", headers=hdr, json={"feed_url": "", "guid": "ep-1"}).status_code == 400
    assert (
        client.post(
            "/api/episodes/envelope",
            headers=hdr,
            json={"feed_url": "https://feeds.example/macroweekly.rss", "guid": "missing"},
        ).status_code
        == 404
    )

    # Saved digest_deliveries envelope: exact subject/HTML/attachment, zero legacy recipient leak
    r_saved = client.post(
        "/api/episodes/envelope",
        headers=hdr,
        json={"feed_url": "https://feeds.example/macroweekly.rss", "guid": "ep-saved"},
    )
    assert r_saved.status_code == 200
    payload = r_saved.json()
    raw_json = json.dumps(payload)
    assert private_rcpt not in raw_json
    assert "to" not in payload
    assert "date_header" not in payload
    assert payload["ok"] is True
    assert payload["subject"] == "[Podcast] Macro Weekly — How Freight Pricing Works (50m)"
    assert "Saved HTML" in payload["body_html"]
    assert "Freight volumes rose 12% in Q4." in payload["summary_html"]
    assert "<html" not in payload["summary_html"].lower()
    assert "<body" not in payload["summary_html"].lower()
    assert len(payload["attachments"]) == 1
    assert payload["attachments"][0]["filename"] == "macro-weekly-freight.md"
    assert base64.b64decode(payload["attachments"][0]["content_base64"]) == att_bytes

    # Finalized digest_deliveries envelope has attachment bytes pruned from JSON;
    # get_episode_envelope must fall back to the transcript on disk instead of returning 0 bytes.
    tx_saved = tmp_path / "transcripts" / "macro-weekly-saved.txt"
    tx_saved.parent.mkdir(parents=True, exist_ok=True)
    tx_saved.write_text("Raw saved transcript", encoding="utf-8")
    (tmp_path / "transcripts" / "macro-weekly-saved.clean.md").write_text(
        "# Clean Saved Transcript\n", encoding="utf-8"
    )
    db.set_status(
        feed_url="https://feeds.example/macroweekly.rss",
        guid="ep-saved",
        status="emailed",
        transcript_path=str(tx_saved),
    )
    deliv = db.get_delivery("https://feeds.example/macroweekly.rss", "ep-saved")
    assert deliv is not None
    db.finalize_delivery(deliv.operation_id)
    r_finalized = client.post(
        "/api/episodes/envelope",
        headers=hdr,
        json={"feed_url": "https://feeds.example/macroweekly.rss", "guid": "ep-saved"},
    )
    assert r_finalized.status_code == 200
    fin_payload = r_finalized.json()
    assert len(fin_payload["attachments"]) == 1
    assert fin_payload["attachments"][0]["filename"].endswith(".md")
    assert (
        base64.b64decode(fin_payload["attachments"][0]["content_base64"])
        == b"# Clean Saved Transcript\n"
    )

    # include_attachments=False omits attachments
    r_no_att = client.post(
        "/api/episodes/envelope",
        headers=hdr,
        json={
            "feed_url": "https://feeds.example/macroweekly.rss",
            "guid": "ep-saved",
            "include_attachments": False,
        },
    )
    assert r_no_att.status_code == 200
    assert r_no_att.json()["attachments"] == []

    # Fallback when no digest_deliveries row exists: renders via _wrap_email + reads .clean.md
    fb = get_episode_envelope(
        tmp_path,
        feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
        guid="yt:video:dQw4w9WgXcQ",
    )
    assert fb["ok"] is True
    assert fb["subject"].startswith("[Podcast] Tech Digest — Recursive Self Improvement")
    assert "pd-wrap" in fb["body_html"]
    assert "Watch on YouTube" in fb["body_html"]
    assert fb["producer"]["service"] == "podcast-digest-mcp"
    assert fb["producer"]["version"]
    assert fb["producer"]["source_revision"]
    assert len(fb["attachments"]) == 1
    assert fb["attachments"][0]["filename"].endswith(".md")
    assert base64.b64decode(fb["attachments"][0]["content_base64"]) == b"# Clean YT Transcript\n"
