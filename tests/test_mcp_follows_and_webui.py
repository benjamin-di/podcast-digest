"""Tests for MCP follow/admin parity and Starlette Web UI with synthetic OIDC."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from podcast_digest.db import Database
from podcast_digest_mcp import feeds_io
from podcast_digest_mcp.follows import FollowStore
from podcast_digest_mcp.server import build_app

TOKEN = "x" * 40
ACCEPT_MCP = {"Accept": "application/json, text/event-stream"}


def _mcp_call(
    client: TestClient,
    tool_name: str,
    arguments: dict,
    *,
    person: str = "alice",
    groups: str = "podcasts-users",
    admin_hdr: str | None = None,
) -> dict:
    headers = {
        **ACCEPT_MCP,
        "Authorization": f"Bearer {TOKEN}",
        "X-Fleet-Person": person,
        "X-Fleet-Groups": groups,
    }
    if admin_hdr is not None:
        headers["X-Fleet-Admin"] = admin_hdr
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    resp = client.post("/mcp", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body


def _tool_result(rpc_body: dict) -> dict:
    result = rpc_body["result"]
    assert not result.get("isError"), f"unexpected tool error: {result}"
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    text = result["content"][0]["text"]
    return json.loads(text)


def test_mcp_follow_unfollow_search_ingest_and_admin_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_dir = tmp_path / "state"
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'id = "alpine-111111"\n'
        'name = "Alpine Finance"\n'
        'rss_url = "https://feeds.example.com/alpine.xml"\n',
        encoding="utf-8",
    )

    # Seed an archived one-shot audio episode in state.db
    archived_audio = "https://cdn.example.com/archived-talk.mp3"
    archived_guid = f"audio:{hashlib.sha1(archived_audio.encode()).hexdigest()[:16]}"
    db = Database(data_dir / "state.db")
    db.upsert_feed(url="https://feeds.example.com/alpine.xml", name="Alpine Finance")
    db.upsert_feed(url=archived_audio, name="Archived Keynote")
    db.insert_episode(
        feed_url=archived_audio,
        guid=archived_guid,
        title="Archived Keynote",
        published_at="2026-11-25T00:00:00+00:00",
        duration_seconds=2100,
        audio_url=archived_audio,
    )
    db.set_status(
        feed_url=archived_audio,
        guid=archived_guid,
        status="emailed",
        summary_html="<p>Already summarized keynote.</p>",
        emailed_at="2026-11-25T05:00:00+00:00",
    )
    db.close()

    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PODCAST_WEB_ADMIN_GROUP", "fleet-admins")
    monkeypatch.setenv("PODCAST_WEB_HISTORY_URL", "https://briefs.example.com/?view=history")

    _mcp, app = build_app()
    with TestClient(app) as client:
        # 1. subscription_list shows Alpine Finance paused (0 followers)
        listed = _tool_result(_mcp_call(client, "subscription_list", {}))
        assert len(listed["feeds"]) == 1
        assert listed["feeds"][0]["id"] == "alpine-111111"
        assert listed["feeds"][0]["following"] is False
        assert listed["feeds"][0]["follower_count"] == 0
        assert listed["feeds"][0]["paused"] is True

        # 2. follow + subscription_list(followed_only=True)
        fol = _tool_result(_mcp_call(client, "follow", {"feed": "Alpine Finance"}))
        assert fol["followed"] is True
        assert fol["feed_id"] == "alpine-111111"

        listed_mine = _tool_result(
            _mcp_call(client, "subscription_list", {"followed_only": True})
        )
        assert len(listed_mine["feeds"]) == 1
        assert listed_mine["feeds"][0]["following"] is True
        assert listed_mine["feeds"][0]["paused"] is False

        # 3. search_podcasts annotates library + following status
        fake_hits = [
            {
                "collection_id": "1001",
                "name": "Alpine Finance",
                "artist": "Alpine Media",
                "rss_url": "https://feeds.example.com/alpine.xml",
                "artwork_url": "",
                "genre": "Business",
                "track_count": 50,
            },
            {
                "collection_id": "1002",
                "name": "Harbor Weekly",
                "artist": "Harbor Press",
                "rss_url": "https://feeds.example.com/harbor.xml",
                "artwork_url": "",
                "genre": "Tech",
                "track_count": 20,
            },
        ]
        with patch("podcast_digest_mcp.apple.search_podcasts", AsyncMock(return_value=fake_hits)):
            sr = _tool_result(_mcp_call(client, "search_podcasts", {"query": "finance"}))
        assert sr["count"] == 2
        assert sr["results"][0]["in_library"] is True
        assert sr["results"][0]["following"] is True
        assert sr["results"][1]["in_library"] is False
        assert sr["results"][1]["following"] is False

        # 4. ingest auto-follows for caller on already_subscribed AND new feed, and detects archived one-shot
        rss_xml = b'<?xml version="1.0"?><rss><channel><title>Harbor Weekly</title></channel></rss>'
        with (
            patch("podcast_digest_mcp.routing.classify") as m_cls,
            patch("podcast_digest_mcp.tools.fetch_rss", AsyncMock(return_value=rss_xml)),
        ):
            from podcast_digest_mcp.routing import Classification

            # Bob ingests already-subscribed Alpine Finance -> auto-follows for bob
            m_cls.return_value = Classification("rss", "https://feeds.example.com/alpine.xml", {})
            ing_dup = _tool_result(
                _mcp_call(
                    client,
                    "ingest",
                    {"url": "https://feeds.example.com/alpine.xml"},
                    person="bob",
                )
            )
            assert ing_dup["status"] == "already_subscribed"
            assert ing_dup["following"] is True

            # Bob ingests new Harbor Weekly -> added + auto-followed
            m_cls.return_value = Classification("rss", "https://feeds.example.com/harbor.xml", {})
            ing_new = _tool_result(
                _mcp_call(
                    client,
                    "ingest",
                    {"url": "https://feeds.example.com/harbor.xml"},
                    person="bob",
                )
            )
            assert ing_new["status"] == "added"
            assert ing_new["following"] is True

            # Archived one-shot returns already_archived + history_url
            m_cls.return_value = Classification("audio", archived_audio, {})
            ing_arch = _tool_result(
                _mcp_call(client, "ingest", {"url": archived_audio}, person="alice")
            )
            assert ing_arch["already_archived"] is True
            assert ing_arch["episode"]["guid"] == archived_guid
            assert "briefs.example.com" in ing_arch["history_url"]

        # 5. unfollow removes only alice's follow, leaving bob & shared library intact
        unf = _tool_result(_mcp_call(client, "unfollow", {"feed": "alpine-111111"}, person="alice"))
        assert unf["unfollowed"] is True
        assert unf["was_following"] is True
        assert len(feeds_io.read(feeds_toml).feeds) == 2

        # 6. Non-admin CANNOT call library_remove or subscription_remove
        non_admin_lib = _mcp_call(
            client,
            "library_remove",
            {"name": "Alpine Finance", "confirm": True},
            person="alice",
            groups="podcasts-users",
        )
        assert non_admin_lib["result"]["isError"] is True
        assert "admin privilege required" in non_admin_lib["result"]["content"][0]["text"]

        non_admin_sub = _mcp_call(
            client,
            "subscription_remove",
            {"name": "Alpine Finance"},
            person="alice",
            groups="podcasts-users",
        )
        assert non_admin_sub["result"]["isError"] is True
        assert "admin privilege required" in non_admin_sub["result"]["content"][0]["text"]

        # 7. Admin library_remove confirm=False previews without deleting; confirm=True deletes & cleans follows
        preview_rm = _tool_result(
            _mcp_call(
                client,
                "library_remove",
                {"name": "Alpine Finance", "confirm": False},
                person="admin-user",
                groups="fleet-admins",
            )
        )
        assert preview_rm["confirmed"] is False
        assert preview_rm["removed"] is False
        assert preview_rm["follower_count"] == 1
        assert preview_rm["affected_followers"] == ["bob"]
        assert len(feeds_io.read(feeds_toml).feeds) == 2

        confirm_rm = _tool_result(
            _mcp_call(
                client,
                "library_remove",
                {"name": "Alpine Finance", "confirm": True},
                person="admin-user",
                groups="fleet-admins",
            )
        )
        assert confirm_rm["confirmed"] is True
        assert confirm_rm["removed"] is True
        assert confirm_rm["removed_follows"] == 1
        assert [f.name for f in feeds_io.read(feeds_toml).feeds] == ["Harbor Weekly"]


def test_web_ui_tabs_csrf_admin_fresh_and_spoofed_headers_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_dir = tmp_path / "state"
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'id = "alpine-111111"\n'
        'name = "Alpine Finance"\n'
        'rss_url = "https://feeds.example.com/alpine.xml"\n',
        encoding="utf-8",
    )

    db = Database(data_dir / "state.db")
    db.upsert_feed(url="https://feeds.example.com/alpine.xml", name="Alpine Finance")
    db.insert_episode(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="ep-1",
        title="Winter Markets Outlook",
        published_at="2026-11-28T01:00:00+00:00",
        duration_seconds=1800,
        audio_url="https://cdn.example.com/ep1.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="ep-1",
        status="emailed",
        summary_html="<p>Detailed winter outlook.</p>",
        emailed_at="2026-11-28T05:00:00+00:00",
    )
    db.close()

    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PODCAST_WEB_ENABLED", "true")
    monkeypatch.setenv("PODCAST_WEB_PUBLIC_URL", "https://podcasts.example.com")
    monkeypatch.setenv("PODCAST_WEB_ALLOWED_HOSTS", "podcasts.example.com,testserver")
    monkeypatch.setenv("PODCAST_WEB_ADMIN_GROUP", "fleet-admins")
    monkeypatch.setenv("PODCAST_WEB_BRIEFS_URL", "https://briefs.example.com/")
    monkeypatch.setenv("PODCAST_WEB_HISTORY_URL", "https://briefs.example.com/?view=history")

    current_user: dict = {
        "sub": "sub-alice",
        "person_id": "alice",
        "name": "Alice Reader",
        "groups": ["podcasts-users"],
    }
    session_is_fresh = {"value": True}

    def _ident(_req: Request) -> dict | None:
        return current_user

    def _fresh(_req: Request) -> bool:
        return session_is_fresh["value"]

    _mcp, app = build_app(identity_override=_ident, fresh_override=_fresh)
    origin_hdr = {"Origin": "https://podcasts.example.com"}

    with TestClient(app, base_url="https://podcasts.example.com") as client:
        # 1. All 4 tabs render with strict CSP & Briefs banner
        for tab in ("following", "library", "queue", "search"):
            r = client.get(f"/?tab={tab}")
            assert r.status_code == 200
            assert "default-src 'self'" in r.headers.get("content-security-policy", "")
            assert "briefs.example.com" in r.text

        # Static assets served cleanly
        assert client.get("/connections/assets/app.css").status_code == 200
        assert client.get("/connections/assets/app.js").status_code == 200

        # Episode reader works
        r_ep = client.get("/podcasts/episode?guid=ep-1")
        assert r_ep.status_code == 200
        assert "Winter Markets Outlook" in r_ep.text

        # 2. POST without valid Origin is rejected with 403
        r_bad_origin = client.post(
            "/podcasts/follow",
            data={"feed_id": "alpine-111111"},
            headers={"Origin": "https://evil.example.com"},
        )
        assert r_bad_origin.status_code == 403

        # 3. Follow & unfollow with valid Origin succeed
        r_fol = client.post(
            "/podcasts/follow",
            data={"feed_id": "alpine-111111"},
            headers=origin_hdr,
            follow_redirects=False,
        )
        assert r_fol.status_code == 303
        assert FollowStore(state_dir).followed_ids("alice") == {"alpine-111111"}

        r_unf = client.post(
            "/podcasts/unfollow",
            data={"feed_id": "alpine-111111"},
            headers=origin_hdr,
            follow_redirects=False,
        )
        assert r_unf.status_code == 303
        assert FollowStore(state_dir).followed_ids("alice") == set()

        # 4. Ingest via Web UI adds & auto-follows
        rss_xml = b'<?xml version="1.0"?><rss><channel><title>Nordic Brief</title></channel></rss>'
        with (
            patch("podcast_digest_mcp.routing.classify") as m_cls,
            patch("podcast_digest_mcp.tools.fetch_rss", AsyncMock(return_value=rss_xml)),
        ):
            from podcast_digest_mcp.routing import Classification

            m_cls.return_value = Classification("rss", "https://feeds.example.com/nordic.xml", {})
            r_ing = client.post(
                "/podcasts/ingest",
                data={"url": "https://feeds.example.com/nordic.xml"},
                headers=origin_hdr,
                follow_redirects=False,
            )
        assert r_ing.status_code == 303
        assert len(feeds_io.read(feeds_toml).feeds) == 2

        # 5. CRITICAL SECURITY: spoofed X-Fleet-Groups / X-Fleet-Admin headers are IGNORED on browser routes
        r_spoof = client.post(
            "/podcasts/admin/remove",
            data={"feed_id": "alpine-111111"},
            headers={
                **origin_hdr,
                "X-Fleet-Groups": "fleet-admins",
                "X-Fleet-Admin": "true",
                "X-Fleet-Person": "admin-user",
            },
        )
        assert r_spoof.status_code == 403
        assert len(feeds_io.read(feeds_toml).feeds) == 2

        # 6. Admin with STALE session is blocked by require_fresh (403)
        current_user["groups"] = ["podcasts-users", "fleet-admins"]
        session_is_fresh["value"] = False
        r_stale = client.post(
            "/podcasts/admin/remove",
            data={"feed_id": "alpine-111111"},
            headers=origin_hdr,
        )
        assert r_stale.status_code == 403
        assert len(feeds_io.read(feeds_toml).feeds) == 2

        # 7. Admin with FRESH session deletes successfully
        session_is_fresh["value"] = True
        r_ok_rm = client.post(
            "/podcasts/admin/remove",
            data={"feed_id": "alpine-111111"},
            headers=origin_hdr,
            follow_redirects=False,
        )
        assert r_ok_rm.status_code == 303
        assert [f.name for f in feeds_io.read(feeds_toml).feeds] == ["Nordic Brief"]


def test_trust_admin_header_is_authoritative_over_groups_and_referrer_same_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_dir = tmp_path / "state"
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'id = "alpine-111111"\n'
        'name = "Alpine Finance"\n'
        'rss_url = "https://feeds.example.com/alpine.xml"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PODCAST_WEB_ENABLED", "true")
    monkeypatch.setenv("PODCAST_WEB_PUBLIC_URL", "https://podcasts.example.com")
    monkeypatch.setenv("PODCAST_WEB_ALLOWED_HOSTS", "podcasts.example.com,testserver,localhost")
    monkeypatch.setenv("PODCAST_WEB_ADMIN_GROUP", "fleet-admins")
    monkeypatch.setenv("PODCAST_MCP_TRUST_ADMIN_HEADER", "true")

    def _ident(_req: Request) -> dict | None:
        return {"sub": "u-1", "person_id": "alice", "groups": ["podcasts-users"]}

    _mcp, app = build_app(identity_override=_ident, fresh_override=lambda _r: True)
    with TestClient(app) as client:
        # Even though X-Fleet-Groups includes fleet-admins, X-Fleet-Admin="" keeps caller non-admin
        res = _mcp_call(
            client,
            "library_remove",
            {"name": "Alpine Finance", "confirm": True},
            person="alice",
            groups="podcasts-users,fleet-admins",
            admin_hdr="",
        )
        assert res["result"]["isError"] is True
        assert "admin privilege required" in res["result"]["content"][0]["text"]

        # Browser HTML uses Referrer-Policy: same-origin so form POSTs send Origin header
        home = client.get("/")
        assert home.status_code == 200
        assert home.headers.get("referrer-policy") == "same-origin"


def test_web_ui_clean_cards_completed_oneoffs_and_formatted_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_dir = tmp_path / "state"
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'id = "alpine-111111"\n'
        'name = "Alpine Finance"\n'
        'rss_url = "https://feeds.example.com/alpine.xml"\n'
        'min_minutes = 15\n\n'
        '[[feeds]]\n'
        'id = "done-oneoff-1"\n'
        'name = "Finished Clip"\n'
        'audio_url = "https://cdn.example.com/done.mp3"\n',
        encoding="utf-8",
    )

    import hashlib

    done_guid = f"audio:{hashlib.sha1(b'https://cdn.example.com/done.mp3').hexdigest()[:16]}"
    db = Database(data_dir / "state.db")
    db.upsert_feed(url="https://feeds.example.com/alpine.xml", name="Alpine Finance")
    db.insert_episode(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="ep-1",
        title="Winter Markets Outlook",
        published_at="2026-11-28T01:00:00+00:00",
        duration_seconds=3720,
        audio_url="https://cdn.example.com/ep1.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="ep-1",
        status="emailed",
        summary_html="<h2>Key Points</h2><p>Detailed outlook.</p><script>alert(1)</script>",
        emailed_at="2026-11-28T05:00:00+00:00",
    )
    db.insert_episode(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="ep-fail",
        title="Broken Download",
        published_at="2026-11-27T01:00:00+00:00",
        duration_seconds=1800,
        audio_url="https://cdn.example.com/fail.mp3",
    )
    for _ in range(5):
        db.mark_failed(
            feed_url="https://feeds.example.com/alpine.xml",
            guid="ep-fail",
            error="RuntimeError: too many redirects",
        )
    db.upsert_feed(url="https://cdn.example.com/done.mp3", name="Finished Clip")
    db.insert_episode(
        feed_url="https://cdn.example.com/done.mp3",
        guid=done_guid,
        title="Finished Clip",
        published_at="2026-11-26T01:00:00+00:00",
        duration_seconds=1200,
        audio_url="https://cdn.example.com/done.mp3",
    )
    db.set_status(
        feed_url="https://cdn.example.com/done.mp3",
        guid=done_guid,
        status="emailed",
        summary_html="<p>Done.</p>",
        emailed_at="2026-11-26T02:00:00+00:00",
    )
    db.close()

    fs = FollowStore(state_dir)
    fs.follow("alice", "alpine-111111")
    fs.follow("bob", "alpine-111111")

    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PODCAST_WEB_ENABLED", "true")
    monkeypatch.setenv("PODCAST_WEB_PUBLIC_URL", "https://podcasts.example.com")
    monkeypatch.setenv("PODCAST_WEB_ALLOWED_HOSTS", "podcasts.example.com,testserver")
    monkeypatch.setenv("PODCAST_WEB_ADMIN_GROUP", "fleet-admins")
    monkeypatch.setenv("PODCAST_WEB_BRIEFS_URL", "https://briefs.example.com/")

    def _ident(_req: Request) -> dict | None:
        return {
            "sub": "u-alice",
            "person_id": "alice",
            "name": "Alice",
            "groups": ["podcasts-users", "fleet-admins"],
        }

    _mcp, app = build_app(identity_override=_ident, fresh_override=lambda _r: True)
    with TestClient(app, base_url="https://podcasts.example.com") as client:
        # 1. Following card omits "2 followers ·" and "min 15m", puts admin Remove in overflow confirm
        r_fol = client.get("/?tab=following")
        assert r_fol.status_code == 200
        assert "2 followers ·" not in r_fol.text
        assert "min 15m" not in r_fol.text
        assert "card-menu" in r_fol.text
        assert "all 2 followers" in r_fol.text
        assert 'action="/podcasts/admin/remove"' in r_fol.text
        assert 'id="library-filter"' in r_fol.text

        # 2. Queue hides completed one-off in <details> and surfaces failed episode error + recent delivered
        r_q = client.get("/?tab=queue")
        assert r_q.status_code == 200
        assert "Completed one-shots (1)" in r_q.text
        assert "too many redirects" in r_q.text
        assert ">Failed<" in r_q.text
        assert "<b>0</b>Queued" in r_q.text
        assert "<b>1</b>Failed" in r_q.text
        assert "Recently delivered" in r_q.text
        assert "Winter Markets Outlook" in r_q.text

        # 3. Search tab shows show dropdown and recent episodes when q is empty
        r_s = client.get("/?tab=search&feed=Alpine+Finance")
        assert r_s.status_code == 200
        assert "Recent episodes · Alpine Finance" in r_s.text
        assert "Winter Markets Outlook" in r_s.text

        # 4. Episode reader renders sanitized summary HTML (no <script>) and preserves back link
        r_ep = client.get("/podcasts/episode?guid=ep-1&back_q=winter&back_feed=Alpine+Finance")
        assert r_ep.status_code == 200
        assert "<h2>Key Points</h2><p>Detailed outlook.</p>" in r_ep.text
        assert "<script>" not in r_ep.text
        assert "Nov 28, 2026" in r_ep.text
        assert "1h 2m" in r_ep.text
        assert "q=winter" in r_ep.text

        # 5. Follow/Unfollow preserves next_tab on form redirect
        r_unf = client.post(
            "/podcasts/unfollow",
            data={"feed_id": "alpine-111111", "next_tab": "library"},
            headers={"Origin": "https://podcasts.example.com"},
            follow_redirects=False,
        )
        assert r_unf.status_code == 303
        assert "tab=library" in r_unf.headers["location"]


def test_oneoff_identity_isolation_and_completed_oneoff_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One-shots sharing a recurring show's name must not bleed URLs, health, or followers,
    and completed one-shots render as episode cards with real state.db titles sorted newest-first."""
    from podcast_digest_mcp import archive
    from podcast_digest_mcp.feeds_io import read as read_feeds

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_dir = tmp_path / "state"
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'id = "rec-conf"\n'
        'name = "Conference Talks"\n'
        'youtube = "UC1111111111111111111111"\n\n'
        '[[feeds]]\n'
        'id = "oneoff-june"\n'
        'name = "Conference Talks"\n'
        'youtube_video = "https://www.youtube.com/watch?v=vidSample01"\n\n'
        '[[feeds]]\n'
        'id = "oneoff-rawurl"\n'
        'name = "https://youtu.be/vidSample02?si=tracking123"\n'
        'youtube_video = "https://youtu.be/vidSample02"\n',
        encoding="utf-8",
    )

    rec_url = "https://www.youtube.com/feeds/videos.xml?channel_id=UC1111111111111111111111"
    june_url = "https://www.youtube.com/watch?v=vidSample01"
    july_url = "https://www.youtube.com/watch?v=vidSample02"

    db = Database(data_dir / "state.db")
    db.upsert_feed(url=rec_url, name="Conference Talks")
    db.set_resolved_url("Conference Talks", "UC1111111111111111111111", rec_url)
    db.insert_episode(
        feed_url=rec_url,
        guid="yt:video:NEWCHAN0001",
        title="Fresh Channel Episode",
        published_at="2026-11-25T00:00:00+00:00",
        duration_seconds=1800,
        audio_url="https://www.youtube.com/watch?v=NEWCHAN0001",
    )
    db.set_status(
        feed_url=rec_url,
        guid="yt:video:NEWCHAN0001",
        status="emailed",
        summary_html="<p>Channel ep</p>",
        emailed_at="2026-11-25T00:48:56+00:00",
    )

    # June one-shot with same name as recurring show + a stale feed error
    db.upsert_feed(url=june_url, name="Conference Talks")
    db.mark_feed_polled(june_url, error="transient one-shot error")
    db.insert_episode(
        feed_url=june_url,
        guid="yt:video:vidSample01",
        title="Quarterly Outlook Discussion",
        published_at="2026-06-11T00:00:00+00:00",
        duration_seconds=1816,
        audio_url=june_url,
    )
    db.set_status(
        feed_url=june_url,
        guid="yt:video:vidSample01",
        status="emailed",
        summary_html="<p>Outlook summary</p>",
        emailed_at="2026-06-17T14:53:33+00:00",
    )

    # July one-shot whose feeds.toml name fell back to a raw tracking URL
    db.upsert_feed(url=july_url, name="https://youtu.be/vidSample02?si=tracking123")
    db.insert_episode(
        feed_url=july_url,
        guid="yt:video:vidSample02",
        title="Systems Design Primer",
        published_at="2026-06-26T00:00:00+00:00",
        duration_seconds=1200,
        audio_url=july_url,
    )
    db.set_status(
        feed_url=july_url,
        guid="yt:video:vidSample02",
        status="emailed",
        summary_html="<p>Harness summary</p>",
        emailed_at="2026-07-12T00:59:08+00:00",
    )
    db.close()

    doc = read_feeds(feeds_toml)
    url_map = archive.resolve_feed_urls(data_dir, doc.feeds)
    health = archive.feed_health_map(data_dir, doc.feeds)

    # 1. Bidirectional isolation: recurring != oneoff URLs, timestamps, or errors
    assert url_map["rec-conf"] == {rec_url}
    assert url_map["oneoff-june"] == {june_url}
    assert url_map["oneoff-rawurl"] == {july_url}
    assert health["rec-conf"]["last_episode_at"] == "2026-11-25T00:48:56+00:00"
    assert health["rec-conf"]["last_error"] is None
    assert health["oneoff-june"]["last_episode_at"] == "2026-06-17T14:53:33+00:00"
    assert health["oneoff-rawurl"]["last_episode_at"] == "2026-07-12T00:59:08+00:00"

    # 2. Follower isolation: /api/episodes/followers must not fan out a one-shot to recurring followers
    fs = FollowStore(state_dir)
    fs.follow("alice", "rec-conf")
    fs.follow("bob", "rec-conf")
    fs.follow("carol", "oneoff-june", is_oneoff=True, feed_url=june_url)

    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PODCAST_WEB_ENABLED", "true")
    monkeypatch.setenv("PODCAST_WEB_PUBLIC_URL", "https://podcasts.example.com")
    monkeypatch.setenv("PODCAST_WEB_ALLOWED_HOSTS", "podcasts.example.com,testserver")
    monkeypatch.setenv("PODCAST_WEB_ADMIN_GROUP", "fleet-admins")
    monkeypatch.setenv("PODCAST_WEB_BRIEFS_URL", "https://briefs.example.com/")

    def _ident(_req: Request) -> dict | None:
        return {
            "sub": "u-alice",
            "person_id": "alice",
            "name": "Alice",
            "groups": ["podcasts-users", "fleet-admins"],
        }

    _mcp, app = build_app(identity_override=_ident, fresh_override=lambda _r: True)
    with TestClient(app, base_url="https://podcasts.example.com") as client:
        # One-shot video named "Conference Talks" -> only Carol, NOT Alice/Bob
        r_oneoff = client.post(
            "/api/episodes/followers",
            json={"feed_url": june_url, "show": "Conference Talks"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert r_oneoff.status_code == 200
        assert r_oneoff.json()["followers"] == ["carol"]

        # Unfollowed one-shot video named "Conference Talks" -> empty, NOT Alice/Bob
        r_unfollowed = client.post(
            "/api/episodes/followers",
            json={"feed_url": "https://www.youtube.com/watch?v=vidSample03", "show": "Conference Talks"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert r_unfollowed.status_code == 200
        assert r_unfollowed.json()["followers"] == []

        # Recurring channel episode -> Alice and Bob, NOT Carol
        r_rec = client.post(
            "/api/episodes/followers",
            json={"feed_url": rec_url, "show": "Conference Talks"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert r_rec.status_code == 200
        assert r_rec.json()["followers"] == ["alice", "bob"]

        # 3. Completed one-shots UI: real titles linked to episode reader, newest-first, no raw URL or "Latest episode"
        r_q = client.get("/?tab=queue")
        assert r_q.status_code == 200
        body = r_q.text
        details_start = body.index("Completed one-shots (2)")
        details_html = body[details_start:]
        assert "Quarterly Outlook Discussion" in details_html
        assert "Systems Design Primer" in details_html
        assert "/podcasts/episode?guid=yt%3Avideo%3AvidSample01" in details_html
        assert "/podcasts/episode?guid=yt%3Avideo%3AvidSample02" in details_html
        assert "https://youtu.be/vidSample02" not in details_html
        assert "Latest episode" not in details_html
        assert "delivered " in details_html
        # Newest-delivered (July) appears before older (June)
        assert details_html.index("Systems Design Primer") < details_html.index(
            "Quarterly Outlook Discussion"
        )


def test_automatic_browser_entry_preserves_tab_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(tmp_path / "feeds.toml"))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PODCAST_WEB_ENABLED", "true")
    monkeypatch.setenv("PODCAST_WEB_PUBLIC_URL", "https://podcasts.example.com")
    monkeypatch.setenv("PODCAST_WEB_OIDC_ISSUER", "https://id.example.com")
    monkeypatch.setenv("PODCAST_WEB_OIDC_CLIENT_ID", "podcasts")
    monkeypatch.setenv("PODCAST_WEB_OIDC_GROUP", "podcasts")
    _, app = build_app()
    with TestClient(app, base_url="https://podcasts.example.com", follow_redirects=False) as client:
        login = "/connections/login?automatic=1"
        assert client.get("/?tab=library&q=private").headers["location"] == login + "&next=/%3Ftab%3Dlibrary"
        assert client.get("/?tab=unknown").headers["location"] == login
        assert client.post("/podcasts/follow").status_code == 403
        for response in (
            client.post("/podcasts/follow", headers={"Origin": "https://podcasts.example.com"}),
            client.get("/podcasts/episode?guid=private"),
        ):
            assert response.status_code == 401
            assert "location" not in response.headers
            assert "no-store" in response.headers["cache-control"]
            assert "Your sign-in has ended" in response.text
            assert "private" not in response.text
