"""Starred shows: which followed shows send one email per episode."""
from __future__ import annotations

import sqlite3

import pytest
from starlette.testclient import TestClient

from podcast_digest_mcp.follows import FollowStore
from podcast_digest_mcp.server import build_app

TOKEN = "test-token"
ORIGIN = "https://podcasts.example.com"
FEEDS = """
recipient = "reader@example.com"
[[feeds]]
id = "f-daily"
name = "Daily Show"
rss_url = "https://feeds.example.com/daily.xml"
[[feeds]]
id = "f-weekly"
name = "Weekly Show"
rss_url = "https://feeds.example.com/weekly.xml"
[[feeds]]
id = "f-once"
name = "Weekly Show"
youtube_video = "https://www.youtube.com/watch?v=vidSample01"
"""


@pytest.fixture
def store(tmp_path):
    return FollowStore(tmp_path / "state")


@pytest.fixture
def client(tmp_path, store, monkeypatch):
    feeds = tmp_path / "feeds.toml"
    feeds.write_text(FEEDS)
    for key, value in {
        "PODCAST_MCP_BEARER_TOKEN": TOKEN, "PODCAST_DIGEST_CONFIG": feeds,
        "PODCAST_DIGEST_DATA_DIR": tmp_path / "data", "PODCAST_MCP_STATE_DIR": store.state_dir,
        "PODCAST_WEB_ENABLED": "true", "PODCAST_WEB_PUBLIC_URL": ORIGIN,
        "PODCAST_WEB_ALLOWED_HOSTS": "podcasts.example.com",
    }.items():
        monkeypatch.setenv(key, str(value))
    person = {"sub": "u-ana", "person_id": "ana", "name": "Ana", "groups": []}
    _mcp, app = build_app(identity_override=lambda _r: person, fresh_override=lambda _r: True)
    with TestClient(app, base_url=ORIGIN) as c:
        yield c


def _email_followers(client, feed_url, show="Daily Show"):
    r = client.post("/api/episodes/followers", json={"feed_url": feed_url, "show": show},
                    headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    return r.json()["all_followers"], r.json()["followers"]


DAILY, WEEKLY = "https://feeds.example.com/daily.xml", "https://feeds.example.com/weekly.xml"


def test_first_star_narrows_that_persons_episode_emails_only(client, store):
    for person in ("ana", "bo"):
        store.follow(person, "f-daily")
        store.follow(person, "f-weekly")
    assert _email_followers(client, DAILY) == (["ana", "bo"], ["ana", "bo"])

    assert store.set_starred("ana", "f-weekly", True)
    assert _email_followers(client, DAILY) == (["ana", "bo"], ["bo"])
    assert _email_followers(client, WEEKLY, "Weekly Show") == (["ana", "bo"], ["ana", "bo"])

    assert store.set_starred("ana", "f-weekly", False)
    assert _email_followers(client, DAILY) == (["ana", "bo"], ["ana", "bo"])


def test_requested_one_shot_is_sent_whatever_is_starred(client, store):
    url = "https://www.youtube.com/watch?v=vidSample01"
    store.follow("ana", "f-daily")
    store.set_starred("ana", "f-daily", True)
    store.follow("ana", "f-once", is_oneoff=True, feed_url=url)
    assert _email_followers(client, url, "Weekly Show") == (["ana"], ["ana"])


def test_unfollowing_a_starred_show_drops_its_star(store):
    store.follow("ana", "f-daily")
    store.set_starred("ana", "f-daily", True)
    store.unfollow("ana", "f-daily")
    store.follow("ana", "f-daily")
    assert store.starred_ids("ana") == set()
    assert not store.set_starred("ana", "f-unknown", True)


def test_existing_follow_database_gains_stars_and_stays_readable_by_the_old_version(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "follows.db") as conn:
        conn.execute(
            "CREATE TABLE user_follows (person_id TEXT NOT NULL, feed_id TEXT NOT NULL, "
            "is_oneoff INTEGER NOT NULL DEFAULT 0, feed_url TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL, PRIMARY KEY (person_id, feed_id))"
        )
        conn.execute("INSERT INTO user_follows VALUES ('ana', 'f-daily', 0, '', '2026-01-01')")
    store = FollowStore(state)
    assert store.set_starred("ana", "f-daily", True)
    FollowStore(state)  # reopening migrates nothing twice
    with sqlite3.connect(state / "follows.db") as conn:  # the old version's insert
        conn.execute("INSERT INTO user_follows (person_id, feed_id, is_oneoff, feed_url, created_at) "
                     "VALUES ('bo', 'f-daily', 0, '', '2026-01-01')")
    assert store.wanting_episode_email({"ana", "bo"}, {"f-weekly"}) == {"bo"}


def test_star_button_on_the_following_page(client, store):
    store.follow("ana", "f-daily")
    assert "Too many emails?" in client.get("/?tab=following").text

    r = client.post("/podcasts/star", data={"feed_id": "f-daily", "starred": "1"},
                    headers={"Origin": ORIGIN})
    assert "only from your 1 starred show" in r.text
    assert 'aria-pressed="true"' in r.text and 'name="starred" value="0"' in r.text
    assert store.starred_ids("ana") == {"f-daily"}

    r = client.post("/podcasts/star", data={"feed_id": "f-weekly", "starred": "1"},
                    headers={"Origin": ORIGIN})
    assert "Follow the show first" in r.text
    r = client.post("/podcasts/star", data={"feed_id": "f-daily", "starred": "0"},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and store.starred_ids("ana") == {"f-daily"}
