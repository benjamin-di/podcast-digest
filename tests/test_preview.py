"""End-to-end CLI tests for `podcast-digest preview`.

Exercises the real CLI (`main(["preview", ...])`), `ApiCompleter`, `summarize`,
`sanitize_summary_html`, `pipeline._wrap_email`, `fetch_rss`, `parse_episodes`,
`publisher.fetch`, and `publisher.parse` against synthetic `respx` HTTP mocks.
No live network, no SMTP, no SQLite, and no real credentials.
"""
from __future__ import annotations

import json
import logging
import stat

import httpx
import pytest
import respx

from podcast_digest.__main__ import main

from .conftest import EPISODE_URLS, FEED_URL, RSS_BYTES

TRANSCRIPT_URL = "https://cdn.example.com/ep3.vtt"
OLDER_TRANSCRIPT_URL = "https://cdn.example.com/ep2.vtt"

ANTHROPIC_ROUTE = dict(method="POST", scheme="https", host="api.anthropic.com", path="/v1/messages")
OPENAI_ROUTE = dict(method="POST", scheme="https", host="api.openai.com", path="/v1/responses")
LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"
LOCAL_CHAT_URL = f"{LOCAL_BASE_URL}/chat/completions"

@pytest.fixture(autouse=True)
def isolate_api_endpoints(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


SAFE_SUMMARY_HTML = (
    "<h2>TL;DR</h2><p>Concise synthetic summary.</p>"
    "<h2>Key takeaways</h2><ul><li>First grounded point.</li></ul>"
)


def _feed_with_transcripts(
    *,
    ep3_url: str = TRANSCRIPT_URL,
    ep2_url: str | None = OLDER_TRANSCRIPT_URL,
    audio_url_override: str | None = None,
) -> bytes:
    body = RSS_BYTES.decode()
    body = body.replace(
        'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"',
        'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:podcast="https://podcastindex.org/namespace/1.0"',
    )
    body = body.replace(
        "<itunes:duration>01:30:00</itunes:duration>",
        "<itunes:duration>01:30:00</itunes:duration>\n"
        f'      <podcast:transcript url="{ep3_url}" type="text/vtt" language="en"/>',
    )
    if ep2_url is not None:
        body = body.replace(
            "<itunes:duration>45:00</itunes:duration>",
            "<itunes:duration>45:00</itunes:duration>\n"
            f'      <podcast:transcript url="{ep2_url}" type="text/vtt" language="en"/>',
        )
    if audio_url_override is not None:
        body = body.replace(EPISODE_URLS["ep-3-guid"], audio_url_override)
    return body.encode()


def _plausible_vtt(
    minutes: int = 90,
    marker: str = "synthetic transcript words",
) -> str:
    lines = ["WEBVTT", ""]
    for i in range(minutes * 10):
        s, e = i * 6, i * 6 + 5
        start = f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}.000"
        end = f"{e // 3600:02d}:{e % 3600 // 60:02d}:{e % 60:02d}.000"
        lines += [f"{start} --> {end}", f"<v Ana>{marker} {i} " + "lorem " * 8, ""]
    return "\n".join(lines)


def _anthropic_response(text: str = SAFE_SUMMARY_HTML, model: str = "claude-sonnet-5") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "msg_test_01",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1200, "output_tokens": 250},
        },
    )


def _openai_responses_reply(text: str = SAFE_SUMMARY_HTML, model: str = "gpt-5.4-mini") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "resp_test_01",
            "object": "response",
            "status": "completed",
            "model": model,
            "output": [
                {
                    "id": "msg_01",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }
            ],
            "usage": {"input_tokens": 900, "output_tokens": 200, "total_tokens": 1100},
        },
    )


def _openai_chat_reply(text: str = SAFE_SUMMARY_HTML, model: str = "llama3") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl_test_01",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 800, "completion_tokens": 180, "total_tokens": 980},
        },
    )


# ---------------------------------------------------------------------------
# RSS end-to-end: Anthropic, OpenAI, custom OpenAI-compatible
# ---------------------------------------------------------------------------


