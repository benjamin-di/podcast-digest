# Configuration reference

This reference covers subscriptions in `feeds.toml` and environment variables for `podcast-digest`. See [the main README](../README.md) for installation and quickstart steps, and [operations.md](operations.md) for episode selection, CLI commands, data layout, delivery recovery, and build provenance.

## Subscriptions: `feeds.toml`

The shows, addresses and IDs below are placeholders. Put your own in.

```toml
recipient = "you@example.com"   # comma-separated for several
poll_seconds = 21600            # between polls (default 6 h)
min_minutes = 5                 # skip anything shorter (teasers, promos)
max_new_per_tick = 10           # ceiling on new episodes per feed per poll (first run sends 1)

[[feeds]]
name = "Market Hours"
search = "Market Hours"         # a show's name, resolved via the iTunes Search API

[[feeds]]
name = "Company Histories"
rss_url = "https://feeds.example.com/company-histories.xml"  # a pinned feed (preferred)
min_minutes = 15                # per-feed override; 0 opts a feed out

[[feeds]]
name = "Lecture Hall"
youtube = "@lecturehall"        # channel URL, @handle, UC… id or videos.xml URL

[[feeds]]
name = "A talk I want once"
youtube_video = "https://www.youtube.com/watch?v=exampleVid1"

[[feeds]]
name = "A single episode"
show = "The show it belongs to" # optional: used as the show name in the email
audio_url = "https://cdn.example.com/episode-123.mp3"

[[feeds]]
name = "示例播客"
rss_url = "https://feeds.example.com/example-mandarin-show.xml"
language = "zh"                 # transcribe in Mandarin, summarize in English
webhook = false                 # leave this feed out of the delivery webhook
publisher_transcripts = false   # always transcribe locally, ignore the feed's transcripts
```

Each feed needs exactly one source among `rss_url`, `search`, `youtube`,
`youtube_video` and `audio_url`. The file is re-read on every poll, so edits
need no restart. `podcast-digest check-config path/to/feeds.toml` validates a
file without credentials or network.

`min_minutes` is checked against the declared duration and, for every recurring
source, against the real audio length measured before transcription. One-off
sources (`youtube_video`, `audio_url`) are explicit picks and exempt. For an
`audio_url`, `name` is the episode title, and `show` (optional) names the show
it belongs to. Feed, audio and transcript URLs that resolve to private or local
network addresses are refused.

## Configuration

Everything else is environment variables, or a `.env` file in the working
directory. [`example.env`](../example.env) is a commented starting point. An
empty variable counts as unset.

### Mail

| Variable | Default | |
|---|---|---|
| `PODCAST_DIGEST_MAIL_FROM` | _(required)_ | Sender address |
| `PODCAST_DIGEST_MAILER` | `smtp`, or `graph` when the Graph credentials are set | Backend |
| `PODCAST_DIGEST_SMTP_HOST` | | SMTP server |
| `PODCAST_DIGEST_SMTP_PORT` | `587` | |
| `PODCAST_DIGEST_SMTP_SECURITY` | `starttls` | `starttls`, `ssl` (port 465) or `none` (local relay only) |
| `PODCAST_DIGEST_SMTP_USERNAME` / `_PASSWORD` | | Login, if the server needs one |
| `PODCAST_DIGEST_GRAPH_TENANT_ID` / `_CLIENT_ID` / `_CLIENT_SECRET` | | Microsoft 365 Entra ID app registration with the `Mail.Send` application permission (scope it to the sender mailbox) |

For an archive without email, set `PODCAST_DIGEST_MAILER=none`. Keep a
nonempty `recipient` in the feed file. This completes delivery in the database
without contacting a mail provider. Switching to SMTP later does not mail
those completed episodes. Configured webhooks can still run.

