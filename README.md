# Podcast Digest

**Know what to skip. Know what to hear.** Follow podcasts and YouTube channels
and get one email per new episode. Skim the argument, jump to a recommended
passage and search past transcripts on your own machine.

[Explore the example](docs/sample-digest.md) · [Try one episode](#try-one-episode) ·
[Set up automatic email](#quickstart) · [Configuration](docs/configuration.md)

[![Fictional episode of The Last Platform, rated 7/10. Listen from 02:00 to 05:00 for the station walk.](docs/listening-guide.svg)](docs/sample-digest.md)

The train got eight minutes faster. Why did commuters get home twelve minutes
later? [Read the digest](docs/sample-digest.md), [check the transcript](docs/the-last-platform.txt)
or [find the guest’s forecast](docs/sample-digest.md#find-the-forecast) without installing anything.

## Try one episode

With [uv](https://docs.astral.sh/uv/), Git and a summarization model, you can
read a private HTML preview before setting up Docker, Whisper or email.
This example uses an already running local Ollama server with `llama3.1:8b`
installed. [Other models and hosted APIs](docs/installation.md#preview-a-transcript)
can receive your transcript and charge for usage.

```bash
git clone https://github.com/benjamin-di/podcast-digest.git
cd podcast-digest
PODCAST_DIGEST_OPENAI_BASE_URL=http://localhost:11434/v1 \
  uv run --python 3.12 --frozen podcast-digest preview --model llama3.1:8b \
  --transcript docs/the-last-platform.txt
```

Open `preview.html` in your browser. Try your own `.txt`, `.vtt` or `.srt` file,
or replace `--transcript docs/the-last-platform.txt` with `--rss "YOUR_FEED_URL"`
for the latest episode. Use `--output another.html` to keep both previews.

Preview skips audio downloads and leaves your subscriptions, archive and
inbox untouched. If the publisher doesn't provide a usable transcript,
the [full setup](#quickstart) can transcribe the audio locally.

## How it works

1. **Pick a show or a single episode.** Start with a podcast RSS feed,
   a show name, a YouTube channel, a video or a direct audio URL.
   A new subscription starts with the latest eligible episode. You won't
   get the entire back catalogue in your inbox.
2. **Use the publisher's transcript or transcribe locally.** If the feed
   lacks a usable transcript, the default engine runs whisper.cpp on your CPU.
   You can also use Parakeet for English or Qwen3-ASR for Mandarin and Cantonese.
   [Multilingual setup](docs/configuration.md#non-english-podcasts) produces
   an English summary while keeping the original title.
3. **Read the email or listen to a passage.** The built-in prompts ask your
   model to rate what you'd gain by hearing the full episode. YouTube
   timestamps link to the video. For podcasts, use the times in your player.
   For a best passage, the built-in prompts require a 2–20 minute range
   with both times in the transcript. Check the original if timing matters.
   The rating is subjective.

## Quickstart

For a **new installation** on Linux x86-64 with Git and Docker Compose.
No GPU or local Python installation is required. Allow space for the engine
image (about 6 GB unpacked), the English model (about 1.5 GB), audio and
saved transcripts. On Apple Silicon or ARM, use the
[native guide](docs/installation.md#running-without-docker).

### 1. Start with one feed

```bash
git clone https://github.com/benjamin-di/podcast-digest.git
cd podcast-digest
mkdir -p config
cp feeds.example.toml config/feeds.toml
cp example.env .env
awk -F'"' '/^version = / {print "DIGEST_VERSION=" $2; exit}' pyproject.toml >> .env
chmod 600 .env config/feeds.toml
```

If you already cloned the repository, start with `mkdir`.
The `awk` command pins the prebuilt engine to the version in this checkout.
Edit `config/feeds.toml`. Replace the example recipient, show name and
`rss_url` with your address, a label and a public podcast RSS URL.
Start with a short English episode. For a YouTube channel, replace the
`rss_url` line with `youtube = "@yourchannel"`. Use one source per entry.

### 2. Choose where to send mail and summarize

Edit `.env` before starting. Keep both files private.

- **Mail** — Set `PODCAST_DIGEST_MAIL_FROM` and `PODCAST_DIGEST_SMTP_HOST`.
  Replace the example SMTP username and enter your password if required.
  The defaults use STARTTLS on port 587. [Microsoft 365 and other settings](docs/configuration.md#mail)
- **Summaries** — For the default Anthropic setup, fill in `ANTHROPIC_API_KEY`
  and choose a model your account can use. To use OpenAI, set
  `PODCAST_DIGEST_MODEL` to an OpenAI model and set `OPENAI_API_KEY`.
  For a local model, use the [Ollama instructions](docs/installation.md#local-summaries).

**What leaves your machine?** A hosted summarizer receives the episode
transcript and context, and API usage may cost money. A local model keeps
summarization on your machine. The engine still contacts sources and model
download servers, and your mail provider receives the digest and any
attachments you enable.

### 3. Check the feed file and start

```bash
docker compose run --rm --entrypoint podcast-digest digest check-config /config/feeds.toml
```

Look for `config ok` and `feeds=1`. This checks the file structure only.
It accepts placeholders and doesn't verify URLs, credentials or delivery.

```bash
docker compose up -d
docker compose logs -f digest
```

The first start downloads the model, then checks for episodes immediately.
Look for `tick.done` with `emailed` equal to `1` and check your inbox for
a subject starting with `[Podcast]`. Long episodes can take hours on CPU.
Press Ctrl+C to leave the logs. The scheduler keeps running.

Add more [subscriptions](docs/configuration.md#subscriptions-feedstoml) to
`config/feeds.toml` at any time. The scheduler reads it on each poll,
about every six hours by default. After changing `.env`, run
`docker compose up -d` again. [First-run help and upgrades](docs/installation.md)

## Find something you heard last month

The engine saves summaries and transcripts locally and checks for repeat
episodes across feeds. With the [optional MCP server](docs/mcp.md), a
connected assistant can search the archive by keyword or phrase. Try
“Find the episode about ferry timetables and show me the surrounding transcript.”

Enable [company mentions and predictions](docs/configuration.md#company-views-and-predictions)
to look up who made a forecast, its deadline and any conditions. This adds
a model call after delivery. The optional [web reader](docs/mcp.md#web-reader)
requires separate sign-in setup.

## Guides

- [Installation](docs/installation.md) · [Configuration reference](docs/configuration.md) · [Operations and delivery recovery](docs/operations.md)
- [Customize the summary](docs/configuration.md#summary-prompt) · [Use a command-line model](docs/command-backend.md) · [Send a webhook](docs/webhook.md)
- [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE) · [Third-party notices](NOTICE)