def test_rss_preview_anthropic_default_output_newest_only_and_disclosure_order(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    disclosure_seen_before_send: list[str] = []

    def handle_anthropic(request: httpx.Request) -> httpx.Response:
        # Disclosure must already have been flushed to stderr before sending.
        disclosure_seen_before_send.append(capsys.readouterr().err)
        assert request.headers["x-api-key"] == "sk-ant-test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "claude-sonnet-5"
        assert "Episode 3: Long episode" in payload["messages"][0]["content"]
        return _anthropic_response()

    with respx.mock(assert_all_called=False) as router:
        router.get(FEED_URL).mock(
            return_value=httpx.Response(
                200,
                content=_feed_with_transcripts(),
                headers={"content-type": "application/xml"},
            )
        )
        router.get(TRANSCRIPT_URL).mock(
            return_value=httpx.Response(200, text=_plausible_vtt())
        )
        older_route = router.get(OLDER_TRANSCRIPT_URL).mock(
            return_value=httpx.Response(200, text=_plausible_vtt(minutes=45))
        )
        audio_route = router.get(EPISODE_URLS["ep-3-guid"]).mock(
            return_value=httpx.Response(200, content=b"audio-never-fetched")
        )
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(side_effect=handle_anthropic)

        rc = main(["preview", "--rss", FEED_URL, "--model", "claude-sonnet-5"])

    assert rc == 0
    assert llm_route.call_count == 1
    assert older_route.call_count == 0
    assert audio_route.call_count == 0
    assert len(disclosure_seen_before_send) == 1
    assert "hosted anthropic API" in disclosure_seen_before_send[0]
    assert "charges apply" in disclosure_seen_before_send[0]

    out_path = tmp_path / "preview.html"
    assert out_path.is_file()
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["preview.html"]

    html = out_path.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in html
    assert "The Test Podcast" in html
    assert "Episode 3: Long episode" in html
    assert "Concise synthetic summary." in html
    assert "Summarized from the publisher's transcript" in html
    assert "Generated by podcast-digest" in html


def test_rss_preview_uses_exported_model_and_openai_key(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("PODCAST_DIGEST_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test-key")
    out_path = tmp_path / "custom-digest.html"

    def handle_openai(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-openai-test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-5.4-mini"
        return _openai_responses_reply()

    with respx.mock(assert_all_called=False) as router:
        router.get(FEED_URL).mock(
            return_value=httpx.Response(200, content=_feed_with_transcripts())
        )
        router.get(TRANSCRIPT_URL).mock(
            return_value=httpx.Response(200, text=_plausible_vtt())
        )
        llm_route = router.route(**OPENAI_ROUTE).mock(side_effect=handle_openai)

        rc = main(["preview", "--rss", FEED_URL, "--output", str(out_path)])

    assert rc == 0
    assert llm_route.call_count == 1
    captured = capsys.readouterr()
    assert "hosted openai API" in captured.err
    assert str(out_path) in captured.out
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
    assert "Concise synthetic summary." in out_path.read_text(encoding="utf-8")


def test_custom_openai_base_url_does_not_forward_cloud_openai_key(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-cloud-secret-must-not-be-forwarded")
    monkeypatch.setenv("PODCAST_DIGEST_OPENAI_BASE_URL", LOCAL_BASE_URL)
    tx = tmp_path / "episode.txt"
    tx.write_text("Host: Welcome to the local server test episode.\n", encoding="utf-8")
    out_path = tmp_path / "local.html"

    seen_auth: list[str] = []

    def handle_local(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        return _openai_chat_reply()

    with respx.mock(assert_all_called=False) as router:
        local_route = router.post(LOCAL_CHAT_URL).mock(side_effect=handle_local)
        cloud_route = router.route(**OPENAI_ROUTE).mock(
            return_value=_openai_responses_reply()
        )

        rc = main([
            "preview",
            "--transcript", str(tx),
            "--model", "llama3",
            "--output", str(out_path),
        ])

    assert rc == 0
    assert local_route.call_count == 1
    assert cloud_route.call_count == 0
    assert seen_auth == ["Bearer not-needed"]
    captured = capsys.readouterr()
    assert "sk-cloud-secret-must-not-be-forwarded" not in captured.err
    assert "sk-cloud-secret-must-not-be-forwarded" not in captured.out
    assert "no cloud API key sent" in captured.err
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# Absent / unusable publisher transcript fails before LLM or audio
# ---------------------------------------------------------------------------


def test_rss_without_publisher_transcript_fails_before_llm_and_audio(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    out_path = tmp_path / "out.html"

    with respx.mock(assert_all_called=False) as router:
        # Stock RSS_BYTES fixture has no <podcast:transcript> tags.
        router.get(FEED_URL).mock(return_value=httpx.Response(200, content=RSS_BYTES))
        audio_route = router.get(EPISODE_URLS["ep-3-guid"]).mock(
            return_value=httpx.Response(200, content=b"audio")
        )
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())

        rc = main([
            "preview", "--rss", FEED_URL,
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 1
    assert audio_route.call_count == 0
    assert llm_route.call_count == 0
    assert not out_path.exists()
    err = capsys.readouterr().err
    assert "no publisher transcript" in err
    assert "--transcript" in err


def test_rss_with_implausible_publisher_transcript_fails_before_llm_and_audio(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    out_path = tmp_path / "out.html"

    with respx.mock(assert_all_called=False) as router:
        router.get(FEED_URL).mock(
            return_value=httpx.Response(200, content=_feed_with_transcripts())
        )
        # Only a few words for a 90-minute episode -> publisher.implausible rejects it.
        router.get(TRANSCRIPT_URL).mock(
            return_value=httpx.Response(
                200,
                text="WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nToo short teaser.\n",
            )
        )
        audio_route = router.get(EPISODE_URLS["ep-3-guid"]).mock(
            return_value=httpx.Response(200, content=b"audio")
        )
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())

        rc = main([
            "preview", "--rss", FEED_URL,
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 1
    assert audio_route.call_count == 0
    assert llm_route.call_count == 0
    assert not out_path.exists()
    assert "no usable publisher transcript" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Local transcript files (.vtt / .srt / .txt) + isolation from service config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "content", "expected_snippet"),
    [
        (
            "sample.vtt",
            "WEBVTT\n\n00:00:01.000 --> 00:00:05.000\n<v Ana>Hello from VTT transcript.</v>\n",
            "Ana: Hello from VTT transcript.",
        ),
        (
            "sample.srt",
            "1\n00:00:01,000 --> 00:00:05,000\nHello from SRT transcript.\n",
            "Hello from SRT transcript.",
        ),
        (
            "sample.txt",
            "Plain text transcript line for preview testing.\n",
            "Plain text transcript line for preview testing.",
        ),
    ],
)
def test_local_transcript_formats_work_without_smtp_db_feeds_or_dotenv(
    filename, content, expected_snippet, monkeypatch, tmp_path,
):
    monkeypatch.chdir(tmp_path)
    # Hostile service config, .env, command backend, SMTP, and data dir must all be ignored.
    (tmp_path / ".env").write_text(
        "PODCAST_DIGEST_MODEL=ignored\n"
        "ANTHROPIC_API_KEY=ignored\n"
        "PODCAST_DIGEST_SUMMARIZER=command\n"
        "PODCAST_DIGEST_COMMAND=/bin/false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PODCAST_DIGEST_SUMMARIZER", "command")
    monkeypatch.setenv("PODCAST_DIGEST_COMMAND", "/bin/false")
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(tmp_path / "missing-feeds.toml"))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(tmp_path / "never-created-data"))
    monkeypatch.setenv("PODCAST_DIGEST_MAIL_FROM", "broken")
    monkeypatch.setenv("PODCAST_DIGEST_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-exported-only")

    tx = tmp_path / filename
    tx.write_text(content, encoding="utf-8")
    out_path = tmp_path / "out.html"

    def handle_anthropic(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "sk-ant-exported-only"
        payload = json.loads(request.content)
        assert expected_snippet in payload["messages"][0]["content"]
        return _anthropic_response()

    with respx.mock(assert_all_called=False) as router:
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(side_effect=handle_anthropic)
        rc = main([
            "preview",
            "--transcript", str(tx),
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 0
    assert llm_route.call_count == 1
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
    assert not (tmp_path / "never-created-data").exists()
    html = out_path.read_text(encoding="utf-8")
    assert "Local transcript" in html
    assert "Concise synthetic summary." in html
    assert "Listen to the episode" not in html


def test_dotenv_is_never_used_for_model_or_key(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "PODCAST_DIGEST_MODEL=ignored\n"
        "ANTHROPIC_API_KEY=ignored\n",
        encoding="utf-8",
    )
    tx = tmp_path / "notes.txt"
    tx.write_text("Some transcript text.\n", encoding="utf-8")

    with respx.mock(assert_all_called=False) as router:
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())
        rc = main(["preview", "--transcript", str(tx)])

    assert rc == 1
    assert llm_route.call_count == 0
    err = capsys.readouterr().err
    assert "--model" in err
    assert "PODCAST_DIGEST_MODEL" in err


def test_local_transcript_rejects_unsupported_extension_and_oversized_input(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    bad_ext = tmp_path / "episode.mp3"
    bad_ext.write_bytes(b"not a transcript")
    big_txt = tmp_path / "huge.txt"
    big_txt.write_bytes(b"a" * 1024)
    out_path = tmp_path / "out.html"

    with respx.mock(assert_all_called=False) as router:
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())

        assert main([
            "preview", "--transcript", str(bad_ext),
            "--model", "claude-sonnet-5", "--output", str(out_path),
        ]) == 1
        assert "unsupported transcript format" in capsys.readouterr().err

        monkeypatch.setattr("podcast_digest.preview.MAX_TRANSCRIPT_BYTES", 512)
        assert main([
            "preview", "--transcript", str(big_txt),
            "--model", "claude-sonnet-5", "--output", str(out_path),
        ]) == 1
        assert "exceeds maximum size" in capsys.readouterr().err

    assert llm_route.call_count == 0
    assert not out_path.exists()


# ---------------------------------------------------------------------------
# Hostile output paths, symlink protection, preflight before provider, no partials
# ---------------------------------------------------------------------------


def test_output_preflight_refuses_overwrite_including_symlinks_before_provider(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    tx = tmp_path / "ep.txt"
    tx.write_text("Transcript body.\n", encoding="utf-8")

    existing_file = tmp_path / "existing.html"
    existing_file.write_text("KEEP ME", encoding="utf-8")

    target_file = tmp_path / "target.html"
    target_file.write_text("TARGET KEEP", encoding="utf-8")
    live_symlink = tmp_path / "link.html"
    live_symlink.symlink_to(target_file)

    dangling_symlink = tmp_path / "dangling.html"
    dangling_symlink.symlink_to(tmp_path / "does-not-exist.html")

    existing_dir = tmp_path / "outdir"
    existing_dir.mkdir()

    missing_parent = tmp_path / "no-such-dir" / "out.html"

    with respx.mock(assert_all_called=False) as router:
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())

        for hostile in (existing_file, live_symlink, dangling_symlink, existing_dir, missing_parent):
            rc = main([
                "preview", "--transcript", str(tx),
                "--model", "claude-sonnet-5",
                "--output", str(hostile),
            ])
            assert rc == 1
            assert capsys.readouterr().err.startswith("podcast-digest preview:")

    assert llm_route.call_count == 0
    assert existing_file.read_text(encoding="utf-8") == "KEEP ME"
    assert target_file.read_text(encoding="utf-8") == "TARGET KEEP"
    assert live_symlink.is_symlink()
    assert dangling_symlink.is_symlink()
    assert not (tmp_path / "does-not-exist.html").exists()


def test_output_race_during_provider_call_refuses_overwrite_and_leaves_no_partial_file(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    tx = tmp_path / "ep.txt"
    tx.write_text("Transcript body.\n", encoding="utf-8")
    out_path = tmp_path / "raced.html"

    def create_raced_file(_request: httpx.Request) -> httpx.Response:
        # Simulate another process creating the target (even as a dangling symlink)
        # after preflight succeeded.
        out_path.symlink_to(tmp_path / "victim.html")
        return _anthropic_response()

    with respx.mock(assert_all_called=False) as router:
        router.route(**ANTHROPIC_ROUTE).mock(side_effect=create_raced_file)
        rc = main([
            "preview", "--transcript", str(tx),
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 1
    assert "refusing to overwrite" in capsys.readouterr().err
    assert out_path.is_symlink()
    assert not (tmp_path / "victim.html").exists()
    # No stray .preview-*.tmp partial files left behind.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["ep.txt", "raced.html"]


# ---------------------------------------------------------------------------
# SSRF / unsafe URL guards, output HTML safety, and log/error privacy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1/feed.xml",
        "http://localhost:8080/feed.xml",
        "file:///etc/passwd",
        "https://secretpass@example.com/feed.xml",
    ],
)
def test_unsafe_rss_urls_are_rejected_before_network_or_llm(
    unsafe_url, monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    out_path = tmp_path / "out.html"

    with respx.mock(assert_all_called=False) as router:
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())
        rc = main([
            "preview", "--rss", unsafe_url,
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 1
    assert llm_route.call_count == 0
    assert not out_path.exists()
    err = capsys.readouterr().err
    assert "unsafe RSS URL" in err
    assert "secretpass" not in err


def test_rss_redirect_to_internal_host_is_blocked_before_llm(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    out_path = tmp_path / "out.html"

    with respx.mock(assert_all_called=False) as router:
        router.get(FEED_URL).mock(
            return_value=httpx.Response(
                302,
                headers={"location": "http://127.0.0.1/private-feed.xml"},
            )
        )
        llm_route = router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response())
        rc = main([
            "preview", "--rss", FEED_URL,
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 1
    assert llm_route.call_count == 0
    assert not out_path.exists()
    err = capsys.readouterr().err
    assert "unsafe RSS URL" in err
    assert "private-feed.xml" not in err


def test_hostile_model_html_and_audio_url_are_sanitized(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    out_path = tmp_path / "safe.html"
    hostile_summary = (
        "<h2>TL;DR</h2><p>Clean text.</p>"
        "<script>alert('xss')</script>"
        "<img src=x onerror=alert(1)>"
        '<iframe src="https://evil.example/embed"></iframe>'
        '<p><a href="javascript:alert(1)">bad link</a></p>'
    )

    with respx.mock(assert_all_called=False) as router:
        router.get(FEED_URL).mock(
            return_value=httpx.Response(
                200,
                content=_feed_with_transcripts(audio_url_override="javascript:alert(1)"),
            )
        )
        router.get(TRANSCRIPT_URL).mock(
            return_value=httpx.Response(200, text=_plausible_vtt())
        )
        router.route(**ANTHROPIC_ROUTE).mock(return_value=_anthropic_response(hostile_summary))

        rc = main([
            "preview", "--rss", FEED_URL,
            "--model", "claude-sonnet-5",
            "--output", str(out_path),
        ])

    assert rc == 0
    html = out_path.read_text(encoding="utf-8")
    assert "Clean text." in html
    assert "<script" not in html.lower()
    assert "onerror" not in html.lower()
    assert "<iframe" not in html.lower()
    assert "javascript:" not in html.lower()
    assert "Listen to the episode" not in html


def test_sensitive_urls_transcript_model_output_and_provider_errors_stay_out_of_logs(
    monkeypatch, tmp_path, capsys, caplog,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    secret_feed = f"{FEED_URL}?token=SECRET_FEED_TOKEN_999"
    secret_tx_url = f"{TRANSCRIPT_URL}?sig=SECRET_TX_SIG_888"
    transcript_marker = "CONFIDENTIAL_TRANSCRIPT_PHRASE_777"
    error_marker = "SECRET_PROVIDER_ERR_555"
    reply_marker = "SECRET_UNUSABLE_MODEL_REPLY_444"

    # Case 1: provider returns 401 with sensitive body -> no leak, no output file.
    out_auth = tmp_path / "auth-fail.html"
    with caplog.at_level(logging.DEBUG), respx.mock(assert_all_called=False) as router:
        router.get(secret_feed).mock(
            return_value=httpx.Response(
                200, content=_feed_with_transcripts(ep3_url=secret_tx_url),
            )
        )
        router.get(secret_tx_url).mock(
            return_value=httpx.Response(200, text=_plausible_vtt(marker=transcript_marker))
        )
        router.route(**ANTHROPIC_ROUTE).mock(
            return_value=httpx.Response(
                401,
                json={"type": "error", "error": {"type": "authentication_error", "message": error_marker}},
            )
        )
        rc = main([
            "preview", "--rss", secret_feed,
            "--model", "claude-sonnet-5",
            "--output", str(out_auth),
        ])

    assert rc == 1
    assert not out_auth.exists()
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for secret in (secret_feed, "SECRET_FEED_TOKEN_999", "SECRET_TX_SIG_888", transcript_marker, error_marker):
        assert secret not in combined
    assert "rejected authentication" in captured.err

    # Case 2: model returns unusable reply (triggers retry + summarize.failed) -> no leak.
    caplog.clear()
    out_unusable = tmp_path / "unusable-fail.html"
    with caplog.at_level(logging.DEBUG), respx.mock(assert_all_called=False) as router:
        router.get(secret_feed).mock(
            return_value=httpx.Response(
                200, content=_feed_with_transcripts(ep3_url=secret_tx_url),
            )
        )
        router.get(secret_tx_url).mock(
            return_value=httpx.Response(200, text=_plausible_vtt(marker=transcript_marker))
        )
        router.route(**ANTHROPIC_ROUTE).mock(
            return_value=_anthropic_response(reply_marker)
        )
        rc = main([
            "preview", "--rss", secret_feed,
            "--model", "claude-sonnet-5",
            "--output", str(out_unusable),
        ])

    assert rc == 1
    assert not out_unusable.exists()
    captured2 = capsys.readouterr()
    combined2 = captured2.out + captured2.err + caplog.text
    for secret in (
        secret_feed, "SECRET_FEED_TOKEN_999", "SECRET_TX_SIG_888",
        transcript_marker, reply_marker,
    ):
        assert secret not in combined2
    assert "unusable summary response" in captured2.err


def test_missing_provider_keys_and_invalid_base_url_report_actionable_errors(
    monkeypatch, tmp_path, capsys,
):
    tx = tmp_path / "ep.txt"
    tx.write_text("Hello world.\n", encoding="utf-8")
    out_path = tmp_path / "out.html"

    # Anthropic model without ANTHROPIC_API_KEY
    assert main([
        "preview", "--transcript", str(tx),
        "--model", "claude-sonnet-5", "--output", str(out_path),
    ]) == 1
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err

    # OpenAI model without OPENAI_API_KEY or PODCAST_DIGEST_OPENAI_BASE_URL
    assert main([
        "preview", "--transcript", str(tx),
        "--model", "gpt-5.4-mini", "--output", str(out_path),
    ]) == 1
    err = capsys.readouterr().err
    assert "OPENAI_API_KEY" in err
    assert "PODCAST_DIGEST_OPENAI_BASE_URL" in err

    # Invalid PODCAST_DIGEST_OPENAI_BASE_URL
    monkeypatch.setenv("PODCAST_DIGEST_OPENAI_BASE_URL", "ftp://127.0.0.1:11434/v1")
    assert main([
        "preview", "--transcript", str(tx),
        "--model", "llama3", "--output", str(out_path),
    ]) == 1
    assert "PODCAST_DIGEST_OPENAI_BASE_URL" in capsys.readouterr().err
    assert not out_path.exists()


@pytest.mark.parametrize(("override", "model"), [
    ("OPENAI_BASE_URL", "gpt-test"),
    ("ANTHROPIC_BASE_URL", "claude-test"),
])
def test_preview_refuses_implicit_provider_redirects(override, model, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(override, "https://proxy.example.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    source = tmp_path / "episode.txt"
    source.write_text("Fictional transcript.")
    with respx.mock as router:
        assert main(["preview", "--transcript", str(source), "--model", model]) == 1
        assert not router.calls
    assert override in capsys.readouterr().err
    assert not (tmp_path / "preview.html").exists()
