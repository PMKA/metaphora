# Metaphora

Metaphora mirrors your Spotify playlists into [Navidrome](https://www.navidrome.org/):
same names, same track order, same cover art. Tracks you don't own yet are listed with
links to buy them, and anything you drop into an import folder is filed into your
library and slotted into its playlists on the next sync.

It's a single small container with a web UI, a SQLite database and no other services.

![Playlists view](docs/screenshot-playlists.png)

## How it works

1. **Read.** Metaphora signs in to your own Spotify developer app (OAuth with PKCE, no
   client secret) and reads your playlists, including ones you follow.
2. **Match.** Every track is matched against your Navidrome library, in this order:
   ISRC tag, then exact title + artist + length, then a careful fuzzy match that refuses
   different versions (live, remix, acoustic...) and anything ambiguous. It never guesses;
   unmatched tracks are listed with their closest candidates so you can pick one.
3. **Write.** Playlists are created or updated in Navidrome through the Subsonic API, and
   covers are uploaded through Navidrome's own API. A second sync changes nothing unless
   Spotify or your library changed. A playlist you delete in Navidrome is recreated.
4. **Fill gaps.** The Missing view links each missing track to Qobuz, Bandcamp and
   7digital (configurable). Optionally, albums can be handed to Lidarr.
5. **Import.** Files dropped into the inbox are filed into the library as
   `Album Artist/Album (Year)/NN Title.ext` by atomic rename, Navidrome is asked to rescan,
   and the playlists are matched again.

Metaphora can also download missing tracks itself and drop them into the import inbox, where they are tagged, filed and slotted into their playlists automatically. Sources are Tidal through the `tiddl` CLI (real FLAC only; a download is verified against the Spotify track's title, artist, duration and ISRC before it is filed) and the bundled spotify-lossless binary; which sources are enabled, their priority order and one format per source are saved settings (environment defaults apply until changed in Setup). In **ordered fallback chain** mode a track tries the first enabled source and, on a rate-limit pause, `not_found`, no FLAC, download error or post-download verification failure, falls to the next enabled source — at most one attempt per source per track, and a track that finished on one source is never retried on another. In **single source only** mode only the first enabled source is used and the others are refused with the reason on the row. Each job records the per-source outcome chain (for example `tidal: not_found → spotify: ok`). The Tidal resolver is streamability-aware: among copies that pass the matching rules it prefers one Tidal flags `streamReady/allowStreaming`, and if a download still fails as unstreamable it tries the next valid same-ISRC copy within the duration tolerance silently (noted on the job, e.g. `used The Collection version 3285519 → 33745659, same ISRC`). Different editions (different length, live/remix/remaster) are never auto-picked: the row stops as **Needs review**, shows `Not streamable on Tidal — N other versions` with candidate details (title · album · duration · bit depth · reason) and **Use this** / **Skip** actions, and other tracks keep downloading. If no alternative exists the row shows `Not streamable on Tidal` and falls to the next enabled source. `scripts/tidal_bulk_resolve.py --verify-streamable` re-checks the stored matched rows for flagged copies and re-resolves them with the streamable preference. Duplicate guards stay: already in the library, one active/done job per track, and the same Tidal track is downloaded once, and a person can pick one source per row for a single job (no fallback; the chosen source is marked on the Downloads row). `POST /api/downloads/preview` resolves a list of tracks on Tidal without downloading anything, and `scripts/tidal_coverage.py` does the same for a CSV with a detail sidecar (matched track, or rejected candidates and why) so matches can be reviewed before a batch is queued; the image ships it under `/app/scripts`. The coverage CSV carries no durations, so the script matches without the length check: the live resolve uses Spotify's real duration and some rows the coverage pass marked `y` can be refused on length, so read the coverage count as a ceiling rather than the expected yield. An ISRC match is only accepted when title, artist, version and duration (within 3 s) also agree; a same-ISRC hit with a different duration is recorded as `isrc_length_conflict`, the resolver falls through to title+artist search, and if only such a length-mismatched candidate exists the track is refused rather than queued for a download that cannot pass the length check. For the real yield over every queueable missing playlist track, `scripts/tidal_bulk_resolve.py` reads the tracks straight from Metaphora's database (Spotify duration and ISRC included), runs the same resolver rules without queueing or downloading, writes each decision to the `resolve_results` table and writes a review CSV plus a `summary.md` (decisions, refusal reasons, duration/ISRC differences, queue and download-size estimate) to the output directory; a re-run skips rows that are already current in the store (same resolver version and younger than `--max-age-days`, default 14), so pass `--force` to resolve them again. Results are also appended to a JSONL journal, which is a crash-recovery aid only (a journaled row missing from the database is merged in on the next run); the script spaces Tidal API requests to at most 100 per minute and retries rate limits with backoff. The image ships it under `/app/scripts`.

The **Matches** tab is the review screen for those stored Tidal decisions: each row shows the Spotify track, the Tidal candidate (title, artist, duration, id), the method badge and score, the decision with a plain-English reason, filters (decision, method, reason, playlist, text) and actions to queue matches, skip/unskip a row, or unqueue it. Every Missing, Matches and playlist-detail row also has a small source pick beside its download/queue button: `Auto` follows the Download order (the select shows which source it resolves to, e.g. `Auto · Tidal`, or `(on download)` when the match happens at download time) or you can pick one enabled source for that job only — no fallback, and the chosen source is marked on the Downloads row. Disabled or unhealthy sources are greyed out with the reason; a row that cannot be downloaded says why (no track link, refused, already done). **Resolve missing** runs the same resolver in the background with progress and resumes from the store; **Queue matches** only takes `match` rows, confirms the count first, and goes through the normal queue path so the existing guards (already in library, already queued, same Tidal id once) still apply. On the playlist detail page, **Download missing** queues the stored track list and matches without any Spotify request (so it still works while Spotify syncs are rate-limited), while **Sync this playlist** refreshes the tracklist from Spotify and shows its own rate-limit state. While every active source is paused the source pick reads `Auto (Tidal paused until 14:05)` (naming the provider and time) instead of `no source ready`, and the **Missing** tab shows the same pause banner with a Resume button plus a compact queue strip (queued/running/done/failed, ETA) polled from `/api/downloads/progress`. When `POST /api/downloads` adds nothing because every active source is paused or none is ready, the response carries `reason` (`paused` or `no_source_ready`) and `paused_until` so the interface can say why. Queueing a whole Missing list is batched: `POST /api/downloads` works in chunks of 500 tracks, prefetches the existing rows and runs the per-track library checks concurrently (and skips them when a track is already matched or no source is usable), so a few thousand tracks queue in seconds in short transactions instead of one long write lock; if the browser stops waiting, the Missing tab says the queue may still be filling and points to the Downloads tab. A sync run whose task dies before it records its outcome (for example `OperationalError: database is locked`) is written as failed instead of staying `running`, the final write retries while the database is briefly busy, and a stale `running` run is cleared on the next start or sync. The **Downloads** tab opens with a batch progress panel — queued/running/done/failed/refused counts, tracks per hour over the last hour, ETA, GB so far with average MB/track, pause/resume for both providers and the last error — for long runs on a phone. Queued rows have a per-row **cancel** action and the panel has **Clear queue** for every queued row; both ask for confirmation with the count, only touch queued rows (a running download finishes), and keep the rows as `cancelled` (reason `cancelled by you`) for audit. `POST /api/downloads/pause` and `/api/downloads/resume` remain available for scripts; a pause reports why it exists (`pause_reason`: `manual`, `rate_limit` or `legacy`) so a manual pause is never shown as rate-limiting. The Account tab has a **Text size** setting (Compact / Default / Large) that scales the interface and is saved in the browser.

**Search.** The **Search** tab finds any song or album on Tidal, or opens a pasted Tidal
track or album link, and queues it even if no playlist contains it. Each download can use
high (16/44.1) or max (up to 24/192) FLAC; tracks Tidal only has in a lossy format cannot
be queued. Results show what is already in your library. Searching waits while Tidal is
rate limiting, and never pauses the download queue itself.

**Album fill.** The **More** menu on a Missing or Matches row can also queue the whole
album of the matched Tidal release. It shows the matched release (album, year, track
count from the release's full track list — which can be larger than Tidal's
`numberOfTracks` metadata on compilations — plus the disc count on a multi-disc
release, how many tracks are already in your library), a release picker when the matched
copy is a compilation or single (the studio album is the default), the track list
(grouped by disc when the release has more than one) with
what is already owned, and a cost line (≈ MB, ≈ minutes at the Tidal hourly cap). The
primary button queues the song plus the missing album tracks; "Queue song only" queues
just the song. Album tracks go through the normal resolve/verify path (FLAC only, tags
and ISRC/title/artist/duration ±5 s checked before filing) and tracks already in the
library (Navidrome ISRC, then title+artist+album) are skipped; existing tracks are never
re-downloaded. One album is one job group: `downloads` rows carry `album_group_id` and
an `album_groups` row holds the album title, artist, year and track count, so the
**Downloads** tab shows a group row ("Album · artist — title · N of M to fetch · N
already in library") with progress, Pause and Cancel for the group and its child track
rows underneath; pausing or cancelling a group stops its remaining jobs only. Queueing
an album that is already queued or downloading reuses its group and only adds tracks
that are still missing. When rows are selected on Missing a bulk bar offers **Queue
songs** and **Queue songs + albums**, showing the extra track count, size and time
before you confirm. Setup → **Albums** sets what happens when you download a single
song: **Song only**, **Ask each time** (default: the row's More panel) or **Always whole
album**; it is saved per household in the database.

**Auto.** Setup → **Auto** wires the scheduled sync to a safe automatic fetcher. With
**Auto-fetch new tracks** on (off by default), each scheduled sync mirrors the followed
playlists as before and then queues tracks that are genuinely new: only tracks first
seen after auto was switched on and never queued before, so the pre-existing backlog is
never touched. The per-sync cap (default 50, editable; 0 = no per-run cap) and Tidal's
hourly cap still apply, and the household album rule ("Always whole album") applies too.
**Pause auto** stops auto-fetching without affecting a manual queue. **Follow new Spotify
playlists automatically** flags playlists first seen on a sync as auto-followed and
lists them in the Auto card with an **Unfollow** button; nothing is ever unfollowed
automatically. The Auto panel shows the last and next sync times, what auto fetched last,
the counts of auto-queued jobs (done / queued / downloading / failed / refused) and
anything waiting (needs review, failed, not streamable) with a link to the Needs review
filter. `GET /api/auto` and `PUT /api/auto` expose the same state for scripts.

## Sign-in and first-run setup

On first start the log prints a one-time, short-lived setup token (only while no user exists). Open the UI, enter that token and create the admin account, enrol an authenticator app (TOTP, 6 digits / 30 s), and save the recovery codes shown once. After that, sign-in is password + TOTP, with a session cookie, CSRF protection and logout on the Account tab; there is no HTTP Basic auth any more. The Account tab also changes the password and resets the authenticator or recovery codes.

Spotify and Navidrome credentials can be entered in the Setup tab (stored in the database, secrets encrypted with `METAPHORA_SECRET_KEY`); environment variables still work as a default. Blank env values are ignored. If the key is lost, stored credentials simply need re-entering; the library and database are untouched. The Setup tab also edits the import filing layout, multi-disc mode, optional subfolder and Navidrome dedup, with a live path preview (the inbox/library mount paths themselves stay in the container environment).

The Setup tab has one card per download source (Tidal and Spotify): login state (logged in, not signed in, session expired, paused by you for a manual pause, rate-limited until a time only for a real throttle, or binary missing), a **Sign in** button, a format menu taken from what that source and account support (Tidal: `High — FLAC 16-bit / 44.1 kHz (CD lossless)`, or `Max — FLAC up to 24-bit / 192 kHz; CD FLAC where hi-res isn't available; never lossy`; Spotify: FLAC lossless), its token state and login controls. Tidal device-code sign-in runs inside the app: Metaphora starts `tiddl auth login`, shows the `link.tidal.com` URL and code, and polls until the session is written; if the access token expires and a refresh token is present it refreshes the session before calling it expired. The session lives only in `auth.json` under `TIDDL_PATH`; tokens are never sent to the browser or logged. Spotify uses the existing OAuth flow and shows the same card state. A separate **Download order** card holds the ordered list with enable toggles, the mode switch (ordered fallback chain or single source only) and the fallback triggers; these settings are stored in the database and override the environment variables. Tidal Max is a ceiling: hi-res FLAC where Tidal offers it, otherwise CD FLAC 16/44.1, never lossy (a track with no FLAC is refused as `no_flac`).

## Quick start

You need Docker, a recent Navidrome server (tested with 0.65) and a Spotify account.

1. **Create a Spotify app** at <https://developer.spotify.com/dashboard>. Tick *Web API*,
   and add the redirect URI from step 2. Copy the client ID.
2. **Pick the address you'll use for Metaphora.** Spotify only accepts `https://` redirect
   URIs, or `http://127.0.0.1:<port>`:
   - Behind a reverse proxy with TLS (Caddy, Traefik, Nginx Proxy Manager): set
     `METAPHORA_BASE_URL=https://metaphora.your.domain` and register
     `https://metaphora.your.domain/api/auth/spotify/callback`.
   - Without one: keep `METAPHORA_BASE_URL=http://127.0.0.1:8484` and register
     `http://127.0.0.1:8484/api/auth/spotify/callback`. After signing in, the browser lands
     on a page that won't load if Metaphora is on another machine. Copy that address into
     the box on the Setup tab. You only do this once; the refresh token is kept.
3. **Configure and start:**

   ```sh
   cp .env.example .env    # fill in Spotify and Navidrome
   docker compose up -d --build
   ```

4. Open the UI, go to **Setup**, connect Spotify, then press **Sync all now**.

**When it syncs.** Press **Sync all now** in the top bar at any time, or **Sync this
playlist** on a single playlist. Scheduled syncs are set from the "Next sync" link beside
it: off, every few hours, or at set times of day. The schedule is saved in Metaphora's
database; the environment variables below only set the starting value.

Playlists are created as the Navidrome user you configure, so that user owns them and can
edit them. Navidrome needs `EnableArtworkUpload` on (the default) for covers, or the user
must be an admin.

## Configuration

All settings are environment variables with the `METAPHORA_` prefix (or lines in `.env`).

| Variable | Default | |
|---|---|---|
| `BASE_URL` | `http://127.0.0.1:8484` | Address you open Metaphora at; builds the redirect URI |
| `SPOTIFY_CLIENT_ID` | | Your Spotify app's client ID |
| `SPOTIFY_REDIRECT_URI` | `{BASE_URL}/api/auth/spotify/callback` | Override if needed |
| `SPOTIFY_INCLUDE_LIKED` | `false` | Also sync Liked Songs as a playlist |
| `NAVIDROME_URL` | | e.g. `http://navidrome:4533` |
| `NAVIDROME_USER` / `NAVIDROME_PASSWORD` | | Playlists are owned by this user |
| `NAVIDROME_PUBLIC_PLAYLISTS` | `false` | Make synced playlists public |
| `NAVIDROME_PLAYLIST_PREFIX` | | Prefix for playlist names |
| `SYNC_INTERVAL_MINUTES` | `360` | Starting schedule: minutes between syncs, `0` for off |
| `SYNC_TIMES` | | Starting schedule as times of day instead, e.g. `03:00,18:30` |
| `TIMEZONE` | `$TZ`, else `UTC` | Time zone for daily sync times |
| `SYNC_ON_START` | `false` | Sync when the container starts |
| `FUZZY_MIN_SCORE` | `90` | Raise to be stricter |
| `INBOX_DIR` / `LIBRARY_DIR` | | Both set turns the import folder on |
| `IMPORT_SUBDIR` | | File imports under a subfolder of the library |
| `IMPORT_SETTLE_SECONDS` | `20` | How long a file must stop changing before import |
| `IMPORT_DELETE_DUPLICATES` | `false` | Delete inbox files already in the library (otherwise parked in `_duplicates`) |
| `STORE_LINKS` | Qobuz, Bandcamp, 7digital | JSON object of name to URL template with `{query}` |
| `SECRET_KEY` | generated in `/data/secret.key` | Encrypts UI-managed credentials and TOTP seeds; losing it only means re-entering credentials |
| `DOWNLOAD_ENABLED` | `true` | Master switch for downloading missing tracks |
| `DOWNLOAD_SOURCE_MODE` | `fallback` | `fallback` tries enabled sources in order; `single` allows only the first enabled source and refuses the others |
| `DOWNLOAD_SOURCES` | `tidal,spotify` | Default provider priority; unknown names ignored (DB settings override) |
| `TIDAL_ENABLED` / `DOWNLOAD_SPOTIFY_ENABLED` | `true` / `true` | Per-source enable switches (UI overrides these) |
| `TIDAL_QUALITY` | `high` | `high` = CD FLAC 16/44.1; `max` = FLAC ceiling up to 24/192 where offered, CD FLAC floor, never lossy |
| `TIDDL_PATH` | `$TIDDL_PATH`, else `{DATA_DIR}/tiddl` | tiddl config dir (`auth.json`, `config.toml`) |
| `TIDAL_COUNTRY` | session country | Override the Tidal country code |
| `TIDAL_HOURLY_CAP` | `100` | Soft cap on Tidal download attempts per hour |
| `TIDAL_GAP_SECONDS` | `5` | Minimum gap between Tidal download starts |
| `TIDAL_CONCURRENCY` | `2` | Concurrent Tidal downloads within the worker pool (`1`–`3`); the gap and hourly cap stay Tidal-wide |
| `DOWNLOAD_PROXY` | | Proxy passed to tiddl as `HTTPS_PROXY` and used for Tidal API calls |
| `LIDARR_URL` / `LIDARR_API_KEY` / `LIDARR_ROOT_FOLDER` | | Optional Lidarr hand-off |
| `DATA_DIR` | `/data` | Database location |

## Storage on Proxmox

See [docs/proxmox.md](docs/proxmox.md) for mounting the music share on the Proxmox host
and passing it to Navidrome's LXC (read-only) and to Metaphora (read-write, for imports).

## Development

```sh
uv sync                      # Python 3.12+
cd frontend && npm ci && npm run build && cd ..
uv run pytest && uv run ruff check src tests && uv run mypy
```

Try it without Spotify: `METAPHORA_SOURCE=demo` uses built-in sample playlists, and
`uv run python scripts/dev_library.py ./devdata/music` makes a sample library for a test
Navidrome. `cd frontend && npm run dev` serves the UI with hot reload against the API on
port 8484.

New sources and targets are plugins; see [docs/plugins.md](docs/plugins.md).

API docs are served at `/api/docs`.
