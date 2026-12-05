"""Read/write feeds.toml while preserving comments and key order.

The digest re-parses feeds.toml on every poll tick, so an atomic in-place
rewrite is picked up live with no restart. The bind-mount on the digest side
is the directory (not the single file), so a tempfile+rename within the same
dir lands at the same logical path with a new inode — the container's next
open() sees the new contents.

Schema mirrors podcast_digest.config.Feed: every entry has `name` plus exactly
one source field (`rss_url`, `search`, `youtube`, `youtube_video`, or
`audio_url`), and an optional stable `id`.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

import tomlkit

from podcast_digest.config import FeedsFile, compute_stable_feed_id
from podcast_digest.feeds import FeedError
from podcast_digest.youtube import extract_video_id

_ONESHOT_SOURCES = frozenset({"youtube_video", "audio_url"})


@dataclass(frozen=True)
class FeedEntry:
    name: str
    rss_url: str | None
    search: str | None
    youtube: str | None
    youtube_video: str | None
    audio_url: str | None
    min_minutes: int | None
    # Non-English spoken language as a bare ISO-639-1 code (e.g. "zh"); None/"en"
    # keeps the English transcription path. Mirrors podcast_digest.config.Feed.
    language: str | None = None
    # Episode metadata captured at ingest for audio one-shots (Apple episode →
    # enclosure). Mirrors podcast_digest.config.Feed; unset for every other source.
    published_at: str | None = None
    duration_seconds: int | None = None
    # Real podcast/show name for a one-shot (its `name` is the episode title).
    show: str | None = None
    # Stable URL-safe identifier (backfilled deterministically for legacy entries).
    id: str | None = None

    @property
    def source_kind(self) -> str | None:
        for key in ("rss_url", "search", "youtube", "youtube_video", "audio_url"):
            if getattr(self, key):
                return key
        return None

    @property
    def source_value(self) -> str | None:
        kind = self.source_kind
        return getattr(self, kind) if kind else None

    @property
    def is_oneoff(self) -> bool:
        return self.source_kind in _ONESHOT_SOURCES

    @property
    def effective_id(self) -> str:
        if self.id:
            return self.id
        return compute_stable_feed_id(self.source_kind or "unknown", self.source_value or self.name)


@dataclass(frozen=True)
class FeedsDoc:
    recipient: str
    poll_seconds: int
    feeds: list[FeedEntry]
    min_minutes: int = 0


# One lock per process — serialises concurrent ingest() writers.
_WRITE_LOCK = asyncio.Lock()


def _table_effective_id(table) -> str:
    explicit = _opt_str(table, "id")
    if explicit and explicit.strip():
        return explicit.strip()
    for key in ("rss_url", "search", "youtube", "youtube_video", "audio_url"):
        val = _opt_str(table, key)
        if val:
            return compute_stable_feed_id(key, val)
    return compute_stable_feed_id("name", str(table.get("name", "")))


def generate_feed_id(name: str, existing_ids: set[str]) -> str:
    """Generate a URL-safe, short, unique feed ID."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:24] or "feed"
    for _ in range(100):
        candidate = f"{slug}-{secrets.token_hex(3)}"
        if candidate not in existing_ids:
            return candidate
    return f"feed-{secrets.token_hex(6)}"


def read(path: Path) -> FeedsDoc:
    raw = tomlkit.parse(path.read_text(encoding="utf-8"))
    feeds: list[FeedEntry] = []
    for f in raw.get("feeds", []):
        feeds.append(FeedEntry(
            id=_opt_str(f, "id"),
            name=str(f["name"]),
            rss_url=_opt_str(f, "rss_url"),
            search=_opt_str(f, "search"),
            youtube=_opt_str(f, "youtube"),
            youtube_video=_opt_str(f, "youtube_video"),
            audio_url=_opt_str(f, "audio_url"),
            min_minutes=_opt_int(f, "min_minutes"),
            language=_opt_str(f, "language"),
            published_at=_opt_str(f, "published_at"),
            duration_seconds=_opt_int(f, "duration_seconds"),
            show=_opt_str(f, "show"),
        ))
    recipient = raw.get("recipient")
    if recipient is None:
        raise ValueError(f"{path} is missing the required 'recipient' key")
    return FeedsDoc(
        recipient=str(recipient),
        poll_seconds=int(raw.get("poll_seconds", 21600)),
        feeds=feeds,
        min_minutes=int(raw.get("min_minutes", 0)),
    )


