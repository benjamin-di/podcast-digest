# Changelog

## [1.15.4] - 2026-12-30

### Security

- Upgrade `anyio` (4.17.0), `cryptography` (51.0.1), `dnspython` (2.9.2), `joserfc` (1.8.0), and `pyjwt` (2.15.1) in `uv.lock` to remediate critical and high advisories.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.15.3.

## [1.15.3] - 2026-12-28

### Fixed

- Upgrade `pip` to `26.3.1` in `deploy/Dockerfile.mcp` so its vendored `certifi` (`2026.10.23`) resolves past CVE-2026-144304.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.15.2.

## [1.15.2] - 2026-12-28

### Fixed

- Require `certifi>=2026.10.18` so container image builds resolve past CVE-2026-144304.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.15.1.

## [1.15.1] - 2026-12-26

### Fixed

- Rebuild search results faster when backfilling episodes in a large library. (9dbb8b447a)

### Upgrade

- Action required: none.
- Rollback: compatible with 1.15.0.

## [1.15.0] - 2026-12-26

### Added

- Preview a local text, WebVTT or SRT transcript or the newest RSS episode with a usable publisher transcript. The native `preview` command writes a private HTML file without setting up mail, downloading audio or changing subscriptions and delivery history. Choose a model explicitly. Hosted models receive transcript content and may charge for usage.
- Compare a fictional episode transcript with its digest and look up a forecast in the sample archive.

### Fixed

- Drop unsupported best-passage ranges from new built-in summaries. Keep the listening score when the model gives invalid times or the transcript has no matching markers.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.14.3. Existing summaries and delivery state are unchanged. The preview command requires 1.15.0 or later.

## [1.14.3] - 2026-12-26

### Fixed

- Summarize episodes skipped against the shared delivery log once per feed at INFO. Set `LOG_LEVEL=DEBUG` for individual `episode.identity_duplicate` events.
- Omit successful `GET /health` probes from the MCP access log at INFO. DEBUG still records them.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.14.2.

## [1.14.2] - 2026-12-26

### Fixed

- Fix the first-run instructions for Docker and native installs. Start with one feed, check its configuration before processing, and read a fictional digest before choosing a model.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.14.1.

## [1.14.1] - 2026-12-22

### Fixed

- Episodes of two hours or more are processed after every other show, shortest first, so one long interview no longer delays the rest of a poll.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.14.0.

## [1.14.0] - 2026-12-22

### Changed

- The closing verdict is a score from 1 to 10 with the episode's best passage, instead of yes/no/skim.
- Publisher transcripts that do not name their speakers get the cleanup pass, and names stay consistent across a long transcript.
- `POST /api/episodes/recent` returns up to 200 episodes with summaries of up to 12,000 characters. `POST /api/episodes/followers` returns who wants a separate email; `all_followers` has everyone.

### Added

- Send every new episode after an outage. New episodes of a known feed are chosen by publish date, not only the newest per poll; `max_new_per_tick` is now a ceiling (default 10, was 1) and anything above it is logged and listed as `skipped_new` in `digest_status`. A feed seen for the first time still sends its latest episode only.
- Star shows to get one email per episode from those only (`follow(feed, starred)` and ☆ on the Following page). Without a star nothing changes.
- `PODCAST_DIGEST_INSIGHTS=true` (off by default) stores what speakers said about companies and which dated predictions they made. New MCP tools `company_mentions` and `predictions`, and `GET /api/companies/mentions`. `PODCAST_MENTIONS_TOKEN` is an optional second token that opens only that endpoint.

### Fixed

- A first poll that is interrupted neither floods nor loses episodes, and a YouTube upload whose metadata could not be fetched is tried again.
- Highlight timestamps that are not in the transcript are removed.

### Upgrade

- Action required: none. Feeds that relied on the old default of one episode per poll can set `max_new_per_tick = 1`.
- Rollback: compatible with 1.13.2. The new tables and the `starred` column are ignored by it; every follower then gets each episode again.

## [1.13.2] - 2026-12-14

### Security

