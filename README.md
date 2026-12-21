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

Metaphora can also download missing tracks from Spotify itself (bundled spotify-lossless binary, FLAC or lower tiers via the quality selector on the Missing tab) and drop them into the import inbox, where they are tagged, filed and slotted into their playlists automatically.

## Sign-in and first-run setup

On first start the log prints a one-time, short-lived setup token (only while no user exists). Open the UI, enter that token and create the admin account, enrol an authenticator app (TOTP, 6 digits / 30 s), and save the recovery codes shown once. After that, sign-in is password + TOTP, with a session cookie, CSRF protection and logout on the Account tab; there is no HTTP Basic auth any more. The Account tab also changes the password and resets the authenticator or recovery codes.

Spotify and Navidrome credentials can be entered in the Setup tab (stored in the database, secrets encrypted with `METAPHORA_SECRET_KEY`); environment variables still work as a default. Blank env values are ignored. If the key is lost, stored credentials simply need re-entering; the library and database are untouched. The Setup tab also edits the import filing layout, multi-disc mode, optional subfolder and Navidrome dedup, with a live path preview (the inbox/library mount paths themselves stay in the container environment).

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
