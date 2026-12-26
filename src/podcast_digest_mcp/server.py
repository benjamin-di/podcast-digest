"""FastMCP server entry: wires HTTP clients, tools, bearer-token auth,
per-user follow store, internal HTTP APIs, and optional Starlette Web UI.

Auth is FastMCP's static bearer verifier on the MCP endpoint
(PODCAST_MCP_BEARER_TOKEN); /health stays open for container healthchecks.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from podcast_digest import USER_AGENT
from podcast_digest.log import configure, diagnostic, stamp_handlers
from podcast_digest.net import build_async_client, build_sync_client

from . import archive, feeds_io, tools
from .context import caller_admin_var, caller_groups_var, caller_person_var
from .follows import FollowStore
from .identity import BUILD

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Manage podcast and video digest subscriptions, per-user follows, and search saved summaries/transcripts. "
    "company_mentions and predictions query what speakers said about companies and the future. "
    "Use search_podcasts or preview before ingest; follow/unfollow control your personal delivery list. "
    "ingest adds and auto-follows a show or one-shot episode; digest_status shows pipeline progress."
)


def _truthy_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _wrap_mcp_identity_middleware(
    inner: ASGIApp,
    *,
    bearer_token: str,
    admin_group: str,
    trust_admin_header: bool,
) -> ASGIApp:
    """Extract X-Fleet-* identity headers on bearer-authenticated `/mcp` requests."""

    class _IdentityMiddleware:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app
            self.lifespan = getattr(app, "lifespan", None)

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http" or scope.get("path") not in ("/mcp", "/mcp/"):
                await self.app(scope, receive, send)
                return

            hdrs = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers") or []
            }
            auth_hdr = hdrs.get("authorization", "")
            provided = auth_hdr[7:] if auth_hdr.startswith("Bearer ") else ""
            token_ok = bool(provided) and hmac.compare_digest(
                provided.encode("latin-1"), bearer_token.encode("utf-8")
            )
            if not token_ok:
                await self.app(scope, receive, send)
                return

            person = hdrs.get("x-fleet-person", "").strip()
            groups_set: set[str] = set()
            for raw_k, raw_v in scope.get("headers") or []:
                if raw_k.decode("latin-1").lower() == "x-fleet-groups":
                    for part in raw_v.decode("latin-1").split(","):
                        cleaned = part.strip()
                        if cleaned:
                            groups_set.add(cleaned)
            groups = frozenset(groups_set)
            x_admin = hdrs.get("x-fleet-admin", "").strip().lower() == "true"
            is_admin = (
                bool(x_admin)
                if trust_admin_header
                else bool(admin_group and admin_group in groups)
            )

            ptok = caller_person_var.set(person)
            gtok = caller_groups_var.set(groups)
            atok = caller_admin_var.set(is_admin)
            try:
                await self.app(scope, receive, send)
            finally:
                caller_admin_var.reset(atok)
                caller_groups_var.reset(gtok)
                caller_person_var.reset(ptok)

    return _IdentityMiddleware(inner)


def build_app(
    *,
    identity_override: Any = None,
    fresh_override: Any = None,
):
    """Construct the FastMCP server and the ASGI app to serve."""
    token = os.environ.get("PODCAST_MCP_BEARER_TOKEN")
    if not token:
        raise RuntimeError(diagnostic("PODCAST_MCP_BEARER_TOKEN must be set", record_name=__name__))

    feeds_path = Path(os.environ.get("PODCAST_DIGEST_CONFIG", "/app/config/feeds.toml"))
    data_dir_env = os.environ.get("PODCAST_DIGEST_DATA_DIR", "").strip()
    data_dir = Path(data_dir_env) if data_dir_env else None
    state_dir_env = os.environ.get("PODCAST_MCP_STATE_DIR", "").strip()
    state_dir = Path(state_dir_env) if state_dir_env else None

    admin_group = os.environ.get("PODCAST_WEB_ADMIN_GROUP", "").strip()
    trust_admin_header = _truthy_env("PODCAST_MCP_TRUST_ADMIN_HEADER", False)
    public_url = os.environ.get("PODCAST_WEB_PUBLIC_URL", "http://localhost:8000").strip()
    briefs_url = os.environ.get("PODCAST_WEB_BRIEFS_URL", "").strip()
    history_url = os.environ.get("PODCAST_WEB_HISTORY_URL", "").strip()

    follow_store: FollowStore | None = None
    if state_dir is not None:
        follow_store = FollowStore(state_dir)
        initial_persons = [
            p.strip()
            for p in os.environ.get("PODCAST_INITIAL_FOLLOW_PERSONS", "").split(",")
            if p.strip()
        ]
        if feeds_path.is_file():
            doc = feeds_io.backfill_feed_ids(feeds_path)
            if initial_persons:
                follow_store.seed_initial(doc.feeds, initial_persons)
        follow_store.export_active_feeds()

    http_async = build_async_client(
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )
    http_sync = build_sync_client(
        timeout=httpx.Timeout(15.0, connect=10.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )

    mcp = FastMCP(
        "podcast-digest",
        version=BUILD.version,  # serverInfo: this package's version, not FastMCP's
        instructions=INSTRUCTIONS,
        # Header bearer only: tokens in URLs end up in access logs.
        auth=StaticTokenVerifier(tokens={token: {"client_id": "bearer", "scopes": []}}),
        # Unexpected exceptions reach clients as a generic error, not their
        # raw text; ToolError messages and returned error dicts are unchanged.
        mask_error_details=True,
        # Tool lists only change on deploy: 10-minute private cache hint for
        # clients on the 2026-07-28 protocol.
        cache_ttl=600,
    )

    @mcp.custom_route("/health", methods=["GET"])
    async def _health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    def _bearer_ok(request: Request, *also: str) -> bool:
        auth_hdr = request.headers.get("authorization", "")
        provided = auth_hdr[7:] if auth_hdr.startswith("Bearer ") else ""
        return bool(provided) and any(
            hmac.compare_digest(provided.encode(), accepted.encode())
            for accepted in (token, *also) if accepted
        )

    @mcp.custom_route("/api/episodes/recent", methods=["POST"])
    async def _recent_episodes(request: Request) -> JSONResponse:
        if not _bearer_ok(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
            from_date = str(body.get("from_date") or "").strip()
            to_date = body.get("to_date")
            shows = body.get("shows")
            exact_shows = body.get("exact_shows")
            followed_by_raw = body.get("followed_by")
            followed_by = str(followed_by_raw).strip() if followed_by_raw else None
            query = body.get("query")
            limit = int(body.get("limit", 30))
            max_summary_chars = int(body.get("max_summary_chars", 2500))
            delivered_only = bool(body.get("delivered_only", False))
            include_summary = bool(body.get("include_summary", True))

            feed_urls_filter: set[str] | None = None
            follow_meta: dict[str, Any] = {}
            if followed_by is not None:
                doc = (
                    await asyncio.to_thread(feeds_io.read, feeds_path)
                    if feeds_path.is_file()
                    else feeds_io.FeedsDoc(recipient="", poll_seconds=21600, feeds=[])
                )
                recurring_feeds = [f for f in doc.feeds if not f.is_oneoff]
                if follow_store is not None:
                    f_ids = await asyncio.to_thread(follow_store.followed_ids, followed_by)
                    followed_entries = [f for f in doc.feeds if f.effective_id in f_ids]
                    resolved_map = await asyncio.to_thread(
                        archive.resolve_feed_urls, data_dir, followed_entries
                    )
                    allowed_urls: set[str] = set()
                    for urls in resolved_map.values():
                        allowed_urls.update(urls)
                    allowed_urls.update(
                        await asyncio.to_thread(follow_store.followed_oneoff_urls, followed_by)
                    )
                    feed_urls_filter = allowed_urls
                    follow_meta = {
                        "followed_count": len(f_ids),
                        "total_library_count": len(recurring_feeds),
                        "follow_fingerprint": await asyncio.to_thread(
                            follow_store.follow_fingerprint, followed_by
                        ),
                    }
                else:
                    follow_meta = {
                        "followed_count": len(recurring_feeds),
                        "total_library_count": len(recurring_feeds),
                        "follow_fingerprint": "disabled",
                    }

            result = await asyncio.to_thread(
                archive.list_recent_episodes,
                data_dir,
                from_date=from_date,
                to_date=str(to_date) if to_date is not None else None,
                shows=[str(s) for s in shows] if isinstance(shows, list) else None,
                exact_shows=[str(s) for s in exact_shows] if isinstance(exact_shows, list) else None,
                feed_urls=feed_urls_filter,
                query=str(query) if query is not None else None,
                limit=limit,
                max_summary_chars=max_summary_chars,
                delivered_only=delivered_only,
                include_summary=include_summary,
            )
            if follow_meta:
                result.update(follow_meta)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse(result)

    @mcp.custom_route("/api/episodes/followers", methods=["POST"])
    async def _episode_followers(request: Request) -> JSONResponse:
        if not _bearer_ok(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
            feed_url = str(body.get("feed_url") or "").strip()
            show = str(body.get("show") or "").strip()
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        if follow_store is None:
            return JSONResponse({"ok": True, "follows_enabled": False, "followers": []})

        doc = (
            await asyncio.to_thread(feeds_io.read, feeds_path)
            if feeds_path.is_file()
            else feeds_io.FeedsDoc(recipient="", poll_seconds=21600, feeds=[])
        )
        url_map = await asyncio.to_thread(archive.resolve_feed_urls, data_dir, doc.feeds)
        matched_feed_id: str | None = None
        followers: set[str] = set()
        recurring_ids: set[str] = set()  # matched shows, as opposed to one-shots

        canonical_req_url = archive._canonical_episode_url(feed_url) if feed_url else ""
        show_cf = show.casefold()
        oneoff_urls = {
            u
            for f in doc.feeds
            if f.is_oneoff
            for u in url_map.get(f.effective_id, set())
        }

        if feed_url:
            for f in doc.feeds:
                fid = f.effective_id
                urls = url_map.get(fid, set())
                if feed_url in urls or (canonical_req_url and canonical_req_url in urls):
                    if matched_feed_id is None:
                        matched_feed_id = fid
                    if not f.is_oneoff:
                        recurring_ids.add(fid)
                    followers.update(await asyncio.to_thread(follow_store.followers_for_feed, fid))
            followers.update(await asyncio.to_thread(follow_store.followers_for_feed_url, feed_url))
            if canonical_req_url and canonical_req_url != feed_url:
                followers.update(
                    await asyncio.to_thread(follow_store.followers_for_feed_url, canonical_req_url)
                )

        # Name fallback applies only to recurring feeds when feed_url did not match
        # and is not a one-shot URL (preventing same-named one-shots from fanning out
        # to a recurring show's followers).
        if (
            matched_feed_id is None
            and not followers
            and show_cf
            and not archive.is_oneoff_url(feed_url, oneoff_urls)
        ):
            for f in doc.feeds:
                if f.is_oneoff:
                    continue
                if f.name.strip().casefold() == show_cf:
                    fid = f.effective_id
                    if matched_feed_id is None:
                        matched_feed_id = fid
                    recurring_ids.add(fid)
                    followers.update(await asyncio.to_thread(follow_store.followers_for_feed, fid))

        # A one-shot was asked for by name, so its followers always get the email.
        email_followers = followers
        if recurring_ids:
            email_followers = await asyncio.to_thread(
                follow_store.wanting_episode_email, followers, recurring_ids
            )
        return JSONResponse({
            "ok": True,
            "follows_enabled": True,
            # Who gets a separate email: what every client has read this for.
            "followers": sorted(email_followers),
            "all_followers": sorted(followers),
            "matched_feed_id": matched_feed_id,
        })

    @mcp.custom_route("/api/companies/mentions", methods=["GET"])
    async def _company_mentions(request: Request) -> JSONResponse:
        """Every company mention extracted after `after` (a previous `cursor`).

        Deliberately without a company filter: a consumer that matches them to
        somebody's holdings does so on its side and never sends them here. Such a
        consumer gets a token of its own that opens nothing else.
        """
        if not _bearer_ok(request, os.environ.get("PODCAST_MENTIONS_TOKEN", "").strip()):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        result = await asyncio.to_thread(
            archive.company_mentions, data_dir,
            extracted_after=request.query_params.get("after", ""), limit=5_000,
        )
        return JSONResponse({"ok": result["available"], **result})

    @mcp.custom_route("/api/follows/summary", methods=["GET"])
    async def _follows_summary(request: Request) -> JSONResponse:
        if not _bearer_ok(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        person_id = request.query_params.get("person_id")
        doc = (
            await asyncio.to_thread(feeds_io.read, feeds_path)
            if feeds_path.is_file()
            else feeds_io.FeedsDoc(recipient="", poll_seconds=21600, feeds=[])
        )
        if follow_store is None:
            recurring = [f for f in doc.feeds if not f.is_oneoff]
            return JSONResponse({
                "ok": True,
                "follows_enabled": False,
                "total_library": len(recurring),
                "by_person": {},
                "podcasts_url": public_url if _truthy_env("PODCAST_WEB_ENABLED", False) else "",
            })
        res = await asyncio.to_thread(
            follow_store.summary,
            doc.feeds,
            person_id=person_id,
            podcasts_url=public_url if _truthy_env("PODCAST_WEB_ENABLED", False) else "",
        )
        return JSONResponse(res)

    @mcp.custom_route("/api/episodes/envelope", methods=["POST"])
    async def _episode_envelope(request: Request) -> JSONResponse:
        if not _bearer_ok(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
            feed_url = str(body.get("feed_url") or "").strip()
            guid = str(body.get("guid") or "").strip()
            include_attachments = bool(body.get("include_attachments", True))
            result = await asyncio.to_thread(
                archive.get_episode_envelope,
                data_dir,
                feed_url=feed_url,
                guid=guid,
                include_attachments=include_attachments,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if result.get("found") is False:
            return JSONResponse(result, status_code=404)
        return JSONResponse(result)

    tools.register(
        mcp,
        feeds_path=feeds_path,
        http=http_async,
        http_sync=http_sync,
        data_dir=data_dir,
        follow_store=follow_store,
        history_url=history_url,
    )

    mcp_http_app: ASGIApp = mcp.http_app(
        stateless_http=True,
        json_response=True,
        host_origin_protection=False,
    )
    app: ASGIApp = _wrap_mcp_identity_middleware(
        mcp_http_app,
        bearer_token=token,
        admin_group=admin_group,
        trust_admin_header=trust_admin_header,
    )

    if _truthy_env("PODCAST_WEB_ENABLED", False):
        from .web import create_web_app

        raw_hosts = os.environ.get("PODCAST_WEB_ALLOWED_HOSTS", "").strip()
        allowed_hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()] if raw_hosts else None
        app = create_web_app(
            mcp_app=app,
            feeds_path=feeds_path,
            data_dir=data_dir,
            follow_store=follow_store,
            state_dir=state_dir,
            http=http_async,
            http_sync=http_sync,
            public_url=public_url,
            allowed_hosts=allowed_hosts,
            oidc_issuer=os.environ.get("PODCAST_WEB_OIDC_ISSUER", "").strip(),
            oidc_client_id=os.environ.get("PODCAST_WEB_OIDC_CLIENT_ID", "").strip(),
            oidc_client_secret=os.environ.get("PODCAST_WEB_OIDC_CLIENT_SECRET", "").strip(),
            oidc_required_group=(
                os.environ.get("PODCAST_WEB_OIDC_REQUIRED_GROUP")
                or os.environ.get("PODCAST_WEB_OIDC_GROUP")
                or ""
            ).strip(),
            oidc_cookie_name=(
                os.environ.get("PODCAST_WEB_OIDC_COOKIE_NAME")
                or os.environ.get("PODCAST_WEB_COOKIE_NAME")
                or "__Host-podcast-digest"
            ).strip(),
            admin_group=admin_group,
            briefs_url=briefs_url,
            history_url=history_url,
            identity_override=identity_override,
            fresh_override=fresh_override,
        )

    return mcp, app


def _keep_access_log(record: logging.LogRecord) -> bool:
    """Suppress only Uvicorn's structured successful health probe at INFO."""
    args = record.args
    return not (
        record.levelno == logging.INFO
        and record.msg == '%s - "%s %s HTTP/%s" %d'
        and isinstance(args, tuple)
        and len(args) == 5
        and isinstance(args[0], str)
        and args[1] == "GET"
        and args[2] == "/health"
        and isinstance(args[3], str)
        and isinstance(args[4], int)
        and args[4] == 200
    )