- Force-refresh the `transcriber-runtime` Ubuntu 24.04 `apt-get upgrade` layer to pick up `libbrotli1` (`1.1.0-2ubuntu0.1`, KEV CVE-2026-111497).
- Upgrade `certifi` to `2026.11.20` in `uv.lock` to address CVE-2026-144304 in `podcast-digest-mcp`.

### Upgrade

- Action required: none.
- Rollback: compatible with previous version.

## [1.13.1] - 2026-12-14

### Security

- Rebuild `local-transcriber`, `podcast-digest`, and `podcast-digest-mcp` container images to pick up Ubuntu 24.04 `libbrotli1` (`1.1.0-2ubuntu0.1`, KEV CVE-2026-111497) and refreshed Python runtime dependencies.

### Upgrade

- Action required: none.
- Rollback: compatible with previous version.

## [1.13.0] - 2026-12-12

### Fixed

- Retain the requested tab through sign-in, require a new submission after expiry and accept provider logout notifications. Browser sessions now last up to 12 hours. Configure back-channel logout before upgrading.

### Upgrade

- Action required: Register the browser client back-channel logout endpoint before deploying to extend session duration.
- Rollback: compatible with 1.12.5. Restore the preceding application and its locked dependencies together.

## [1.12.5] - 2026-12-06

### Fixed

- Replaced real subscription show names, episode titles, and YouTube channel/video IDs in `tests/test_mcp_follows_and_webui.py` and `tests/test_recent_episodes_and_noop_mailer.py` with synthetic fixtures.

### Upgrade

- Action required: none.
- Rollback: compatible with `v1.12.4`.

## [1.12.4] - 2026-12-06

### Fixed

- Renamed a synthetic test recipient variable in `tests/test_recent_episodes_and_noop_mailer.py` to avoid a secret-keyword false positive during public mirror export.

### Upgrade

- Action required: none.
- Rollback: compatible with `v1.12.3`.

## [1.12.3] - 2026-11-30

### Fixed

- Return `podcast-digest-mcp` build identity (`producer`) from `/api/episodes/envelope` so Signal Briefs `podcast-episodes` footers include producer version and source revision.

### Upgrade

- Action required: None.
- Rollback: Compatible with `1.12.2`; additive JSON response field only.

## [1.12.2] - 2026-11-29

### Fixed

- Isolate one-shot feeds from recurring shows in `archive.resolve_feed_urls()` and `server._episode_followers` so same-named one-shots and recurring channels can no longer bleed URLs, timestamps, feed errors, or followers across each other.
- Render completed one-shots on `Queue & One-shots` as episode cards hydrated from `state.db` (clickable real episode title linking to `/podcasts/episode?guid=...`, show/date/duration/`delivered <age>` metadata, and newest-delivered-first ordering) instead of raw `feeds.toml` names or URLs.
- Fall back to the on-disk transcript in `get_episode_envelope` (`POST /api/episodes/envelope`) when `digest_deliveries.envelope` has pruned attachment bytes after `finalize_delivery`, preventing 0-byte attachments from being dropped by downstream consumers.

### Upgrade

- Action required: none.
- Rollback: compatible with `1.12.1`; no schema change.

## [1.12.1] - 2026-11-29

### Fixed

- Retry idempotent RSS fetches once on `httpx.RemoteProtocolError` in `feeds.fetch_page()` so transient stale keep-alive disconnects (e.g. S3/Libsyn idle socket closes) recover transparently without flashing a feed error.
- Stop double-counting failed/retired episodes under `Queued` in the Podcasts Connect `Queue & One-shots` tab by splitting non-retired `active_counts` from `failed_retired` in `archive.digest_status()`.

### Upgrade

- Action required: none.
- Rollback: compatible with `1.12.0`; no schema change.

## [1.12.0] - 2026-11-29

### Changed

