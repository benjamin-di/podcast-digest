"""Read-only access to state.db and saved transcripts for the MCP server.

The MCP server never mutates SQLite or transcript files. When `/data` is
bind-mounted read-only in Docker and `state.db` uses WAL mode, SQLite cannot
create/map `-shm` in the read-only directory; in that case we snapshot
`state.db` (plus `-wal` if present) into a private temporary directory so
SQLite replays committed WAL frames cleanly without touching `/data`.
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import hashlib
import logging
import os
import re
import shlex
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from podcast_digest.db import MAX_ATTEMPTS, SUMMARIZE_TRANSPORT_HARD_CAP
from podcast_digest.delivery import Envelope
from podcast_digest.mail import _html_to_text
from podcast_digest.pipeline import _build_subject, _wrap_email
from podcast_digest.youtube import canonical_watch_url, extract_video_id, is_youtube_url

logger = logging.getLogger(__name__)

_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_DIR: Path | None = None
_SNAPSHOT_KEY: tuple[object, ...] | None = None
_SNAPSHOT_DB: Path | None = None
_SNAPSHOT_GEN = 0
_SNAPSHOT_REFS: dict[Path, int] = {}
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def _cleanup_snapshot_dir() -> None:
    global _SNAPSHOT_DIR
    if _SNAPSHOT_DIR is not None:
        shutil.rmtree(_SNAPSHOT_DIR, ignore_errors=True)
        _SNAPSHOT_DIR = None


atexit.register(_cleanup_snapshot_dir)


def _stat_id(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


def _db_fingerprint(db_path: Path) -> tuple[str, tuple[int, int, int, int, int], tuple[int, int, int, int, int] | None]:
    db_id = _stat_id(db_path.stat())
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        wal_id: tuple[int, int, int, int, int] | None = _stat_id(wal.stat())
    except FileNotFoundError:
        wal_id = None
    return (str(db_path.resolve()), db_id, wal_id)


def _prune_unreferenced_snapshots_locked(keep: Path | None) -> None:
    if _SNAPSHOT_DIR is None or not _SNAPSHOT_DIR.exists():
        return
    for child in list(_SNAPSHOT_DIR.iterdir()):
        if child == keep:
            continue
        if _SNAPSHOT_REFS.get(child, 0) == 0:
            shutil.rmtree(child, ignore_errors=True)
            _SNAPSHOT_REFS.pop(child, None)


def _acquire_snapshot(db_path: Path, *, force: bool = False) -> tuple[Path, Path]:
    """Return ``(gen_dir, snapshot_db_path)`` with ``gen_dir`` pinned by refcount.

    Copies ``state.db`` + optional ``-wal`` (never ``-shm``) and verifies the
    stat fingerprint did not change during copy; raises ``sqlite3.OperationalError``
    if the writer keeps mutating across all retries rather than caching stale bytes.
    """
    global _SNAPSHOT_DIR, _SNAPSHOT_KEY, _SNAPSHOT_DB, _SNAPSHOT_GEN
    with _SNAPSHOT_LOCK:
        fp = _db_fingerprint(db_path)
        if not force and fp == _SNAPSHOT_KEY and _SNAPSHOT_DB is not None and _SNAPSHOT_DB.is_file():
            gen_dir = _SNAPSHOT_DB.parent
            _SNAPSHOT_REFS[gen_dir] = _SNAPSHOT_REFS.get(gen_dir, 0) + 1
            return gen_dir, _SNAPSHOT_DB
        if _SNAPSHOT_DIR is None or not _SNAPSHOT_DIR.exists():
            _SNAPSHOT_DIR = Path(tempfile.mkdtemp(prefix="podcast-mcp-db-"))
        for _attempt in range(3):
            before = _db_fingerprint(db_path)
            _SNAPSHOT_GEN += 1
            gen_dir = _SNAPSHOT_DIR / f"snap-{_SNAPSHOT_GEN}"
            gen_dir.mkdir(parents=True, exist_ok=True)
            dst = gen_dir / db_path.name
            try:
                shutil.copy2(db_path, dst)
                wal = db_path.with_name(db_path.name + "-wal")
                if before[2] is not None:
                    shutil.copy2(wal, gen_dir / wal.name)
            except OSError:
                shutil.rmtree(gen_dir, ignore_errors=True)
                continue
            after = _db_fingerprint(db_path)
            if after == before:
                _SNAPSHOT_KEY = after
                _SNAPSHOT_DB = dst
                _SNAPSHOT_REFS[gen_dir] = _SNAPSHOT_REFS.get(gen_dir, 0) + 1
                _prune_unreferenced_snapshots_locked(gen_dir)
                return gen_dir, dst
            shutil.rmtree(gen_dir, ignore_errors=True)
        raise sqlite3.OperationalError("read-only WAL snapshot unstable while writer active")


def _release_snapshot(gen_dir: Path) -> None:
    with _SNAPSHOT_LOCK:
        remaining = _SNAPSHOT_REFS.get(gen_dir, 1) - 1
        if remaining <= 0:
            _SNAPSHOT_REFS.pop(gen_dir, None)
        else:
            _SNAPSHOT_REFS[gen_dir] = remaining
        keep = _SNAPSHOT_DB.parent if _SNAPSHOT_DB is not None else None
        _prune_unreferenced_snapshots_locked(keep)


@contextlib.contextmanager
def _open_readonly(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a read-only SQLite connection, even on a read-only WAL mount."""
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        if conn is not None:
            conn.close()
        snap_conn: sqlite3.Connection | None = None
        gen_dir: Path | None = None
        for attempt in range(2):
            gen_dir, snap = _acquire_snapshot(db_path, force=(attempt > 0))
            try:
                snap_conn = sqlite3.connect(snap)
                snap_conn.row_factory = sqlite3.Row
                snap_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                break
            except sqlite3.DatabaseError:
                if snap_conn is not None:
                    snap_conn.close()
                    snap_conn = None
                _release_snapshot(gen_dir)
                gen_dir = None
                if attempt == 1:
                    raise
        assert snap_conn is not None and gen_dir is not None
        try:
            yield snap_conn
        finally:
            snap_conn.close()
            _release_snapshot(gen_dir)
        return
    try:
        yield conn
    finally:
        conn.close()


