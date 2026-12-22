"""Prove that the previous release still works on state this version has written.

Runs the previous release's own code, taken from its tag, against a database and
a follow store that this version has upgraded and used, and writes the receipt
the release tool asks for. Needs the tag in the local clone and no network.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPATIBILITY = json.loads((ROOT / "release/compatibility.json").read_text())
PREVIOUS = COMPATIBILITY["state"]["rollback_versions"][-1]

COMMON = """
import json, sys
from pathlib import Path
import podcast_digest
assert podcast_digest.__file__.startswith(sys.argv[3]), podcast_digest.__file__
from podcast_digest.db import Database
from podcast_digest_mcp import archive
from podcast_digest_mcp.follows import FollowStore
data, state = Path(sys.argv[1]), Path(sys.argv[2])
db, follows = Database(data / "state.db"), FollowStore(state)
FEED, MOVED = "https://feeds.example.com/daily.xml", "https://feeds.example.com/moved.xml"

def episode(guid, feed=FEED):
    db.insert_episode(feed_url=feed, guid=guid, title=f"Title {guid}", published_at="2026-01-02T00:00:00+00:00",
                      duration_seconds=1800, audio_url=f"https://cdn.example.com/{guid}.mp3")

def deliver(guid, feed=FEED):
    episode(guid, feed)
    db.set_status(feed_url=feed, guid=guid, status="summarized", summary_html="<h2>TL;DR</h2><p>x</p>")
    db.set_status(feed_url=feed, guid=guid, status="emailed", emailed_at="2026-01-02T01:00:00+00:00",
                  terminal_reason="sent")

def journal():
    return sorted(tuple(r) for r in db._conn.execute(
        "SELECT operation_id, guid, state, envelope, receipt FROM digest_deliveries"))
"""

OLD_BEFORE = COMMON + """
db.upsert_feed(url=FEED, name="Daily Show")
deliver("before")
db._conn.execute(
    "INSERT INTO digest_deliveries (operation_id, feed_url, guid, target, envelope, state, receipt, created_at, updated_at) "
    "VALUES ('op-1', ?, 'before', 'test', '{}', 'accepted', 'r-1', '2026-01-02', '2026-01-02')", (FEED,))
db.mark_feed_polled(FEED)
follows.follow("ana", "f-daily")
"""

NEW = COMMON + """
from podcast_digest.insights import Company, Insights, Prediction
assert not db.is_first_sight(FEED) and db.get_episode(FEED, "before").status == "emailed"
db.store_insights(FEED, "before", Insights(
    (Company("Acme", "ACME", "bullish", "Orders rose.", "Ana", 5),),
    (Prediction("Acme doubles by 2027.", "Acme", "Ana", "2027-12-31", "", 5),)))
db.bump_insights_attempt(FEED, "before")
db.hold_catchup(FEED, "2026-01-01T00:00:00+00:00", still_open=True)
episode("skipped")
db.set_status(feed_url=FEED, guid="skipped", status="emailed", terminal_reason="catchup_truncated")
assert follows.set_starred("ana", "f-daily", True)
print(json.dumps(journal()))
"""

OLD_READ = COMMON + """
status = archive.digest_status(data)
assert status["counts"]["emailed"] == 2 and status["recent_delivered"][0]["guid"] == "before"
assert db.has_episode(FEED, "skipped") and db.episodes_in_progress(FEED) == []
assert follows.followed_ids("ana") == {"f-daily"}
print(json.dumps(journal()))
"""

OLD_WRITE = COMMON + """
deliver("after")
follows.follow("bo", "f-daily")
assert db.rekey_feed(FEED, MOVED) == 3
assert db.upsert_feed(url=MOVED, name="Daily Show") is False
"""

NEW_AGAIN = COMMON + """
assert db.get_episode(MOVED, "after").status == "emailed"
assert archive.company_mentions(data)["count"] == archive.predictions(data)["count"] == 1
assert follows.starred_ids("ana") == {"f-daily"} and follows.starred_ids("bo") == set()
print(json.dumps(journal()))
"""


def main() -> int:
    archive = subprocess.run(
        ["git", "archive", f"v{PREVIOUS}", "src"], cwd=ROOT, check=True, capture_output=True,
    ).stdout
    with tempfile.TemporaryDirectory(prefix="rollback-check-") as tmp:
        old_root = Path(tmp) / "old"
        with tarfile.open(fileobj=BytesIO(archive)) as tar:
            tar.extractall(old_root, filter="data")
        data, state = Path(tmp) / "data", Path(tmp) / "state"
        data.mkdir()

        def run(source: Path, code: str) -> list:
            done = subprocess.run(
                [sys.executable, "-c", code, str(data), str(state), str(source)], cwd=tmp, check=True,
                env={**os.environ, "PYTHONPATH": str(source)}, stdout=subprocess.PIPE, text=True,
            )
            return json.loads(done.stdout or "[]")

        old, new = old_root / "src", ROOT / "src"
        run(old, OLD_BEFORE)
        upgraded = run(new, NEW)
        read = run(old, OLD_READ)
        run(old, OLD_WRITE)
        final = run(new, NEW_AGAIN)
        assert upgraded == read == final and len(final) == 1

    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    result = {
        "schema": 1, "source_sha": source, "previous_version": PREVIOUS, "status": "passed",
        "finished_at": datetime.now(UTC).isoformat(),
        "scenarios": dict.fromkeys(
            ("upgrade", "previous-read", "previous-write", "controls-preserved",
             "delivery-journal-preserved"), "passed",
        ),
    }
    evidence = ROOT / ".artifacts/rollback-check/evidence.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps(result, indent=2) + "\n")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    (ROOT / ".artifacts/rollback-check.json").write_text(json.dumps({
        **result, "artifacts": [{"path": str(evidence.relative_to(ROOT)), "sha256": digest}],
    }, indent=2) + "\n")
    print(f"Rollback to {PREVIOUS} verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