- Remove `N followers ·` and `min Xm` clutter from Web UI show cards, replace the permanent Briefs banner with compact nav links, and move admin `Remove` behind a `⋯` overflow menu with follower-count confirmation (preserving `require_fresh` native form POST).
- Update `Queue & One-shots` to hide completed one-shots behind a collapsible `Completed one-shots` section, surface failure reasons on failed/retired episodes, split active stage counts from lifetime deliveries, and list recently delivered episodes.

### Added

- Add client-side show filter, sort (`Default`, `Latest episode`, `A–Z`, `Errors first`), and top `N feed error` filter chip on `Following` and `All library` in the Podcasts Connect Web UI.
- Add in-place Follow/Unfollow toggling (preserving tab and scroll), Apple Search artwork + genre thumbnails, a `Clear` lookup button, show filter + recent-episodes browsing on `Search transcripts`, sanitized HTML summary rendering (`summary_html`) in `archive.get_episode()` and the Episode Reader, and a `Copy transcript` button.

### Fixed

- Fall back to `curl` on HTTP `502` (in addition to `403`/`429`) in `feeds.fetch_page()` so Cloudflare Worker–proxied feeds that surface origin TLS-fingerprint blocks as `502` recover cleanly.
- Increase audio download and `curlfetch` redirect hop ceilings from `5` to `10` so multi-tracker podcast enclosures no longer fail with `too many redirects`.

### Upgrade

- Action required: none.
- Rollback: compatible with `1.11.0`; no schema change.

## [1.11.0] - 2026-11-29

### Added

- Add optional `signin-window[oidc]` Podcasts Web UI (`PODCAST_WEB_ENABLED=true`) with Following, All library, Queue & One-shots, Search transcripts, unified URL/Apple-search Add bar, `Referrer-Policy: same-origin`, strict CSP, and step-up admin remove.
- Add stable feed IDs, SQLite `FollowStore` (`follows.db` + atomic `active_feed_ids.json`), one-time initial person seeding, and 0-follower recurring feed auto-pause in `podcast-digest` engine (`PODCAST_DIGEST_ACTIVE_FEEDS_FILE`).
- Add SQL-side `followed_by` filtering (before `LIMIT`), `exact_shows`, `POST /api/episodes/followers`, and `GET /api/follows/summary`.
- Add MCP parity (`follow`, `unfollow`, `search_podcasts`, admin-only `library_remove` and `subscription_remove`) with authoritative `X-Fleet-Admin` / `X-Fleet-Person` / `X-Fleet-Groups` handling.

### Upgrade

- Action required: Optional `PODCAST_MCP_STATE_DIR` and `PODCAST_WEB_*` env vars enable per-user follows and the Web UI; single-user setups without them continue unchanged.
- Rollback: Compatible with `1.10.0`; `state.db` and `feeds.toml` remain backward-compatible (`id` field is ignored by older versions).

## [1.10.0] - 2026-11-27

### Added

- Expose bearer-authenticated read-only `POST /api/episodes/envelope` on `podcast-digest-mcp` returning each episode's rendered classic HTML email (`subject`, `body_html`, `summary_text`, and optional base64 transcript `attachments`), preferring the saved `digest_deliveries` envelope and falling back to `_wrap_email` + transcript file while stripping legacy `to` and `date_header` fields.
- Add optional `delivered_only` (filtering strictly `status='emailed' AND emailed_at IS NOT NULL`) and `include_summary` flags to `POST /api/episodes/recent` for lightweight per-episode polling.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.9.0; no schema change.

## [1.9.0] - 2026-11-27

### Added

- Support archive-only `PODCAST_DIGEST_MAILER=none` (`NoopMailer`) so `podcast-digest` can run transcription, summarization, FTS5 indexing, dedup, and audio cleanup without holding M365 Graph or SMTP mail credentials.
- Expose bearer-authenticated read-only `POST /api/episodes/recent` on `podcast-digest-mcp` (date window, optional `shows` filter, optional keyword `query`) for downstream cross-episode synthesis in `signal-briefs`.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.8.1; no schema change.

## [1.8.1] - 2026-11-26

### Fixed

- Exclude private CI release test `tests/test_ci_release.py` from public mirror exports and use native containerd BuildKit store in `ci-release.sh`.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.8.0. Existing databases, delivery journals, and transcripts remain readable.