def _resolve_transcript_paths(
    data_dir: Path, recorded_path: str | None,
) -> tuple[Path | None, Path | None]:
    """Resolve `.clean.md` and `.txt` safely within ``data_dir / 'transcripts'``."""
    if not recorded_path:
        return None, None
    transcripts_root = (data_dir / "transcripts").resolve()
    raw_candidate = Path(recorded_path)
    candidates: list[Path] = []
    if raw_candidate.is_absolute():
        candidates.append(raw_candidate)
        parts = raw_candidate.parts
        if "transcripts" in parts:
            idx = len(parts) - 1 - parts[::-1].index("transcripts")
            rel = Path(*parts[idx + 1:])
            candidates.append(transcripts_root / rel)
    else:
        candidates.append(transcripts_root / raw_candidate)

    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(transcripts_root):
            continue
        clean = resolved.with_suffix(".clean.md")
        raw = resolved if resolved.is_file() else None
        clean_file = clean if clean.is_file() else None
        if clean_file or raw:
            return clean_file, raw
    return None, None


def _read_transcript(data_dir: Path, recorded_path: str | None) -> tuple[str | None, str | None]:
    """Return ``(kind, text)`` where kind is ``'cleaned'``, ``'raw'``, or ``None``."""
    clean_file, raw_file = _resolve_transcript_paths(data_dir, recorded_path)
    for kind, path in (("cleaned", clean_file), ("raw", raw_file)):
        if path is None:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            if text.strip():
                return kind, text
        except PermissionError as exc:
            logger.warning("archive.transcript_unreadable path=%s err=%s", path, exc)
        except OSError:
            continue
    return None, None


def _has_transcript(data_dir: Path, recorded_path: str | None) -> bool:
    clean_file, raw_file = _resolve_transcript_paths(data_dir, recorded_path)
    return any(p is not None and os.access(p, os.R_OK) for p in (clean_file, raw_file))


def _db_path(data_dir: Path | None) -> Path | None:
    if data_dir is None:
        return None
    path = data_dir / "state.db"
    return path if path.is_file() else None


def _snippet(text: str, terms: list[str], *, radius: int = 160) -> str:
    lower = text.casefold()
    pos = -1
    for term in terms:
        idx = lower.find(term)
        if idx >= 0 and (pos == -1 or idx < pos):
            pos = idx
    if pos < 0:
        return " ".join(text[: radius * 2].split())
    start = max(0, pos - radius)
    end = min(len(text), pos + radius)
    excerpt = " ".join(text[start:end].split())
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{excerpt}{suffix}"


def oneoff_key(source: str | None, value: str | None) -> tuple[str, str] | None:
    """Return ``(feed_url, guid)`` for a one-shot source, or ``None`` if invalid."""
    if not value:
        return None
    if source == "audio_url":
        guid = f"audio:{hashlib.sha1(value.encode()).hexdigest()[:16]}"
        return (value, guid)
    if source == "youtube_video":
        try:
            video_id = extract_video_id(value)
        except Exception:
            return None
        return (canonical_watch_url(video_id), f"yt:video:{video_id}")
    return None


