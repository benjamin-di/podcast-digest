"""The MCP tools clients call: ingest, preview, search_podcasts, follow, unfollow,
subscription_list, digest_status, search_transcripts, get_episode, library_remove,
subscription_remove, process_now.

Every tool reads or writes the shared config dir (and optional FollowStore) —
the digest container does everything downstream. No state.db writes, no background
tasks: a feed appended to the config file is processed by the digest. `ingest`
additionally bumps a wake sentinel (`process_now` does so on demand) so the digest
runs a tick within seconds instead of waiting out the poll interval.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from podcast_digest.feeds import FeedError, fetch_rss, parse_episodes
from podcast_digest.net import validate_outbound_url_async
from podcast_digest.wake import signal_wake
from podcast_digest.youtube import (
    list_channel_uploads,
    resolve_channel_feed,
    single_video_episode,
)

from . import apple, archive, feeds_io, lang, routing
from .context import caller_admin_var, caller_person_var
from .follows import FollowStore

logger = logging.getLogger(__name__)


def _caller_person() -> str:
    return caller_person_var.get().strip() or "local"


def _require_admin(follow_store: FollowStore | None) -> None:
    if follow_store is not None and not caller_admin_var.get():
        raise ToolError("admin privilege required")


async def perform_search_podcasts(
    feeds_path: Path,
    *,
    query: str,
    limit: int = 10,
    http: httpx.AsyncClient,
    follow_store: FollowStore | None = None,
    person_id: str = "",
) -> dict[str, Any]:
    """Search Apple Podcasts and annotate each result with library & follow state."""
    term = query.strip()
    if not term:
        return {"query": "", "count": 0, "results": []}
    try:
        hits = await apple.search_podcasts(term, limit=limit, http=http)
    except (ValueError, httpx.HTTPError) as exc:
        return {"query": term, "error": str(exc), "count": 0, "results": []}

    doc = (
        await asyncio.to_thread(feeds_io.read, feeds_path)
        if feeds_path.is_file()
        else feeds_io.FeedsDoc(recipient="", poll_seconds=21600, feeds=[])
    )
    followed = (
        await asyncio.to_thread(follow_store.followed_ids, person_id)
        if follow_store is not None and person_id
        else set()
    )
    by_url = {
        routing.strip_tracking_params(f.rss_url): f
        for f in doc.feeds
        if f.rss_url
    }
    by_name = {f.name.strip().casefold(): f for f in doc.feeds}

    enriched: list[dict[str, Any]] = []
    for item in hits:
        rss_clean = routing.strip_tracking_params(str(item.get("rss_url") or ""))
        name_key = str(item.get("name") or "").strip().casefold()
        existing = (by_url.get(rss_clean) if rss_clean else None) or by_name.get(name_key)
        fid = existing.effective_id if existing is not None else None
        enriched.append({
            **item,
            "in_library": existing is not None,
            "feed_id": fid,
            "following": bool(fid and fid in followed),
        })
    return {"query": term, "count": len(enriched), "results": enriched}


async def perform_preview(
    url: str,
    *,
    http: httpx.AsyncClient,
    http_sync: httpx.Client,
) -> dict[str, Any]:
    """Dry-run of ingest: classify URL and return metadata without writing."""
    try:
        c = await asyncio.to_thread(routing.classify, url, http=http_sync)

        if c.kind == "rss":
            body = await fetch_rss(c.canonical, client=http)
            rss_title, declared_lang, episodes = await asyncio.to_thread(
                _parse_rss_once, body,
            )
            name = rss_title or "(unknown)"
            titles = [e.title for e in episodes[:3]]
            return {
                "kind": "subscription",
                "source": "rss_url",
                "name": name,
                "rss_url": c.canonical,
                "latest_episodes": titles,
                "publisher_transcripts": any(e.transcripts for e in episodes[:3]),
                "language": lang.resolve_language(
                    None, declared_lang, [name, *titles],
                ),
            }

        if c.kind == "itunes_podcast":
            p = await apple.lookup_podcast(c.canonical, http=http)
            if error := await _publisher_url_error(p.rss_url):
                return {"error": error}
            body = await fetch_rss(p.rss_url, client=http)
            _rss_title, declared_lang, episodes = await asyncio.to_thread(
                _parse_rss_once, body,
            )
            titles = [e.title for e in episodes[:3]]
            return {
                "kind": "subscription",
                "source": "rss_url",
                "name": p.name,
                "rss_url": p.rss_url,
                "latest_episodes": titles,
                "publisher_transcripts": any(e.transcripts for e in episodes[:3]),
                "language": lang.resolve_language(
                    None, declared_lang, [p.name, *titles],
                ),
            }

        if c.kind == "youtube_channel":
            channel_feed = await resolve_channel_feed(c.canonical, client=http)
            channel_name, episodes = await list_channel_uploads(channel_feed, limit=5)
            titles = [e.title for e in episodes]
            return {
                "kind": "subscription",
                "source": "youtube",
                "name": channel_name or c.canonical,
                "youtube": c.canonical,
                "latest_episodes": titles[:3],
                "language": lang.resolve_language(None, None, [channel_name or "", *titles]),
            }

        if c.kind == "youtube_video":
            video_ep = await single_video_episode(c.canonical)
            return {
                "kind": "oneoff_youtube_video",
                "source": "youtube_video",
                "name": video_ep.title,
                "youtube_video": c.canonical,
                "duration_seconds": video_ep.duration_seconds,
                "language": lang.resolve_language(None, None, [video_ep.title]),
            }

        if c.kind == "audio":
            head = await _audio_head(c.canonical, http=http)
            audio_name = _audio_name(c.canonical, head) or c.canonical
            return {
                "kind": "oneoff_audio",
                "source": "audio_url",
                "name": audio_name,
                "audio_url": c.canonical,
                "content_type": head.get("content_type") or c.extra.get("content_type"),
                "size_bytes": head.get("size_bytes"),
                "language": lang.resolve_language(None, None, [audio_name]),
            }

        if c.kind == "itunes_episode":
            apple_ep = await apple.lookup_episode(
                c.canonical, c.extra["episode_track_id"], http=http,
            )
            if error := await _publisher_url_error(apple_ep.audio_url):
                return {"error": error}
            return {
                "kind": "oneoff_audio",
                "source": "audio_url",
                "name": apple_ep.title,
                "collection": apple_ep.collection_name,
                "audio_url": apple_ep.audio_url,
                "duration_seconds": apple_ep.duration_seconds,
                "published_at": apple_ep.published_at,
                "language": lang.resolve_language(
                    None, None, [apple_ep.title, apple_ep.collection_name or ""],
                ),
            }

        return {"error": f"unhandled classification: {c.kind}"}
    except (ValueError, FeedError, httpx.HTTPError) as e:
        return {"error": str(e)}


async def perform_ingest(
    feeds_path: Path,
    *,
    url: str,
    http: httpx.AsyncClient,
    http_sync: httpx.Client,
    data_dir: Path | None = None,
    follow_store: FollowStore | None = None,
    person_id: str = "",
    history_url: str = "",
    name: str | None = None,
    min_minutes: int | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    """Classify and add a feed or one-shot, auto-following for `person_id`."""
    if name is not None:
        name = name.strip() or None
    try:
        c = await asyncio.to_thread(routing.classify, url, http=http_sync)

        if c.kind == "rss":
            title, declared, titles = await _rss_meta(c.canonical, http=http)
            final_name = name or title or c.canonical
            lang_code = lang.resolve_language(language, declared, [final_name, *titles])
            return await _append(
                feeds_path,
                kind="subscription",
                name=final_name,
                rss_url=c.canonical,
                min_minutes=min_minutes,
                language=lang_code,
                follow_store=follow_store,
                person_id=person_id,
            )

        if c.kind == "itunes_podcast":
            p = await apple.lookup_podcast(c.canonical, http=http)
            if error := await _publisher_url_error(p.rss_url):
                return {"error": error}
            _title, declared, titles = await _rss_meta(p.rss_url, http=http)
            final_name = name or p.name
            lang_code = lang.resolve_language(language, declared, [final_name, *titles])
            return await _append(
                feeds_path,
                kind="subscription",
                name=final_name,
                rss_url=p.rss_url,
                min_minutes=min_minutes,
                language=lang_code,
                follow_store=follow_store,
                person_id=person_id,
            )

        if c.kind == "youtube_channel":
            channel_feed = await resolve_channel_feed(c.canonical, client=http)
            ch_name, titles = await _channel_meta(channel_feed)
            channel_name = name or ch_name or c.canonical
            lang_code = lang.resolve_language(language, None, [channel_name, *titles])
            return await _append(
                feeds_path,
                kind="subscription",
                name=channel_name,
                youtube=c.canonical,
                min_minutes=min_minutes,
                language=lang_code,
                follow_store=follow_store,
                person_id=person_id,
            )

        if c.kind == "youtube_video":
            archived = await asyncio.to_thread(
                archive.find_archived_oneoff,
                data_dir,
                source="youtube_video",
                value=c.canonical,
            )
            if archived is not None:
                return _archived_oneoff_response(
                    kind="oneoff_youtube_video",
                    archived=archived,
                    history_url=history_url,
                )
            video_name = name or await _youtube_video_title(c.canonical) or c.canonical
            lang_code = lang.resolve_language(language, None, [video_name])
            return await _append(
                feeds_path,
                kind="oneoff_youtube_video",
                name=video_name,
                youtube_video=c.canonical,
                min_minutes=min_minutes,
                language=lang_code,
                follow_store=follow_store,
                person_id=person_id,
            )

        if c.kind == "audio":
            clean_audio = routing.strip_tracking_params(c.canonical) or c.canonical
            archived = await asyncio.to_thread(
                archive.find_archived_oneoff,
                data_dir,
                source="audio_url",
                value=clean_audio,
            )
            if archived is not None:
                return _archived_oneoff_response(
                    kind="oneoff_audio",
                    archived=archived,
                    history_url=history_url,
                )
            audio_name = name or await _audio_title(c.canonical, http=http) or c.canonical
            lang_code = lang.resolve_language(language, None, [audio_name])
            return await _append(
                feeds_path,
                kind="oneoff_audio",
                name=audio_name,
                audio_url=c.canonical,
                min_minutes=min_minutes,
                language=lang_code,
                follow_store=follow_store,
                person_id=person_id,
            )

        if c.kind == "itunes_episode":
            ep = await apple.lookup_episode(
                c.canonical, c.extra["episode_track_id"], http=http,
            )
            if error := await _publisher_url_error(ep.audio_url):
                return {"error": error}
            clean_audio = routing.strip_tracking_params(ep.audio_url) or ep.audio_url
            archived = await asyncio.to_thread(
                archive.find_archived_oneoff,
                data_dir,
                source="audio_url",
                value=clean_audio,
            )
            if archived is not None:
                return _archived_oneoff_response(
                    kind="oneoff_audio",
                    archived=archived,
                    history_url=history_url,
                )
            final_name = name or ep.title
            lang_code = lang.resolve_language(
                language, None, [final_name, ep.collection_name or ""],
            )
            return await _append(
                feeds_path,
                kind="oneoff_audio",
                name=final_name,
                audio_url=ep.audio_url,
                min_minutes=min_minutes,
                language=lang_code,
                published_at=ep.published_at,
                duration_seconds=ep.duration_seconds,
                show=ep.collection_name,
                follow_store=follow_store,
                person_id=person_id,
            )

        return {"error": f"unhandled classification: {c.kind}"}
    except (ValueError, FeedError, httpx.HTTPError) as e:
        return {"error": str(e)}


def _archived_oneoff_response(
    *,
    kind: str,
    archived: dict[str, Any],
    history_url: str,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "kind": kind,
        "status": "already_archived",
        "already_archived": True,
        "name": archived.get("title") or archived.get("show") or "",
        "episode": archived,
    }
    if history_url:
        out["history_url"] = history_url
    return out


# Annotations tell clients which tools only read and which change state, so
# they can confirm destructive calls (MCP 2025-03-26; honoured by claude.ai,
# Claude Code, ChatGPT and Codex).
def register(
    mcp: FastMCP,
    *,
    feeds_path: Path,
    http: httpx.AsyncClient,
    http_sync: httpx.Client,
    data_dir: Path | None = None,
    follow_store: FollowStore | None = None,
    history_url: str = "",
) -> None:
    """Wire the MCP tools onto the FastMCP app."""

    # -- ingest -----------------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Add podcast or episode",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def ingest(
        url: Annotated[
            str,
            Field(
                description=(
                    "URL to add: RSS feed, Apple Podcasts show or episode, YouTube channel or video, "
                    "or direct audio file (.mp3/.m4a)."
                )
            ),
        ],
        name: Annotated[
            str | None,
            Field(description="Optional display name override; defaults to the resolved show, channel, or episode title."),
        ] = None,
        min_minutes: Annotated[
            int | None,
            Field(
                ge=0,
                description=(
                    "Optional minimum episode duration in minutes "
                    "(omit to inherit file default; 0 disables filtering)."
                ),
            ),
        ] = None,
        language: Annotated[
            str | None,
            Field(
                description=(
                    "Optional ISO-639-1 spoken language override (e.g. 'en', 'zh', 'ja'); "
                    "omitted auto-detects from feed metadata and titles."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Add a podcast/YouTube channel to the shared library or queue a one-shot episode, and auto-follow it for you.

        Classifies the URL automatically: RSS feeds, Apple Podcasts shows, and YouTube channels become
        recurring subscriptions; individual YouTube videos, Apple Podcasts episodes, and direct audio links
        are queued once. Idempotent: if a show is already in the shared library, it still follows it for you;
        if a one-shot episode is already archived, returns its existing episode metadata.
        """
        return await perform_ingest(
            feeds_path,
            url=url,
            http=http,
            http_sync=http_sync,
            data_dir=data_dir,
            follow_store=follow_store,
            person_id=_caller_person(),
            history_url=history_url,
            name=name,
            min_minutes=min_minutes,
            language=language,
        )

    # -- preview ----------------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Preview podcast URL",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def preview(
        url: Annotated[
            str,
            Field(description="Podcast, RSS, Apple Podcasts, YouTube, or direct audio URL to classify without saving."),
        ],
    ) -> dict[str, Any]:
        """Dry-run of ingest: resolve a URL and report its classification, detected language, and recent titles.

        Makes no writes. Returns feed/channel metadata and latest 3 titles (plus publisher transcript detection
        for RSS/Apple Podcasts), or episode title, duration, and enclosure/media metadata for one-shot URLs.
        """
        return await perform_preview(url, http=http, http_sync=http_sync)

    # -- search_podcasts --------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Search Apple Podcasts",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def search_podcasts(
        query: Annotated[
            str,
            Field(description="Show title or keywords to search on Apple Podcasts."),
        ],
        limit: Annotated[
            int,
            Field(ge=1, le=25, description="Maximum search results to return."),
        ] = 10,
    ) -> dict[str, Any]:
        """Search Apple Podcasts by name and indicate which shows are already in the shared library or followed by you."""
        return await perform_search_podcasts(
            feeds_path,
            query=query,
            limit=limit,
            http=http,
            follow_store=follow_store,
            person_id=_caller_person(),
        )

    # -- follow -----------------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Follow podcast show",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def follow(
        feed: Annotated[
            str,
            Field(description="Feed ID or exact show name from subscription_list to follow for your briefs."),
        ],
        starred: Annotated[
            bool | None,
            Field(description=(
                "true to star the show, false to unstar it; omit to leave stars alone. "
                "With no starred shows you get one email per episode of every followed show; "
                "once any show is starred, only starred shows send one."
            )),
        ] = None,
    ) -> dict[str, Any]:
        """Follow an existing show from the shared library so its episodes are included in your briefs.

        Also stars or unstars it: starred shows are the ones that send an email per episode."""
        if follow_store is None:
            raise ToolError("per-user follows are not enabled on this server")
        person_id = _caller_person()
        doc = await asyncio.to_thread(feeds_io.read, feeds_path)
        needle = feed.strip()
        entry = next(
            (
                f
                for f in doc.feeds
                if f.effective_id == needle or f.name.strip().casefold() == needle.casefold()
            ),
            None,
        )
        if entry is None:
            raise ToolError(f"feed not found in shared library: {needle}")
        oneoff_url = (
            archive.canonical_oneoff_feed_url(entry.source_kind, entry.source_value)
            if entry.is_oneoff
            else ""
        )
        newly_added = await asyncio.to_thread(
            follow_store.follow,
            person_id,
            entry.effective_id,
            is_oneoff=entry.is_oneoff,
            feed_url=oneoff_url,
        )
        if starred is not None and not entry.is_oneoff:
            await asyncio.to_thread(
                follow_store.set_starred, person_id, entry.effective_id, starred
            )
        starred_ids = await asyncio.to_thread(follow_store.starred_ids, person_id)
        return {
            "followed": True,
            "newly_followed": newly_added,
            "starred": entry.effective_id in starred_ids,
            "starred_count": len(starred_ids),
            "feed_id": entry.effective_id,
            "name": entry.name,
            "person_id": person_id,
        }

    # -- unfollow ---------------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Unfollow podcast show",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def unfollow(
        feed: Annotated[
            str,
            Field(description="Feed ID or exact show name from subscription_list to unfollow for your briefs."),
        ],
    ) -> dict[str, Any]:
        """Unfollow a show for yourself so it stops appearing in your briefs without removing it from the shared library."""
        if follow_store is None:
            raise ToolError("per-user follows are not enabled on this server")
        person_id = _caller_person()
        needle = feed.strip()
        feed_id = needle
        resolved_name = needle
        if feeds_path.is_file():
            doc = await asyncio.to_thread(feeds_io.read, feeds_path)
            entry = next(
                (
                    f
                    for f in doc.feeds
                    if f.effective_id == needle or f.name.strip().casefold() == needle.casefold()
                ),
                None,
            )
            if entry is not None:
                feed_id = entry.effective_id
                resolved_name = entry.name
        was_following = await asyncio.to_thread(follow_store.unfollow, person_id, feed_id)
        return {
            "unfollowed": True,
            "was_following": was_following,
            "feed_id": feed_id,
            "name": resolved_name,
            "person_id": person_id,
        }

    # -- subscription_list ------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "List podcast subscriptions",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def subscription_list(
        include_completed_oneoffs: Annotated[
            bool,
            Field(description="Include one-shot episodes that have already been processed (hidden by default)."),
        ] = False,
        followed_only: Annotated[
            bool,
            Field(description="Return only shows followed by the current caller."),
        ] = False,
    ) -> dict[str, Any]:
        """List configured recurring subscriptions and queued one-shot episodes with follow state and feed health.

        Completed one-shot episodes are omitted by default; pass include_completed_oneoffs=true to include them.
        Pass followed_only=true to see only shows you currently follow.
        """
        doc = await asyncio.to_thread(feeds_io.read, feeds_path)
        has_oneoffs = any(_feed_type(_source_of(f)) == "oneoff" for f in doc.feeds)
        completed = (
            set() if (include_completed_oneoffs or not has_oneoffs)
            else await asyncio.to_thread(archive.completed_oneoff_keys, data_dir)
        )
        person_id = _caller_person()
        followed_ids = (
            await asyncio.to_thread(follow_store.followed_ids, person_id)
            if follow_store is not None
            else set()
        )
        starred_ids = (
            await asyncio.to_thread(follow_store.starred_ids, person_id)
            if follow_store is not None
            else set()
        )
        counts_map = (
            await asyncio.to_thread(follow_store.follower_counts)
            if follow_store is not None
            else {}
        )
        health_map = await asyncio.to_thread(archive.feed_health_map, data_dir, doc.feeds)

        items = []
        hidden_completed = 0
        for f in doc.feeds:
            source = _source_of(f)
            value = getattr(f, source) if source else None
            feed_type = _feed_type(source)
            if (
                feed_type == "oneoff"
                and not include_completed_oneoffs
                and archive.oneoff_is_completed(source, value, completed)
            ):
                hidden_completed += 1
                continue
            fid = f.effective_id
            is_following = (fid in followed_ids) if follow_store is not None else True
            if followed_only and not is_following:
                continue
            fcount = counts_map.get(fid, 0) if follow_store is not None else 1
            health = health_map.get(fid) or {}
            items.append({
                "id": fid,
                "name": f.name,
                "type": feed_type,
                "source": source,
                "value": value,
                "min_minutes": f.min_minutes if f.min_minutes is not None else doc.min_minutes,
                "language": f.language,
                "following": is_following,
                "starred": fid in starred_ids,
                "follower_count": fcount,
                "paused": bool(follow_store is not None and feed_type == "subscription" and fcount == 0),
                "last_episode_at": health.get("last_episode_at"),
                "last_error": health.get("last_error"),
            })
        counts: dict[str, int] = {
            "subscriptions": sum(1 for it in items if it["type"] == "subscription"),
            "oneoffs": sum(1 for it in items if it["type"] == "oneoff"),
        }
        if hidden_completed:
            counts["completed_oneoffs_hidden"] = hidden_completed
        return {
            "recipient": doc.recipient,
            "poll_seconds": doc.poll_seconds,
            "min_minutes": doc.min_minutes,
            "follows_enabled": follow_store is not None,
            "counts": counts,
            "feeds": items,
        }

    # -- digest_status ----------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Digest pipeline status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def digest_status(
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum recent deliveries and errors to return.")] = 10,
    ) -> dict[str, Any]:
        """Read digest pipeline status: stage counts, recent deliveries, in-progress episodes, held deliveries, and feed errors."""
        return await asyncio.to_thread(archive.digest_status, data_dir, limit=limit)

    # -- search_transcripts -----------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Search podcast transcripts",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def search_transcripts(
        query: Annotated[str, Field(description="Keyword or phrase query over saved podcast summaries and transcripts.")],
        feed: Annotated[str | None, Field(description="Optional feed or show name filter.")] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Maximum matching episodes to return.")] = 10,
    ) -> dict[str, Any]:
        """Search saved podcast summaries and transcripts by keyword(s).

        Returns matching episodes ranked by relevance with context snippets and GUIDs for get_episode.
        """
        return await asyncio.to_thread(
            archive.search_transcripts, data_dir, query=query, feed=feed, limit=limit,
        )

    # -- company_mentions / predictions -------------------------------------

    @mcp.tool(
        annotations={
            "title": "What podcasts said about a company",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def company_mentions(
        company: Annotated[str | None, Field(description="Ticker (NVDA) or part of the company's name. Omit for all companies.")] = None,
        days: Annotated[int, Field(ge=1, le=365, description="Only episodes published in the last N days.")] = 30,
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum mentions to return.")] = 20,
    ) -> dict[str, Any]:
        """What podcast speakers said about a company: the point, their stance, who said it, and a link to the moment.

        Statements are extracted by a model from transcripts; quote them as the speaker's view, not as fact.
        """
        since = (datetime.now(UTC) - timedelta(days=days)).date().isoformat()
        return await asyncio.to_thread(
            archive.company_mentions, data_dir, company=company, published_since=since, limit=limit,
        )

    @mcp.tool(
        annotations={
            "title": "Podcast predictions",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def predictions(
        query: Annotated[str | None, Field(description="Words that must all appear in the claim, its subject or the speaker's name.")] = None,
        due_before: Annotated[str | None, Field(
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="YYYY-MM-DD: only calls whose stated horizon ends by this date, soonest first. Use today's date to find calls that can be checked now.",
        )] = None,
        days: Annotated[int, Field(ge=1, le=1825, description="Only episodes published in the last N days.")] = 365,
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum predictions to return.")] = 20,
    ) -> dict[str, Any]:
        """Checkable calls podcast speakers made about the future, with horizon, hedge, speaker and a link to the moment.

        Whether a call came true is not recorded; check it against current data.
        """
        since = (datetime.now(UTC) - timedelta(days=days)).date().isoformat()
        return await asyncio.to_thread(
            archive.predictions, data_dir, query=query, due_before=due_before,
            published_since=since, limit=limit,
        )

    # -- get_episode ------------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Get podcast episode",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def get_episode(
        query_or_guid: Annotated[str, Field(description="Episode GUID from search_transcripts or a title search string.")],
        feed: Annotated[str | None, Field(description="Optional feed URL or show name to disambiguate colliding GUIDs.")] = None,
        include_transcript: Annotated[bool, Field(description="Include the saved transcript text alongside the summary.")] = True,
        max_chars: Annotated[int, Field(ge=1000, le=200_000, description="Maximum transcript characters returned in this slice.")] = 40_000,
        offset: Annotated[int, Field(ge=0, description="Character offset for paginating long transcripts.")] = 0,
    ) -> dict[str, Any]:
        """Read one episode's metadata, summary, and saved transcript (cleaned Markdown preferred, raw text fallback).

        Use offset and max_chars to paginate long transcripts.
        """
        return await asyncio.to_thread(
            archive.get_episode,
            data_dir,
            query_or_guid=query_or_guid,
            feed=feed,
            include_transcript=include_transcript,
            max_chars=max_chars,
            offset=offset,
        )

    # -- library_remove ---------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Remove show from shared library (admin)",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def library_remove(
        name: Annotated[
            str,
            Field(description="Exact show name or feed ID from subscription_list to delete from the shared library."),
        ],
        confirm: Annotated[
            bool,
            Field(description="Set true to execute deletion; false previews affected followers without deleting."),
        ] = False,
    ) -> dict[str, Any]:
        """ADMIN ONLY: permanently delete a show from the shared library for ALL users. Use unfollow to stop receiving it yourself."""
        _require_admin(follow_store)
        doc = await asyncio.to_thread(feeds_io.read, feeds_path)
        needle = name.strip()
        matches = [f for f in doc.feeds if f.name == needle or f.effective_id == needle]
        affected: list[str] = []
        if follow_store is not None:
            seen_p: set[str] = set()
            for m in matches:
                for p in await asyncio.to_thread(follow_store.followers_for_feed, m.effective_id):
                    seen_p.add(p)
            affected = sorted(seen_p)
        if not confirm:
            return {
                "confirmed": False,
                "removed": False,
                "name": needle,
                "matched_count": len(matches),
                "follower_count": len(affected),
                "affected_followers": affected,
            }
        removed_entries = await feeds_io.remove_feed_entries(
            feeds_path, name=needle, feed_id=needle,
        )
        removed_follows = 0
        if follow_store is not None:
            for item in removed_entries:
                removed_follows += await asyncio.to_thread(
                    follow_store.remove_feed_follows, item.effective_id,
                )
        return {
            "confirmed": True,
            "removed": bool(removed_entries),
            "name": needle,
            "removed_follows": removed_follows,
            "affected_followers": affected,
        }

    # -- subscription_remove ---------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Remove podcast subscription (admin)",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def subscription_remove(
        name: Annotated[str, Field(description="Exact subscription or one-shot entry name from subscription_list.")],
    ) -> dict[str, Any]:
        """ADMIN ONLY: permanently deletes show from the shared library for ALL users; use unfollow to stop receiving it yourself."""
        _require_admin(follow_store)
        removed_entries = await feeds_io.remove_feed_entries(feeds_path, name=name)
        removed_follows = 0
        if follow_store is not None:
            for item in removed_entries:
                removed_follows += await asyncio.to_thread(
                    follow_store.remove_feed_follows, item.effective_id,
                )
        return {"removed": bool(removed_entries), "name": name, "removed_follows": removed_follows}

    # -- process_now ------------------------------------------------------

    @mcp.tool(
        annotations={
            "title": "Trigger digest processing",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def process_now() -> dict[str, Any]:
        """Signal the digest pipeline to run a processing tick immediately instead of waiting for the next poll.

        Safe to call repeatedly: ticks are single-flight and a no-op when no episodes are pending.
        """
        return {"triggered": _signal_processing(feeds_path)}


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


async def _publisher_url_error(url: str) -> str | None:
    """Validate a URL learned from third-party metadata before persisting it."""
    try:
        await validate_outbound_url_async(url)
    except ValueError as exc:
        return f"refusing unsafe publisher URL: {exc}"
    return None


async def _append(
    feeds_path: Path,
    *,
    kind: str,
    name: str,
    rss_url: str | None = None,
    youtube: str | None = None,
    youtube_video: str | None = None,
    audio_url: str | None = None,
    min_minutes: int | None = None,
    language: str | None = None,
    published_at: str | None = None,
    duration_seconds: int | None = None,
    show: str | None = None,
    follow_store: FollowStore | None = None,
    person_id: str = "",
) -> dict[str, Any]:
    rss_url = routing.strip_tracking_params(rss_url)
    youtube = routing.strip_tracking_params(youtube)
    youtube_video = routing.strip_tracking_params(youtube_video)
    audio_url = routing.strip_tracking_params(audio_url)

    status, existing, feed_id = await feeds_io.add_feed_with_id(
        feeds_path,
        name=name,
        rss_url=rss_url,
        youtube=youtube,
        youtube_video=youtube_video,
        audio_url=audio_url,
        min_minutes=min_minutes,
        language=language,
        published_at=published_at,
        duration_seconds=duration_seconds,
        show=show,
    )
    is_oneoff = kind in {"oneoff_youtube_video", "oneoff_audio"}
    oneoff_url = ""
    if youtube_video:
        oneoff_url = archive.canonical_oneoff_feed_url("youtube_video", youtube_video)
    elif audio_url:
        oneoff_url = archive.canonical_oneoff_feed_url("audio_url", audio_url)

    following = False
    if follow_store is not None and person_id:
        await asyncio.to_thread(
            follow_store.follow,
            person_id,
            feed_id,
            is_oneoff=is_oneoff,
            feed_url=oneoff_url,
        )
        following = True

    if status == "already_subscribed":
        res: dict[str, Any] = {
            "kind": kind,
            "status": "already_subscribed",
            "name": existing,
            "feed_id": feed_id,
        }
        if follow_store is not None:
            res["following"] = following
        return res

    triggered = _signal_processing(feeds_path)
    out: dict[str, Any] = {
        "kind": kind,
        "status": "added",
        "name": name,
        "feed_id": feed_id,
        "rss_url": rss_url,
        "youtube": youtube,
        "youtube_video": youtube_video,
        "audio_url": audio_url,
        "language": language,
        "processing_triggered": triggered,
    }
    if follow_store is not None:
        out["following"] = following
    return out


def _signal_processing(feeds_path: Path) -> bool:
    """Bump the wake sentinel so the digest runs a tick within seconds. Returns
    False (and logs) if signalling fails — never fails the caller."""
    try:
        signal_wake(feeds_path)
        return True
    except OSError as e:
        logger.warning("mcp.signal_wake_failed err=%s", e)
        return False


def _source_of(f: feeds_io.FeedEntry) -> str | None:
    for k in ("rss_url", "search", "youtube", "youtube_video", "audio_url"):
        if getattr(f, k):
            return k
    return None


_ONESHOT_SOURCES = frozenset({"youtube_video", "audio_url"})


def _feed_type(source: str | None) -> str:
    return "oneoff" if source in _ONESHOT_SOURCES else "subscription"


# -- audio one-shot helpers -------------------------------------------------

_AUDIO_EXTS = (".mp3", ".m4a", ".aac", ".ogg", ".wav", ".flac")
_DISPOSITION_FILENAME = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', re.IGNORECASE)


async def _audio_head(url: str, *, http: httpx.AsyncClient) -> dict[str, Any]:
    info: dict[str, Any] = {}
    try:
        r = await http.head(url)
        ct = (r.headers.get("content-type") or "").split(";", 1)[0].strip()
        info["content_type"] = ct or None
        cl = r.headers.get("content-length")
        info["size_bytes"] = int(cl) if cl and cl.isdigit() else None
        m = _DISPOSITION_FILENAME.search(r.headers.get("content-disposition", ""))
        info["filename"] = m.group(1).strip() if m else None
    except Exception:
        pass
    return info


def _audio_name(url: str, head: dict[str, Any]) -> str | None:
    from urllib.parse import unquote, urlparse

    candidate = head.get("filename") or unquote(urlparse(url).path.rsplit("/", 1)[-1])
    candidate = (candidate or "").strip()
    for ext in _AUDIO_EXTS:
        if candidate.lower().endswith(ext):
            candidate = candidate[: -len(ext)]
            break
    return candidate.strip() or None


async def _audio_title(url: str, *, http: httpx.AsyncClient) -> str | None:
    return _audio_name(url, await _audio_head(url, http=http))


def _parse_rss_once(body: bytes) -> tuple[str | None, str | None, list]:
    import feedparser
    parsed = feedparser.parse(body)
    feed_obj = parsed.feed if hasattr(parsed, "feed") else {}
    title = feed_obj.get("title") or None
    declared = feed_obj.get("language") or None
    episodes = parse_episodes(body)
    return title, declared, episodes


async def _rss_meta(
    rss_url: str, *, http: httpx.AsyncClient
) -> tuple[str | None, str | None, list[str]]:
    try:
        body = await fetch_rss(rss_url, client=http)
        title, declared, episodes = await asyncio.to_thread(_parse_rss_once, body)
        return title, declared, [e.title for e in episodes[:5]]
    except Exception:
        return None, None, []


async def _channel_meta(channel_feed: str) -> tuple[str | None, list[str]]:
    try:
        name, eps = await list_channel_uploads(channel_feed, limit=5)
        return name, [e.title for e in eps]
    except Exception:
        return None, []


async def _youtube_video_title(url: str) -> str | None:
    try:
        ep = await single_video_episode(url)
        return ep.title
    except Exception:
        return None
