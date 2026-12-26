"""Backfill uses the existing FTS5 index, including stale and duplicate rows."""
from contextlib import closing
from pathlib import Path

import pytest

from podcast_digest import pipeline
from podcast_digest.db import Database
from podcast_digest_mcp.archive import search_transcripts

FEED = "https://example.com/weather"
OTHER = "https://example.com/other"


def _add(db: Database, guid: str, feed: str = FEED) -> None:
    db.insert_episode(
        feed_url=feed, guid=guid, title="Forecast", published_at="2026-01-01T00:00:00Z",
        duration_seconds=90, audio_url="https://example.com/forecast.mp3",
    )
    db.set_status(feed_url=feed, guid=guid, status="summarized", summary_html="<p>Aurora 極光</p>")


def _stale(db: Database, guid: str) -> None:
    db._conn.execute(
        "INSERT INTO episode_search(feed_url, guid, summary) VALUES (?, ?, 'obsolete')",
        (FEED, guid),
    )


def test_backfill_bounds_scans_and_replaces_only_exact_pairs(tmp_path: Path):
    with closing(Database(tmp_path / "state.db")) as db:
        guid = "冬'?,🌦"
        with db.tx():
            for feed in (FEED, OTHER):
                db.upsert_feed(url=feed, name="Weather")
            _add(db, guid)
            _stale(db, guid)
            _stale(db, guid)
            _add(db, "second", OTHER)
            # Both cross-product pairs already have a document and a watermark.
            for feed, key in ((OTHER, guid), (FEED, "second")):
                _add(db, key, feed)
                db.upsert_search_index(
                    feed_url=feed, guid=key, show="Weather", title="Forecast",
                    summary_text="preserved", transcript_text="",
                )
            for i in range(1025):
                _add(db, str(i))

        statements = []
        db._conn.set_trace_callback(statements.append)
        pipeline._backfill_search_index(db)
        db._conn.set_trace_callback(None)

        assert not db.unindexed_searchable_episodes()
        assert search_transcripts(tmp_path, query="preserved")["total_matches"] == 2
        assert search_transcripts(tmp_path, query="obsolete")["total_matches"] == 0
        assert search_transcripts(tmp_path, query="aurora")["total_matches"] == 1027
        assert db._conn.execute("SELECT count(*) FROM episode_search").fetchone()[0] == 1029
        deletes = [s for s in statements if s.startswith("DELETE FROM episode_search")]
        assert len(deletes) == 33  # 32 full batches and a three-episode remainder


def test_failed_watermark_keeps_old_document_and_retries_only_failed_row(tmp_path: Path):
    with closing(Database(tmp_path / "state.db")) as db:
        db.upsert_feed(url=FEED, name="Weather")
        _add(db, "retry")
        _stale(db, "retry")
        _add(db, "ok")
        db._conn.execute("""
            CREATE TEMP TRIGGER fail_stamp BEFORE UPDATE OF search_indexed_at ON episodes
            WHEN NEW.guid = 'retry' BEGIN SELECT RAISE(ABORT, 'write failed'); END
        """)
        pipeline._backfill_search_index(db)
        assert [ep.guid for ep, _ in db.unindexed_searchable_episodes()] == ["retry"]
        assert search_transcripts(tmp_path, query="obsolete")["total_matches"] == 1
        assert search_transcripts(tmp_path, query="aurora")["total_matches"] == 1
        db._conn.execute("DROP TRIGGER fail_stamp")
        pipeline._backfill_search_index(db)
        assert not db.unindexed_searchable_episodes()
        assert search_transcripts(tmp_path, query="obsolete")["total_matches"] == 0
        assert search_transcripts(tmp_path, query="aurora")["total_matches"] == 2


def test_interruption_rolls_back_all_batches(tmp_path: Path, monkeypatch):
    with closing(Database(tmp_path / "state.db")) as db:
        db.upsert_feed(url=FEED, name="Weather")
        with db.tx():
            for i in range(70):
                _add(db, str(i))
        _stale(db, "0")
        reads = 0

        def interrupt(ep):
            nonlocal reads
            reads += 1
            if reads == 69:
                raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "_read_transcript_for_webhook", interrupt)
            with pytest.raises(KeyboardInterrupt):
                pipeline._backfill_search_index(db)
        assert len(db.unindexed_searchable_episodes()) == 70
        assert search_transcripts(tmp_path, query="obsolete")["total_matches"] == 1
        assert search_transcripts(tmp_path, query="aurora")["total_matches"] == 0
        pipeline._backfill_search_index(db)
        assert not db.unindexed_searchable_episodes()
        assert search_transcripts(tmp_path, query="aurora")["total_matches"] == 70


def test_database_rollback_aborts_backfill_without_autocommit_retries(tmp_path: Path):
    with closing(Database(tmp_path / "state.db")) as db:
        db.upsert_feed(url=FEED, name="Weather")
        _add(db, "rollback")
        _add(db, "neighbor")
        _stale(db, "rollback")
        db._conn.execute("""
            CREATE TEMP TRIGGER abort_tx BEFORE UPDATE OF search_indexed_at ON episodes
            WHEN NEW.guid = 'rollback' BEGIN SELECT RAISE(ROLLBACK, 'transaction lost'); END
        """)
        pipeline._backfill_search_index(db)
        assert len(db.unindexed_searchable_episodes()) == 2
        assert search_transcripts(tmp_path, query="obsolete")["total_matches"] == 1
        assert search_transcripts(tmp_path, query="aurora")["total_matches"] == 0