def completed_oneoff_episodes(
    data_dir: Path | None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Return ``{(feed_url, guid): metadata}`` for emailed episodes in state.db."""
    db_path = _db_path(data_dir)
    if db_path is None:
        return {}
    with _open_readonly(db_path) as conn:
        rows = conn.execute(
            """
            SELECT e.feed_url, e.guid, e.title, e.published_at, e.emailed_at,
                   e.duration_seconds, COALESCE(f.name, '') AS show
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.status = 'emailed'
            """
        ).fetchall()
    return {
        (str(r["feed_url"]), str(r["guid"])): {
            "feed_url": str(r["feed_url"]),
            "guid": str(r["guid"]),
            "title": str(r["title"] or ""),
            "show": str(r["show"] or ""),
            "published_at": r["published_at"],
            "emailed_at": r["emailed_at"],
            "duration_seconds": r["duration_seconds"],
        }
        for r in rows
    }


def completed_oneoff_keys(data_dir: Path | None) -> set[tuple[str, str]]:
    """Return ``(feed_url, guid)`` pairs for emailed episodes so completed one-offs can be hidden."""
    return set(completed_oneoff_episodes(data_dir).keys())


def oneoff_is_completed(
    source: str | None,
    value: str | None,
    completed: set[tuple[str, str]] | dict[tuple[str, str], Any],
) -> bool:
    if not value or not completed:
        return False
    key = oneoff_key(source, value)
    return key is not None and key in completed


def is_oneoff_url(url: str | None, oneoff_urls: set[str] | None = None) -> bool:
    """True if `url` identifies a single-episode one-shot (watch URL or known one-shot feed URL)."""
    clean = (url or "").strip()
    if not clean:
        return False
    if oneoff_urls:
        if clean in oneoff_urls:
            return True
        canon = _canonical_episode_url(clean)
        if canon and canon in oneoff_urls:
            return True
    if is_youtube_url(clean):
        try:
            extract_video_id(clean)
            return True
        except Exception:
            return False
    return False


def canonical_oneoff_feed_url(source: str | None, value: str | None) -> str:
    """Return the canonical state.db `feed_url` for a one-shot source."""
    if not value:
        return ""
    if source == "audio_url":
        return value.strip()
    if source == "youtube_video":
        try:
            return canonical_watch_url(extract_video_id(value))
        except Exception:
            return value.strip()
    return ""


def find_archived_oneoff(
    data_dir: Path | None, *, source: str, value: str
) -> dict[str, Any] | None:
    """Return episode metadata if this one-shot URL is already archived in state.db."""
    db_path = _db_path(data_dir)
    if db_path is None or not value:
        return None
    if source == "audio_url":
        feed_url = value.strip()
        guid = f"audio:{hashlib.sha1(feed_url.encode()).hexdigest()[:16]}"
    elif source == "youtube_video":
        try:
            video_id = extract_video_id(value)
        except Exception:
            return None
        feed_url = canonical_watch_url(video_id)
        guid = f"yt:video:{video_id}"
    else:
        return None
    with _open_readonly(db_path) as conn:
        row = conn.execute(
            """
            SELECT e.feed_url, e.guid, e.title, e.published_at, e.emailed_at,
                   e.duration_seconds, e.status, COALESCE(f.name, e.feed_url) AS show
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.feed_url = ? AND e.guid = ?
              AND (e.status = 'emailed' OR (e.summary_html IS NOT NULL AND TRIM(e.summary_html) != ''))
            """,
            (feed_url, guid),
        ).fetchone()
    if row is None:
        return None
    return {
        "feed_url": str(row["feed_url"]),
        "guid": str(row["guid"]),
        "show": str(row["show"] or ""),
        "title": str(row["title"] or ""),
        "published_at": row["published_at"],
        "emailed_at": row["emailed_at"],
        "duration_seconds": row["duration_seconds"],
        "status": str(row["status"] or ""),
    }


def resolve_feed_urls(
    data_dir: Path | None, feeds: list[Any]
) -> dict[str, set[str]]:
    """Map each FeedEntry's `effective_id` to all known state.db `feed_url` values.

    One-shots resolve strictly to their own canonical URL and never participate
    in name-based lookups; recurring feeds ignore one-shot URLs in `state.db`
    so same-named one-shots and recurring shows cannot bleed URLs or health.
    """
    mapping: dict[str, set[str]] = {}
    oneoff_urls: set[str] = set()
    for f in feeds:
        fid = f.effective_id
        urls = mapping.setdefault(fid, set())
        if f.rss_url:
            urls.add(f.rss_url.strip())
        elif f.audio_url:
            clean_audio = f.audio_url.strip()
            urls.add(clean_audio)
            oneoff_urls.add(clean_audio)
        elif f.youtube_video:
            cu = canonical_oneoff_feed_url("youtube_video", f.youtube_video)
            if cu:
                urls.add(cu)
                oneoff_urls.add(cu)
        elif f.youtube and "videos.xml" in f.youtube:
            urls.add(f.youtube.strip())

    db_path = _db_path(data_dir)
    if db_path is None or not feeds:
        return mapping

    by_name: dict[str, list[str]] = {}
    by_name_spec: dict[tuple[str, str], list[str]] = {}
    for f in feeds:
        if f.is_oneoff:
            continue
        name_key = f.name.strip().casefold()
        by_name.setdefault(name_key, []).append(f.effective_id)
        spec = (f.search or f.youtube or "").strip()
        if spec:
            by_name_spec.setdefault((name_key, spec), []).append(f.effective_id)

    if not by_name:
        return mapping

    with _open_readonly(db_path) as conn:
        for row in conn.execute("SELECT url, name FROM feeds"):
            url_str = str(row["url"] or "").strip()
            if not url_str or is_oneoff_url(url_str, oneoff_urls):
                continue
            key = str(row["name"] or "").strip().casefold()
            for fid in by_name.get(key, ()):
                mapping[fid].add(url_str)
        try:
            for row in conn.execute("SELECT name, source_spec, url FROM resolved_urls"):
                url_str = str(row["url"] or "").strip()
                if not url_str or is_oneoff_url(url_str, oneoff_urls):
                    continue
                name_key = str(row["name"] or "").strip().casefold()
                spec_key = str(row["source_spec"] or "").strip()
                targets = by_name_spec.get((name_key, spec_key)) or by_name.get(name_key) or []
                for fid in targets:
                    mapping[fid].add(url_str)
        except sqlite3.OperationalError:
            with contextlib.suppress(sqlite3.OperationalError):
                for row in conn.execute("SELECT name, url FROM resolved_urls"):
                    url_str = str(row["url"] or "").strip()
                    if not url_str or is_oneoff_url(url_str, oneoff_urls):
                        continue
                    key = str(row["name"] or "").strip().casefold()
                    for fid in by_name.get(key, ()):
                        mapping[fid].add(url_str)
    return mapping


def feed_health_map(
    data_dir: Path | None, feeds: list[Any]
) -> dict[str, dict[str, Any]]:
    """Return `{feed_id: {last_episode_at, last_error, last_polled_at}}` from state.db."""
    url_map = resolve_feed_urls(data_dir, feeds)
    result: dict[str, dict[str, Any]] = {
        f.effective_id: {"last_episode_at": None, "last_error": None, "last_polled_at": None}
        for f in feeds
    }
    db_path = _db_path(data_dir)
    if db_path is None or not feeds:
        return result

    with _open_readonly(db_path) as conn:
        feed_rows = {
            str(r["url"]): (r["last_polled_at"], r["last_error"])
            for r in conn.execute("SELECT url, last_polled_at, last_error FROM feeds")
        }
        ep_rows = {
            str(r["feed_url"]): r["last_ep"]
            for r in conn.execute(
                """
                SELECT feed_url, MAX(COALESCE(emailed_at, published_at, updated_at)) AS last_ep
                FROM episodes
                GROUP BY feed_url
                """
            )
        }
    for f in feeds:
        fid = f.effective_id
        urls = url_map.get(fid, set())
        last_ep: str | None = None
        last_err: str | None = None
        last_polled: str | None = None
        for u in urls:
            ep_ts = ep_rows.get(u)
            if ep_ts and (last_ep is None or str(ep_ts) > last_ep):
                last_ep = str(ep_ts)
            if u in feed_rows:
                polled, err = feed_rows[u]
                if polled and (last_polled is None or str(polled) > last_polled):
                    last_polled = str(polled)
                if err and not last_err:
                    last_err = str(err)
        result[fid] = {
            "last_episode_at": last_ep,
            "last_error": last_err,
            "last_polled_at": last_polled,
        }
    return result


def digest_status(data_dir: Path | None, *, limit: int = 10) -> dict[str, Any]:
    """Read-only pipeline status: counts, recent deliveries, in-progress, held, feed errors."""
    db_path = _db_path(data_dir)
    if db_path is None or data_dir is None:
        return {
            "available": False,
            "reason": "state.db is not available (set PODCAST_DIGEST_DATA_DIR)",
        }
    limit = max(1, min(limit, 100))
    with _open_readonly(db_path) as conn:
        stage_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM episodes GROUP BY status"
        ).fetchall()
        counts: dict[str, int] = {str(r["status"]): int(r["n"]) for r in stage_rows}
        delivered_row = conn.execute(
            "SELECT COUNT(*) AS n FROM episodes WHERE status = 'emailed' AND emailed_at IS NOT NULL"
        ).fetchone()
        counts["delivered"] = int(delivered_row["n"]) if delivered_row else 0
        counts["suppressed"] = max(0, counts.get("emailed", 0) - counts["delivered"])
        failed_retired = conn.execute(
            "SELECT COUNT(*) AS n FROM episodes "
            "WHERE status != 'emailed' AND (attempts >= ? OR summarize_attempts >= ?)",
            (MAX_ATTEMPTS, SUMMARIZE_TRANSPORT_HARD_CAP),
        ).fetchone()
        counts["failed_retired"] = int(failed_retired["n"]) if failed_retired else 0

        active_stage_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM episodes "
            "WHERE status != 'emailed' AND attempts < ? AND summarize_attempts < ? "
            "GROUP BY status",
            (MAX_ATTEMPTS, SUMMARIZE_TRANSPORT_HARD_CAP),
        ).fetchall()
        active_counts: dict[str, int] = {str(r["status"]): int(r["n"]) for r in active_stage_rows}

        held_rows = conn.execute(
            "SELECT operation_id, show, feed_url, guid, updated_at, last_error "
            "FROM digest_deliveries WHERE state='unknown' ORDER BY updated_at DESC"
        ).fetchall()
        counts["held_deliveries"] = len(held_rows)

        recent_rows = conn.execute(
            """
            SELECT e.feed_url, e.guid, e.title, e.published_at, e.duration_seconds,
                   e.emailed_at, e.transcript_path, COALESCE(f.name, e.feed_url) AS show
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.status = 'emailed' AND e.emailed_at IS NOT NULL
            ORDER BY e.emailed_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        in_progress_rows = conn.execute(
            """
            SELECT e.feed_url, e.guid, e.title, e.status, e.attempts, e.summarize_attempts,
                   e.last_error, e.updated_at, COALESCE(f.name, e.feed_url) AS show,
                   (e.attempts >= ? OR e.summarize_attempts >= ?) AS is_retired
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.status != 'emailed'
            ORDER BY is_retired ASC, e.updated_at DESC
            LIMIT ?
            """,
            (MAX_ATTEMPTS, SUMMARIZE_TRANSPORT_HARD_CAP, limit),
        ).fetchall()

        skipped_rows = conn.execute(
            """
            SELECT COALESCE(f.name, e.feed_url) AS show, e.title, e.guid, e.published_at
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.terminal_reason = 'catchup_truncated'
            ORDER BY e.created_at DESC, e.published_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        feed_error_rows = conn.execute(
            """
            SELECT name, url, last_polled_at, last_error
            FROM feeds
            WHERE last_error IS NOT NULL AND last_error != ''
            ORDER BY last_polled_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    return {
        "available": True,
        "counts": counts,
        "active_counts": active_counts,
        "recent_delivered": [
            {
                "show": r["show"],
                "title": r["title"],
                "guid": r["guid"],
                "published_at": r["published_at"],
                "emailed_at": r["emailed_at"],
                "duration_seconds": r["duration_seconds"],
                "has_transcript": _has_transcript(data_dir, r["transcript_path"]),
            }
            for r in recent_rows
        ],
        "in_progress": [
            {
                "show": r["show"],
                "title": r["title"],
                "guid": r["guid"],
                "status": r["status"],
                "attempts": r["attempts"],
                "summarize_attempts": r["summarize_attempts"],
                "retired": bool(r["is_retired"]),
                "last_error": r["last_error"],
                "updated_at": r["updated_at"],
            }
            for r in in_progress_rows
        ],
        "held_deliveries": [dict(r) for r in held_rows],
        # New episodes that exceeded a feed's max_new_per_tick and were never sent.
        "skipped_new": [dict(r) for r in skipped_rows],
        "feed_errors": [dict(r) for r in feed_error_rows],
    }


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_query_terms(query: str) -> list[str]:
    """Parse search query into normalized terms/phrases, stripping outer quotes."""
    try:
        raw_terms = shlex.split(query)
    except ValueError:
        raw_terms = [t.strip('"').strip("'") for t in query.split()]
    return [t.casefold().strip() for t in raw_terms if t.strip()]


def _fts5_query(terms: list[str]) -> str:
    """Build a safe FTS5 AND query with each term/phrase double-quoted."""
    return " ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _search_via_fts5(
    conn: sqlite3.Connection,
    *,
    data_dir: Path,
    terms: list[str],
    feed_filter: str | None,
    limit: int,
) -> tuple[int, list[dict[str, Any]]] | None:
    """Query the FTS5 index when present and populated; return None to fall back."""
    # unicode61 does not segment CJK characters; fall back to substring scan.
    if any(_CJK_RE.search(t) for t in terms):
        return None
    try:
        has_rows = conn.execute("SELECT 1 FROM episode_search LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None
    if has_rows is None:
        return None

    fts_query = _fts5_query(terms)
    where = "WHERE episode_search MATCH ?"
    params: list[Any] = [fts_query]
    if feed_filter:
        where += " AND lower(s.show) LIKE ? ESCAPE '\\'"
        params.append(f"%{_escape_like(feed_filter)}%")

    count_sql = f"SELECT COUNT(*) AS n FROM episode_search s {where}"
    sql = f"""
        SELECT s.feed_url, s.guid, s.show, s.title,
               e.published_at, e.emailed_at, e.duration_seconds,
               e.status, e.transcript_path,
               snippet(episode_search, 5, '\x01', '\x02', '…', 24) AS transcript_snippet,
               snippet(episode_search, 4, '\x01', '\x02', '…', 24) AS summary_snippet,
               bm25(episode_search, 0.0, 0.0, 4.0, 5.0, 2.0, 1.0) AS rank
        FROM episode_search s
        LEFT JOIN episodes e ON e.feed_url = s.feed_url AND e.guid = s.guid
        {where}
        ORDER BY rank ASC LIMIT ?
    """
    try:
        total_row = conn.execute(count_sql, params).fetchone()
        total_matches = int(total_row["n"]) if total_row else 0
        rows = conn.execute(sql, [*params, limit]).fetchall()
    except sqlite3.OperationalError:
        return None

    results: list[dict[str, Any]] = []
    for r in rows:
        clean_file, raw_file = _resolve_transcript_paths(data_dir, r["transcript_path"])
        t_kind = (
            "cleaned" if clean_file is not None and os.access(clean_file, os.R_OK)
            else ("raw" if raw_file is not None and os.access(raw_file, os.R_OK) else None)
        )
        t_raw = str(r["transcript_snippet"] or "")
        s_raw = str(r["summary_snippet"] or "")
        t_matched = "\x01" in t_raw
        s_matched = "\x01" in s_raw
        t_snip = t_raw.replace("\x01", "").replace("\x02", "").strip()
        s_snip = s_raw.replace("\x01", "").replace("\x02", "").strip()
        title_lower = f"{r['show']} {r['title']}".casefold()
        if all(term in title_lower for term in terms):
            match_source = "title"
            snippet_text = s_snip or t_snip or str(r["title"])
        elif s_matched and not t_matched:
            match_source = "summary"
            snippet_text = s_snip
        elif t_matched:
            match_source = "transcript"
            snippet_text = t_snip
        elif s_matched:
            match_source = "summary"
            snippet_text = s_snip
        elif any(term in title_lower for term in terms):
            match_source = "title"
            snippet_text = s_snip or t_snip or str(r["title"])
        else:
            match_source = "transcript"
            snippet_text = t_snip or s_snip
        results.append({
            "show": str(r["show"] or ""),
            "title": str(r["title"] or ""),
            "guid": r["guid"],
            "feed_url": r["feed_url"],
            "published_at": r["published_at"],
            "emailed_at": r["emailed_at"],
            "duration_seconds": r["duration_seconds"],
            "status": r["status"],
            "transcript_kind": t_kind,
            "match_source": match_source,
            "snippet": " ".join(snippet_text.split()),
        })
    return total_matches, results


def search_transcripts(
    data_dir: Path | None,
    *,
    query: str,
    feed: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search titles, summaries, and saved transcripts across episodes.

    Uses the SQLite FTS5 BM25 index when populated, falling back transparently
    to a linear scan on databases that have not been indexed yet or for CJK queries.
    """
    db_path = _db_path(data_dir)
    if db_path is None or data_dir is None:
        return {
            "available": False,
            "reason": "state.db is not available (set PODCAST_DIGEST_DATA_DIR)",
        }
    terms = _parse_query_terms(query)
    if not terms:
        return {"error": "query must not be empty"}
    limit = max(1, min(limit, 50))
    feed_filter = feed.casefold().strip() if feed else None

    with _open_readonly(db_path) as conn:
        fts_hit = _search_via_fts5(
            conn, data_dir=data_dir, terms=terms, feed_filter=feed_filter, limit=limit,
        )
        if fts_hit is not None:
            total_matches, fts_results = fts_hit
            return {
                "available": True,
                "engine": "fts5",
                "query": query,
                "total_matches": total_matches,
                "results": fts_results,
            }
        indexed_transcripts: dict[tuple[str, str], str] = {}
        with contextlib.suppress(sqlite3.OperationalError):
            for srow in conn.execute("SELECT feed_url, guid, transcript FROM episode_search"):
                indexed_transcripts[(str(srow["feed_url"]), str(srow["guid"]))] = str(
                    srow["transcript"] or ""
                )
        rows = conn.execute(
            """
            SELECT e.feed_url, e.guid, e.title, e.published_at, e.duration_seconds,
                   e.status, e.emailed_at, e.summary_html, e.transcript_path,
                   COALESCE(f.name, e.feed_url) AS show
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.summary_html IS NOT NULL OR e.transcript_path IS NOT NULL
            ORDER BY COALESCE(e.emailed_at, e.published_at, e.updated_at) DESC
            """
        ).fetchall()
        seen_keys = {(str(r["feed_url"]), str(r["guid"])) for r in rows}
        missing_keys = [k for k in indexed_transcripts if k not in seen_keys]
        if missing_keys:
            rows = list(rows)
            for m_feed, m_guid in missing_keys:
                extra = conn.execute(
                    """
                    SELECT e.feed_url, e.guid, e.title, e.published_at, e.duration_seconds,
                           e.status, e.emailed_at, e.summary_html, e.transcript_path,
                           COALESCE(f.name, e.feed_url) AS show
                    FROM episodes e
                    LEFT JOIN feeds f ON f.url = e.feed_url
                    WHERE e.feed_url = ? AND e.guid = ?
                    """,
                    (m_feed, m_guid),
                ).fetchone()
                if extra is not None:
                    rows.append(extra)

    matches: list[tuple[int, dict[str, Any]]] = []
    for r in rows:
        show = str(r["show"] or "")
        if feed_filter and feed_filter not in show.casefold():
            continue
        title = str(r["title"] or "")
        summary_text = _html_to_text(r["summary_html"]) if r["summary_html"] else ""
        t_kind, t_text = _read_transcript(data_dir, r["transcript_path"])
        t_text = t_text or indexed_transcripts.get((str(r["feed_url"]), str(r["guid"])), "")

        combined_lower = "\n".join((show, title, summary_text, t_text)).casefold()
        if not all(term in combined_lower for term in terms):
            continue

        title_lower = f"{show} {title}".casefold()
        summary_lower = summary_text.casefold()
        score = 0
        match_source = "transcript"
        snippet_source = t_text
        if any(term in title_lower for term in terms):
            score += 5
            match_source = "title"
            snippet_source = summary_text or t_text or title
        if summary_text and all(term in summary_lower for term in terms):
            score += 3
            if match_source == "transcript":
                match_source = "summary"
                snippet_source = summary_text
        if t_text:
            t_lower = t_text.casefold()
            score += min(10, sum(t_lower.count(term) for term in terms))
            if match_source == "transcript":
                snippet_source = t_text

        matches.append((
            score,
            {
                "show": show,
                "title": title,
                "guid": r["guid"],
                "feed_url": r["feed_url"],
                "published_at": r["published_at"],
                "emailed_at": r["emailed_at"],
                "duration_seconds": r["duration_seconds"],
                "status": r["status"],
                "transcript_kind": t_kind,
                "match_source": match_source,
                "snippet": _snippet(snippet_source, terms),
            },
        ))

    matches.sort(key=lambda item: item[0], reverse=True)
    return {
        "available": True,
        "query": query,
        "total_matches": len(matches),
        "results": [item[1] for item in matches[:limit]],
    }


def _has_insights(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='predictions'"
    ).fetchone() is not None


_INSIGHTS_OFF = {
    "available": False,
    "reason": "no extracted insights yet (the engine needs PODCAST_DIGEST_INSIGHTS=true)",
}
_INSIGHT_EPISODE_SQL = """
    e.title, e.guid, e.feed_url, e.published_at, e.audio_url, i.extracted_at,
    COALESCE(f.name, e.feed_url) AS show
"""
_INSIGHT_JOINS_SQL = """
    JOIN episode_insights i ON i.feed_url = x.feed_url AND i.guid = x.guid
    JOIN episodes e ON e.feed_url = x.feed_url AND e.guid = x.guid
    LEFT JOIN feeds f ON f.url = e.feed_url
"""


def _insight_source(row: sqlite3.Row) -> dict[str, Any]:
    """Where a statement was made, with a link that starts there."""
    url = _canonical_episode_url(str(row["audio_url"] or ""))
    at = row["at_seconds"]
    if at is not None and url:
        url = f"{url}&t={at}s" if is_youtube_url(url) else f"{url.split('#', 1)[0]}#t={at}"
    return {
        "speaker": row["speaker"],
        "at": None if at is None else f"{at // 3600:02d}:{at % 3600 // 60:02d}:{at % 60:02d}",
        "show": str(row["show"]),
        "title": str(row["title"]),
        "guid": str(row["guid"]),
        "published_at": row["published_at"],
        "url": url,
    }


def company_mentions(
    data_dir: Path | None, *, company: str | None = None, published_since: str | None = None,
    extracted_after: str | None = None, limit: int = 20,
) -> dict[str, Any]:
    """What episodes said about companies, newest episode first.

    ``company`` is a ticker or part of a name. ``extracted_after`` with the
    returned ``cursor`` lets a consumer fetch each mention exactly once.
    """
    db_path = _db_path(data_dir)
    if db_path is None:
        return dict(_INSIGHTS_OFF)
    where, params = ["1=1"], []
    needle = (company or "").strip().lstrip("$")
    if needle:
        where.append("(x.ticker = ? COLLATE NOCASE OR x.name LIKE ? ESCAPE '\\')")
        params += [needle, f"%{_escape_like(needle)}%"]
    if published_since:
        where.append("e.published_at >= ?")
        params.append(published_since)
    if extracted_after:
        where.append("i.extracted_at > ?")
        params.append(extracted_after)
    with _open_readonly(db_path) as conn:
        if not _has_insights(conn):
            return dict(_INSIGHTS_OFF)
        # Read before the rows: a later extraction then falls after the cursor.
        cursor = conn.execute("SELECT MAX(extracted_at) FROM episode_insights").fetchone()[0]
        rows = conn.execute(
            f"SELECT x.*, {_INSIGHT_EPISODE_SQL} FROM company_mentions x {_INSIGHT_JOINS_SQL} "
            f"WHERE {' AND '.join(where)} AND i.extracted_at <= ? "
            "ORDER BY e.published_at DESC, x.position LIMIT ?",
            (*params, cursor or "", limit),
        ).fetchall()
    return {
        "available": True,
        "cursor": cursor,
        "count": len(rows),
        "mentions": [
            {"company": r["name"], "ticker": r["ticker"] or None, "stance": r["stance"],
             "point": r["point"], **_insight_source(r), "extracted_at": r["extracted_at"]}
            for r in rows
        ],
    }


def predictions(
    data_dir: Path | None, *, query: str | None = None, due_before: str | None = None,
    published_since: str | None = None, limit: int = 20,
) -> dict[str, Any]:
    """Dated, checkable calls made in episodes. With ``due_before``: those whose
    stated horizon ends by then, soonest first; else newest episode first."""
    db_path = _db_path(data_dir)
    if db_path is None:
        return dict(_INSIGHTS_OFF)
    where, params, order = ["1=1"], [], "e.published_at DESC, x.position"
    for term in (query or "").split():
        where.append("(x.claim || ' ' || x.subject || ' ' || x.speaker) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(term)}%")
    if published_since:
        where.append("e.published_at >= ?")
        params.append(published_since)
    if due_before:
        where.append("x.by_date != '' AND x.by_date <= ?")
        params.append(due_before)
        order = "x.by_date, e.published_at"
    with _open_readonly(db_path) as conn:
        if not _has_insights(conn):
            return dict(_INSIGHTS_OFF)
        rows = conn.execute(
            f"SELECT x.*, {_INSIGHT_EPISODE_SQL} FROM predictions x {_INSIGHT_JOINS_SQL} "
            f"WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?",
            (*params, limit),
        ).fetchall()
    return {
        "available": True,
        "count": len(rows),
        "predictions": [
            {"claim": r["claim"], "subject": r["subject"], "by": r["by_date"] or None,
             "hedge": r["hedge"] or None, **_insight_source(r)}
            for r in rows
        ],
    }


def recent_episodes_for_web(
    data_dir: Path | None,
    *,
    feed: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return recent summarized/transcribed episodes for browsing in the Web UI."""
    db_path = _db_path(data_dir)
    if db_path is None or data_dir is None:
        return []
    bounded = max(1, min(int(limit), 50))
    feed_filter = feed.strip() if feed else ""
    where = "WHERE (e.summary_html IS NOT NULL AND TRIM(e.summary_html) != '') OR e.transcript_path IS NOT NULL"
    params: list[Any] = []
    if feed_filter:
        where += " AND lower(COALESCE(f.name, e.feed_url)) = lower(?)"
        params.append(feed_filter)
    sql = f"""
        SELECT e.feed_url, e.guid, e.title, e.published_at, e.emailed_at,
               e.duration_seconds, e.transcript_path,
               COALESCE(f.name, e.feed_url) AS show
        FROM episodes e
        LEFT JOIN feeds f ON f.url = e.feed_url
        {where}
        ORDER BY COALESCE(e.emailed_at, e.published_at, e.updated_at) DESC
        LIMIT ?
    """
    with _open_readonly(db_path) as conn:
        rows = conn.execute(sql, [*params, bounded]).fetchall()
    return [
        {
            "show": str(r["show"] or ""),
            "title": str(r["title"] or ""),
            "guid": str(r["guid"]),
            "feed_url": str(r["feed_url"]),
            "published_at": r["published_at"],
            "emailed_at": r["emailed_at"],
            "duration_seconds": r["duration_seconds"],
            "has_transcript": _has_transcript(data_dir, r["transcript_path"]),
        }
        for r in rows
    ]


def get_episode(
    data_dir: Path | None,
    *,
    query_or_guid: str,
    feed: str | None = None,
    include_transcript: bool = True,
    max_chars: int = 40_000,
    offset: int = 0,
) -> dict[str, Any]:
    """Fetch one episode's metadata, summary, and (optionally sliced) transcript."""
    db_path = _db_path(data_dir)
    if db_path is None or data_dir is None:
        return {
            "available": False,
            "reason": "state.db is not available (set PODCAST_DIGEST_DATA_DIR)",
        }
    needle = query_or_guid.strip()
    if not needle:
        return {"error": "query_or_guid must not be empty"}
    max_chars = max(1_000, min(max_chars, 200_000))
    offset = max(0, offset)
    feed_filter = feed.strip() if feed else None

    def _pick_by_feed(rows: list[sqlite3.Row]) -> sqlite3.Row | None:
        if not rows:
            return None
        if not feed_filter:
            return rows[0]
        needle_cf = feed_filter.casefold()
        exact = [
            r for r in rows
            if str(r["feed_url"]) == feed_filter or str(r["show"] or "").casefold() == needle_cf
        ]
        if exact:
            return exact[0]
        partial = [
            r for r in rows
            if needle_cf in str(r["show"] or "").casefold()
        ]
        return partial[0] if partial else None

    with _open_readonly(db_path) as conn:
        guid_candidates = conn.execute(
            """
            SELECT e.feed_url, e.guid, COALESCE(f.name, e.feed_url) AS show
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.guid = ?
            ORDER BY COALESCE(e.emailed_at, e.updated_at) DESC
            """,
            (needle,),
        ).fetchall()
        chosen = _pick_by_feed(guid_candidates)
        if chosen is None:
            like = f"%{_escape_like(needle)}%"
            like_candidates = conn.execute(
                """
                SELECT e.feed_url, e.guid, COALESCE(f.name, e.feed_url) AS show
                FROM episodes e
                LEFT JOIN feeds f ON f.url = e.feed_url
                WHERE e.title LIKE ? ESCAPE '\\' OR f.name LIKE ? ESCAPE '\\'
                ORDER BY COALESCE(e.emailed_at, e.published_at, e.updated_at) DESC
                """,
                (like, like),
            ).fetchall()
            chosen = _pick_by_feed(like_candidates)
        row = (
            conn.execute(
                """
                SELECT e.*, COALESCE(f.name, e.feed_url) AS show
                FROM episodes e
                LEFT JOIN feeds f ON f.url = e.feed_url
                WHERE e.feed_url = ? AND e.guid = ?
                """,
                (chosen["feed_url"], chosen["guid"]),
            ).fetchone()
            if chosen is not None else None
        )

    if row is None:
        return {"available": True, "found": False, "query_or_guid": query_or_guid}

    t_kind, t_text = _read_transcript(data_dir, row["transcript_path"])
    from podcast_digest.sanitize import sanitize_summary_html

    raw_summary_html = str(row["summary_html"]) if row["summary_html"] else ""
    clean_summary_html = sanitize_summary_html(raw_summary_html).strip() if raw_summary_html else None
    summary_text = _html_to_text(raw_summary_html).strip() if raw_summary_html else None
    result: dict[str, Any] = {
        "available": True,
        "found": True,
        "show": row["show"],
        "title": row["title"],
        "guid": row["guid"],
        "feed_url": row["feed_url"],
        "published_at": row["published_at"],
        "emailed_at": row["emailed_at"],
        "duration_seconds": row["duration_seconds"],
        "status": row["status"],
        "summary": summary_text,
        "summary_html": clean_summary_html,
        "transcript_kind": t_kind,
        "transcript_total_chars": len(t_text) if t_text is not None else 0,
    }
    if include_transcript and t_text is not None:
        sliced = t_text[offset : offset + max_chars]
        result["transcript_offset"] = offset
        result["transcript_truncated"] = (offset + len(sliced)) < len(t_text)
        result["transcript"] = sliced
    elif include_transcript:
        result["transcript_offset"] = 0
        result["transcript_truncated"] = False
        result["transcript"] = None
    return result


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _canonical_episode_url(raw_url: str) -> str:
    ep_url = raw_url.strip()
    if ep_url and ("youtube.com" in ep_url or "youtu.be" in ep_url):
        try:
            return canonical_watch_url(extract_video_id(ep_url))
        except Exception:
            return ep_url
    return ep_url


def _safe_attachment_slug(text: str, *, max_len: int = 80) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return (slug[:max_len].strip("-") or "transcript")


def list_recent_episodes(
    data_dir: Path | None,
    *,
    from_date: str,
    to_date: str | None = None,
    shows: list[str] | None = None,
    exact_shows: list[str] | None = None,
    feed_urls: set[str] | None = None,
    query: str | None = None,
    limit: int = 30,
    max_summary_chars: int = 2_500,
    delivered_only: bool = False,
    include_summary: bool = True,
) -> dict[str, Any]:
    """Return recently summarized episodes in a UTC date window for downstream digest synthesis."""
    db_path = _db_path(data_dir)
    if db_path is None or data_dir is None:
        return {
            "ok": False,
            "available": False,
            "reason": "state.db is not available (set PODCAST_DIGEST_DATA_DIR)",
        }
    from_clean = from_date.strip()
    if not _ISO_DATE_RE.fullmatch(from_clean):
        raise ValueError("from_date must be YYYY-MM-DD")
    to_clean = to_date.strip() if to_date else None
    if to_clean is not None and not _ISO_DATE_RE.fullmatch(to_clean):
        raise ValueError("to_date must be YYYY-MM-DD")

    # Room for the catch-up after an outage: one brief must see all of it.
    limit = max(1, min(int(limit), 200))
    max_summary_chars = max(200, min(int(max_summary_chars), 12_000))
    show_filters = [s.strip().casefold() for s in (shows or []) if s and s.strip()]
    exact_show_filters = [s.strip().casefold() for s in (exact_shows or []) if s and s.strip()]
    terms = [t for t in re.split(r"\s+", (query or "").strip().casefold()) if t]

    if feed_urls is not None and not feed_urls:
        return {
            "ok": True,
            "available": True,
            "from_date": from_clean,
            "to_date": to_clean,
            "count": 0,
            "episodes": [],
        }

    status_clause = (
        "e.status = 'emailed' AND e.emailed_at IS NOT NULL"
        if delivered_only
        else "e.status IN ('emailed', 'summarized')"
    )
    sql = f"""
        SELECT e.feed_url, e.guid, e.title, e.published_at, e.emailed_at, e.updated_at,
               e.duration_seconds, e.audio_url, e.summary_html, e.status,
               COALESCE(f.name, e.feed_url) AS show
        FROM episodes e
        LEFT JOIN feeds f ON f.url = e.feed_url
        WHERE {status_clause}
          AND e.summary_html IS NOT NULL
          AND TRIM(e.summary_html) != ''
          AND substr(COALESCE(e.emailed_at, e.updated_at), 1, 10) >= ?
    """
    params: list[Any] = [from_clean]
    if to_clean is not None:
        sql += " AND substr(COALESCE(e.emailed_at, e.updated_at), 1, 10) <= ?"
        params.append(to_clean)
    if feed_urls is not None:
        sorted_urls = sorted(feed_urls)
        placeholders = ",".join("?" for _ in sorted_urls)
        sql += f" AND e.feed_url IN ({placeholders})"
        params.extend(sorted_urls)
    if exact_show_filters:
        placeholders = ",".join("?" for _ in exact_show_filters)
        sql += f" AND lower(COALESCE(f.name, e.feed_url)) IN ({placeholders})"
        params.extend(exact_show_filters)
    sql += " ORDER BY COALESCE(e.emailed_at, e.updated_at) DESC LIMIT 200"

    with _open_readonly(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    episodes: list[dict[str, Any]] = []
    for row in rows:
        show_name = str(row["show"] or "").strip()
        if exact_show_filters and show_name.casefold() not in exact_show_filters:
            continue
        if show_filters and not any(sf in show_name.casefold() for sf in show_filters):
            continue
        title = str(row["title"] or "").strip()
        summary_text = ""
        if include_summary or terms:
            summary_text = _html_to_text(str(row["summary_html"])).strip()
            if not summary_text:
                continue
        if terms:
            haystack = f"{show_name} {title} {summary_text}".casefold()
            if not all(term in haystack for term in terms):
                continue
        ep_url = _canonical_episode_url(str(row["audio_url"] or ""))
        episodes.append({
            "guid": str(row["guid"]),
            "feed_url": str(row["feed_url"]),
            "show": show_name,
            "title": title,
            "published_at": row["published_at"],
            "emailed_at": row["emailed_at"] or row["updated_at"],
            "duration_seconds": row["duration_seconds"],
            "url": ep_url,
            "summary": summary_text[:max_summary_chars] if include_summary else "",
        })
        if len(episodes) >= limit:
            break

    return {
        "ok": True,
        "available": True,
        "from_date": from_clean,
        "to_date": to_clean,
        "count": len(episodes),
        "episodes": episodes,
    }


def get_episode_envelope(
    data_dir: Path | None,
    *,
    feed_url: str,
    guid: str,
    include_attachments: bool = True,
) -> dict[str, Any]:
    """Return one episode's rendered classic email envelope without legacy recipient addresses."""
    db_path = _db_path(data_dir)
    if db_path is None or data_dir is None:
        return {
            "ok": False,
            "available": False,
            "reason": "state.db is not available (set PODCAST_DIGEST_DATA_DIR)",
        }
    clean_feed = feed_url.strip()
    clean_guid = guid.strip()
    if not clean_feed or not clean_guid:
        raise ValueError("feed_url and guid are required")

    with _open_readonly(db_path) as conn:
        row = conn.execute(
            """
            SELECT e.feed_url, e.guid, e.title, e.published_at, e.emailed_at, e.updated_at,
                   e.duration_seconds, e.audio_url, e.summary_html, e.transcript_path,
                   COALESCE(f.name, e.feed_url) AS show
            FROM episodes e
            LEFT JOIN feeds f ON f.url = e.feed_url
            WHERE e.feed_url = ? AND e.guid = ?
              AND e.summary_html IS NOT NULL
              AND TRIM(e.summary_html) != ''
            """,
            (clean_feed, clean_guid),
        ).fetchone()
        if row is None:
            return {"ok": False, "found": False, "error": "episode not found"}
        deliv = conn.execute(
            "SELECT envelope FROM digest_deliveries WHERE feed_url = ? AND guid = ?",
            (clean_feed, clean_guid),
        ).fetchone()

    show_name = str(row["show"] or "").strip()
    title = str(row["title"] or "").strip()
    audio_url = str(row["audio_url"] or "").strip()
    ep_url = _canonical_episode_url(audio_url)
    from podcast_digest.pipeline import _link_youtube_timestamps
    from podcast_digest.sanitize import sanitize_summary_html

    clean_summary_html = _link_youtube_timestamps(
        sanitize_summary_html(str(row["summary_html"])),
        audio_url,
    ).strip()
    summary_text = _html_to_text(str(row["summary_html"])).strip()

    attachments: list[dict[str, str]] = []
    if deliv is not None and deliv["envelope"]:
        # Project strictly subject/body_html/attachments; never expose legacy `to`.
        env = Envelope.parse(str(deliv["envelope"]))
        subject = env.subject
        body_html = env.body_html
        if include_attachments:
            for att in env.attachments:
                if not att.content:
                    continue
                attachments.append({
                    "filename": att.name,
                    "content_type": att.content_type,
                    "content_base64": base64.b64encode(att.content).decode("ascii"),
                })
    else:
        subject = _build_subject(show_name, title, row["duration_seconds"])
        body_html = _wrap_email(
            str(row["summary_html"]),
            show_name,
            title,
            audio_url,
            published_at=row["published_at"],
            duration_seconds=row["duration_seconds"],
        )

    if include_attachments and not attachments:
        # Finalized digest_deliveries rows prune attachment bytes from JSON;
        # fall back to the transcript file on disk so callers still receive it.
        t_kind, t_text = _read_transcript(data_dir, row["transcript_path"])
        if t_kind and t_text:
            ext = "md" if t_kind == "cleaned" else "txt"
            ctype = (
                "text/markdown; charset=utf-8"
                if t_kind == "cleaned"
                else "text/plain; charset=utf-8"
            )
            slug = _safe_attachment_slug(f"{show_name}-{title}")
            attachments.append({
                "filename": f"{slug}.{ext}",
                "content_type": ctype,
                "content_base64": base64.b64encode(t_text.encode("utf-8")).decode("ascii"),
            })

    from podcast_digest_mcp.identity import BUILD as mcp_build

    return {
        "ok": True,
        "found": True,
        "show": show_name,
        "title": title,
        "guid": str(row["guid"]),
        "feed_url": str(row["feed_url"]),
        "url": ep_url,
        "published_at": row["published_at"],
        "emailed_at": row["emailed_at"] or row["updated_at"],
        "duration_seconds": row["duration_seconds"],
        "subject": subject,
        "body_html": body_html,
        "summary_html": clean_summary_html,
        "summary_text": summary_text,
        "producer": {
            "service": mcp_build.service,
            "version": mcp_build.version,
            "source_revision": mcp_build.source_revision,
        },
        "attachments": attachments,
    }
