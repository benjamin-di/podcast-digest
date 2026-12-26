# Operations

This guide covers how `podcast-digest` selects episodes, its CLI commands, on-disk data layout, mail delivery recovery and image build provenance. See [configuration.md](configuration.md) for subscriptions and environment variables, and [the main README](../README.md) for installation and quickstart steps.

## How episodes are selected

- A feed seen for the first time sends only its **latest** episode, and the rest
  of the archive is recorded as seen. After that, publish dates decide. Every
  episode newer than the ones already known is processed, up to two weeks back
  and at most `max_new_per_tick` per show and poll. Older ones are recorded as
  seen, so a restart, a lost database or a long outage does not flood the
  recipient.
- Episodes of two hours or more are processed after all other shows, shortest
  first, because transcribing them locally can take hours.
- With the shared delivery log enabled (`PODCAST_DIGEST_EMITTED_LOG`), already
  logged globally unique GUIDs (UUIDs, long hex IDs, URL GUIDs, namespaced
  platform IDs) are matched across feeds before downloading so an episode
  already delivered through an umbrella feed or show feed is skipped without
  fetching it again. Without it, a duplicate copy is caught after transcription
  by the check below.
- After transcription, the transcript is compared with everything delivered in
  the last 30 days (normalized SHA-256 plus a 128-value MinHash). A lightly
  edited copy of a full programme is skipped, while a clip followed later by the
  full episode is still sent.
