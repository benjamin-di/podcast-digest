"""A multi-hour episode is processed last, so it delays no other show."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from podcast_digest import pipeline
from podcast_digest.config import Feed, FeedsFile
from podcast_digest.pipeline import run_tick

from .conftest import FAKE_MP3, FakeMailer

INTERVIEWS = "https://feeds.example.com/interviews"
DAILY = "https://feeds.example.com/daily"


def _rss(items: dict[str, int]) -> bytes:
    now = datetime.now(UTC)
    body = "".join(
        f"<item><title>Title {guid}</title><guid isPermaLink='false'>{guid}</guid>"
        f"<pubDate>{now - timedelta(hours=i + 1):%a, %d %b %Y %H:%M:%S} +0000</pubDate>"
        f"<enclosure url='https://cdn.example.com/{guid}.mp3' type='audio/mpeg'/>"
        f"<itunes:duration>{seconds}</itunes:duration></item>"
        for i, (guid, seconds) in enumerate(items.items())
    )
    return (
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
        f"<channel><title>Show</title>{body}</channel></rss>"
    ).encode()


@pytest.fixture
def tick(settings, db, mock_llm, mock_transcribe, mock_http, monkeypatch):
    monkeypatch.setattr(pipeline, "find_content_match", lambda *_a: None)
    mock_http.get(url__startswith="https://cdn.example.com/").mock(
        return_value=httpx.Response(200, content=FAKE_MP3, headers={"content-type": "audio/mpeg"}),
    )

    async def run(interviews: dict[str, int], daily: dict[str, int], **feeds):
        mock_http.get(INTERVIEWS).mock(return_value=httpx.Response(200, content=_rss(interviews)))
        mock_http.get(DAILY).mock(return_value=httpx.Response(200, content=_rss(daily)))
        mailer = FakeMailer()
        stats = await run_tick(
            settings=settings, db=db, mailer=mailer, dry_run=False,
            feeds_file=FeedsFile(recipient="reader@example.com", feeds=[
                Feed(name="Interviews", rss_url=INTERVIEWS),
                Feed(name="Daily", rss_url=DAILY),
            ], **feeds),
        )
        return [s["subject"].split("Title ")[1].split(" ")[0] for s in mailer.sent], stats

    return run


async def test_long_episodes_wait_for_every_other_show_shortest_first(tick):
    await tick({"seen": 1800}, {"seen-too": 1800})
    sent, stats = await tick(
        {"six-hours": 6 * 3600, "short": 1800, "three-hours": 3 * 3600, "seen": 1800},
        {"news": 1800, "seen-too": 1800},
    )
    assert sent == ["short", "news", "three-hours", "six-hours"]
    assert stats["emailed"] == 4
    assert (await tick({"six-hours": 6 * 3600}, {"news": 1800}))[0] == []


async def test_a_failing_long_episode_is_counted_and_retried(tick, db, monkeypatch):
    await tick({"seen": 1800}, {"seen-too": 1800})
    feeds = {"six-hours": 6 * 3600, "three-hours": 3 * 3600}, {"news": 1800}
    working = pipeline.transcribe

    async def out_of_memory(audio_path, **kw):
        if "three-hours" in str(kw["basename"]):
            raise RuntimeError("out of memory")
        return await working(audio_path, **kw)

    monkeypatch.setattr(pipeline, "transcribe", out_of_memory)
    sent, stats = await tick(*feeds)
    assert sent == ["news", "six-hours"]
    assert stats["failed"] == 1

    monkeypatch.setattr(pipeline, "transcribe", working)
    assert (await tick(*feeds))[0] == ["three-hours"]


SHARED = "0b5a5f0e-6c1d-4d3e-9a51-1f2e3d4c5b6a"


async def test_a_waiting_shared_episode_takes_no_place_in_the_other_feed(tick, settings, db, tmp_path):
    settings.PODCAST_DIGEST_EMITTED_LOG = str(tmp_path / "emitted.tsv")
    await tick({"seen": 1800}, {"seen-too": 1800})
    feeds = {SHARED: 3 * 3600, "seen": 1800}, {SHARED: 3 * 3600, "news": 1800, "seen-too": 1800}
    sent, _ = await tick(*feeds, max_new_per_tick=1)
    assert sent == ["news", SHARED]
    assert (await tick(*feeds, max_new_per_tick=1))[0] == []
    assert db.get_episode(DAILY, SHARED) is None


async def test_a_database_error_in_one_long_episode_does_not_end_the_tick(tick, db, monkeypatch):
    await tick({"seen": 1800}, {"seen-too": 1800})
    working, mark_failed = pipeline.transcribe, db.mark_failed

    async def broken(audio_path, **kw):
        if "three-hours" in str(kw["basename"]):
            raise RuntimeError("out of memory")
        return await working(audio_path, **kw)

    def locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pipeline, "transcribe", broken)
    monkeypatch.setattr(db, "mark_failed", locked)
    feeds = {"six-hours": 6 * 3600, "three-hours": 3 * 3600}, {"news": 1800}
    sent, stats = await tick(*feeds)
    assert sent == ["news", "six-hours"]
    assert stats["feed_failed"] == 1

    monkeypatch.setattr(pipeline, "transcribe", working)
    monkeypatch.setattr(db, "mark_failed", mark_failed)
    assert (await tick(*feeds))[0] == ["three-hours"]