Each digest commits a stable operation ID, transport target and complete
envelope (recipient, subject, HTML and attachment bytes) to SQLite before
submission. Uncertain outcomes stay held at `summarized` instead of resending
automatically, and only a proven pre-submission failure or explicit rejection
permits a later retry with the same saved envelope. See
[Delivery recovery](operations.md#delivery-recovery) for `delivery` CLI
commands, Microsoft Graph Sent Items reconciliation (`Mail.Read`), SMTP
investigation notes and shared delivery log caveats.

### Summarizer

| Variable | Default | |
|---|---|---|
| `PODCAST_DIGEST_SUMMARIZER` | `api` | `api` or `command` |
| `PODCAST_DIGEST_MODEL` | `claude-opus-5-5` | `api` model. `claude-*` uses Anthropic (`claude-sonnet-5-5` is cheaper), anything else uses OpenAI or a compatible server |
| `PODCAST_DIGEST_MODEL_EFFORT` | unset | Optional Anthropic Messages reasoning effort (`low`, `medium`, `high`) for API summarization and transcript cleanup |
| `PODCAST_DIGEST_PROVIDER` | `auto` | Force `anthropic` or `openai` |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | | The provider's key (or `*_FILE` to read from a mounted secret file, as do `PODCAST_DIGEST_SMTP_PASSWORD_FILE`, `PODCAST_DIGEST_GRAPH_CLIENT_SECRET_FILE`, and `PODCAST_DIGEST_WEBHOOK_TOKEN_FILE`) |
| `PODCAST_DIGEST_OPENAI_BASE_URL` | | An OpenAI-compatible server, see [local summaries](installation.md#local-summaries) for Docker and native URLs |
| `PODCAST_DIGEST_COMMAND` | | `command` executable run per LLM call, prompt on stdin |
| `PODCAST_DIGEST_SSH_HOST` (+ `_PORT`, `_USER`, `_KEY` or `_KEY_B64`, `_KNOWN_HOSTS` or `_KNOWN_HOSTS_B64`) | | Run the command on another host over SSH |

The command backend, its `text` and `json` protocols and its failure handling
are described in [command-backend.md](command-backend.md). The container image
has an SSH client but no model CLIs. To run a CLI such as `claude -p` inside
it, build on the image and install the CLI, or run it on another host over SSH.

Whatever the backend, a summarizer that is down or misconfigured (unreachable,
rejected credentials, an unknown model) does not use up an episode's retries.
Affected episodes wait — one canary attempt per poll after ten failed ones —
and resume without re-downloading or re-transcribing when it works again. An
episode is dropped only after 30 such failures (about a week at the default
poll), so a permanently broken setup does not keep work pending forever. The
heartbeat stays silent while the summarizer is failing.

### Summary prompt

`PODCAST_DIGEST_SUMMARY_STYLE` picks the built-in prompt, either `general`
(default) or `finance` (for a finance-literate reader, with tickers, levels and
a markets glossary). To write your own, point
`PODCAST_DIGEST_SUMMARY_PROMPT_FILE` at a text file to replace the system
prompt. The model's reply goes into the email as HTML, so the prompt must ask
for an HTML fragment using only `h2`, `h3`, `p`, `ul`, `ol`, `li`, `strong`,
`em`, `br` and `a` (anything else is stripped). The user message carries the
show, title, date, duration, show notes and the transcript with `[hh:mm:ss]`
markers.

The built-in prompts ask the model to score what hearing the episode adds
beyond its summary on a scale of 1 to 10 and pick a passage worth hearing.

### Company views and predictions

`PODCAST_DIGEST_INSIGHTS=true` (default `false`) makes one more LLM call per
delivered episode and stores what was said about companies and which checkable
predictions were made, including who said it, their stance or hedge, the
horizon and the timestamp. It runs after delivery and starts with the last 30
days. Query it through the MCP server, or page through
`GET /api/companies/mentions?after=CURSOR` with the server's bearer token, or
with `PODCAST_MENTIONS_TOKEN` if you set one to open only that endpoint.

### Transcript attachment

`PODCAST_DIGEST_ATTACH_TRANSCRIPT` controls whether a transcript file is
attached to the digest email.

- `none` (default) — no attachment.
- `raw` — the whisper `.txt`.
- `cleaned` — the summarizer turns the transcript into readable Markdown
  (speaker labels, punctuation, obvious ASR errors fixed, ad reads removed),
  chunked so any length fits. The summary is then written from the cleaned
  text. A failed cleanup is retried on the next two ticks, and after that the
  digest ships anyway, summarized from the raw transcript. A publisher
  transcript is attached as Markdown without this pass (see
  [Publisher transcripts](#publisher-transcripts)).

### Transcription

| Variable | Default | |
|---|---|---|
| `PODCAST_DIGEST_PUBLISHER_TRANSCRIPTS` | `true` | Use transcripts the feeds link (see [Publisher transcripts](#publisher-transcripts)) before transcribing locally |
| `PODCAST_DIGEST_WHISPER_MODELS` | `medium.en` | Models fetched on first start, adding `large-v3-turbo` for non-English feeds |
| `PODCAST_DIGEST_WHISPER_MODEL` | `/data/models/ggml-medium.en.bin` | Default Whisper model, including English fallback |
| `PODCAST_DIGEST_WHISPER_MODEL_MULTILINGUAL` | `/data/models/ggml-large-v3-turbo.bin` | For feeds with a `language` |
| `PODCAST_DIGEST_WHISPER_LANGUAGE` | `en` | Language passed to whisper for feeds without a `language` |
| `PODCAST_DIGEST_WHISPER_THREADS` | `8` | CPU threads |
| `PODCAST_DIGEST_PARAKEET_MODEL_DIR` | unset | Enable Parakeet for English and cache the pinned INT8 ONNX assets in this directory |
| `PODCAST_DIGEST_PARAKEET_WORKER_SSH_CONFIG` | unset | Optional OpenSSH config for the English decoder, using the host alias `parakeet-worker` |
| `PODCAST_DIGEST_PARAKEET_THREADS` | `4` | Parakeet CPU threads |
| `PODCAST_DIGEST_QWEN_MODEL_DIR` | unset | Enable Qwen3-ASR 0.6B for Chinese and cache the pinned INT8 ONNX assets in this directory |
| `PODCAST_DIGEST_QWEN_THREADS` | `4` | Qwen CPU threads |
| `PODCAST_DIGEST_WHISPER_BIN` | `/usr/local/bin/whisper-cli` | whisper.cpp binary |
| `PODCAST_DIGEST_OPENVINO` | `auto` | Convert models for OpenVINO — `auto` (only with a `/dev/dri` GPU), `on`, or `off` |
| `WHISPER_GPU_LOCK_PATH` | | A lock file shared with other containers that use the same GPU |
| `PODCAST_DIGEST_YTDLP_FORMAT` | `bestaudio/best` | yt-dlp audio selector |
| `PODCAST_DIGEST_YTDLP_COOKIES` | | A `cookies.txt` for sign-in or age-gated videos |

### Optional

| Variable | |
|---|---|
| `PODCAST_DIGEST_WEBHOOK_URL` (+ `_TOKEN`, `_FIELDS`, `_ACK_FIELD`, `_TIMEOUT`) | POST every delivered episode as JSON — see [webhook.md](webhook.md) |
| `PODCAST_DIGEST_HEARTBEAT_URL` | GET after every tick in which the summarizer worked — point a dead-man's switch (Healthchecks, Uptime Kuma, …) at it, with a window exceeding `poll_seconds` + 10 min jitter + a slow tick |
| `PODCAST_DIGEST_EMITTED_LOG` | A shared delivery log recording accepted deliveries so standby or migrated instances skip already-logged episodes — a cross-instance hint that cannot prevent concurrent sends (see [Delivery recovery](operations.md#delivery-recovery)) |
| `PODCAST_DIGEST_DATA_DIR` | State, models, transcripts (default `/data`) |
| `PODCAST_DIGEST_CONFIG` | Path of `feeds.toml` (default `/app/feeds.toml`, or `/app/config/feeds.toml` in the MCP image) |
| `PODCAST_DIGEST_WAKE_POLL_SECONDS` | How often the scheduler checks for an MCP "process now" signal (default 15) |
| `LOG_LEVEL` | Default `INFO` (logs are one JSON object per line when not on a terminal) |

## English transcription with Parakeet

Set `PODCAST_DIGEST_PARAKEET_MODEL_DIR` to a directory on the data volume,
such as `/data/models/parakeet-unified-en-0.6b-int8`. The engine image includes
the CPU runtime. It downloads the pinned INT8 ONNX export on first start and
verifies the cached assets on later starts. The offline worker splits long
audio near quiet boundaries around 30 seconds and writes the same timestamped
text and JSON artifacts used by the rest of the digest. Publisher transcripts
retain priority. A missing runtime, unavailable model, inference error, or
empty result falls back to Whisper. Unset the directory to select Whisper
directly. Keep the intended Whisper models available in either mode.

An enabled English model can also use a native SSH worker. Set
`PODCAST_DIGEST_PARAKEET_WORKER_SSH_CONFIG` to a read-only SSH configuration
with a pinned host key and a dedicated identity for the alias `parakeet-worker`.
Restrict that identity to a forced command running
`python -m local_transcriber.worker --model-dir MODEL_DIR --lock-path LOCK_FILE`
from an installed, revision-stamped wheel with the Parakeet dependencies.
The worker takes one normalized WAV at a time, uses four CPU threads by default,
and discards temporary audio when the request finishes or disconnects. It returns
timestamped segments and the decoder's version, model digest and source revision.
A busy or unavailable worker or invalid reply retries the same WAV with local
Parakeet. The existing Whisper fallback still applies after local Parakeet failure.

For a source install, use `pip install -e ./packages/local-transcriber -e '.[parakeet]'`
and run `deploy/prepare-onnx-model.sh parakeet <model-dir>`. The
[NVIDIA model card](https://huggingface.co/nvidia/parakeet-unified-en-0.6b)
links to the NVIDIA Open Model License for the weights.

## Chinese transcription with Qwen

Set `PODCAST_DIGEST_QWEN_MODEL_DIR` to a persistent directory such as
`/data/models/qwen3-asr-0.6b-int8`, and set the feed language to `zh` for
Mandarin or `yue` for Cantonese. Publisher transcripts still take priority.
The engine verifies the pinned CPU model on startup and falls back to
multilingual Whisper if the model is unavailable or inference fails.
Qwen transcript timestamps mark audio chunks of roughly 20 seconds.

For a source install, use the same `parakeet` extra for the shared runtime
and run `deploy/prepare-onnx-model.sh qwen <model-dir>`.
[Qwen3-ASR model card](https://huggingface.co/Qwen/Qwen3-ASR-0.6B)

## Non-English podcasts

Set `language` on a feed using an ISO 639-1 code such as `zh`, `ja` or `de`.
Its episodes are transcribed in that language with the multilingual model, and
the summary is written in English from the original-language transcript, with a
"translated from" note in the email, while titles stay as published. Mandarin
gets extra guidance, including pinyin with characters on first mention and
correct 万/亿 unit conversion. Remember to add the multilingual model to
`PODCAST_DIGEST_WHISPER_MODELS`.

## Publisher transcripts

Many feeds link a transcript for each episode
([Podcasting 2.0 `<podcast:transcript>`](https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/tags/transcript.md)),
made or edited by the publisher. When one is usable it replaces the download and
the local transcription — minutes of compute per episode — and usually brings
punctuation and speaker names along.

- Supported formats are the JSON transcript format, WebVTT and SubRip (timed),
  then HTML and plain text. Among an item's links, the feed's language comes
  first, then timed formats.
- Each candidate must be plausible for the episode, with at least 40 words per
  minute of its declared length (100 at least) and, for timed formats, timing
  that covers 60 % of it. Anything else — an error, an unknown format, a
  teaser-length text — moves on to the next link, and finally to local
  transcription in the same poll.
- With `PODCAST_DIGEST_ATTACH_TRANSCRIPT=cleaned`, a publisher's transcript that
  names its speakers is attached as Markdown with speaker turns and timestamps,
  without an LLM cleanup pass. One that does not ("Speaker 1") is cleaned like a
  local transcript. Every email made from one notes "Summarized from the
  publisher's transcript".
- Switch it off globally with `PODCAST_DIGEST_PUBLISHER_TRANSCRIPTS=false`, or
  per feed with `publisher_transcripts = false`. The MCP `preview` tool says
  whether a feed's recent episodes link transcripts.