- Every episode moves forward through `discovered → downloaded → transcribed →
  summarized → emailed`, persisted in SQLite. A failure leaves it at its last
  completed stage and the next poll resumes from there. Five consecutive
  episode-level failures retire it (summarizer outages count separately, see
  [Summarizer](configuration.md#summarizer)).

## CLI

```
podcast-digest preview (--rss URL | --transcript FILE) [--model MODEL] [--output FILE]
podcast-digest serve                            # long-running scheduler (the container default)
podcast-digest run [--feed NAME] [--dry-run]    # one tick, then exit
podcast-digest check-config [PATH]              # validate feeds.toml, no side effects
podcast-digest delivery list                    # list saved delivery operations and outcomes
podcast-digest delivery inspect OPERATION_ID    # show a saved delivery envelope and state
podcast-digest delivery reconcile OPERATION_ID --graph-message-id MESSAGE_ID
podcast-digest --version
podcast-digest-mcp                              # the MCP server
```

Use [preview](installation.md#preview-a-transcript) to read one digest without
creating pending deliveries or changing the archive.

`run --dry-run` is a real pipeline run that discovers episodes, downloads audio,
transcribes and summarizes, and saves that pending work in SQLite and under
`PODCAST_DIGEST_DATA_DIR`. It leaves episodes at `summarized` without sending
mail, calling the webhook, finalizing deliveries or extracting insights.
New summaries can appear in search even though the dry run skips the
historical index backfill. The next real `run` or `serve` tick can resume from
the saved stages and deliver those pending episodes without re-downloading or
re-transcribing them.

## Data

Under `PODCAST_DIGEST_DATA_DIR`, the pipeline keeps the following paths.

- `state.db` — SQLite database holding feeds, episodes and their stage, terminal
  outcomes, delivery operations and transcript fingerprints
- `transcripts/<feed>--<hash>/<episode>--<hash>.{txt,json,manifest.json,clean.md}`
  — kept (`tmp/` holds work in progress)
- `audio/` — deleted once an episode is sent or retired
- `models/` — whisper models, OpenVINO encoders and optional ONNX model caches

## Delivery recovery

See [Mail](configuration.md#mail) for SMTP and Microsoft Graph settings.

Each digest commits a stable operation ID, transport target and complete
envelope (recipient, subject, HTML and attachment bytes) to SQLite before
submission. The key correlates attempts. Providers may still accept duplicates. A lost verdict,
process crash or storage failure after possible submission leaves an `unknown`
operation held at `summarized`, with no automatic resend, `emailed` watermark,
webhook or sent cleanup. Only a proven pre-submission failure or explicit
rejection permits a later attempt with the same saved envelope. Graph 5xx
responses and socket closure are uncertain. A safe retry still checks positive
GUID and transcript delivery evidence. A match suppresses the retry while
preserving its non-submission outcome and saved envelope, and it does not
manufacture an acceptance receipt. Unknown sends remain held even when another
delivery matches. A crash immediately before sending also stays held because a
local journal cannot prove which side of submission a crashed process reached.

Inspect saved operations with `list` and `inspect` (read-only, so they do not
block on an active tick), and run `reconcile` under the same single-writer lock
used by ticks.

```bash
uv run podcast-digest delivery list
uv run podcast-digest delivery inspect OPERATION_ID
uv run podcast-digest delivery reconcile OPERATION_ID --graph-message-id MESSAGE_ID
```

`inspect` includes the saved message and attachments, so treat its output as
private. Find the candidate message in the sender mailbox's Sent Items through
an authorized mail client or Graph read tool, then pass its Graph message ID.
Reconciliation reads that item through Graph and requires a matching
`x-podcast-digest-operation` header, sender, recipients, subject and positive
sent metadata. It records the receipt and `emailed` watermark in one
transaction and does not send mail. This read requires `Mail.Read` on the sender
mailbox in addition to `Mail.Send`. Lack of permission, a missing or moved item
or an observation error leaves the operation held. A missing receipt, expired
lock or old operation is never proof of non-submission.

Ordinary acceptance and positive reconciliation both publish the shared delivery
log and clean up sent audio. These steps are journaled separately from
acceptance. If they are interrupted or unsuccessful, the next real tick retries
them without sending mail, even if the feed has been removed from configuration.
A successful recovery command also attempts pending finalization under the
writer lock. The shared log is a cross-instance hint rather than a distributed
lock, so independent instances can still race before either publishes its
accepted delivery.

SMTP carries the same operation header and a stable Message-ID, but has no
supported Sent Items API here. Its unknown operations remain held for provider
investigation, and there is deliberately no force-retry or unchecked mark-sent
command. Keep the state database and artifacts when investigating. Do not delete
unknown rows or clear their state to retry. Restarted ticks report the operation
ID and inspection command. Keep the original transport target configured to
retry a proven non-submission. A changed mailbox or backend cannot take over an
existing operation.

## Image build identity and provenance

Published runtime candidates carry OCI source, full revision and release version
labels, and the image smoke verifies all three before promotion. When running
`scripts/smoke-image.sh` directly, set `GITHUB_REPOSITORY` to the source
repository whose artifact is being verified. This check performs no feed, mail
or model work.

Runtime identity is embedded before packaging, independently of environment or
container labels. The worker (`podcast-digest`) and MCP service
(`podcast-digest-mcp`) use the root distribution version, while
`local-transcriber` uses its own package version. Their log records include
`service`, `version`, `source_revision` (the full revision) and an opaque
process `instance`. Existing structured fields, redaction and log suppression
remain in effect. Successful CLI stdout (including the transcription artifact)
stays unchanged. The MCP initialize response reports the installed product
version.

Each digest email ends with `Generated by podcast-digest <version>, source
revision <full revision|unknown>.` This identifies the worker build that
authored the stored summary. Its identity is saved in the nullable
`episodes.summary_build` column together with `summary_html`. A later build
retrying delivery retains that identity. Summaries stored before this column was
added keep NULL and are sent without an invented provenance line.

The delivery-time wrapper supplies the title, episode metadata, listening link
and transcript-source note. They are frozen with the first delivery intent, and
retries reuse that saved envelope and its attachments. They are outside the
summary producer's identity. The email footer does not name a separate delivery
build. The stored summary and webhook `summary` contain no build footer.

Image builds require `VERSION` and `VCS_REF` (40 or 64 hexadecimal characters).
`deploy/Dockerfile`'s `transcriber-runtime` target takes the transcriber product
`VERSION`, while its alternate `podcast-runtime` target takes the root `VERSION`
and a separate `TRANSCRIBER_VERSION`. The MCP Dockerfile also requires both
product versions. The derived podcast Dockerfile stamps only the root product,
retaining the transcriber stamp from its input digest. Invalid or conflicting
inputs fail before installation. The three image tags and OCI version labels
continue to use the root release-wave version.

Noneditable wheels and sdists built from a clean Git checkout embed that commit
through the package's `hatch_build.py`. A wheel built from an sdist keeps the
stamp the sdist ships. Uncommitted changes and index-hidden inputs (sparse
checkouts, skip-worktree or assume-unchanged) are refused. Without Git metadata,
as in the Docker build contexts, first run `python3
scripts/embed-build-identity.py podcast-digest "$VERSION" "$VCS_REF"`, or
`local-transcriber` with its own `VERSION`. A build with no stamp is refused.
Generated manifests are excluded from Git and Docker build contexts. A missing
stamp is allowed only in an uninstalled source tree or an explicitly editable
install, where the revision is `unknown`, while a noneditable installed package
with a missing or invalid stamp fails closed. The transcriber images still
export `LOCAL_TRANSCRIBER_SOURCE_REV` with the same revision for downstream pin
checks, and it never changes the installed identity.

The exact-image smoke accepts `variant image full-revision image-release-version
transcriber-product-version`. It checks the actual installed stamps and the MCP
initialize version, without invoking providers, downloading models or
transcribing.
