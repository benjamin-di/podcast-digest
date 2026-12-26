"""Stateless, transcript-first local HTML digest preview.

Runs one episode from either a public RSS feed (requiring an existing usable
publisher transcript — never downloading or transcribing audio) or a local
``.vtt``/``.srt``/``.txt`` transcript file through the default summarizer and
email renderer, writing a private (0600) standalone HTML file without reading
service configuration, ``.env``, ``feeds.toml``, credentials files, or touching
SQLite, delivery, scheduler, or hooks.
"""
from __future__ import annotations

import logging
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import feedparser
import httpx

from . import USER_AGENT, publisher
from .feeds import HTTP_TIMEOUT, FeedError, fetch_rss, parse_episodes
from .identity import BUILD
from .llm import ApiCompleter, SummarizerUnavailable, UnusableReply, provider_for_model
from .net import UnsafeOutboundURL, build_async_client, validate_outbound_url_async
from .pipeline import _wrap_email
from .publisher import MAX_TRANSCRIPT_BYTES
from .sanitize import sanitize_summary_html
from .summarize import SummarizationInput, summarize

_LOCAL_FORMATS: dict[str, str] = {
    ".vtt": "vtt",
    ".srt": "srt",
    ".txt": "text",
}

_MAX_TRANSCRIPT_MIB = MAX_TRANSCRIPT_BYTES // (1024 * 1024)


class PreviewError(RuntimeError):
    """Actionable, log-safe failure raised by ``podcast-digest preview``."""


@dataclass(frozen=True)
class _PreviewEpisode:
    inp: SummarizationInput
    audio_url: str
    transcript_source: str


@contextmanager
def _suppress_sensitive_logs() -> Iterator[None]:
    """Keep feed URLs, transcripts, model output, and raw provider errors out of logs."""
    # This command owns the whole CLI process. Include loggers created lazily
    # by provider SDKs and restore the prior level on every exit path.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(previous)


def _build_preview_completer(model: str | None) -> ApiCompleter:
    name = (model if model is not None else os.getenv("PODCAST_DIGEST_MODEL", "")).strip()
    if not name:
        raise PreviewError("pass --model MODEL or export PODCAST_DIGEST_MODEL")

    provider = provider_for_model(name)
    base = os.getenv("PODCAST_DIGEST_OPENAI_BASE_URL", "").strip()
    if base:
        try:
            url = urlsplit(base)
            valid = (
                url.scheme in {"http", "https"} and url.hostname
                and url.username is None and url.port != 0 and not url.query and not url.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise PreviewError("invalid PODCAST_DIGEST_OPENAI_BASE_URL, expected an HTTP(S) API root")
        # A custom endpoint is an explicit choice, even for model aliases
        # starting with claude-. Do not pass either hosted provider's key.
        return ApiCompleter(model=name, provider="openai", openai_base_url=base)

    override = provider.upper() + "_BASE_URL"
    if os.getenv(override):
        raise PreviewError(f"unset {override} before using the hosted API")
    client = ApiCompleter(
        model=name,
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "") if provider == "anthropic" else "",
        openai_api_key=os.getenv("OPENAI_API_KEY", "") if provider == "openai" else "",
    )
    problem = client.config_problem()
    if problem:
        raise PreviewError(problem)
    return client


def _preflight_output(output_path: Path) -> None:
    if not output_path.name or output_path.name == "..":
        raise PreviewError("invalid output path")
    if os.path.lexists(output_path):
        raise PreviewError("output path already exists (refusing to overwrite)")
    if not output_path.parent.is_dir() or not os.access(output_path.parent, os.W_OK | os.X_OK):
        raise PreviewError("output directory does not exist or is not writable")


def _load_local_transcript(path: Path) -> _PreviewEpisode:
    fmt = _LOCAL_FORMATS.get(path.suffix.lower())
    if fmt is None:
        raise PreviewError(
            "unsupported transcript format; "
            "expected a .vtt, .srt, or .txt file"
        )

    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise PreviewError("transcript path must be a regular file")
        with path.open("rb") as fh:
            raw = fh.read(MAX_TRANSCRIPT_BYTES + 1)
    except OSError as exc:
        raise PreviewError("cannot read transcript file") from exc

    if len(raw) > MAX_TRANSCRIPT_BYTES:
        raise PreviewError(
            f"transcript file exceeds maximum size of "
            f"{_MAX_TRANSCRIPT_MIB} MiB"
        )
    if b"\x00" in raw:
        raise PreviewError(
            "transcript file appears to be binary, not text"
        )

    try:
        transcript = publisher.parse(raw.decode("utf-8-sig"), fmt)
    except ValueError as exc:
        raise PreviewError(
            f"transcript file is empty or invalid {fmt}: {path}"
        ) from exc

    duration = int(max(s.end for s in transcript.segments)) if transcript.segments else None
    if duration is not None and duration <= 0:
        duration = None

    inp = SummarizationInput(
        podcast_name="Local transcript",
        title="Episode preview",
        published_at="",
        duration_seconds=duration,
        description=None,
        transcript_text=transcript.text,
        segments=transcript.segments,
    )
    return _PreviewEpisode(inp=inp, audio_url="", transcript_source="local")