def main() -> None:
    import uvicorn
    from uvicorn.logging import AccessFormatter

    log_level = os.environ.get("LOG_LEVEL", "INFO")
    stage = "logging"
    try:
        configure(log_level, mcp=True)
        stage = "application"
        _mcp, app = build_app()
        stamp_handlers(mcp=True)
        stage = "listener_settings"
        port = int(os.environ.get("PORT", "8000"))
        stage = "listener"
        access = logging.getLogger("uvicorn.access")
        if not access.handlers and access.propagate and not access.disabled:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(AccessFormatter(
                '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
                use_colors=False,
            ))
            access.addHandler(handler)
            access.propagate = False
            if access.level == logging.NOTSET:
                access.setLevel(log_level.upper())
        # Uvicorn emits access records at INFO even when debugging.
        if log_level.upper() == "DEBUG" or access.isEnabledFor(logging.DEBUG):
            access.removeFilter(_keep_access_log)
        else:
            access.addFilter(_keep_access_log)
        stamp_handlers(mcp=True)
        uvicorn.run(
            app,
            host=os.environ.get("HOST", "0.0.0.0"),
            port=port,
            # Inherit the configured thresholds without replacing SDK sinks.
            log_level=None,
            log_config=None,
        )
    except Exception as exc:
        configure("ERROR", mcp=True)
        fields = {"reason": f"{stage}_startup_failed", "error_type": type(exc).__name__}
        if stage == "logging":
            fields.update(reason="invalid_log_level", setting="LOG_LEVEL")
        elif not os.environ.get("PODCAST_MCP_BEARER_TOKEN"):
            fields.update(reason="missing_bearer_token", setting="PODCAST_MCP_BEARER_TOKEN")
        elif stage == "listener_settings" and isinstance(exc, ValueError):
            fields.update(reason="invalid_listener_port", setting="PORT")
        logger.error("MCP startup failed; details withheld.", extra={"extras": fields})
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
