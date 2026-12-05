"""Tests for stable feed IDs, FollowStore, 0-follower engine pause, and follow HTTP APIs."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from podcast_digest.config import Feed, FeedsFile, Settings, load_feeds
from podcast_digest.db import Database
from podcast_digest.feeds import EpisodeMeta
from podcast_digest.pipeline import run_tick
from podcast_digest_mcp import feeds_io
from podcast_digest_mcp.follows import FollowStore
from podcast_digest_mcp.server import build_app

from .conftest import FakeMailer


def test_legacy_feed_id_backfill_and_persistence(tmp_path: Path) -> None:
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'name = "Alpine Finance Hour"\n'
        'rss_url = "https://feeds.example.com/alpine.xml"\n',
        encoding="utf-8",
    )
    doc1 = feeds_io.read(feeds_toml)
    fallback_id = doc1.feeds[0].effective_id
    assert fallback_id.startswith("f-")

    doc2 = feeds_io.backfill_feed_ids(feeds_toml)
    assert doc2.feeds[0].id == fallback_id
    assert doc2.feeds[0].effective_id == fallback_id

    # Model validation still succeeds and preserves the backfilled id
    loaded = load_feeds(feeds_toml)
    assert loaded.feeds[0].id == fallback_id
    assert loaded.feeds[0].effective_id == fallback_id


def test_follow_store_persistence_seed_active_export_and_cascade(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    feeds = [
        feeds_io.FeedEntry(
            id="alpine-111111",
            name="Alpine Finance Hour",
            rss_url="https://feeds.example.com/alpine.xml",
            search=None,
            youtube=None,
            youtube_video=None,
            audio_url=None,
            min_minutes=None,
        ),
        feeds_io.FeedEntry(
            id="nordic-222222",
            name="Nordic Signal Weekly",
            rss_url="https://feeds.example.com/nordic.xml",
            search=None,
            youtube=None,
            youtube_video=None,
            audio_url=None,
            min_minutes=None,
        ),
        feeds_io.FeedEntry(
            id="clip-333333",
            name="One-off Clip",
            rss_url=None,
            search=None,
            youtube=None,
            youtube_video=None,
            audio_url="https://cdn.example.com/clip.mp3",
            min_minutes=None,
        ),
    ]

    store = FollowStore(state_dir)
    # Initial seed only seeds recurring feeds, and is idempotent
    assert store.seed_initial(feeds, ["alice", "bob"]) is True
    assert store.seed_initial(feeds, ["charlie"]) is False
    assert store.followed_ids("alice") == {"alpine-111111", "nordic-222222"}
    assert store.followed_ids("bob") == {"alpine-111111", "nordic-222222"}
    assert store.followed_ids("charlie") == set()

    # Unfollow bob from nordic, then alice from nordic -> active_feed_ids drops nordic
    assert store.unfollow("bob", "nordic-222222") is True
    assert store.follower_counts() == {"alpine-111111": 2, "nordic-222222": 1}
    assert store.unfollow("alice", "nordic-222222") is True
    assert store.follower_counts() == {"alpine-111111": 2}

    active_json = json.loads((state_dir / "active_feed_ids.json").read_text(encoding="utf-8"))
    assert active_json["enabled"] is True
    assert active_json["active_feed_ids"] == ["alpine-111111"]

    # Reopen from disk to verify persistence
    reopened = FollowStore(state_dir)
    assert reopened.followed_ids("alice") == {"alpine-111111"}
    assert reopened.followers_for_feed("alpine-111111") == ["alice", "bob"]

    # Cascade delete
    deleted = reopened.remove_feed_follows("alpine-111111")
    assert deleted == 2
    assert reopened.followers_for_feed("alpine-111111") == []
    active_after = json.loads((state_dir / "active_feed_ids.json").read_text(encoding="utf-8"))
    assert active_after["active_feed_ids"] == []


async def test_pipeline_pauses_zero_follower_recurring_feed_and_resumes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = tmp_path / "state"
    store = FollowStore(state_dir)
    active_file = store.export_active_feeds()

    db = Database(tmp_path / "state.db")
    settings = Settings(
        PODCAST_DIGEST_DATA_DIR=tmp_path,
        PODCAST_DIGEST_ACTIVE_FEEDS_FILE=active_file,
        PODCAST_DIGEST_MAILER="none",
    )
    recurring_feed = Feed(
        id="harbor-aaaaaa",
        name="Harbor Tech Review",
        rss_url="https://feeds.example.com/harbor.xml",
    )
    feeds_file = FeedsFile(recipient="reader@example.com", feeds=[recurring_feed])

    discover_mock = AsyncMock(
        return_value=(
            "https://feeds.example.com/harbor.xml",
            None,
            [
                EpisodeMeta(
                    guid="ep-1",
                    title="Episode One",
                    published_at="2026-11-28T00:00:00+00:00",
                    duration_seconds=1800,
                    audio_url="https://cdn.example.com/ep1.mp3",
                    audio_type="audio/mpeg",
                    description="Episode one description.",
                )
            ],
        )
    )

    # 0 followers -> skipped without polling
    with caplog.at_level(logging.INFO), patch(
        "podcast_digest.pipeline._discover_episodes", discover_mock
    ):
        stats_paused = await run_tick(
            settings=settings,
            feeds_file=feeds_file,
            db=db,
            mailer=FakeMailer(),
            dry_run=True,
        )
    assert stats_paused["feeds"] == 0
    assert stats_paused.get("paused_feeds") == 1
    assert discover_mock.await_count == 0
    assert any("feed.paused_no_followers" in rec.getMessage() for rec in caplog.records)

    # Now alice follows the feed -> immediately resumes polling
    store.follow("alice", "harbor-aaaaaa")
    with patch("podcast_digest.pipeline._discover_episodes", discover_mock):
        stats_resumed = await run_tick(
            settings=settings,
            feeds_file=feeds_file,
            db=db,
            mailer=FakeMailer(),
            dry_run=True,
        )
    assert stats_resumed["feeds"] == 1
    assert stats_resumed.get("paused_feeds", 0) == 0
    assert discover_mock.await_count == 1
    db.close()


def test_recent_episodes_followed_by_sql_before_limit_and_follow_apis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_dir = tmp_path / "state"
    feeds_toml = tmp_path / "feeds.toml"
    feeds_toml.write_text(
        'recipient = "reader@example.com"\n\n'
        '[[feeds]]\n'
        'id = "noise-111111"\n'
        'name = "Noise Daily"\n'
        'rss_url = "https://feeds.example.com/noise.xml"\n\n'
        '[[feeds]]\n'
        'id = "alpine-222222"\n'
        'name = "Alpine Finance"\n'
        'rss_url = "https://feeds.example.com/alpine.xml"\n\n'
        '[[feeds]]\n'
        'id = "alpine-extra-333333"\n'
        'name = "Alpine Finance Extra"\n'
        'rss_url = "https://feeds.example.com/alpine-extra.xml"\n',
        encoding="utf-8",
    )

    db = Database(data_dir / "state.db")
    db.upsert_feed(url="https://feeds.example.com/noise.xml", name="Noise Daily")
    db.upsert_feed(url="https://feeds.example.com/alpine.xml", name="Alpine Finance")
    db.upsert_feed(url="https://feeds.example.com/alpine-extra.xml", name="Alpine Finance Extra")

    # Insert 230 newer episodes on the UNFOLLOWED "Noise Daily" feed
    for i in range(230):
        guid = f"noise-{i:03d}"
        ts = f"2026-11-28T{10 + (i // 60):02d}:{i % 60:02d}:00+00:00"
        db.insert_episode(
            feed_url="https://feeds.example.com/noise.xml",
            guid=guid,
            title=f"Noise Episode {i}",
            published_at=ts,
            duration_seconds=1200,
            audio_url=f"https://cdn.example.com/noise-{i}.mp3",
        )
        db.set_status(
            feed_url="https://feeds.example.com/noise.xml",
            guid=guid,
            status="emailed",
            summary_html=f"<p>Noise summary {i}.</p>",
            emailed_at=ts,
        )

    # Insert 1 OLDER episode on "Alpine Finance" (would be truncated if filtered after LIMIT 200!)
    db.insert_episode(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="alpine-ep-1",
        title="Alpine Special",
        published_at="2026-11-27T01:00:00+00:00",
        duration_seconds=1800,
        audio_url="https://cdn.example.com/alpine-1.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example.com/alpine.xml",
        guid="alpine-ep-1",
        status="emailed",
        summary_html="<p>Key alpine insights.</p>",
        emailed_at="2026-11-27T02:00:00+00:00",
    )

    # Insert 1 episode on "Alpine Finance Extra" to verify exact_shows doesn't substring-match it
    db.insert_episode(
        feed_url="https://feeds.example.com/alpine-extra.xml",
        guid="alpine-extra-1",
        title="Extra Episode",
        published_at="2026-11-28T23:00:00+00:00",
        duration_seconds=1500,
        audio_url="https://cdn.example.com/alpine-extra-1.mp3",
    )
    db.set_status(
        feed_url="https://feeds.example.com/alpine-extra.xml",
        guid="alpine-extra-1",
        status="emailed",
        summary_html="<p>Extra insights.</p>",
        emailed_at="2026-11-28T23:30:00+00:00",
    )
    db.close()

    store = FollowStore(state_dir)
    store.follow("alice", "alpine-222222")

    token = "t" * 40
    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", token)
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(feeds_toml))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PODCAST_MCP_STATE_DIR", str(state_dir))

    _mcp, app = build_app()
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {token}"}

    # 1. followed_by returns the older followed episode despite >200 newer unfollowed episodes
    r = client.post(
        "/api/episodes/recent",
        headers=hdr,
        json={"from_date": "2026-11-27", "followed_by": "alice"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert [e["guid"] for e in body["episodes"]] == ["alpine-ep-1"]
    assert body["followed_count"] == 1
    assert body["total_library_count"] == 3
    assert body["follow_fingerprint"] != "empty"

    # Unfollowing alice returns 0 episodes and "empty" fingerprint
    r_bob = client.post(
        "/api/episodes/recent",
        headers=hdr,
        json={"from_date": "2026-11-27", "followed_by": "bob"},
    )
    assert r_bob.status_code == 200
    assert r_bob.json()["episodes"] == []
    assert r_bob.json()["follow_fingerprint"] == "empty"

    # 2. exact_shows matches "alpine finance" exactly, NOT "Alpine Finance Extra"
    r_exact = client.post(
        "/api/episodes/recent",
        headers=hdr,
        json={"from_date": "2026-11-27", "exact_shows": ["alpine finance"]},
    )
    assert r_exact.status_code == 200
    assert [e["guid"] for e in r_exact.json()["episodes"]] == ["alpine-ep-1"]

    # 3. /api/episodes/followers resolves followers for recurring feed
    r_fol = client.post(
        "/api/episodes/followers",
        headers=hdr,
        json={"feed_url": "https://feeds.example.com/alpine.xml", "show": "Alpine Finance"},
    )
    assert r_fol.status_code == 200
    fol_data = r_fol.json()
    assert fol_data["ok"] is True
    assert fol_data["followers"] == ["alice"]
    assert fol_data["matched_feed_id"] == "alpine-222222"

    # 4. /api/follows/summary
    r_sum = client.get("/api/follows/summary?person_id=alice", headers=hdr)
    assert r_sum.status_code == 200
    sum_data = r_sum.json()
    assert sum_data["ok"] is True
    assert sum_data["follows_enabled"] is True
    assert sum_data["total_library"] == 3
    assert sum_data["by_person"]["alice"]["followed_count"] == 1
    assert sum_data["by_person"]["alice"]["feed_ids"] == ["alpine-222222"]