def backfill_feed_ids(path: Path) -> FeedsDoc:
    """Assign deterministic `id` values to any legacy [[feeds]] entries lacking one.

    Idempotent and atomic: does not rewrite the file when all entries already have IDs.
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    raw = tomlkit.parse(path.read_text(encoding="utf-8"))
    feeds = raw.get("feeds") or []
    used: set[str] = set()
    for f in feeds:
        existing_id = _opt_str(f, "id")
        if existing_id and existing_id.strip():
            used.add(existing_id.strip())
    changed = False
    for f in feeds:
        existing_id = _opt_str(f, "id")
        if existing_id and existing_id.strip():
            continue
        fid = _table_effective_id(f)
        if fid in used:
            fid = generate_feed_id(str(f.get("name", "feed")), used)
        used.add(fid)
        f["id"] = fid
        changed = True
    if changed:
        rendered = tomlkit.dumps(raw)
        FeedsFile.model_validate(tomllib.loads(rendered))
        _atomic_write(path, rendered)
    return read(path)


def _opt_str(table, key: str) -> str | None:
    v = table.get(key)
    return str(v) if v is not None else None


def _opt_int(table, key: str) -> int | None:
    v = table.get(key)
    return int(v) if v is not None else None


async def add_feed(
    path: Path,
    *,
    name: str,
    rss_url: str | None = None,
    search: str | None = None,
    youtube: str | None = None,
    youtube_video: str | None = None,
    audio_url: str | None = None,
    min_minutes: int | None = None,
    language: str | None = None,
    published_at: str | None = None,
    duration_seconds: int | None = None,
    show: str | None = None,
) -> tuple[str, str]:
    """Dedup-check and append a [[feeds]] entry atomically.

    Returns ``("added", name)`` on append, or ``("already_subscribed", existing)``
    if an entry with the same name or same source value already exists.
    """
    status, resolved_name, _feed_id = await add_feed_with_id(
        path,
        name=name,
        rss_url=rss_url,
        search=search,
        youtube=youtube,
        youtube_video=youtube_video,
        audio_url=audio_url,
        min_minutes=min_minutes,
        language=language,
        published_at=published_at,
        duration_seconds=duration_seconds,
        show=show,
    )
    return status, resolved_name


async def add_feed_with_id(
    path: Path,
    *,
    name: str,
    rss_url: str | None = None,
    search: str | None = None,
    youtube: str | None = None,
    youtube_video: str | None = None,
    audio_url: str | None = None,
    min_minutes: int | None = None,
    language: str | None = None,
    published_at: str | None = None,
    duration_seconds: int | None = None,
    show: str | None = None,
) -> tuple[str, str, str]:
    """Dedup-check and append a [[feeds]] entry atomically, returning `(status, name, feed_id)`."""
    sources = [s for s in (rss_url, search, youtube, youtube_video, audio_url) if s]
    if len(sources) != 1:
        raise ValueError(
            "exactly one of rss_url / search / youtube / youtube_video / audio_url "
            "must be set"
        )
    async with _WRITE_LOCK:
        return await asyncio.to_thread(
            _add_feed_blocking,
            path, name, rss_url, search, youtube, youtube_video, audio_url, min_minutes,
            language, published_at, duration_seconds, show,
        )


def _same_youtube_video(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        return extract_video_id(a) == extract_video_id(b)
    except (ValueError, FeedError):
        return False


def _add_feed_blocking(
    path: Path,
    name: str,
    rss_url: str | None,
    search: str | None,
    youtube: str | None,
    youtube_video: str | None,
    audio_url: str | None,
    min_minutes: int | None,
    language: str | None,
    published_at: str | None,
    duration_seconds: int | None,
    show: str | None,
) -> tuple[str, str, str]:
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    feeds = doc.get("feeds")
    if feeds is None:
        feeds = tomlkit.aot()
        doc["feeds"] = feeds

    existing_ids: set[str] = set()
    for f in feeds:
        existing_ids.add(_table_effective_id(f))

    for f in feeds:
        existing = str(f.get("name", ""))
        existing_id = _table_effective_id(f)
        if existing == name:
            return ("already_subscribed", existing, existing_id)
        if rss_url and _opt_str(f, "rss_url") == rss_url:
            return ("already_subscribed", existing, existing_id)
        if search and _opt_str(f, "search") == search:
            return ("already_subscribed", existing, existing_id)
        if youtube and _opt_str(f, "youtube") == youtube:
            return ("already_subscribed", existing, existing_id)
        if youtube_video and _same_youtube_video(_opt_str(f, "youtube_video"), youtube_video):
            return ("already_subscribed", existing, existing_id)
        if audio_url and _opt_str(f, "audio_url") == audio_url:
            return ("already_subscribed", existing, existing_id)

    new_id = generate_feed_id(name, existing_ids)
    entry = tomlkit.table()
    entry["id"] = new_id
    entry["name"] = name
    if rss_url:
        entry["rss_url"] = rss_url
    if search:
        entry["search"] = search
    if youtube:
        entry["youtube"] = youtube
    if youtube_video:
        entry["youtube_video"] = youtube_video
    if audio_url:
        entry["audio_url"] = audio_url
    # Non-English feeds route to the multilingual whisper model (`-l <language>`).
    if language:
        entry["language"] = language
    if min_minutes is not None:
        entry["min_minutes"] = min_minutes
    # Episode metadata for audio one-shots — write-once at ingest so the email
    # shows the real release date / runtime (Apple episode lookup).
    if published_at:
        entry["published_at"] = published_at
    if duration_seconds is not None and duration_seconds >= 0:
        entry["duration_seconds"] = duration_seconds
    if show:
        entry["show"] = show
    feeds.append(entry)

    rendered = tomlkit.dumps(doc)
    FeedsFile.model_validate(tomllib.loads(rendered))
    _atomic_write(path, rendered)
    return ("added", name, new_id)


async def remove_feed(path: Path, *, name: str) -> bool:
    """Remove a feed by exact name match. Returns True if anything was removed."""
    removed = await remove_feed_entries(path, name=name)
    return bool(removed)


async def remove_feed_entries(
    path: Path, *, name: str | None = None, feed_id: str | None = None
) -> list[FeedEntry]:
    """Remove matching feed entries by exact name or effective feed_id; returns removed entries."""
    async with _WRITE_LOCK:
        return await asyncio.to_thread(_remove_feed_entries_blocking, path, name, feed_id)


def _remove_feed_entries_blocking(
    path: Path, name: str | None, feed_id: str | None
) -> list[FeedEntry]:
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    feeds = doc.get("feeds")
    if not feeds:
        return []
    new_feeds = tomlkit.aot()
    removed: list[FeedEntry] = []
    for f in feeds:
        entry_name = str(f.get("name", ""))
        entry_id = _table_effective_id(f)
        matched = (name is not None and entry_name == name) or (
            feed_id is not None and entry_id == feed_id
        )
        if matched:
            removed.append(FeedEntry(
                id=_opt_str(f, "id") or entry_id,
                name=entry_name,
                rss_url=_opt_str(f, "rss_url"),
                search=_opt_str(f, "search"),
                youtube=_opt_str(f, "youtube"),
                youtube_video=_opt_str(f, "youtube_video"),
                audio_url=_opt_str(f, "audio_url"),
                min_minutes=_opt_int(f, "min_minutes"),
                language=_opt_str(f, "language"),
                published_at=_opt_str(f, "published_at"),
                duration_seconds=_opt_int(f, "duration_seconds"),
                show=_opt_str(f, "show"),
            ))
            continue
        new_feeds.append(f)
    if not removed:
        return []
    doc["feeds"] = new_feeds
    rendered = tomlkit.dumps(doc)
    FeedsFile.model_validate(tomllib.loads(rendered))
    _atomic_write(path, rendered)
    return removed


def _atomic_write(path: Path, content: str) -> None:
    # Unique tempfile in the SAME directory so os.replace is atomic across the
    # rename (same filesystem) and concurrent writers cannot collide. Preserve
    # any existing file's permissions; for a new file the kernel applies umask.
    existing_mode: int | None
    try:
        existing_mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    open_mode = existing_mode if existing_mode is not None else 0o666
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, open_mode)
    try:
        if existing_mode is not None:
            os.fchmod(fd, existing_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
