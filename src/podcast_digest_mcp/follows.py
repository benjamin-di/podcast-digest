"""Per-user podcast follow store (SQLite WAL) and atomic active-feed export.

Stored at `Path(PODCAST_MCP_STATE_DIR) / "follows.db"`. Whenever follows change,
an atomic `active_feed_ids.json` is written alongside it so the `podcast-digest`
engine can read active feed IDs from a read-only mount without WAL/SHM issues.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .feeds_io import FeedEntry

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_follows (
    person_id TEXT NOT NULL,
    feed_id TEXT NOT NULL,
    is_oneoff INTEGER NOT NULL DEFAULT 0,
    feed_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    starred INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (person_id, feed_id)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_follows_feed_id
    ON user_follows(feed_id);
CREATE INDEX IF NOT EXISTS idx_user_follows_feed_url
    ON user_follows(feed_url);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    content = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class FollowStore:
    """Thread-safe SQLite store for per-user podcast follows."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "follows.db"
        self.active_feeds_path = self.state_dir / "active_feed_ids.json"
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA)
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(user_follows)")}
            if "starred" not in columns:
                conn.execute(
                    "ALTER TABLE user_follows ADD COLUMN starred INTEGER NOT NULL DEFAULT 0"
                )

    def seed_initial(self, feeds: list[FeedEntry], persons: list[str]) -> bool:
        """Idempotent one-time seed of all existing recurring feeds for `persons`."""
        clean_persons = [p.strip() for p in persons if p and p.strip()]
        if not clean_persons:
            return False
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'initial_seeded'"
                ).fetchone()
                if row is not None:
                    return False
                now = _now_iso()
                recurring = [f for f in feeds if not f.is_oneoff]
                for pid in clean_persons:
                    for feed in recurring:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO user_follows
                                (person_id, feed_id, is_oneoff, feed_url, created_at)
                            VALUES (?, ?, 0, '', ?)
                            """,
                            (pid, feed.effective_id, now),
                        )
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('initial_seeded', '1')"
                )
            self._export_active_feeds_locked()
            return True

    def follow(
        self,
        person_id: str,
        feed_id: str,
        *,
        is_oneoff: bool = False,
        feed_url: str = "",
    ) -> bool:
        """Follow a feed for `person_id`. Returns True if newly added."""
        pid = person_id.strip()
        fid = feed_id.strip()
        if not pid or not fid:
            raise ValueError("person_id and feed_id are required")
        clean_url = feed_url.strip()
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO user_follows
                        (person_id, feed_id, is_oneoff, feed_url, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (pid, fid, 1 if is_oneoff else 0, clean_url, _now_iso()),
                )
                added = cur.rowcount > 0
                if not added and clean_url:
                    conn.execute(
                        """
                        UPDATE user_follows
                        SET feed_url = ?
                        WHERE person_id = ? AND feed_id = ? AND feed_url = ''
                        """,
                        (clean_url, pid, fid),
                    )
            self._export_active_feeds_locked()
            return added

    def unfollow(self, person_id: str, feed_id: str) -> bool:
        """Unfollow a feed for `person_id`. Returns True if a row was removed."""
        pid = person_id.strip()
        fid = feed_id.strip()
        if not pid or not fid:
            return False
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM user_follows WHERE person_id = ? AND feed_id = ?",
                    (pid, fid),
                )
                removed = cur.rowcount > 0
            if removed:
                self._export_active_feeds_locked()
            return removed

    def set_starred(self, person_id: str, feed_id: str, starred: bool) -> bool:
        """Star or unstar a followed show. Returns False if it is not followed.

        Stars decide which shows send one email per episode. Someone without any
        star gets all of them; the first star narrows that to the starred shows.
        """
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE user_follows SET starred = ? "
                "WHERE person_id = ? AND feed_id = ? AND is_oneoff = 0",
                (1 if starred else 0, person_id.strip(), feed_id.strip()),
            )
            return cur.rowcount > 0

    def starred_ids(self, person_id: str) -> set[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT feed_id FROM user_follows WHERE person_id = ? AND starred = 1",
                (person_id.strip(),),
            ).fetchall()
        return {str(r["feed_id"]) for r in rows}

    def wanting_episode_email(self, followers: set[str], feed_ids: set[str]) -> set[str]:
        """The followers who want a separate email for an episode of these feeds."""
        wanting = set()
        for person_id in followers:
            starred = self.starred_ids(person_id)
            if not starred or starred & feed_ids:
                wanting.add(person_id)
        return wanting

    def remove_feed_follows(self, feed_id: str) -> int:
        """Delete all follow records for a removed feed. Returns deleted row count."""
        fid = feed_id.strip()
        if not fid:
            return 0
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM user_follows WHERE feed_id = ?",
                    (fid,),
                )
                deleted = cur.rowcount
            self._export_active_feeds_locked()
            return deleted

    def followed_ids(self, person_id: str) -> set[str]:
        pid = person_id.strip()
        if not pid:
            return set()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT feed_id FROM user_follows WHERE person_id = ?",
                (pid,),
            ).fetchall()
        return {str(r["feed_id"]) for r in rows}

    def followed_oneoff_urls(self, person_id: str) -> set[str]:
        pid = person_id.strip()
        if not pid:
            return set()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT feed_url FROM user_follows
                WHERE person_id = ? AND is_oneoff = 1 AND feed_url != ''
                """,
                (pid,),
            ).fetchall()
        return {str(r["feed_url"]) for r in rows}

    def follower_counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT feed_id, COUNT(*) AS n FROM user_follows GROUP BY feed_id"
            ).fetchall()
        return {str(r["feed_id"]): int(r["n"]) for r in rows}

    def followers_for_feed(self, feed_id: str) -> list[str]:
        fid = feed_id.strip()
        if not fid:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT person_id FROM user_follows WHERE feed_id = ? ORDER BY person_id ASC",
                (fid,),
            ).fetchall()
        return [str(r["person_id"]) for r in rows]

    def followers_for_feed_url(self, feed_url: str) -> list[str]:
        clean = feed_url.strip()
        if not clean:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT person_id FROM user_follows
                WHERE feed_url = ?
                ORDER BY person_id ASC
                """,
                (clean,),
            ).fetchall()
        return [str(r["person_id"]) for r in rows]

    def follow_fingerprint(self, person_id: str) -> str:
        ids = sorted(self.followed_ids(person_id))
        if not ids:
            return "empty"
        return hashlib.sha256(",".join(ids).encode("utf-8")).hexdigest()[:16]

    def export_active_feeds(self) -> Path:
        """Atomically write `active_feed_ids.json` for the digest engine."""
        with self._lock:
            return self._export_active_feeds_locked()

    def _export_active_feeds_locked(self) -> Path:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT feed_id FROM user_follows ORDER BY feed_id ASC"
            ).fetchall()
        active_ids = [str(r["feed_id"]) for r in rows]
        _atomic_write_json(
            self.active_feeds_path,
            {
                "enabled": True,
                "updated_at": _now_iso(),
                "active_feed_ids": active_ids,
            },
        )
        return self.active_feeds_path

    def summary(
        self,
        feeds: list[FeedEntry],
        *,
        person_id: str | None = None,
        podcasts_url: str = "",
    ) -> dict[str, Any]:
        """Summarize library size and per-person follow counts."""
        recurring_ids = {f.effective_id for f in feeds if not f.is_oneoff}
        with self._lock, self._connect() as conn:
            if person_id:
                rows = conn.execute(
                    """
                    SELECT person_id, feed_id FROM user_follows
                    WHERE person_id = ?
                    ORDER BY person_id ASC, feed_id ASC
                    """,
                    (person_id.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT person_id, feed_id FROM user_follows
                    ORDER BY person_id ASC, feed_id ASC
                    """
                ).fetchall()
        by_person: dict[str, dict[str, Any]] = {}
        if person_id and person_id.strip():
            by_person[person_id.strip()] = {"followed_count": 0, "feed_ids": []}
        for r in rows:
            pid = str(r["person_id"])
            fid = str(r["feed_id"])
            if fid not in recurring_ids:
                continue
            entry = by_person.setdefault(pid, {"followed_count": 0, "feed_ids": []})
            entry["feed_ids"].append(fid)
            entry["followed_count"] = len(entry["feed_ids"])
        return {
            "ok": True,
            "follows_enabled": True,
            "total_library": len(recurring_ids),
            "by_person": by_person,
            "podcasts_url": podcasts_url,
        }