## [1.8.0] - 2026-11-25

### Added

- Bundle `whisper-server` (built with OpenVINO support from the same `whisper.cpp` stage) alongside `whisper-cli` in the `local-transcriber` and `podcast-digest` images, and smoke-check `whisper-server --help` before image promotion.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.7.x. Existing databases, delivery journals, and transcripts remain readable.

## [1.7.1] - 2026-11-24

### Fixed

- Update `README.md` with `PODCAST_DIGEST_MODEL_EFFORT` (`1.6.0`), `ingest(min_minutes=0)`, FTS5/CJK `search_transcripts`, and `get_episode(feed=...)`.
- Allowlist the synthetic test key assertion in `tests/test_summarize.py` in `publish/config.toml` so public mirror exports pass secret scanning cleanly.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.7.0. Existing databases, delivery journals, and transcripts remain readable.

## [1.7.0] - 2026-11-23

### Changed

- Upgrade digest emails to full HTML documents with `<head>`, `color-scheme` meta tags, hidden TL;DR preheader, MSO table wrapper, inline summary styles, HTMLParser-based YouTube timestamp deep links, deduplicated one-shot subjects/eyebrows, YouTube CTA label, improved WCAG light-mode footer contrast, and cleaner plain-text link/separator rendering.

### Fixed

- Create staged transcript, wake, and feed files with kernel-applied umask (preserving existing `feeds.toml` mode before writing) so non-root `podcast-digest-mcp` can read published transcripts without loosening private permissions.
- Refuse HTTP redirects on webhook POSTs to prevent `Authorization` disclosure and false delivery confirmation, and bound webhook/feed/audio response sizes and stream deadlines across explicit validated redirect hops.
- Normalize multiline/long email subjects, classify local SMTP `EmailMessage` preparation failures as proven non-submissions (`MailError`), and sanitize CR/Unicode line separators in `emitted.tsv`.
- Filter known-short and enriched-short YouTube channel teasers before cap-1 selection so qualifying episodes behind them are not pre-suppressed.
- Fix MCP `search_transcripts` uncapped FTS5 `total_matches`, CJK substring fallback (including indexed transcripts), quoted phrase handling, highlight-driven snippets, `LIKE` wildcard escaping, and `get_episode` exact-first Unicode feed disambiguation.
- Cache refcounted read-only SQLite WAL snapshots in `podcast-digest-mcp` (copying only `state.db` + `-wal`, never `-shm`), validate `feeds.toml` with `FeedsFile` before atomic writes, support explicit `min_minutes=0` opt-out, canonicalize/deduplicate YouTube video URLs, and return structured errors from `ingest`/`preview`.
- Fix Dockerfile healthchecks to match `bin/podcast-digest serve|podcast_digest serve` via exec form, eliminate quadratic FTS5 backfill scans via `search_indexed_at`, cache local-transcriber model SHA-256 digests with file-identity validation, preserve Unicode attachment filenames, and harden subprocess group cleanup, publisher transcript validation, command-backend JSON parsing, and scheduler wake backoff.

### Upgrade

- Action required: none. Existing databases gain the nullable `episodes.search_indexed_at` column automatically on startup.
- Rollback: compatible with 1.6.0. Existing databases, delivery journals, and transcripts remain readable.

## [1.6.0] - 2026-11-23

### Added

- Add `PODCAST_DIGEST_MODEL_EFFORT` (`low`, `medium`, `high`) to forward Anthropic Messages `output_config.effort` for API summarization and transcript cleanup.
- Require physical observed `response.model` provenance (rejecting missing or unexpanded alias names as unusable replies) and log the served model when calling `fleet-*` aliases through an Anthropic-compatible proxy.

### Upgrade

- Action required: none. Existing physical `PODCAST_DIGEST_MODEL` configurations continue unchanged.
- Rollback: compatible with 1.5.0. Existing databases, delivery journals and transcripts remain readable.

## [1.5.0] - 2026-11-21

### Added

