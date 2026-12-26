# Installation

Use the [Docker quickstart](../README.md#quickstart) for a fresh x86-64
installation. It runs the engine only. Use the [native instructions](#running-without-docker)
on Apple Silicon or to run a model CLI on the same machine.

## Preview a transcript

From the cloned repository, run the [local example](../README.md#try-one-episode)
or choose a hosted model. Preview reads exported model settings from your
shell. It ignores the scheduler's `.env` and feed file.

**Privacy and cost.** Your model receives the transcript and episode context.
A hosted service may charge for this, including retries. Use a local server
to keep summarization on your machine. RSS mode also contacts the feed and
transcript providers. Only use public feed URLs, since command arguments
can appear in shell history.

For a hosted model, export the matching key (`ANTHROPIC_API_KEY` for
`claude-*` models or `OPENAI_API_KEY` for OpenAI) through your usual secret
manager. Leave `PODCAST_DIGEST_OPENAI_BASE_URL` unset. Replace the model name
below with one your account can use.

```bash
uv run --python 3.12 --frozen podcast-digest preview --model YOUR_MODEL \
  --transcript docs/the-last-platform.txt --output sample.html
```

For a local OpenAI-compatible server, export `PODCAST_DIGEST_OPENAI_BASE_URL`
with the server's API root, including `/v1`, and use an installed model.
You can export `PODCAST_DIGEST_MODEL` instead of passing `--model`.
This setting takes precedence over hosted APIs. Use a trusted endpoint
that works without a key. Preview never forwards your cloud key to it.
Unset the SDK variables `OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` for hosted
calls. Choose a context window large enough for the episode and reply.

- **Local file** — Use UTF-8 plain text, WebVTT or SRT up to 10 MiB. For plain text,
  include markers such as `[00:02:00]` at the start of turns if available.
  A transcript without timing can still produce a summary.
- **Feed** — Use `--rss "YOUR_FEED_URL"` instead of `--transcript FILE`.
  Preview tries the newest episode with an audio enclosure. If its transcript
  is missing or unusable, preview stops before calling the model. Supply a
  file or [install the engine](../README.md#quickstart) for audio transcription.
- **Result** — Open the HTML file locally. Use a new filename on a filesystem that
  supports hard links. Keep previews private, especially if you share the checkout.
  Previews are separate from the searchable archive. Subscribing later can
  summarize the same episode again.

## First-run help

| What you see | What to check |
|---|---|
| `config ok`, then no digest | Confirm the file names a real public RSS feed or channel. Check the recipient and the latest episode's duration against `min_minutes`. |
| `summarizer_configuration` | Check the model name, provider and key in `.env`. A blank key counts as unset. |
| `mail_configuration` or a rejected login | Check the sender, server, port and login with your [mail provider](configuration.md#mail). Remove the example username for a relay without authentication. |
| A long wait before the first poll | The container prepares Whisper even if the first feed provides transcripts. Check free space and the download in `docker compose logs -f digest`. |
| A delivery with an unknown outcome | Preserve the data volume. [Inspect the delivery](operations.md#delivery-recovery) before taking any action. |

`docker compose stop` stops the quickstart scheduler. Run `docker compose up -d`
to start it again. The [data volume](operations.md#data) holds your models,
transcripts and delivery history. Keep it private and back it up with the
engine stopped. Deleting it loses that history.

## Upgrading an existing installation

The root [compose.yaml](../compose.yaml) uses `DIGEST_VERSION` in `.env` to select a release of
`ghcr.io/benjamin-di/podcast-digest-engine` by exact version. It does
not follow the newest release automatically. To upgrade, read the
[upgrade notes](../CHANGELOG.md), select the matching engine version on
[GitHub Packages](https://github.com/benjamin-di/podcast-digest/pkgs/container/podcast-digest-engine)
and change `DIGEST_VERSION` in `.env` to that version without the leading
`v`. Use a published release number. The `buildcache` tag is for builds. Run `docker compose pull` and
`docker compose up -d` in the same project directory.

If you're already using [deploy/docker-compose.yml](../deploy/docker-compose.yml),
continue using that file with the same project name. The two Compose files
use different volumes. Starting both against the same subscriptions can
send duplicate mail. The same applies to running a native scheduler alongside
Docker with separate state.

## Local summaries

For Ollama on the Docker host, replace the existing model setting in `.env`
and set the base URL. Use the exact name of a model you have installed. Leave
the cloud API keys unset for a local server without authentication.

```dotenv
PODCAST_DIGEST_MODEL=llama3.1:8b
PODCAST_DIGEST_OPENAI_BASE_URL=http://host.docker.internal:11434/v1
```

The server must accept connections from the container. A host service bound
only to loopback may be unreachable from a Linux container. Restrict access
to trusted clients. For a native install on the model host, use
`http://localhost:11434/v1`. Choose a context window large enough for the
transcript and reply. Try a short episode first.

LM Studio, vLLM and other OpenAI-compatible servers can use the same
[settings](configuration.md#summarizer). A [command backend](command-backend.md)
can run a model CLI locally or over SSH.

## Running without Docker

Install [uv](https://docs.astral.sh/uv/), Git, ffmpeg (including ffprobe),
and [whisper.cpp](https://github.com/ggml-org/whisper.cpp) with `whisper-cli`
on your PATH. On macOS with Homebrew, use `brew install ffmpeg whisper-cpp`.
The following uses Python 3.12 and installs yt-dlp with the core dependencies.
Keep the default dependency groups enabled. The bundled local transcriber
is in the dev group, so `--no-dev` would leave it out.

```bash
git clone https://github.com/benjamin-di/podcast-digest.git
cd podcast-digest
uv sync --python 3.12 --frozen
mkdir -p config data/models
cp feeds.example.toml config/feeds.toml
cp example.env .env
chmod 600 .env config/feeds.toml
```

Edit the [feed, recipient, mail and summarizer settings](../README.md#quickstart).
Download [ggml-medium.en.bin](https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-medium.en.bin)
into `data/models/`. For other languages, also set the
[multilingual model path](configuration.md#transcription).

```bash
export PODCAST_DIGEST_DATA_DIR="$PWD/data"
export PODCAST_DIGEST_CONFIG="$PWD/config/feeds.toml"
export PODCAST_DIGEST_WHISPER_BIN="$(command -v whisper-cli)"
export PODCAST_DIGEST_WHISPER_MODEL="$PWD/data/models/ggml-medium.en.bin"
uv run --frozen podcast-digest check-config config/feeds.toml
uv run --frozen podcast-digest serve
```

Repeat the exports in each new shell, or set absolute paths in your service
environment. Use `uv run --frozen podcast-digest run` for a single poll.
**`run --dry-run` can still incur model charges and save pending mail.**
The [next normal poll](operations.md#cli) can deliver that work. The dry run doesn't
print a sample email. [Read the example](sample-digest.md) without running anything.

For the optional MCP server use `uv sync --python 3.12 --frozen --extra mcp`
and `uv run --frozen --extra mcp podcast-digest-mcp` with the
[server environment](mcp.md) configured. Without uv, install both packages
with `pip install -e ./packages/local-transcriber -e '.[mcp]'`.

## Build the images from source

Use this path for development, the [MCP profile](mcp.md) or Intel GPU
acceleration. Start in a clean Git checkout with Python 3.11+ for
`tomllib`, Docker Compose, and the edited `.env` and `config/feeds.toml`
from the quickstart. Leave the root Compose scheduler stopped.

```bash
export VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
export TRANSCRIBER_VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("packages/local-transcriber/pyproject.toml", "rb"))["project"]["version"])')"
export VCS_REF="$(git rev-parse HEAD)"
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
docker compose --env-file .env -f deploy/docker-compose.yml logs -f
```

For a supported Intel iGPU, uncomment the `devices` mapping in the build
Compose file before starting. OpenVINO encoder conversion adds about 1.5 GB
of downloads and a few minutes on the first run.

Run `./scripts/check` (or `make check`) for frozen dependencies, lint,
type checking, tests and validation of the larger [example feed file](../feeds.toml).
See [build identity](operations.md#image-build-identity-and-provenance) for
packaging and smoke checks.
