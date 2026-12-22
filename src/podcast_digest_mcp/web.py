"""Starlette Web UI for Podcast Digest (OIDC via signin-window, strict CSP).

Browser routes NEVER read `X-Fleet-*` headers — they use OIDC session claims
(`person_id`, `groups`) exclusively. Admin deletion requires both admin group
membership and `auth.require_fresh(request)`.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from signin_window.connections import Suite, SuiteDirectory, SuiteLink
from signin_window.oidc import BrowserAuth, OIDCConfig
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import archive, feeds_io, tools
from .follows import FollowStore
from .identity import BUILD

logger = logging.getLogger(__name__)

HUB_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' https: data:; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

_STATIC_ASSETS = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}

_GRID_ICON = (
    '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<rect x="1" y="1" width="4" height="4" rx="1.2"/>'
    '<rect x="6" y="1" width="4" height="4" rx="1.2"/>'
    '<rect x="11" y="1" width="4" height="4" rx="1.2"/>'
    '<rect x="1" y="6" width="4" height="4" rx="1.2"/>'
    '<rect x="6" y="6" width="4" height="4" rx="1.2"/>'
    '<rect x="11" y="6" width="4" height="4" rx="1.2"/>'
    '<rect x="1" y="11" width="4" height="4" rx="1.2"/>'
    '<rect x="6" y="11" width="4" height="4" rx="1.2"/>'
    '<rect x="11" y="11" width="4" height="4" rx="1.2"/></svg>'
)
_MARK_HUES = 9
_SUITE_ENV = "SIGNIN_WINDOW_SUITE"

IdentityProvider = Callable[[Request], dict[str, Any] | None]


def _html_resp(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": HUB_CSP,
        },
    )


def _history_link_for_show(history_url: str, show_name: str) -> str:
    from urllib.parse import parse_qsl, urlunparse

    parsed = urlparse(history_url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "q"]
    params.append(("q", show_name))
    return urlunparse(parsed._replace(query=urlencode(params)))


def _parse_limit(raw: str | None, *, default: int, maximum: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(1, min(val, maximum))


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


def _origin_ok(request: Request, public_url: str) -> bool:
    expected = urlparse(public_url)
    expected_origin = f"{expected.scheme}://{expected.netloc}"
    return request.headers.getlist("origin") == [expected_origin]


def _suite_from_env() -> SuiteDirectory | None:
    text = os.environ.get(_SUITE_ENV, "").strip()
    if not text:
        return None
    try:
        return SuiteDirectory.from_json(text)
    except ValueError as exc:
        logger.warning("Ignoring %s: %s", _SUITE_ENV, exc)
        return None


def _mark(label: str, *, small: bool = False) -> str:
    text = label.strip() or "?"
    hue = sum(text.lower().encode()) % _MARK_HUES
    size = " sm" if small else ""
    hue_class = f" h{hue}" if hue else ""
    return f'<span class="suite-mark{hue_class}{size}" aria-hidden="true">{html.escape(text[0])}</span>'


def _relative_age(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return iso_str[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    secs = max(0, int((datetime.now(UTC) - dt).total_seconds()))
    if secs < 90:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _format_date(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return iso_str[:10]
    return dt.strftime("%b %d, %Y").replace(" 0", " ")


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds <= 0:
        return ""
    mins = max(1, int(round(seconds / 60)))
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h {rem}m" if rem else f"{hours}h"


def _clean_feed_error(raw: str | None) -> str:
    if not raw:
        return ""
    text = str(raw).strip()
    marker = "For more information check:"
    if marker in text:
        text = text.split(marker, 1)[0].strip()
    return " ".join(text.split())[:220]


def _suite_bar(account_label: str, *, show_nav: bool, suite: Suite | None) -> str:
    current = next((link for link in suite.links if link.current), None) if suite else None
    label = current.label if current else "Podcasts"
    subtitle = suite.name if suite else "Podcast Digest"
    brand_inner = (
        f'{_mark(label)}<span class="suite-title"><b>{html.escape(label)}</b>'
        f"<small>{html.escape(subtitle)}</small></span>"
    )
    parts = ['<header class="suite-bar"><div class="suite-inner">']
    if show_nav:
        parts.append(f'<a class="suite-brand" href="/">{brand_inner}</a>')
    else:
        parts.append(f'<div class="suite-brand">{brand_inner}</div>')

    if show_nav and suite is not None:
        others = [link for link in suite.links if not link.current]
        if others:
            parts.append(
                '<nav class="suite-nav" aria-label="Your apps"><details class="suite-switch">'
                f'<summary aria-label="Apps">{_GRID_ICON}<span>Apps</span></summary>'
                '<div class="suite-menu">'
            )
            sections: dict[str, list[SuiteLink]] = {}
            for link in suite.links:
                sections.setdefault(link.section, []).append(link)
            for section, links in sections.items():
                if section:
                    parts.append(f"<h2>{html.escape(section)}</h2>")
                parts.append("<ul>")
                for link in links:
                    here = ' aria-current="page"' if link.current else ""
                    desc = (
                        f"<small>{html.escape(link.description)}</small>"
                        if link.description
                        else ""
                    )
                    target = html.escape(link.url, quote=True)
                    parts.append(
                        f'<li><a href="{target}"{here}>{_mark(link.label, small=True)}'
                        f"<span><b>{html.escape(link.label)}</b>{desc}</span></a></li>"
                    )
                parts.append("</ul>")
            parts.append("</div></details></nav>")

    if show_nav:
        chip_name = (
            suite.account.strip() if suite and suite.account.strip() else account_label.strip()
        )
        if chip_name:
            parts.append(
                f'<div class="suite-user"><i aria-hidden="true">{html.escape(chip_name[0])}</i>'
                f"<span>{html.escape(chip_name)}</span></div>"
            )
        parts.append(
            '<form class="inline-form" method="post" action="/connections/logout">'
            '<button type="submit" class="button quiet btn-sm">Sign out</button>'
            "</form>"
        )
    parts.append("</div></header>")
    return "".join(parts)


def _page_shell(
    title: str,
    body: str,
    *,
    account_label: str = "",
    show_nav: bool = True,
    suite: Suite | None = None,
) -> str:
    short_rev = BUILD.source_revision[:7] if BUILD.source_revision else "dev"
    asset_v = html.escape(f"{BUILD.version}-{short_rev}", quote=True)
    effective_suite = suite if show_nav else None
    footer = (
        '<footer class="app-footer">'
        "<span>Podcast Digest library &amp; transcript search.</span>"
        f"<span>{html.escape(BUILD.service)} v{html.escape(BUILD.version)} · {html.escape(short_rev)}</span>"
        "</footer>"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{html.escape(title)} · Podcasts</title>"
        f'<link rel="stylesheet" href="/connections/assets/app.css?v={asset_v}">'
        f'<script src="/connections/assets/app.js?v={asset_v}" defer></script>'
        "</head><body>"
        '<a class="skip" href="#main">Skip to content</a>'
        f"{_suite_bar(account_label, show_nav=show_nav, suite=effective_suite)}"
        '<div class="app-shell"><main id="main" tabindex="-1">'
        f"{body}"
        f"{footer}</main></div></body></html>"
    )


def create_web_app(
    *,
    mcp_app: ASGIApp,
    feeds_path: Path,
    data_dir: Path | None,
    follow_store: FollowStore | None,
    state_dir: Path | None,
    http: httpx.AsyncClient,
    http_sync: httpx.Client,
    public_url: str,
    allowed_hosts: list[str] | None = None,
    oidc_issuer: str = "",
    oidc_client_id: str = "",
    oidc_client_secret: str = "",
    oidc_required_group: str = "",
    oidc_cookie_name: str = "__Host-podcast-digest",
    admin_group: str = "",
    briefs_url: str = "",
    history_url: str = "",
    identity_override: IdentityProvider | None = None,
    fresh_override: Callable[[Request], bool] | None = None,
) -> ASGIApp:
    """Wrap the FastMCP ASGI app in a Starlette Web UI with OIDC + strict CSP."""
    auth: BrowserAuth | None = None
    if identity_override is None and oidc_issuer and oidc_client_id:
        session_dir = (state_dir or feeds_path.parent) / "browser"
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(session_dir, 0o700)
        auth = BrowserAuth(
            OIDCConfig(
                issuer=oidc_issuer,
                client_id=oidc_client_id,
                client_secret=oidc_client_secret,
                public_url=public_url,
                state_dir=session_dir,
                cookie_name=oidc_cookie_name,
                required_group=oidc_required_group,
                claim_names=("email", "person_id"),
            ),
            home="/",
            return_path=lambda path: path in {"/?tab=following", "/?tab=library", "/?tab=queue", "/?tab=search"},
        )
        auth.client.client_kwargs["scope"] = "openid profile email groups"

    fallback_suite_dir = _suite_from_env() if identity_override is not None else None

    def _current_identity(request: Request) -> dict[str, Any] | None:
        # SECURITY: Never read X-Fleet-* headers on browser routes.
        if identity_override is not None:
            return identity_override(request)
        if auth is not None:
            return auth.identity(request)
        return None

    def _extract_person_id(ident: dict[str, Any]) -> str:
        raw = ident.get("person_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        claims = ident.get("claims")
        if isinstance(claims, dict):
            cval = claims.get("person_id")
            if isinstance(cval, str) and cval.strip():
                return cval.strip()
        return str(ident.get("sub") or "").strip()

    def _extract_groups(ident: dict[str, Any]) -> frozenset[str]:
        raw = ident.get("groups")
        if raw is None:
            claims = ident.get("claims")
            if isinstance(claims, dict):
                raw = claims.get("groups")
        if isinstance(raw, (list, tuple, set, frozenset)):
            return frozenset(g.strip() for g in raw if isinstance(g, str) and g.strip())
        return frozenset()

    def _is_admin(ident: dict[str, Any]) -> bool:
        if not admin_group:
            return False
        return admin_group in _extract_groups(ident)

    def _current_suite(request: Request, ident: dict[str, Any], account_label: str) -> Suite | None:
        if auth is not None:
            return auth.suite(request)
        if fallback_suite_dir is None:
            return None
        return fallback_suite_dir.suite(
            groups=sorted(_extract_groups(ident)),
            current=public_url,
            account=account_label,
        )

    def _require_auth(request: Request) -> tuple[dict[str, Any], str, bool, str] | Response:
        ident = _current_identity(request)
        if ident is None:
            if _wants_json(request):
                return JSONResponse({"error": "authentication required"}, status_code=401)
            if auth is not None:
                if request.method != "GET" or request.url.path != "/":
                    return auth.refused(request)
                tab = request.query_params.get("tab", "")
                return auth.entry(request, next=f"/?tab={tab}" if tab else "/")
            return _html_resp(
                _page_shell(
                    "Sign in required",
                    '<article class="panel"><p>Sign in to manage podcast subscriptions.</p></article>',
                    show_nav=False,
                ),
                status_code=401,
            )
        person_id = _extract_person_id(ident)
        if not person_id:
            return JSONResponse({"error": "missing person_id claim"}, status_code=403)
        label = str(ident.get("label") or ident.get("name") or ident.get("email") or person_id)
        return ident, person_id, _is_admin(ident), label

    def _check_origin(request: Request) -> Response | None:
        if auth is not None:
            if not auth.origin_ok(request):
                return JSONResponse({"error": "invalid origin"}, status_code=403)
        elif not _origin_ok(request, public_url):
            return JSONResponse({"error": "invalid origin"}, status_code=403)
        return None

    def _check_fresh(request: Request, *, action: str) -> Response | None:
        if auth is not None:
            return auth.require_fresh(request, next="/?tab=library", action=action)
        if fresh_override is not None and not fresh_override(request):
            return _html_resp(
                _page_shell(
                    "Confirm it's you",
                    f'<article class="panel"><p>Please confirm your sign-in again to {html.escape(action)}.</p></article>',
                    show_nav=False,
                ),
                status_code=403,
            )
        return None

    async def serve_asset(request: Request) -> Response:
        name = request.path_params["name"]
        media_type = _STATIC_ASSETS.get(name)
        if not media_type:
            return Response("Not found", status_code=404)
        content = resources.files("podcast_digest_mcp").joinpath("web_assets", name).read_bytes()
        return Response(
            content,
            media_type=media_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "public, max-age=3600",
            },
        )

    async def connections_redirect(_request: Request) -> Response:
        return RedirectResponse("/", status_code=303)

    def _render_nav_external_links() -> str:
        if not briefs_url and not history_url:
            return ""
        links: list[str] = []
        if briefs_url:
            links.append(f'<a href="{html.escape(briefs_url, quote=True)}">Brief settings ↗</a>')
        if history_url:
            links.append(f'<a href="{html.escape(history_url, quote=True)}">Briefs history ↗</a>')
        return f'<span class="app-nav-links">{"".join(links)}</span>'

    def _render_list_toolbar(items: list[feeds_io.FeedEntry], health_map: dict[str, dict[str, Any]]) -> str:
        err_count = sum(1 for f in items if health_map.get(f.effective_id, {}).get("last_error"))
        err_chip = (
            f'<button type="button" id="error-filter-chip" class="badge bad filter-chip" aria-pressed="false">'
            f"{err_count} feed error{'s' if err_count != 1 else ''}</button>"
            if err_count
            else ""
        )
        return (
            '<div class="list-toolbar">'
            '<input id="library-filter" class="toolbar-search" type="search" '
            'placeholder="Filter shows…" aria-label="Filter shows">'
            '<select id="library-sort" class="toolbar-select" aria-label="Sort shows">'
            '<option value="default">Default order</option>'
            '<option value="recent">Latest episode</option>'
            '<option value="az">A–Z</option>'
            '<option value="errors">Errors first</option>'
            "</select>"
            f"{err_chip}"
            "</div>"
        )

    def _render_feed_card(
        entry: feeds_io.FeedEntry,
        *,
        following: bool,
        follower_count: int,
        paused: bool,
        health: dict[str, Any],
        is_admin: bool,
        current_tab: str = "following",
        completed_oneoff: bool = False,
        starred: bool = False,
    ) -> str:
        fid = entry.effective_id
        source = entry.source_kind or "rss_url"
        source_labels = {
            "rss_url": "RSS",
            "search": "Apple",
            "youtube": "YouTube",
            "youtube_video": "YT Video",
            "audio_url": "Audio",
        }
        badges = [f'<span class="badge">{html.escape(source_labels.get(source, source))}</span>']
        if entry.language and entry.language.lower() != "en":
            badges.append(f'<span class="badge info">{html.escape(entry.language.upper())}</span>')
        if completed_oneoff:
            badges.append('<span class="badge ok">Completed</span>')
        elif paused:
            badges.append('<span class="badge warn">Paused (0 followers)</span>')
        clean_err = _clean_feed_error(health.get("last_error"))
        if clean_err:
            badges.append('<span class="badge bad">Feed error</span>')

        meta_bits: list[str] = []
        last_ep_iso = str(health.get("last_episode_at") or "")
        if last_ep_iso:
            meta_bits.append(f"Latest episode {_relative_age(last_ep_iso)}")

        actions: list[str] = []
        if follow_store is not None and not completed_oneoff:
            if following and not entry.is_oneoff:
                label = "Stop sending" if starred else "Send"
                actions.append(
                    '<form class="inline-form" method="post" action="/podcasts/star">'
                    f'<input type="hidden" name="feed_id" value="{html.escape(fid, quote=True)}">'
                    f'<input type="hidden" name="next_tab" value="{html.escape(current_tab, quote=True)}">'
                    f'<input type="hidden" name="starred" value="{"0" if starred else "1"}">'
                    f'<button type="submit" class="button quiet btn-sm star{" on" if starred else ""}" '
                    f'aria-pressed="{"true" if starred else "false"}" '
                    f'aria-label="Star {html.escape(entry.name, quote=True)}" '
                    f'title="{label} an email for each episode">{"★" if starred else "☆"}</button></form>'
                )
            if following:
                actions.append(
                    '<form class="inline-form" method="post" action="/podcasts/unfollow" data-follow-form="1">'
                    f'<input type="hidden" name="feed_id" value="{html.escape(fid, quote=True)}">'
                    f'<input type="hidden" name="next_tab" value="{html.escape(current_tab, quote=True)}">'
                    '<button type="submit" class="button secondary btn-sm">Unfollow</button></form>'
                )
            else:
                actions.append(
                    '<form class="inline-form" method="post" action="/podcasts/follow" data-follow-form="1">'
                    f'<input type="hidden" name="feed_id" value="{html.escape(fid, quote=True)}">'
                    f'<input type="hidden" name="next_tab" value="{html.escape(current_tab, quote=True)}">'
                    '<button type="submit" class="button btn-sm">Follow</button></form>'
                )
        if history_url:
            hlink = _history_link_for_show(history_url, entry.name)
            actions.append(
                f'<a class="button quiet btn-sm" href="{html.escape(hlink, quote=True)}">History ↗</a>'
            )
        if is_admin:
            follower_note = (
                f"all {follower_count} follower{'s' if follower_count != 1 else ''}"
                if follower_count > 0
                else "the shared library"
            )
            actions.append(
                '<details class="card-menu">'
                f'<summary aria-label="More actions for {html.escape(entry.name, quote=True)}" title="More actions">⋯</summary>'
                '<div class="card-menu-pop">'
                f"<p>Permanently remove <b>{html.escape(entry.name)}</b> for {html.escape(follower_note)}?</p>"
                '<form class="inline-form" method="post" action="/podcasts/admin/remove">'
                f'<input type="hidden" name="feed_id" value="{html.escape(fid, quote=True)}">'
                '<button type="submit" class="button danger btn-sm">Remove from library</button></form>'
                "</div></details>"
            )

        title_html = (
            f'<a class="feed-title" href="/?{urlencode({"tab": "search", "feed": entry.name})}">'
            f"{html.escape(entry.name)}</a>"
            if not entry.is_oneoff
            else f'<span class="feed-title">{html.escape(entry.name)}</span>'
        )
        meta_html = (
            f'<div class="feed-meta">{" · ".join(html.escape(m) for m in meta_bits)}</div>'
            if meta_bits
            else ""
        )
        err_html = f'<div class="small feed-err">{html.escape(clean_err)}</div>' if clean_err else ""
        return (
            f'<article class="feed-card" data-feed-id="{html.escape(fid, quote=True)}" '
            f'data-name="{html.escape(entry.name.lower(), quote=True)}" '
            f'data-latest="{html.escape(last_ep_iso, quote=True)}" '
            f'data-error="{"1" if clean_err else "0"}" '
            f'data-following="{"1" if following else "0"}">'
            '<div class="feed-main">'
            f'<div class="feed-title-row">{title_html}{"".join(badges)}</div>'
            f"{meta_html}"
            f"{err_html}"
            "</div>"
            f'<div class="feed-actions">{"".join(actions)}</div>'
            "</article>"
        )

    def _render_completed_oneoff_card(
        entry: feeds_io.FeedEntry,
        ep: dict[str, Any],
        *,
        is_admin: bool,
    ) -> str:
        fid = entry.effective_id
        source = entry.source_kind or "youtube_video"
        source_labels = {
            "youtube_video": "YT Video",
            "audio_url": "Audio",
        }
        ep_title = str(ep.get("title") or "").strip() or entry.name
        guid = str(ep.get("guid") or "").strip()
        ep_href = "/podcasts/episode?" + urlencode({"guid": guid}) if guid else ""

        badges = [f'<span class="badge">{html.escape(source_labels.get(source, source))}</span>']
        if entry.language and entry.language.lower() != "en":
            badges.append(f'<span class="badge info">{html.escape(entry.language.upper())}</span>')
        badges.append('<span class="badge ok">Completed</span>')

        meta_bits: list[str] = []
        raw_show = (entry.show or str(ep.get("show") or "")).strip()
        if (
            raw_show
            and not raw_show.lower().startswith(("http://", "https://"))
            and raw_show.casefold() != ep_title.casefold()
        ):
            meta_bits.append(raw_show)
        dt_s = _format_date(ep.get("published_at"))
        if dt_s:
            meta_bits.append(dt_s)
        dur_s = _format_duration(ep.get("duration_seconds"))
        if dur_s:
            meta_bits.append(dur_s)
        deliv_age = _relative_age(ep.get("emailed_at"))
        if deliv_age:
            meta_bits.append(f"delivered {deliv_age}")

        actions: list[str] = []
        if history_url:
            hlink = _history_link_for_show(history_url, ep_title)
            actions.append(
                f'<a class="button quiet btn-sm" href="{html.escape(hlink, quote=True)}">History ↗</a>'
            )
        if is_admin:
            actions.append(
                '<details class="card-menu">'
                f'<summary aria-label="More actions for {html.escape(ep_title, quote=True)}" title="More actions">⋯</summary>'
                '<div class="card-menu-pop">'
                f"<p>Permanently remove <b>{html.escape(ep_title)}</b> from the shared library?</p>"
                '<form class="inline-form" method="post" action="/podcasts/admin/remove">'
                f'<input type="hidden" name="feed_id" value="{html.escape(fid, quote=True)}">'
                '<button type="submit" class="button danger btn-sm">Remove from library</button></form>'
                "</div></details>"
            )

        title_html = (
            f'<a class="feed-title" href="{html.escape(ep_href, quote=True)}">{html.escape(ep_title)}</a>'
            if ep_href
            else f'<span class="feed-title">{html.escape(ep_title)}</span>'
        )
        meta_html = (
            f'<div class="feed-meta">{" · ".join(html.escape(m) for m in meta_bits if m)}</div>'
            if meta_bits
            else ""
        )
        emailed_iso = str(ep.get("emailed_at") or "")
        return (
            f'<article class="feed-card" data-feed-id="{html.escape(fid, quote=True)}" '
            f'data-name="{html.escape(ep_title.lower(), quote=True)}" '
            f'data-latest="{html.escape(emailed_iso, quote=True)}" '
            'data-error="0" data-following="0">'
            '<div class="feed-main">'
            f'<div class="feed-title-row">{title_html}{"".join(badges)}</div>'
            f"{meta_html}"
            "</div>"
            f'<div class="feed-actions">{"".join(actions)}</div>'
            "</article>"
        )

    async def index(request: Request) -> Response:
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        ident, person_id, is_admin, account_label = auth_res
        suite = _current_suite(request, ident, account_label)

        tab = request.query_params.get("tab", "following").strip().lower()
        if tab not in {"following", "library", "queue", "search"}:
            tab = "following"
        notice = request.query_params.get("notice", "").strip()
        err_msg = request.query_params.get("error", "").strip()
        search_q = request.query_params.get("q", "").strip()
        feed_q = request.query_params.get("feed", "").strip()

        doc = (
            await asyncio.to_thread(feeds_io.read, feeds_path)
            if feeds_path.is_file()
            else feeds_io.FeedsDoc(recipient="", poll_seconds=21600, feeds=[])
        )
        health_map = await asyncio.to_thread(archive.feed_health_map, data_dir, doc.feeds)
        followed_set = (
            await asyncio.to_thread(follow_store.followed_ids, person_id)
            if follow_store is not None
            else {f.effective_id for f in doc.feeds}
        )
        counts_map = (
            await asyncio.to_thread(follow_store.follower_counts)
            if follow_store is not None
            else {f.effective_id: 1 for f in doc.feeds}
        )

        starred_set = (
            await asyncio.to_thread(follow_store.starred_ids, person_id)
            if follow_store is not None
            else set()
        )
        recurring = [f for f in doc.feeds if not f.is_oneoff]
        oneoffs = [f for f in doc.feeds if f.is_oneoff]
        completed_eps = (
            await asyncio.to_thread(archive.completed_oneoff_episodes, data_dir)
            if oneoffs
            else {}
        )
        active_oneoffs = [
            f for f in oneoffs
            if not archive.oneoff_is_completed(f.source_kind, f.source_value, completed_eps)
        ]
        completed_oneoffs: list[tuple[feeds_io.FeedEntry, dict[str, Any]]] = []
        for f in oneoffs:
            k = archive.oneoff_key(f.source_kind, f.source_value)
            if k is not None and k in completed_eps:
                completed_oneoffs.append((f, completed_eps[k]))
        completed_oneoffs.sort(
            key=lambda pair: (
                str(pair[1].get("emailed_at") or ""),
                str(pair[1].get("published_at") or ""),
            ),
            reverse=True,
        )
        following_feeds = [f for f in recurring if f.effective_id in followed_set]

        parts: list[str] = []
        if notice:
            parts.append(f'<div class="notice-bar">{html.escape(notice)}</div>')
        if err_msg:
            parts.append(f'<div class="notice-bar error">{html.escape(err_msg)}</div>')

        # Unified Add / Search bar
        parts.append(
            '<section class="add-card" aria-label="Add or search podcasts">'
            '<form id="unified-add-form" class="add-form" method="post" action="/podcasts/ingest">'
            '<input id="unified-add-input" class="add-input" name="url" type="text" '
            'placeholder="Paste RSS, Apple Podcasts, YouTube URL — or search Apple Podcasts by name…">'
            '<button type="submit" class="button">Lookup / Add</button>'
            "</form>"
            '<div id="unified-add-results" class="add-results" hidden></div>'
            "</section>"
        )

        # 4 Tabs + right-aligned Briefs links
        tabs_meta = [
            ("following", "Following", len(following_feeds)),
            ("library", "All library", len(recurring)),
            ("queue", "Queue & One-shots", len(active_oneoffs) if active_oneoffs else None),
            ("search", "Search transcripts", None),
        ]
        nav_links: list[str] = []
        for key, label, cnt in tabs_meta:
            cur = ' aria-current="page"' if key == tab else ""
            cnt_html = f'<span class="tab-count">{cnt}</span>' if cnt is not None else ""
            nav_links.append(f'<a href="/?tab={key}"{cur}>{html.escape(label)}{cnt_html}</a>')
        parts.append(
            f'<nav class="app-nav" aria-label="Podcast sections">'
            f'{"".join(nav_links)}{_render_nav_external_links()}</nav>'
        )

        if tab == "following":
            if not following_feeds:
                parts.append(
                    '<section class="panel"><p class="muted">You are not following any shows yet. '
                    'Browse <a href="/?tab=library">All library</a> or paste a URL above to follow.</p></section>'
                )
            else:
                if follow_store is not None:
                    parts.append(
                        '<p class="muted small star-hint">'
                        + (
                            "★ Only your starred shows send an email per episode. "
                            "The daily brief still covers every show you follow."
                            if starred_set
                            else "Too many emails? Star ☆ the shows you want one email per episode from. "
                            "The daily brief keeps covering every show you follow."
                        )
                        + "</p>"
                    )
                parts.append(_render_list_toolbar(following_feeds, health_map))
                cards = [
                    _render_feed_card(
                        f,
                        following=True,
                        follower_count=counts_map.get(f.effective_id, 0),
                        paused=False,
                        health=health_map.get(f.effective_id, {}),
                        is_admin=is_admin,
                        current_tab="following",
                        starred=f.effective_id in starred_set,
                    )
                    for f in following_feeds
                ]
                parts.append(f'<section id="main-feed-list" class="feed-list">{"".join(cards)}</section>')

        elif tab == "library":
            if not recurring:
                parts.append('<section class="panel"><p class="muted">The shared library is empty.</p></section>')
            else:
                parts.append(_render_list_toolbar(recurring, health_map))
                cards = []
                for f in recurring:
                    fc = counts_map.get(f.effective_id, 0)
                    cards.append(
                        _render_feed_card(
                            f,
                            following=(f.effective_id in followed_set),
                            follower_count=fc,
                            paused=(follow_store is not None and fc == 0),
                            health=health_map.get(f.effective_id, {}),
                            is_admin=is_admin,
                            current_tab="library",
                            starred=f.effective_id in starred_set,
                        )
                    )
                parts.append(f'<section id="main-feed-list" class="feed-list">{"".join(cards)}</section>')

        elif tab == "queue":
            status_data = await asyncio.to_thread(archive.digest_status, data_dir, limit=15)
            parts.append('<section class="panel">')
            parts.append(
                '<div class="queue-header">'
                '<h2 class="queue-title">Pipeline queue</h2>'
                '<form class="inline-form" method="post" action="/podcasts/process-now">'
                '<button type="submit" class="button secondary btn-sm">Process now</button></form></div>'
            )
            if status_data.get("available"):
                counts = status_data.get("counts") or {}
                active_counts = status_data.get("active_counts") or {}
                pills = []
                for key, label in (
                    ("discovered", "Queued"),
                    ("downloaded", "Downloaded"),
                    ("transcribed", "Transcribed"),
                    ("summarized", "Summarized"),
                ):
                    n = int(active_counts.get(key, 0))
                    if n > 0 or key == "discovered":
                        pills.append(f'<span class="stage-pill"><b>{n}</b>{html.escape(label)}</span>')
                failed_n = int(counts.get("failed_retired") or 0)
                pills.append(f'<span class="stage-pill"><b>{failed_n}</b>Failed</span>')
                delivered_n = int(counts.get("delivered") or 0)
                parts.append(
                    '<div class="stage-row">'
                    f'<div class="stage-grid">{"".join(pills)}</div>'
                    f'<span class="stage-lifetime"><b>{delivered_n:,}</b> delivered lifetime</span>'
                    "</div>"
                )
                in_prog = status_data.get("in_progress") or []
                if in_prog:
                    parts.append('<div class="feed-list">')
                    for ep in in_prog:
                        retired = bool(ep.get("retired"))
                        tone = "bad" if retired else "info"
                        badge_label = "Failed" if retired else str(ep.get("status") or "in progress")
                        meta_parts = [str(ep.get("show") or "")]
                        attempts = int(ep.get("attempts") or 0)
                        if attempts:
                            meta_parts.append(f"{attempts} attempt{'s' if attempts != 1 else ''}")
                        upd = _relative_age(ep.get("updated_at"))
                        if upd:
                            meta_parts.append(f"updated {upd}")
                        ep_err = _clean_feed_error(ep.get("last_error"))
                        err_div = f'<div class="small feed-err">{html.escape(ep_err)}</div>' if ep_err else ""
                        parts.append(
                            '<article class="feed-card"><div class="feed-main">'
                            f'<div class="feed-title-row"><span class="feed-title">{html.escape(str(ep.get("title") or ""))}</span>'
                            f'<span class="badge {tone}">{html.escape(badge_label)}</span></div>'
                            f'<div class="feed-meta">{" · ".join(html.escape(m) for m in meta_parts if m)}</div>'
                            f"{err_div}"
                            "</div></article>"
                        )
                    parts.append("</div>")
                else:
                    parts.append('<p class="muted small">No episodes currently in progress.</p>')
                skipped = status_data.get("skipped_new") or []
                if skipped:
                    names = "; ".join(f"{s.get('show')}: {s.get('title')}" for s in skipped)
                    parts.append(
                        '<p class="small feed-err">New episodes skipped because too many arrived at once: '
                        f"{html.escape(names)}</p>"
                    )
            else:
                parts.append('<p class="muted small">Pipeline state database is not mounted.</p>')
            parts.append("</section>")

            if active_oneoffs:
                cards = [
                    _render_feed_card(
                        f,
                        following=(f.effective_id in followed_set),
                        follower_count=counts_map.get(f.effective_id, 0),
                        paused=False,
                        health=health_map.get(f.effective_id, {}),
                        is_admin=is_admin,
                        current_tab="queue",
                    )
                    for f in active_oneoffs
                ]
                parts.append(
                    '<section class="panel"><div class="section-head"><h2>Queued one-shots</h2></div>'
                    f'<div class="feed-list">{"".join(cards)}</div></section>'
                )

            recent_deliv = status_data.get("recent_delivered") or [] if status_data.get("available") else []
            if recent_deliv:
                parts.append('<section class="panel"><div class="section-head"><h2>Recently delivered</h2></div><div class="feed-list">')
                for ep in recent_deliv[:10]:
                    ep_href = "/podcasts/episode?" + urlencode({"guid": ep["guid"]})
                    meta_bits = [str(ep.get("show") or "")]
                    dt_s = _format_date(ep.get("published_at"))
                    if dt_s:
                        meta_bits.append(dt_s)
                    dur_s = _format_duration(ep.get("duration_seconds"))
                    if dur_s:
                        meta_bits.append(dur_s)
                    deliv_age = _relative_age(ep.get("emailed_at"))
                    if deliv_age:
                        meta_bits.append(f"delivered {deliv_age}")
                    parts.append(
                        '<article class="feed-card"><div class="feed-main">'
                        f'<div class="feed-title-row"><a class="feed-title" href="{html.escape(ep_href, quote=True)}">'
                        f'{html.escape(str(ep.get("title") or ""))}</a></div>'
                        f'<div class="feed-meta">{" · ".join(html.escape(m) for m in meta_bits if m)}</div>'
                        "</div></article>"
                    )
                parts.append("</div></section>")

            if completed_oneoffs:
                done_cards = [
                    _render_completed_oneoff_card(f, ep, is_admin=is_admin)
                    for f, ep in completed_oneoffs
                ]
                parts.append(
                    '<details class="completed-oneoffs">'
                    f"<summary>Completed one-shots ({len(completed_oneoffs)})</summary>"
                    f'<div class="feed-list">{"".join(done_cards)}</div>'
                    "</details>"
                )

        elif tab == "search":
            show_names = sorted({f.name for f in recurring}, key=str.casefold)
            if feed_q and feed_q not in show_names:
                show_names.insert(0, feed_q)
            options_html = ['<option value="">All shows</option>']
            for sname in show_names:
                sel = " selected" if sname == feed_q else ""
                options_html.append(
                    f'<option value="{html.escape(sname, quote=True)}"{sel}>{html.escape(sname)}</option>'
                )
            parts.append(
                '<section class="panel">'
                '<form class="add-form" method="get" action="/">'
                '<input type="hidden" name="tab" value="search">'
                f'<input class="add-input" name="q" type="search" value="{html.escape(search_q, quote=True)}" '
                'placeholder="Search saved summaries and transcripts…">'
                f'<select class="toolbar-select" name="feed" aria-label="Filter by show">{"".join(options_html)}</select>'
                '<button type="submit" class="button">Search</button>'
                "</form></section>"
            )
            if search_q:
                res = await asyncio.to_thread(
                    archive.search_transcripts, data_dir, query=search_q, feed=feed_q or None, limit=20
                )
                hits = res.get("results") or []
                total_m = int(res.get("total_matches") or len(hits))
                if not hits:
                    parts.append('<section class="panel"><p class="muted">No matching episodes found.</p></section>')
                else:
                    parts.append(
                        f'<p class="search-summary">Showing {len(hits)} of {total_m} '
                        f"match{'es' if total_m != 1 else ''}</p>"
                    )
                    parts.append('<section class="feed-list">')
                    for hit in hits:
                        ep_params: dict[str, str] = {
                            "guid": hit["guid"],
                            "feed": hit.get("feed_url") or "",
                            "back_q": search_q,
                        }
                        if feed_q:
                            ep_params["back_feed"] = feed_q
                        ep_href = "/podcasts/episode?" + urlencode(ep_params)
                        hit_meta = [
                            b
                            for b in (
                                _format_date(hit.get("published_at")),
                                _format_duration(hit.get("duration_seconds")),
                            )
                            if b
                        ]
                        src_badge = (
                            f'<span class="badge info">{html.escape(str(hit["match_source"]))}</span>'
                            if hit.get("match_source")
                            else ""
                        )
                        meta_line = (
                            f'<div class="feed-meta">{" · ".join(html.escape(m) for m in hit_meta)}</div>'
                            if hit_meta
                            else ""
                        )
                        parts.append(
                            '<article class="feed-card"><div class="feed-main">'
                            f'<div class="feed-title-row"><a class="feed-title" href="{html.escape(ep_href, quote=True)}">'
                            f'{html.escape(str(hit.get("title") or ""))}</a>'
                            f'<span class="badge">{html.escape(str(hit.get("show") or ""))}</span>{src_badge}</div>'
                            f"{meta_line}"
                            f'<div class="feed-meta">{html.escape(str(hit.get("snippet") or ""))}</div>'
                            "</div></article>"
                        )
                    parts.append("</section>")
            else:
                recent_eps = await asyncio.to_thread(
                    archive.recent_episodes_for_web, data_dir, feed=feed_q or None, limit=20
                )
                heading = f"Recent episodes · {feed_q}" if feed_q else "Recent episodes"
                if recent_eps:
                    parts.append(f'<p class="search-summary">{html.escape(heading)}</p><section class="feed-list">')
                    for ep in recent_eps:
                        ep_params = {"guid": ep["guid"], "feed": ep.get("feed_url") or ""}
                        if feed_q:
                            ep_params["back_feed"] = feed_q
                        ep_href = "/podcasts/episode?" + urlencode(ep_params)
                        ep_meta = [
                            b
                            for b in (
                                ep.get("show") or "",
                                _format_date(ep.get("published_at")),
                                _format_duration(ep.get("duration_seconds")),
                            )
                            if b
                        ]
                        parts.append(
                            '<article class="feed-card"><div class="feed-main">'
                            f'<div class="feed-title-row"><a class="feed-title" href="{html.escape(ep_href, quote=True)}">'
                            f'{html.escape(str(ep.get("title") or ""))}</a></div>'
                            f'<div class="feed-meta">{" · ".join(html.escape(m) for m in ep_meta)}</div>'
                            "</div></article>"
                        )
                    parts.append("</section>")
                elif feed_q:
                    parts.append(
                        f'<section class="panel"><p class="muted">No saved episodes yet for {html.escape(feed_q)}.</p></section>'
                    )

        return _html_resp(
            _page_shell("Podcasts", "".join(parts), account_label=account_label, suite=suite)
        )

    async def api_search_podcasts(request: Request) -> Response:
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, person_id, _is_admin, _label = auth_res
        q = request.query_params.get("q", "").strip()
        limit = _parse_limit(request.query_params.get("limit"), default=10, maximum=25)
        res = await tools.perform_search_podcasts(
            feeds_path, query=q, limit=limit, http=http, follow_store=follow_store, person_id=person_id
        )
        return JSONResponse(res)

    async def api_preview(request: Request) -> Response:
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, person_id, _is_admin, _label = auth_res
        url = request.query_params.get("url", "").strip()
        if not url:
            return JSONResponse({"error": "url is required"}, status_code=400)
        res = await tools.perform_preview(url, http=http, http_sync=http_sync)
        # Annotate if already in library
        if "error" not in res and feeds_path.is_file():
            doc = await asyncio.to_thread(feeds_io.read, feeds_path)
            src_val = res.get("rss_url") or res.get("youtube") or res.get("youtube_video") or res.get("audio_url")
            match = next(
                (f for f in doc.feeds if (src_val and f.source_value == src_val) or f.name == res.get("name")),
                None,
            )
            if match is not None:
                followed = (
                    await asyncio.to_thread(follow_store.followed_ids, person_id)
                    if follow_store is not None
                    else set()
                )
                res["in_library"] = True
                res["feed_id"] = match.effective_id
                res["following"] = match.effective_id in followed
            else:
                res["in_library"] = False
                res["following"] = False
        return JSONResponse(res)

    async def api_transcripts(request: Request) -> Response:
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        q = request.query_params.get("q", "").strip()
        feed = request.query_params.get("feed") or None
        limit = _parse_limit(request.query_params.get("limit"), default=15, maximum=50)
        res = await asyncio.to_thread(
            archive.search_transcripts, data_dir, query=q, feed=feed, limit=limit
        )
        return JSONResponse(res)

    async def episode_reader(request: Request) -> Response:
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        ident, _person_id, _is_admin, account_label = auth_res
        suite = _current_suite(request, ident, account_label)
        guid = request.query_params.get("guid", "").strip()
        feed = request.query_params.get("feed") or None
        if not guid:
            return JSONResponse({"error": "guid is required"}, status_code=400)
        ep = await asyncio.to_thread(
            archive.get_episode,
            data_dir,
            query_or_guid=guid,
            feed=feed,
            include_transcript=True,
            max_chars=100_000,
        )
        if _wants_json(request):
            return JSONResponse(ep, status_code=200 if ep.get("found") else 404)
        if not ep.get("found"):
            return _html_resp(
                _page_shell(
                    "Episode not found",
                    '<section class="panel"><p>Episode not found.</p><p><a href="/?tab=search">Back to search</a></p></section>',
                    account_label=account_label,
                    suite=suite,
                ),
                status_code=404,
            )
        back_params: dict[str, str] = {"tab": "search"}
        back_q = request.query_params.get("back_q", "").strip()
        back_feed = request.query_params.get("back_feed", "").strip()
        if back_q:
            back_params["q"] = back_q
        if back_feed:
            back_params["feed"] = back_feed
        back_href = "/?" + urlencode(back_params)

        if ep.get("summary_html"):
            summary_block = (
                f'<section class="panel"><div class="section-head"><h2>Summary</h2></div>'
                f'<div class="summary-prose">{ep["summary_html"]}</div></section>'
            )
        elif ep.get("summary"):
            summary_block = (
                f'<section class="panel"><div class="section-head"><h2>Summary</h2></div>'
                f'<div class="summary-prose">{html.escape(str(ep.get("summary") or ""))}</div></section>'
            )
        else:
            summary_block = ""

        transcript_block = (
            '<section class="panel"><div class="section-head">'
            f'<h2>Transcript ({html.escape(str(ep.get("transcript_kind") or "text"))})</h2>'
            '<button type="button" class="button secondary btn-sm" data-copy-target="transcript-content">Copy transcript</button>'
            "</div>"
            f'<div id="transcript-content" class="transcript-box">{html.escape(str(ep.get("transcript") or ""))}</div></section>'
            if ep.get("transcript")
            else '<section class="panel"><p class="muted">No saved transcript available.</p></section>'
        )
        ep_meta = [
            b
            for b in (
                str(ep.get("show") or ""),
                _format_date(ep.get("published_at")),
                _format_duration(ep.get("duration_seconds")),
            )
            if b
        ]
        body = (
            f'<p><a href="{html.escape(back_href, quote=True)}">← Back to search</a></p>'
            f'<section class="panel"><h1 class="episode-title">{html.escape(str(ep.get("title") or ""))}</h1>'
            f'<div class="muted small">{" · ".join(html.escape(m) for m in ep_meta)}</div></section>'
            f"{summary_block}{transcript_block}"
        )
        return _html_resp(
            _page_shell(str(ep.get("title") or "Episode"), body, account_label=account_label, suite=suite)
        )

    async def post_follow(request: Request) -> Response:
        if bad := _check_origin(request):
            return bad
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, person_id, _is_admin, _label = auth_res
        if follow_store is None:
            return JSONResponse({"error": "follows not enabled"}, status_code=400)
        form = await request.form()
        feed_id = str(form.get("feed_id") or "").strip()
        next_tab = str(form.get("next_tab") or "following").strip().lower()
        if next_tab not in {"following", "library", "queue", "search"}:
            next_tab = "following"
        if not feed_id:
            return RedirectResponse("/?tab=library&error=Missing+feed_id", status_code=303)
        doc = await asyncio.to_thread(feeds_io.read, feeds_path)
        entry = next((f for f in doc.feeds if f.effective_id == feed_id or f.name == feed_id), None)
        if entry is None:
            return RedirectResponse("/?tab=library&error=Show+not+found", status_code=303)
        oneoff_url = (
            archive.canonical_oneoff_feed_url(entry.source_kind, entry.source_value)
            if entry.is_oneoff
            else ""
        )
        await asyncio.to_thread(
            follow_store.follow, person_id, entry.effective_id, is_oneoff=entry.is_oneoff, feed_url=oneoff_url
        )
        if _wants_json(request):
            return JSONResponse({"ok": True, "following": True, "feed_id": entry.effective_id})
        return RedirectResponse(
            f"/?tab={next_tab}&notice=" + urlencode({"x": f"Followed {entry.name}"})[2:], status_code=303
        )

    async def post_unfollow(request: Request) -> Response:
        if bad := _check_origin(request):
            return bad
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, person_id, _is_admin, _label = auth_res
        if follow_store is None:
            return JSONResponse({"error": "follows not enabled"}, status_code=400)
        form = await request.form()
        feed_id = str(form.get("feed_id") or "").strip()
        next_tab = str(form.get("next_tab") or "following").strip().lower()
        if next_tab not in {"following", "library", "queue", "search"}:
            next_tab = "following"
        await asyncio.to_thread(follow_store.unfollow, person_id, feed_id)
        if _wants_json(request):
            return JSONResponse({"ok": True, "following": False, "feed_id": feed_id})
        return RedirectResponse(f"/?tab={next_tab}&notice=Unfollowed+show", status_code=303)

    async def post_star(request: Request) -> Response:
        if bad := _check_origin(request):
            return bad
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, person_id, _is_admin, _label = auth_res
        if follow_store is None:
            return JSONResponse({"error": "follows not enabled"}, status_code=400)
        form = await request.form()
        next_tab = str(form.get("next_tab") or "following").strip().lower()
        if next_tab not in {"following", "library"}:
            next_tab = "following"
        changed = await asyncio.to_thread(
            follow_store.set_starred, person_id, str(form.get("feed_id") or ""), form.get("starred") == "1"
        )
        if not changed:
            return RedirectResponse(f"/?tab={next_tab}&error=Follow+the+show+first", status_code=303)
        count = len(await asyncio.to_thread(follow_store.starred_ids, person_id))
        notice = (
            f"Episode emails now come only from your {count} starred show{'s' if count != 1 else ''}"
            if count else "No starred shows: every followed show sends an email per episode"
        )
        return RedirectResponse(
            f"/?tab={next_tab}&" + urlencode({"notice": notice}), status_code=303
        )

    async def post_ingest(request: Request) -> Response:
        if bad := _check_origin(request):
            return bad
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, person_id, _is_admin, _label = auth_res
        form = await request.form()
        url = str(form.get("url") or "").strip()
        name = str(form.get("name") or "").strip() or None
        if not url:
            return RedirectResponse("/?error=URL+is+required", status_code=303)
        res = await tools.perform_ingest(
            feeds_path,
            url=url,
            http=http,
            http_sync=http_sync,
            data_dir=data_dir,
            follow_store=follow_store,
            person_id=person_id,
            history_url=history_url,
            name=name,
        )
        if _wants_json(request):
            return JSONResponse(res, status_code=400 if "error" in res else 200)
        if "error" in res:
            return RedirectResponse("/?error=" + urlencode({"x": str(res["error"])})[2:], status_code=303)
        msg = f"Added and followed {res.get('name', 'show')}"
        if res.get("status") == "already_subscribed":
            msg = f"Followed existing show {res.get('name', '')}"
        elif res.get("already_archived"):
            msg = f"Episode already archived: {res.get('name', '')}"
        return RedirectResponse("/?tab=following&notice=" + urlencode({"x": msg})[2:], status_code=303)

    async def post_process_now(request: Request) -> Response:
        if bad := _check_origin(request):
            return bad
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        triggered = tools._signal_processing(feeds_path)
        if _wants_json(request):
            return JSONResponse({"ok": True, "triggered": triggered})
        return RedirectResponse("/?tab=queue&notice=Processing+tick+triggered", status_code=303)

    async def post_admin_remove(request: Request) -> Response:
        if bad := _check_origin(request):
            return bad
        auth_res = _require_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        _ident, _person_id, is_admin, _label = auth_res
        if not is_admin:
            return JSONResponse({"error": "admin privilege required"}, status_code=403)
        if step_up := _check_fresh(request, action="remove a show from the shared library"):
            return step_up
        form = await request.form()
        feed_id = str(form.get("feed_id") or "").strip()
        name = str(form.get("name") or "").strip() or None
        if not feed_id and not name:
            return JSONResponse({"error": "feed_id or name is required"}, status_code=400)
        removed_entries = await feeds_io.remove_feed_entries(
            feeds_path, name=name, feed_id=feed_id or None
        )
        removed_follows = 0
        if follow_store is not None:
            for item in removed_entries:
                removed_follows += await asyncio.to_thread(
                    follow_store.remove_feed_follows, item.effective_id
                )
        if _wants_json(request):
            return JSONResponse({
                "ok": True,
                "removed": bool(removed_entries),
                "removed_follows": removed_follows,
            })
        return RedirectResponse("/?tab=library&notice=Removed+show+from+shared+library", status_code=303)

    routes: list[Any] = [
        Route("/", index, methods=["GET"]),
        Route("/connections", connections_redirect, methods=["GET"]),
        Route("/connections/", connections_redirect, methods=["GET"]),
        Route("/connections/assets/{name}", serve_asset, methods=["GET"]),
        Route("/podcasts/search", api_search_podcasts, methods=["GET"]),
        Route("/podcasts/preview", api_preview, methods=["GET"]),
        Route("/podcasts/transcripts", api_transcripts, methods=["GET"]),
        Route("/podcasts/episode", episode_reader, methods=["GET"]),
        Route("/podcasts/follow", post_follow, methods=["POST"]),
        Route("/podcasts/unfollow", post_unfollow, methods=["POST"]),
        Route("/podcasts/star", post_star, methods=["POST"]),
        Route("/podcasts/ingest", post_ingest, methods=["POST"]),
        Route("/podcasts/process-now", post_process_now, methods=["POST"]),
        Route("/podcasts/admin/remove", post_admin_remove, methods=["POST"]),
    ]
    if auth is not None:
        routes.extend(auth.routes())

    @asynccontextmanager
    async def _lifespan(app_instance: Starlette):
        inner_lifespan = getattr(mcp_app, "lifespan", None)
        if inner_lifespan is not None:
            async with inner_lifespan(app_instance):
                yield
        else:
            yield

    app: Any = Starlette(routes=routes, lifespan=_lifespan)

    _PASSTHROUGH_PREFIXES = ("/mcp", "/health", "/api/")

    class _MCPDispatchMiddleware:
        def __init__(self, inner: ASGIApp) -> None:
            self.inner = inner

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http":
                path = scope.get("path", "")
                if path in ("/mcp", "/mcp/", "/health") or path.startswith("/api/"):
                    await mcp_app(scope, receive, send)
                    return
            await self.inner(scope, receive, send)

    app.add_middleware(_MCPDispatchMiddleware)

    hosts = list(allowed_hosts or [])
    if not hosts:
        parsed_pub = urlparse(public_url)
        if parsed_pub.hostname:
            hosts.append(parsed_pub.hostname)
        hosts.extend(["localhost", "127.0.0.1", "testserver"])
    # Deduplicate preserving order
    dedup_hosts = list(dict.fromkeys(h for h in hosts if h))
    if dedup_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=dedup_hosts)

    if auth is not None:
        app = auth.middleware(app)

    return app
