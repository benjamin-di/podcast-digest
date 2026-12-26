# Search and manage your library

The optional Model Context Protocol (MCP) server lets a connected assistant
search your saved transcripts and manage subscriptions. The engine does
the transcription and delivery. The server edits `feeds.toml` and signals
the scheduler, which normally checks for a wake request every 15 seconds.

## Connect a client

The [root quickstart](../README.md#quickstart) runs only the engine. For a
new installation with MCP, use the [source build](installation.md#build-the-images-from-source).
Set `PODCAST_MCP_BEARER_TOKEN` to a strong, unique secret in `.env`.
Make sure the configured `PUID` and `PGID` can read the data volume and
write the config directory. The server replaces the file atomically.
With the three build variables exported, run this from the repository root.

```bash
docker compose --env-file .env -f deploy/docker-compose.yml --profile mcp up -d --build
```

Point a local client that supports authorization headers at
`http://127.0.0.1:8000/mcp` with `Authorization: Bearer <token>`.
Keep the token out of URLs. It permits access to the shared archive and
subscription changes. Only connect clients you trust with that data.
For remote access use a TLS reverse proxy and enforce authentication.
Keep the backend private.

Outside Compose, export the token, `PODCAST_DIGEST_CONFIG` (the same file
the engine reads) and `PODCAST_DIGEST_DATA_DIR` (the engine's data directory)
in the server environment. Set `HOST=127.0.0.1` for local use. The standalone
server defaults to `0.0.0.0` and `PORT=8000`. It reads these variables from
the process environment.

## What to ask

| Request | Tools |
|---|---|
| “Find The Last Platform and show me the latest episode before subscribing.” | `search_podcasts`, `preview`, then `ingest` to subscribe |
| “Which episodes mentioned the ferry? Show me what the guest said.” | `search_transcripts` for keywords or phrases, then `get_episode` for the summary and paginated transcript |
| “What did guests predict would happen by December?” | `predictions` with `due_before` in YYYY-MM-DD format. Check the outcome yourself. |
| “What did speakers say about this company?” | `company_mentions` by name or ticker |
| “What is waiting to be emailed?” | `digest_status` for stages, errors and held deliveries, `process_now` to request a poll |
| “Which shows are in the library?” | `subscription_list`. Use `subscription_remove` with care as it removes a shared entry for everyone. |

The company and prediction tools require [insights extraction](configuration.md#company-views-and-predictions).
Search covers the saved archive. The engine doesn't backfill an entire show
when you subscribe.

## Links understood by preview and ingest

| URL | Becomes |
|---|---|
| RSS feed | `rss_url` |
| Apple Podcasts show page | its RSS feed, via iTunes Lookup |
| Apple Podcasts episode link (`?i=…`) | that episode's audio, once (`audio_url`) |
| YouTube channel | `youtube` |
| YouTube video / Short / youtu.be link | `youtube_video` (once) |
| Direct audio link (served as `audio/*`) | `audio_url` (once) |

## Web reader

The optional web interface has a library, follows, a queue for one-off
episodes, transcript search and an episode reader. Neither example Compose
setup enables it. A bearer token by itself doesn't sign you in through a
browser.

For a deployment with an OpenID Connect (OIDC) provider, configure the MCP
service explicitly. The example MCP profile only passes selected variables,
so adding web settings to the root `.env` alone won't enable them.

- Set `PODCAST_WEB_ENABLED=true`, `PODCAST_WEB_PUBLIC_URL` to the external
  HTTPS origin and `PODCAST_WEB_ALLOWED_HOSTS` to the allowed hostnames.
- Set `PODCAST_WEB_OIDC_ISSUER`, `PODCAST_WEB_OIDC_CLIENT_ID` and the
  registered client's `PODCAST_WEB_OIDC_CLIENT_SECRET`. Register
  `/connections/callback` and `/connections/backchannel-logout` on that
  origin as the redirect and back-channel logout endpoints.
- Restrict access to trusted users of the shared library with
  `PODCAST_WEB_OIDC_REQUIRED_GROUP`. Use `PODCAST_WEB_ADMIN_GROUP` for
  administrators. Configure the provider to supply group membership.
- Mount a separate private, writable, persistent `PODCAST_MCP_STATE_DIR`
  for browser sessions and per-person follows. Keep it separate from
  the server's read-only mount of the engine archive.
- For `follow` and `unfollow` through MCP, a trusted identity layer must
  supply the caller's identity and strip caller-supplied identity headers.
  Keep the shared bearer token private to that layer.

Use `follow` to star a show and `unfollow` to leave it without removing it
for everyone. Follows and stars are personal preferences in a shared
library. Anyone with library access can still search the archive. The basic
engine sends mail to its configured recipient.
