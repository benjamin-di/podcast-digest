"""Company views and dated predictions extracted from delivered episodes."""
from __future__ import annotations

import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from podcast_digest import insights, pipeline
from podcast_digest.llm import SummarizerUnavailable
from podcast_digest.pipeline import run_tick
from podcast_digest_mcp import archive
from podcast_digest_mcp.server import build_app

from .conftest import EPISODE_URLS, FEED_URL, FakeMailer

GUID = "ep-3-guid"
REPLY = {
    "companies": [
        {"name": "Acme Chips", "ticker": "$acme", "stance": "Bearish", "speaker": "Ana Alvarez",
         "point": "Orders fell 20% because customers digest inventory.", "at": "00:00:02"},
        {"name": "Foundry Holdings", "ticker": "not sure", "stance": "great", "speaker": None,
         "point": "Builds a second plant.", "at": "03:00:00"},
        {"name": "", "point": "nameless"}, "junk",
    ],
    "predictions": [
        {"claim": "Acme Chips cuts its dividend by the end of 2024.", "subject": "Acme Chips",
         "speaker": "Ana Alvarez", "by": "2024-12-31", "hedge": "if orders stay weak", "at": "[00:00:02]"},
        {"claim": "Rates fall eventually.", "subject": "rates", "speaker": "Bo", "by": "soon", "at": ""},
        {"claim": "  "},
    ],
}


class Model:
    label = "fake"

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def config_problem(self):
        return None

    def complete(self, *, system, prompt, purpose, guid=None, validate=None):
        assert purpose == "insights"
        self.prompts.append(prompt)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if validate and (problem := validate(reply)):
            raise RuntimeError(problem)
        return reply


@pytest.fixture
def tick(settings, db, feeds_file, mock_llm, mock_transcribe, mock_http, monkeypatch):
    settings.PODCAST_DIGEST_INSIGHTS = True

    async def run(*replies):
        model = Model(*replies)
        monkeypatch.setattr(pipeline, "build_completer", lambda _s: model)
        mailer = FakeMailer()
        await run_tick(settings=settings, feeds_file=feeds_file, db=db, mailer=mailer, dry_run=False)
        return model, len(mailer.sent)

    return run


async def test_facts_are_stored_after_delivery_and_can_be_queried(tick, settings):
    model, sent = await tick("Here you go:\n```json\n" + json.dumps(REPLY) + "\n```")
    assert sent == 1 and len(model.prompts) == 1
    assert "Published: 2024-04-02" in model.prompts[0] and "hello world" in model.prompts[0]

    data = settings.PODCAST_DIGEST_DATA_DIR
    found = archive.company_mentions(data)
    acme, foundry = found["mentions"]
    assert (acme["company"], acme["ticker"], acme["stance"]) == ("Acme Chips", "ACME", "bearish")
    assert acme["url"] == EPISODE_URLS[GUID] + "#t=2" and acme["at"] == "00:00:02"
    # A made-up ticker, stance or timestamp is blanked, the statement kept.
    assert (foundry["ticker"], foundry["stance"], foundry["at"]) == (None, "neutral", None)
    assert foundry["url"] == EPISODE_URLS[GUID]

    assert archive.company_mentions(data, company="$ACME")["count"] == 1
    assert archive.company_mentions(data, company="foundry")["count"] == 1
    assert archive.company_mentions(data, company="%")["count"] == 0
    assert archive.company_mentions(data, extracted_after=found["cursor"])["count"] == 0

    calls = archive.predictions(data)["predictions"]
    assert [c["by"] for c in calls] == ["2024-12-31", None]
    assert archive.predictions(data, query="acme alvarez")["count"] == 1
    assert archive.predictions(data, due_before="2024-12-31")["count"] == 1
    assert archive.predictions(data, due_before="2024-12-30")["count"] == 0

    again, sent = await tick(json.dumps(REPLY))
    assert (sent, again.prompts) == (0, [])


async def test_bad_replies_never_touch_the_delivery_and_stop_after_three_polls(tick, db):
    _model, sent = await tick("I could not do that.")
    assert sent == 1 and db.get_episode(FEED_URL, GUID).status == "emailed"
    prompts = [len((await tick("still prose"))[0].prompts) for _ in range(3)]
    assert prompts == [1, 1, 0]


async def test_outage_does_not_use_up_the_attempts(tick, settings):
    for _ in range(5):
        await tick(SummarizerUnavailable("down"))
    await tick(json.dumps(REPLY))
    assert archive.company_mentions(settings.PODCAST_DIGEST_DATA_DIR)["count"] == 2


async def test_nothing_to_extract_is_a_result(tick, settings):
    await tick('{"companies": [], "predictions": []}')
    assert (await tick("unused"))[0].prompts == []
    assert archive.company_mentions(settings.PODCAST_DIGEST_DATA_DIR)["mentions"] == []


async def test_off_by_default(settings, db, feeds_file, mock_llm, mock_transcribe, mock_http, monkeypatch):
    monkeypatch.setattr(insights, "sweep", lambda *_a, **_k: pytest.fail("not enabled"))
    await run_tick(settings=settings, feeds_file=feeds_file, db=db, mailer=FakeMailer(), dry_run=False)


async def test_facts_follow_a_feed_that_moves(tick, db, settings):
    await tick(json.dumps(REPLY))
    db.rekey_feed(FEED_URL, "https://example.com/moved.xml")
    assert archive.company_mentions(settings.PODCAST_DIGEST_DATA_DIR)["count"] == 2


async def test_mentions_api_needs_the_token_and_pages_by_cursor(tick, settings, monkeypatch, tmp_path):
    await tick(json.dumps(REPLY))
    monkeypatch.setenv("PODCAST_MCP_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("PODCAST_DIGEST_CONFIG", str(tmp_path / "feeds.toml"))
    monkeypatch.setenv("PODCAST_DIGEST_DATA_DIR", str(settings.PODCAST_DIGEST_DATA_DIR))
    _mcp, app = build_app()
    auth = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        assert client.get("/api/companies/mentions").status_code == 401
        page = client.get("/api/companies/mentions", headers=auth).json()
        assert page["ok"] and page["count"] == 2
        assert {m["extracted_at"] for m in page["mentions"]} == {page["cursor"]}
        reader = {"Authorization": "Bearer mentions-only"}
        assert client.get("/api/companies/mentions", headers=reader).status_code == 401
        monkeypatch.setenv("PODCAST_MENTIONS_TOKEN", "mentions-only")
        assert client.get("/api/companies/mentions", headers=reader).json()["count"] == 2
        assert client.get("/api/follows/summary", headers=reader).status_code == 401
        assert client.post("/api/episodes/recent", json={}, headers=reader).status_code == 401
        assert client.post("/mcp", json={}, headers=reader).status_code == 401
        monkeypatch.setenv("PODCAST_MENTIONS_TOKEN", " ")
        assert client.get("/api/companies/mentions", headers={"Authorization": "Bearer "}).status_code == 401
        rest = client.get("/api/companies/mentions", params={"after": page["cursor"]}, headers=auth)
        assert rest.json()["mentions"] == [] and rest.json()["cursor"] == page["cursor"]


def test_a_database_from_before_insights_reads_as_unavailable(tmp_path):
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("CREATE TABLE episodes (guid TEXT)")
    assert archive.company_mentions(tmp_path)["available"] is False
    assert archive.predictions(tmp_path)["available"] is False
