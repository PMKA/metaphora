"""Reads playlists from the Spotify Web API.

Uses the endpoints as they stand after Spotify's 2026 changes:
GET /me/playlists, GET /playlists/{id}/items (items[].item) and GET /playlists/{id}/images.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

from metaphora.core.http import HttpError, request, retry_after_seconds
from metaphora.core.models import SourcePlaylist, SourcePlaylistSummary, SourceTrack
from metaphora.core.plugins import PluginStatus
from metaphora.sources.spotify.auth import NotConnected, SpotifyAuth
from metaphora.sources.spotify.link import (
    EMBED_URL,
    EmbedUnavailable,
    parse_embed,
    parse_playlist_ref,
)

log = logging.getLogger(__name__)

API = "https://api.spotify.com/v1"
LIKED_ID = "spotify:liked"


class PlaylistUnavailable(RuntimeError):
    """Spotify won't return this playlist's tracks (for example some Spotify-made mixes)."""


class SpotifySource:
    name = "spotify"

    def __init__(
        self,
        http: httpx.AsyncClient,
        auth: SpotifyAuth,
        *,
        include_liked: bool = False,
        market: str | None = None,
    ) -> None:
        self._http = http
        self.auth = auth
        self.include_liked = include_liked
        self.market = market
        self._me: dict[str, Any] | None = None

    # -- HTTP -------------------------------------------------------------

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not url.startswith("http"):
            url = API + url
        for attempt in (1, 2):
            token = await self.auth.access_token()
            resp = await request(
                self._http, "GET", url, params=params, headers={"Authorization": f"Bearer {token}"}
            )
            if resp.status_code == 401 and attempt == 1:
                # Token rejected early; force a refresh and try once more.
                if self.auth._cached:
                    self.auth._cached.expires_at = 0
                continue
            if resp.status_code in (403, 404):
                raise PlaylistUnavailable(f"Spotify returned {resp.status_code} for {url}")
            if resp.status_code >= 400:
                raise HttpError(
                    f"Spotify {resp.status_code}: {resp.text[:300]}",
                    resp.status_code,
                    retry_after_seconds(resp) if resp.status_code == 429 else None,
                )
            data: dict[str, Any] = resp.json()
            return data
        raise NotConnected("Spotify keeps rejecting the sign-in. Connect again.")

    async def _paged(self, url: str, params: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        page: dict[str, Any] | None = await self._get(url, params)
        while page:
            for item in page.get("items") or []:
                if item is not None:
                    yield item
            nxt = page.get("next")
            page = await self._get(nxt) if nxt else None

    async def me(self) -> dict[str, Any]:
        if self._me is None:
            self._me = await self._get("/me")
        return self._me

    # -- Source protocol -------------------------------------------------------

    async def status(self) -> PluginStatus:
        if not await self.auth.connected():
            return PluginStatus(False, "Not connected")
        try:
            me = await self.me()
        except NotConnected as exc:
            return PluginStatus(False, str(exc))
        except (HttpError, PlaylistUnavailable) as exc:
            return PluginStatus(False, f"Spotify error: {exc}")
        return PluginStatus(True, "Connected", me.get("display_name") or me.get("id"))

    async def list_playlists(self) -> list[SourcePlaylistSummary]:
        me = await self.me()
        out: list[SourcePlaylistSummary] = []
        if self.include_liked:
            liked = await self._get("/me/tracks", {"limit": 1})
            out.append(
                SourcePlaylistSummary(
                    LIKED_ID,
                    "Liked Songs",
                    "Your liked songs on Spotify",
                    me.get("display_name", ""),
                    True,
                    int(liked.get("total", 0)),
                    None,
                    None,
                    "https://open.spotify.com/collection/tracks",
                )
            )
        async for p in self._paged("/me/playlists", {"limit": 50}):
            out.append(self._summary_from_api(p, me))
        return out

    @staticmethod
    def _summary_from_api(p: dict[str, Any], me: dict[str, Any]) -> SourcePlaylistSummary:
        owner = p.get("owner") or {}
        counts = p.get("items") or p.get("tracks") or {}
        images = p.get("images") or []
        return SourcePlaylistSummary(
            source_id=p["id"],
            name=p.get("name") or "Untitled",
            description=p.get("description") or "",
            owner=owner.get("display_name") or owner.get("id") or "",
            owned_by_user=owner.get("id") == me.get("id"),
            track_count=int(counts.get("total") or 0),
            snapshot=p.get("snapshot_id"),
            image_url=images[0]["url"] if images else None,
            url=(p.get("external_urls") or {}).get("spotify"),
        )

    async def _embed(self, playlist_id: str) -> SourcePlaylist:
        """Read a playlist from Spotify's public embed page (no sign-in)."""
        try:
            resp = await request(
                self._http, "GET", EMBED_URL.format(id=playlist_id), attempts=2, max_wait=5.0
            )
        except HttpError as exc:
            raise EmbedUnavailable(
                f"Spotify's public playlist page could not be read: {exc}"
            ) from exc
        if resp.status_code != 200:
            raise EmbedUnavailable(f"Spotify's public playlist page answered {resp.status_code}.")
        return parse_embed(resp.text, playlist_id)

    async def lookup_playlist(self, ref: str) -> SourcePlaylistSummary:
        """Summary of any playlist from a pasted link, whether or not the user follows it.

        Tries the API first (name, owner, cover, count); a playlist the API will not show
        is read from the public embed page instead. Raises InvalidPlaylistLink for text that
        is not a playlist link and PlaylistUnavailable when neither source can see it.
        """
        playlist_id = parse_playlist_ref(ref)
        me = await self.me()
        params = {"market": self.market} if self.market else None
        try:
            data = await self._get(f"/playlists/{playlist_id}", params)
            return self._summary_from_api(data, me)
        except PlaylistUnavailable:
            log.info("Spotify API would not show playlist %s; trying the public page", playlist_id)
        try:
            return (await self._embed(playlist_id)).summary
        except EmbedUnavailable as exc:
            raise PlaylistUnavailable(
                f"Spotify won't show that playlist: it may be private or removed. ({exc})"
            ) from exc

    async def get_playlist(self, summary: SourcePlaylistSummary) -> SourcePlaylist:
        try:
            return await self._get_playlist_api(summary)
        except PlaylistUnavailable:
            if summary.source_id == LIKED_ID:
                raise
            # Spotify-made playlists answer 404 on /items; their public page still lists them.
            log.info("Spotify API would not list %s; trying the public page", summary.source_id)
            try:
                embedded = await self._embed(summary.source_id)
            except EmbedUnavailable as embed_exc:
                raise PlaylistUnavailable(
                    "Spotify won't list this playlist's tracks (it may be private or removed). "
                    f"({embed_exc})"
                ) from None
            return SourcePlaylist(summary, embedded.tracks, embedded.skipped)

    async def _get_playlist_api(self, summary: SourcePlaylistSummary) -> SourcePlaylist:
        playlist = SourcePlaylist(summary)
        params: dict[str, Any] = {"limit": 50}
        if summary.source_id == LIKED_ID:
            url = "/me/tracks"
        else:
            url = f"/playlists/{summary.source_id}/items"
            params["additional_types"] = "track"
        if self.market:
            params["market"] = self.market
        async for entry in self._paged(url, params):
            item = entry.get("item") or entry.get("track")
            track = parse_track(item) if not entry.get("is_local") else None
            if track is None:
                playlist.skipped += 1
            else:
                playlist.tracks.append(track)
        return playlist

    async def fetch_cover(self, summary: SourcePlaylistSummary) -> tuple[bytes, str] | None:
        if summary.source_id == LIKED_ID:
            return None
        url: str | None = None
        try:
            data = await self._get(f"/playlists/{summary.source_id}/images")
            images: list[dict[str, Any]] = data if isinstance(data, list) else data.get("items", [])
            if images:
                url = max(images, key=lambda i: (i.get("width") or 0) * (i.get("height") or 0))[
                    "url"
                ]
        except PlaylistUnavailable:
            pass
        # A playlist found by link may only have the cover its page or lookup gave us.
        url = url or summary.image_url
        if not url:
            return None
        resp = await request(self._http, "GET", url)
        if resp.status_code != 200:
            log.warning("Could not download cover for %s: %s", summary.name, resp.status_code)
            return None
        ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
        return resp.content, ctype


def parse_track(item: dict[str, Any] | None) -> SourceTrack | None:
    """Turn a Spotify track object into a SourceTrack; None for episodes and local files."""
    if (
        not item
        or item.get("type", "track") != "track"
        or not item.get("id")
        or item.get("is_local")
    ):
        return None
    album = item.get("album") or {}
    album_artists = album.get("artists") or []
    return SourceTrack(
        source_id=item["id"],
        title=item.get("name") or "",
        artists=tuple(a.get("name", "") for a in item.get("artists") or [] if a.get("name")),
        album=album.get("name") or "",
        duration_ms=item.get("duration_ms"),
        isrc=(item.get("external_ids") or {}).get("isrc"),
        track_number=item.get("track_number"),
        disc_number=item.get("disc_number"),
        url=(item.get("external_urls") or {}).get("spotify"),
        album_artist=(album_artists[0].get("name") or "") if album_artists else "",
        album_date=album.get("release_date") or None,
        album_total=album.get("total_tracks"),
    )