async def _load_rss_transcript(rss_url: str) -> _PreviewEpisode:
    try:
        await validate_outbound_url_async(rss_url)
    except UnsafeOutboundURL as exc:
        raise PreviewError(
            "refusing unsafe RSS URL "
            "(must be a public http:// or https:// URL without credentials)"
        ) from exc

    async with build_async_client(
        timeout=HTTP_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        try:
            rss_body = await fetch_rss(rss_url, client=client)
        except UnsafeOutboundURL as exc:
            raise PreviewError(
                "refusing unsafe RSS URL or redirect "
                "(must be a public http:// or https:// URL without credentials)"
            ) from exc
        except (FeedError, httpx.HTTPError, OSError) as exc:
            raise PreviewError(
                "failed to fetch RSS feed"
            ) from exc

        try:
            episodes = parse_episodes(rss_body)
        except FeedError as exc:
            raise PreviewError(
                "failed to parse RSS feed"
            ) from exc

        if not episodes:
            raise PreviewError("RSS feed contains no episodes")

        newest = episodes[0]
        if not newest.transcripts:
            raise PreviewError(
                "newest episode has no publisher transcript; "
                "preview does not download or transcribe audio — pass --transcript FILE instead"
            )

        parsed_feed = feedparser.parse(rss_body).feed
        podcast_name = str(parsed_feed.get("title") or "").strip() or "Podcast"
        feed_language = str(parsed_feed.get("language") or "").strip().lower() or None

        pub = await publisher.fetch(
            newest.transcripts,
            client=client,
            language=feed_language,
            declared_seconds=newest.duration_seconds,
        )
        if pub is None:
            raise PreviewError(
                "newest episode has no usable publisher transcript; "
                "preview does not download or transcribe audio — pass --transcript FILE instead"
            )

    inp = SummarizationInput(
        podcast_name=podcast_name,
        title=newest.title,
        published_at=newest.published_at,
        duration_seconds=newest.duration_seconds,
        description=newest.description,
        transcript_text=pub.transcript.text,
        segments=pub.transcript.segments,
    )
    return _PreviewEpisode(
        inp=inp,
        audio_url=newest.audio_url,
        transcript_source="publisher",
    )


def _write_private_new_file(output_path: Path, content: str) -> None:
    # A private, same-directory file becomes visible at the chosen name only
    # after a successful write. link() refuses even a racing dangling symlink.
    try:
        with NamedTemporaryFile(dir=output_path.parent, delete_on_close=False) as staged:
            staged.write(content.encode("utf-8"))
            staged.close()
            os.link(staged.name, output_path)
    except FileExistsError as exc:
        raise PreviewError("output path already exists (refusing to overwrite)") from exc
    except OSError as exc:
        raise PreviewError("cannot save preview, choose a writable directory supporting hard links") from exc


async def run_preview(
    *,
    rss_url: str | None = None,
    transcript_path: Path | None = None,
    output_path: Path = Path("preview.html"),
    model: str | None = None,
) -> Path:
    """Execute a stateless preview and write the rendered HTML to ``output_path``."""
    if (rss_url is None) == (transcript_path is None):
        raise PreviewError(
            "specify exactly one of --rss URL or --transcript FILE"
        )

    client = _build_preview_completer(model)
    _preflight_output(output_path)

    with _suppress_sensitive_logs():
        if transcript_path is not None:
            episode = _load_local_transcript(transcript_path)
        else:
            assert rss_url is not None
            episode = await _load_rss_transcript(rss_url)

        target = (
            "custom OpenAI-compatible endpoint (no cloud API key sent)"
            if client.openai_base_url else f"hosted {client.provider} API"
        )
        print(
            f"Sending the transcript and episode context to {target}. "
            "Usage charges apply for paid models, including retries.",
            file=sys.stderr, flush=True,
        )

        try:
            raw_summary = summarize(episode.inp, completer=client)
        except SummarizerUnavailable as exc:
            if exc.auth_failure:
                raise PreviewError(
                    "model provider rejected authentication "
                    "(check your exported API key)"
                ) from None
            if exc.reason == "config_error":
                raise PreviewError(
                    "model provider rejected the request or billing "
                    "configuration (check --model / PODCAST_DIGEST_MODEL and account status)"
                ) from None
            raise PreviewError(
                "model provider is unavailable or timed out; "
                "try again later"
            ) from None
        except UnusableReply:
            raise PreviewError(
                "model returned an unusable summary response"
            ) from None
        except Exception:
            raise PreviewError(
                "summarization failed "
                "(the transcript may exceed the model's context limit)"
            ) from None

    sanitized = sanitize_summary_html(raw_summary)
    if not sanitized.strip():
        raise PreviewError("model returned an unusable summary response")
    html_doc = _wrap_email(
        sanitized,
        episode.inp.podcast_name,
        episode.inp.title,
        episode.audio_url,
        published_at=episode.inp.published_at or None,
        duration_seconds=episode.inp.duration_seconds,
        transcript_source=episode.transcript_source,
        generated_by=BUILD,
    )
    _write_private_new_file(output_path, html_doc)
    return output_path
