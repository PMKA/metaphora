# Writing a source or target

Metaphora's core only knows about the types in `metaphora/core/models.py`. A source turns a
service's playlists into `SourcePlaylist`s; a target turns `LibraryTrack`s and playlist writes
into calls on a music server. Both are found through Python entry points, so a plugin can live
in this repo or in its own package.

## Source

Implement `metaphora.core.plugins.Source`:

```python
class AppleMusicSource:
    name = "applemusic"

    async def status(self) -> PluginStatus: ...
    async def list_playlists(self) -> list[SourcePlaylistSummary]: ...
    async def get_playlist(self, summary) -> SourcePlaylist: ...
    async def fetch_cover(self, summary) -> tuple[bytes, str] | None: ...
```

Register a factory that receives a `PluginContext` (settings, a shared `httpx.AsyncClient`
with retries in `metaphora.core.http.request`, and a key-value store for tokens) and
returns the source, or `None` when it isn't configured:

```toml
[project.entry-points."metaphora.sources"]
applemusic = "metaphora_applemusic:factory"
```

Select it with `METAPHORA_SOURCE=applemusic`. Add any settings it needs to
`metaphora.config.Settings`, or read your own prefixed environment variables.

## Target

Implement `metaphora.core.plugins.Target`. `library()` should yield every track so the
matcher can build its index; `search()` is the fallback for servers that can't list
everything. Set `supports_cover_upload = False` if the server can't take covers.
`find_own_playlist()` lets a fresh database adopt playlists made earlier; it looks for
`"by Metaphora."` in the playlist comment.

## Checklist

- Map unsupported items (podcasts, local files) to `None` and count them as skipped.
- Raise on real errors. The sync engine isolates failures per playlist and records them in
  the run log.
- Add tests with `respx` mocks, like `tests/test_spotify.py` and `tests/test_navidrome.py`.
- `METAPHORA_SOURCE=demo` (`metaphora/sources/demo`) is a minimal working example.
