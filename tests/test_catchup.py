"""Which unseen episodes of a known feed are new, and which are back catalogue.

A feed's publish dates decide, so a show that publishes several episodes between
polls, or a week without polling, loses nothing — while the archive of a feed
seen for the first time, or followed again after months, still never floods.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from podcast_digest import pipeline, youtube
from podcast_digest.config import Feed, FeedsFile
from podcast_digest.feeds import EpisodeMeta
from podcast_digest.pipeline import run_tick
from podcast_digest_mcp import archive

from .conftest import FAKE_MP3, FEED_URL, FakeMailer

NOW = datetime.now(UTC).replace(microsecond=0)


def _rss(episodes: list[tuple[str, datetime | None]]) -> bytes:
    items = "".join(
        f"<item><title>Title {guid}</title><guid isPermaLink='false'>{guid}</guid>"
        + (f"<pubDate>{when:%a, %d %b %Y %H:%M:%S} +0000</pubDate>" if when else "")
        + f"<enclosure url='https://cdn.example.com/{guid}.mp3' type='audio/mpeg'/>"
        "<itunes:duration>1800</itunes:duration></item>"
        for guid, when in episodes
    )
    return (
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
        f"<channel><title>Daily Show</title>{items}</channel></rss>"
    ).encode()


@pytest.fixture
def tick(settings, db, mock_llm, mock_transcribe, mock_http, monkeypatch):
    """Run one tick against a feed holding the given episodes; returns titles sent."""
    # The fake transcriber returns the same text for every episode.
    monkeypatch.setattr(pipeline, "find_content_match", lambda *_a: None)
    mock_http.get(url__startswith="https://cdn.example.com/").mock(
        return_value=httpx.Response(200, content=FAKE_MP3, headers={"content-type": "audio/mpeg"}),
    )

    async def run(episodes, **feeds):
        mock_http.get(FEED_URL).mock(return_value=httpx.Response(200, content=_rss(episodes)))
        mailer = FakeMailer()
        await run_tick(
            settings=settings, db=db, mailer=mailer, dry_run=False,
            feeds_file=FeedsFile(
                recipient="reader@example.com",
                feeds=[Feed(name="Daily Show", rss_url=FEED_URL)], **feeds,
            ),
        )
        return sorted(s["subject"].split("Title ")[1].split(" ")[0] for s in mailer.sent)

    return run


def _days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


async def test_week_long_outage_loses_no_episode(tick, db):
    archive_eps = [(f"old{i}", _days_ago(9 + i)) for i in range(5)]
    assert await tick(archive_eps) == ["old0"]

    missed = [(f"new{i}", _days_ago(i)) for i in range(8)]
    assert await tick(missed + archive_eps) == [f"new{i}" for i in range(8)]
    assert db.get_episode(FEED_URL, "old1").terminal_reason == "backlog_suppressed"
    assert await tick(missed + archive_eps) == []


async def test_failed_polls_during_an_outage_do_not_shrink_the_catch_up(tick, db):
    await tick([("old", _days_ago(9))])
    db.mark_feed_polled(FEED_URL, error="503")  # what every failed poll does
    assert await tick([("b", _days_ago(1)), ("a", _days_ago(7)), ("old", _days_ago(9))]) == ["a", "b"]


async def test_episodes_published_together_are_all_sent(tick):
    await tick([("old", _days_ago(3))])
    same_morning = [(g, _days_ago(0.1) - timedelta(minutes=10 * i)) for i, g in enumerate("abc")]
    assert await tick([*same_morning, ("old", _days_ago(3))]) == ["a", "b", "c"]


async def test_following_again_after_months_does_not_replay_them(tick):
    await tick([("old", _days_ago(90))])
    since = [(f"e{i:02d}", _days_ago(7 * i + 1)) for i in range(12)]
    assert await tick([*since, ("old", _days_ago(90))]) == ["e00", "e01"]


async def test_late_archive_additions_stay_back_catalogue(tick, db):
    await tick([("latest", _days_ago(1))])
    feed = [("new", _days_ago(0)), ("latest", _days_ago(1)), ("restored", _days_ago(8))]
    assert await tick(feed) == ["new"]
    assert db.get_episode(FEED_URL, "restored").terminal_reason == "backlog_suppressed"


async def test_newest_unseen_is_sent_even_when_its_date_is_old_or_missing(tick):
    await tick([("latest", _days_ago(1))])
    assert await tick([("latest", _days_ago(1)), ("dated-back", _days_ago(30))]) == ["dated-back"]
    assert await tick([("latest", _days_ago(1)), ("undated", None)]) == ["undated"]


async def test_bogus_future_date_does_not_hide_later_episodes(tick):
    await tick([("bogus", _days_ago(-900))])
    assert await tick([("bogus", _days_ago(-900)), ("b", _days_ago(0)), ("a", _days_ago(1))]) == ["a", "b"]


async def test_ceiling_bounds_a_flood_and_reports_what_it_skipped(tick, db, settings):
    await tick([("old", _days_ago(5))])
    feed = [(f"e{i}", _days_ago(i / 10)) for i in range(5)] + [("old", _days_ago(5))]
    assert await tick(feed, max_new_per_tick=2) == ["e0", "e1"]

    assert db.get_episode(FEED_URL, "e4").terminal_reason == "catchup_truncated"
    skipped = archive.digest_status(settings.PODCAST_DIGEST_DATA_DIR)["skipped_new"]
    assert [s["guid"] for s in skipped] == ["e2", "e3", "e4"]
    assert skipped[0]["show"] == "Daily Show"
    assert await tick(feed, max_new_per_tick=2) == []


async def test_first_poll_that_failed_to_record_the_archive_still_sends_one(tick, db, monkeypatch):
    feed = [(f"e{i}", _days_ago(i)) for i in range(5)]
    with monkeypatch.context() as broken:
        broken.setattr(db, "set_status", lambda **_kw: (_ for _ in ()).throw(RuntimeError("disk full")))
        assert await tick(feed) == []
    assert db.get_episode(FEED_URL, "e0") is None
    assert await tick(feed) == ["e0"]


async def test_restart_right_after_recording_the_archive_loses_nothing(tick, db, monkeypatch):
    class Killed(BaseException):
        pass

    async def killed(**_kw):
        raise Killed

    feed = [("old", _days_ago(6)), ("older", _days_ago(7))]
    with monkeypatch.context() as dying:
        dying.setattr(pipeline, "_resume_pending_episodes", killed)
        with pytest.raises(Killed):
            await tick(feed)
    assert await tick([("b", _days_ago(1)), ("a", _days_ago(2)), *feed]) == ["a", "b", "old"]


async def test_placeholder_minimum_date_does_not_break_the_feed(tick, db):
    await tick([("latest", _days_ago(5))])
    db._conn.execute("UPDATE episodes SET published_at='0001-01-01T00:00:00+00:00'")
    assert await tick([("new", _days_ago(1)), ("latest", _days_ago(5))]) == ["new"]


CHANNEL = "https://www.youtube.com/feeds/videos.xml?channel_id=UC" + "z" * 22


@pytest.fixture
def channel_tick(settings, db, mock_llm, mock_transcribe, monkeypatch):
    """Poll a known channel. ``uploads`` maps video id to its date, or None when
    fetching its metadata fails."""
    db.upsert_feed(url=CHANNEL, name="Channel")
    db.insert_episode(feed_url=CHANNEL, guid="previous", title="Previous", published_at="",
                      duration_seconds=1800, audio_url="https://example.com/previous")
    db.set_status(feed_url=CHANNEL, guid="previous", status="emailed",
                  terminal_reason="backlog_suppressed")
    db.mark_feed_polled(CHANNEL)
    monkeypatch.setattr(pipeline, "find_content_match", lambda *_a: None)

    async def download(_url, *, dest_dir, basename, **_kw):
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"{basename}.mp3"
        path.write_bytes(FAKE_MP3)
        return path

    monkeypatch.setattr(pipeline, "audio_download", download)

    async def run(uploads: dict[str, datetime | None]):
        def meta(vid, title, when):
            return EpisodeMeta(
                guid=f"yt:video:{vid}", title=title, published_at=when, duration_seconds=1800,
                audio_url=youtube.canonical_watch_url(vid), audio_type=None, description=None,
            )

        async def fetch(url, *, cookies=None):
            vid = youtube.extract_video_id(url)
            if uploads[vid] is None:
                raise youtube.FeedError("metadata timeout")
            return meta(vid, f"Title {vid}", uploads[vid].isoformat())

        async def resolve(*_a, **_kw):
            return CHANNEL

        async def listing(*_a, **_kw):
            return "Channel", [meta(vid, "?", "") for vid in uploads]

        monkeypatch.setattr(youtube, "resolve_channel_feed", resolve)
        monkeypatch.setattr(youtube, "list_channel_uploads", listing)
        monkeypatch.setattr(youtube, "single_video_episode", fetch)
        mailer = FakeMailer()
        await run_tick(settings=settings, db=db, mailer=mailer, dry_run=False, feeds_file=FeedsFile(
            recipient="reader@example.com", feeds=[Feed(name="Channel", youtube="@channel")],
        ))
        return sorted(s["subject"].split("Title ")[1].split(" ")[0] for s in mailer.sent)

    return run


async def test_channel_catches_up_past_a_single_old_upload(channel_tick, db):
    uploads = {
        "aaaaaaaaaaa": _days_ago(1), "bbbbbbbbbbb": _days_ago(300), "ccccccccccc": _days_ago(6),
        **{f"old{i}aaaaaaa": _days_ago(40 + i) for i in range(5)},
    }
    assert await channel_tick(uploads) == ["aaaaaaaaaaa", "ccccccccccc"]
    assert db.get_episode(CHANNEL, "yt:video:old4aaaaaaa").terminal_reason == "backlog_suppressed"


async def test_channel_upload_with_a_failed_metadata_fetch_is_retried(channel_tick, db):
    uploads = {"aaaaaaaaaaa": _days_ago(1), "bbbbbbbbbbb": None}
    assert await channel_tick(uploads) == ["aaaaaaaaaaa"]
    assert db.get_episode(CHANNEL, "yt:video:bbbbbbbbbbb") is None
    assert await channel_tick({**uploads, "bbbbbbbbbbb": _days_ago(2)}) == ["bbbbbbbbbbb"]


async def test_uploads_deferred_together_are_all_sent_later(channel_tick, db):
    """The ones that succeed first must not age the others out."""
    six, seven = _days_ago(6), _days_ago(7)
    down = {"aaaaaaaaaaa": _days_ago(0), "bbbbbbbbbbb": None, "ccccccccccc": None}
    assert await channel_tick(down) == ["aaaaaaaaaaa"]
    assert await channel_tick({**down, "bbbbbbbbbbb": six}) == ["bbbbbbbbbbb"]
    assert await channel_tick({**down, "bbbbbbbbbbb": six, "ccccccccccc": seven}) == ["ccccccccccc"]
    assert db.catchup_hold(CHANNEL) is None
    late = {**down, "bbbbbbbbbbb": six, "ccccccccccc": seven, "ddddddddddd": _days_ago(8)}
    await channel_tick({"eeeeeeeeeee": _days_ago(0), **late})
    assert db.get_episode(CHANNEL, "yt:video:ddddddddddd").terminal_reason == "backlog_suppressed"


async def test_channel_overflow_is_reported_in_full(channel_tick, settings):
    uploads = {f"vid{i:08d}": _days_ago(1 + i / 10) for i in range(13)}
    assert len(await channel_tick(uploads)) == 10
    assert len(archive.digest_status(settings.PODCAST_DIGEST_DATA_DIR)["skipped_new"]) == 3


def test_undated_upload_ahead_of_a_new_one_is_new():
    def ep(guid, when):
        return EpisodeMeta(guid=guid, title=guid, published_at=when.isoformat() if when else "",
                           duration_seconds=1, audio_url="u", audio_type=None, description=None)
    unseen = [ep("fetch-failed", None), ep("new", _days_ago(1)), ep("flat-archive", None)]
    chosen, _ = pipeline._select_new_episodes(unseen, cutoff=_days_ago(3), ceiling=10)
    assert [e.guid for e in chosen] == ["fetch-failed", "new"]