- Pass trimmed episode show notes into every parallel `clean_transcript` chunk so host/guest names and terminology stay consistent across chunk boundaries without sacrificing parallelism.
- Index episode shows, titles, summaries, and transcripts in a SQLite FTS5 (`episode_search`) virtual table with automatic backfill and BM25 ranking in `podcast-digest-mcp` `search_transcripts` (with transparent linear-scan fallback).
- Allow read-only `podcast-digest delivery list` and `delivery inspect` commands to run without blocking on an active tick's writer lock.
- Migrate `v*.*.*` tag publication to a native Jenkins pipeline (`.github/jenkins/Jenkinsfile`, `.github/jenkins/ci-release.sh`, `.github/jenkins/ci-registry.sh`) preserving `local-transcriber` -> `podcast-digest` digest chaining, provenance/SBOM attestations, exact-digest smoke checks, and all-or-nothing preflight before tag promotion.

### Upgrade

- Action required: none. Existing episodes are indexed into `episode_search` automatically on the next tick.
- Rollback: compatible with 1.4.x. Existing databases, delivery journals and transcripts remain readable.

## [1.4.2] - 2026-11-21

### Fixed

- Rename a local variable in `tests/test_rich_delivery_contract.py` so public mirror export checks pass cleanly.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.4.1.

## [1.4.1] - 2026-11-21

### Fixed

- Sanitize a test fixture label and allowlist two synthetic API-key test assertions for clean public mirror export.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.4.0.

## [1.4.0] - 2026-11-21

### Added

- Redesign digest emails with responsive, dark-mode-safe typography, clean header/metadata hierarchy, clickable YouTube `[hh:mm:ss]` highlight deep links, and `<style>` stripping in plain-text alternatives while preserving the composing-build footer contract.
- Add read-only archive and status tools to `podcast-digest-mcp` (`digest_status`, `search_transcripts`, `get_episode`) backed by read-only SQLite WAL snapshotting and safe transcript path resolution, and hide completed one-offs from `subscription_list` by default.
- Support `*_FILE` secret loading in `Settings` (`ANTHROPIC_API_KEY_FILE`, `OPENAI_API_KEY_FILE`, `PODCAST_DIGEST_SMTP_PASSWORD_FILE`, `PODCAST_DIGEST_GRAPH_CLIENT_SECRET_FILE`, `PODCAST_DIGEST_WEBHOOK_TOKEN_FILE`).
- Make steady-state `max_new_per_tick` configurable globally and per feed in `feeds.toml` (first-run cap remains 1).
- Prune base64 attachment payloads from `digest_deliveries.envelope` once a delivery is accepted and finalized (and idempotently on open for previously finalized rows), keeping attachment metadata without duplicating transcripts in SQLite.

### Upgrade

- Action required: none. Optionally mount `/data` read-only and set `PODCAST_DIGEST_DATA_DIR=/data` on `podcast-digest-mcp` to enable `digest_status`, `search_transcripts`, and `get_episode`.
- Rollback: compatible with 1.3.0. Existing databases, delivery journals and transcripts remain readable.

## [1.3.0] - 2026-11-21

### Added

- Offload English Parakeet decoding to an optional SSH worker. Fall back to local Parakeet on failure and record the worker's source revision and model digest on success.

### Upgrade

- Action required: none. Set `PODCAST_DIGEST_PARAKEET_WORKER_SSH_CONFIG` to opt in after provisioning a worker.
- Rollback: compatible with 1.2.1. Existing databases, delivery journals and transcripts remain readable.

## [1.2.1] - 2026-11-20

### Fixed

