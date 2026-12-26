# Podcast Digest

**Which episodes are worth your time?** Follow podcasts and YouTube channels
and get one email per new episode. Skim the main argument, see what the
speakers predict, and find the few minutes you might want to hear for yourself.

[Read a sample digest](docs/sample-digest.md) · [Quickstart](#quickstart) ·
[Install without Docker](docs/installation.md#running-without-docker) ·
[Configuration](docs/configuration.md)

> **The Last Platform · Why the express train made everyone late**<br>
> *48 minutes · Fictional example*
>
> **TL;DR** — An express train saved riders eight minutes on board but
> made most of them miss the ferry home.
>
> **Worth listening in full?** 6/10. The numbers tell most of the story.
> The walk to the ferry is worth hearing.
>
> **Best passage · 00:18:10–00:24:50** — The boat sounds its horn while
> the host and the timetable designer are still waiting for the lift.

[Read the full example with takeaways and timestamps →](docs/sample-digest.md)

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
   Ratings are subjective and generated timestamps can be wrong.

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
