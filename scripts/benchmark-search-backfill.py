"""Time real backfills against an offline, disposable SQLite archive.

Run with PYTHONPATH=src .venv/bin/python scripts/benchmark-search-backfill.py
or point PYTHONPATH at a different revision's src directory.
"""
import sqlite3
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from podcast_digest import pipeline
from podcast_digest.db import Database

FEED = "https://example.com/feed"
STAMP = "2026-01-01T00:00:00Z"
TEXT = "Local weather this week. " * 800


def measure(path: Path, size: int) -> None:
    with closing(Database(path)) as db:
        with db.tx() as conn:
            db.upsert_feed(url=FEED, name="Weather")
            conn.executemany(
                """INSERT INTO episodes(feed_url, guid, title, published_at, audio_url,
                       summary_html, status, created_at, updated_at, search_indexed_at)
                   VALUES (?, ?, 'Forecast', ?, 'https://example.com/audio',
                           '<p>Forecast</p>', 'emailed', ?, ?, ?)""",
                ((FEED, str(i), STAMP, STAMP, STAMP, STAMP if i < size else None)
                 for i in range(size + 25)),
            )
            conn.executemany(
                """INSERT INTO episode_search(feed_url, guid, show, title, summary, transcript)
                   VALUES (?, ?, 'Weather', 'Forecast', 'Forecast', ?)""",
                ((FEED, str(i), TEXT if i < size - 25 else "") for i in range(size)),
            )

        samples = []
        for run in range(6):
            if run:
                with db.tx():
                    conn.execute("DELETE FROM episode_search WHERE CAST(guid AS INTEGER) >= ?", (size,))
                    conn.execute("UPDATE episodes SET search_indexed_at=NULL WHERE CAST(guid AS INTEGER) >= ?", (size,))
            start = time.perf_counter()
            pipeline._backfill_search_index(db)
            samples.append(round(1000 * (time.perf_counter() - start), 2))
            assert not db.unindexed_searchable_episodes()
            assert conn.execute("SELECT COUNT(*) FROM episode_search").fetchone()[0] == size + 25
            assert conn.execute("SELECT COUNT(DISTINCT guid) FROM episode_search").fetchone()[0] == size + 25
        print(size, "median ms", statistics.median(samples[1:]), "warmup", samples[0], "runs", samples[1:])


if __name__ == "__main__":
    print(pipeline.__file__, sys.version.split()[0], sqlite3.sqlite_version)
    for count in map(int, sys.argv[1:] or [125, 5025, 20025]):
        with tempfile.TemporaryDirectory() as tmp:
            measure(Path(tmp) / "state.db", count)