- Pin validated public IP addresses at TCP connect time in `httpx` transports and per-hop in `curl --resolve`, closing the DNS rebinding bypass against the private-address SSRF guard (#15).
- Preserve Rich console capture, quiet suppression, recording, and live render hooks when attributing logs in standalone `local-transcriber` (#13).
- Refresh rotating RSS enclosure URLs and missing durations on retry for pending episodes that have not yet been transcribed.
- Add Cantonese (`yue`) display name and Chinese numeric-unit guidance, and weight non-ASCII characters when chunking transcripts for cleanup so dense CJK episodes stay within output token budgets.
- Align `README.md`, `example.env`, and `CHANGELOG.md` with Parakeet/Qwen transcription and `delivery` CLI commands.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.2.0. The database, delivery journal and transcript artifact formats retain their contracts.

## [1.2.0] - 2026-11-19

### Added

- Support the offline Qwen3-ASR 0.6B INT8 model for Chinese audio, with Whisper fallback and chunk timestamps in the existing transcript attachments.
- Verify the pinned Qwen model and tokenizer assets on startup and record the engine and model bundle in the existing provenance manifest.

### Upgrade

- Action required: set `PODCAST_DIGEST_QWEN_MODEL_DIR` to enable Qwen. Existing Whisper models remain available for fallback.
- Rollback: compatible with 1.1.0. The database, delivery journal and transcript artifact formats retain their contracts.

## [1.1.0] - 2026-11-18

### Added

- Offer local Parakeet Unified English 0.6B INT8 with Whisper fallback for English podcast audio. Keep publisher transcript priority, multilingual Whisper and the existing timestamped artifacts.
- Verify pinned model assets on startup and record the transcription engine and model bundle in the existing provenance manifest.

### Upgrade

- Action required: opt in by setting `PODCAST_DIGEST_PARAKEET_MODEL_DIR`. The engine image prepares the weights on first start and uses Whisper if preparation or inference fails.
- Rollback: compatible with 1.0.0. The database, delivery journal and timestamped transcript formats retain their contracts.

## [1.0.0] - 2026-11-08

### Added

- Record an immutable delivery intent before mail submission and provide proof-bound recovery for accepted Graph messages. Uncertain sends remain held for investigation rather than being sent again.

- Embed the worker, MCP service and separately versioned transcriber's product version and full source revision in their installed artifacts, and include that identity with an opaque process instance in retained diagnostics.
- Stamp noneditable wheels and sdists built from a clean Git checkout, including Git-URL installs of `local-transcriber`, with that commit; the transcriber images keep exporting `LOCAL_TRANSCRIBER_SOURCE_REV`.
- Verify installed identity and the native MCP product version in exact-image smoke checks; require validated product versions and source revision in all image build paths.
- End each digest email with the product, version and source revision of the build that composed its summary. A later build that retries the send keeps that label. Summaries stored before this release are sent without one.

### Fixed

- Preserve summarized episode progress when transcript files disappear, and finish accepted publication and cleanup after interruptions without another send.

- Keep HTTP access diagnostics on stdout and startup diagnostics on stderr.
- Refuse source builds whose sparse checkout or index flags hide package inputs from verification.

- Preserve enclosing Rich console capture and recording while attributing diagnostics, and retain native sink-error handling and terminal rendering.

### Upgrade

- Action required: stop every worker sharing the database and preserve a consistent backup before the first startup. Existing subscriptions, episode watermarks, shared delivery history and artifacts remain in place. Investigate legacy summarized rows before enabling delivery: earlier builds did not retain submission intents and cannot prove whether those messages were accepted. Never reset or resend an uncertain delivery.
- Rollback: earlier workers do not understand the delivery journal. After the new worker records an operation, keep the compatible worker and recover or fix forward; restoring source alone does not restore delivery safety.

## [0.4.7] - 2026-11-01

### Fixed

- Bind each published runtime image to its source repository, full revision and release version, rather than retaining inherited base-image metadata. Exact-image smoke checks reject mismatched provenance before promotion (#7).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.6. New consumers requiring full OCI provenance must retain 0.4.7 or newer.

[1.5.0]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.5.0
[1.4.0]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.4.0
[1.3.0]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.3.0
[1.2.1]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.2.1
[1.2.0]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.2.0
[1.1.0]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.1.0
[1.0.0]: https://github.com/benjamin-di/podcast-digest/releases/tag/v1.0.0
[0.4.7]: https://github.com/benjamin-di/podcast-digest/releases/tag/v0.4.7
