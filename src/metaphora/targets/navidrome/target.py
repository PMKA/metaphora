"""Navidrome target plugin."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from metaphora.core.http import HttpError
from metaphora.core.matching import clean_title
from metaphora.core.models import LibraryTrack, SourceTrack, TargetPlaylist
from metaphora.core.plugins import PluginStatus
from metaphora.targets.navidrome.client import (
    ERR_NOT_FOUND,
    NativeClient,
    SubsonicClient,
    SubsonicError,
)

PAGE = 500


def parse_song(s: dict[str, Any]) -> LibraryTrack:
    artists = tuple(a["name"] for a in s.get("artists") or [] if a.get("name"))
    album_artists = [a["name"] for a in s.get("albumArtists") or [] if a.get("name")]
    isrc = s.get("isrc") or ()
    if isinstance(isrc, str):
        isrc = (isrc,)
    return LibraryTrack(
        target_id=str(s["id"]),
        title=s.get("title") or "",
        artist=s.get("artist") or "",
        artists=artists,
        album=s.get("album") or "",
        album_artist=s.get("displayAlbumArtist") or (album_artists[0] if album_artists else ""),
        duration_s=s.get("duration"),
        isrcs=tuple(isrc),
        path=s.get("path"),
    )


class NavidromeTarget:
    name = "navidrome"
    supports_cover_upload = True

    def __init__(
        self, http: httpx.AsyncClient, url: str, user: str, password: str, *, public: bool = False
    ) -> None:
        self.subsonic = SubsonicClient(http, url, user, password)
        self.native = NativeClient(http, url, user, password)
        self.public = public

    async def status(self) -> PluginStatus:
        try:
            body = await self.subsonic.call("ping", attempts=1)
        except (HttpError, httpx.HTTPError) as exc:
            return PluginStatus(False, str(exc))
        version = body.get("serverVersion") or body.get("version", "")
        return PluginStatus(
            True, f"{body.get('type', 'subsonic')} {version}".strip(), self.subsonic.user
        )

    async def library(self) -> AsyncIterator[LibraryTrack]:
        offset = 0
        while True:
            body = await self.subsonic.call(
                "search3",
                {
                    "query": "",
                    "artistCount": 0,
                    "albumCount": 0,
                    "songCount": PAGE,
                    "songOffset": offset,
                },
            )
            songs = (body.get("searchResult3") or {}).get("song") or []
            for s in songs:
                yield parse_song(s)
            if len(songs) < PAGE:
                return
            offset += PAGE

    async def search(self, track: SourceTrack, limit: int = 20) -> list[LibraryTrack]:
        query = f"{track.primary_artist} {clean_title(track.title)}".strip()
        body = await self.subsonic.call(
            "search3",
            {
                "query": query,
                "artistCount": 0,
                "albumCount": 0,
                "songCount": limit,
            },
        )
        return [parse_song(s) for s in (body.get("searchResult3") or {}).get("song") or []]

    async def get_playlist(self, target_id: str) -> TargetPlaylist | None:
        try:
            body = await self.subsonic.call("getPlaylist", {"id": target_id})
        except SubsonicError as exc:
            if exc.code == ERR_NOT_FOUND:
                return None
            raise
        pl = body.get("playlist") or {}
        return TargetPlaylist(
            str(pl["id"]), pl.get("name", ""), tuple(str(e["id"]) for e in pl.get("entry") or [])
        )

    async def find_own_playlist(self, name: str, marker: str) -> TargetPlaylist | None:
        body = await self.subsonic.call("getPlaylists")
        for pl in (body.get("playlists") or {}).get("playlist") or []:
            if (
                pl.get("name") == name
                and pl.get("owner") == self.subsonic.user
                and marker in (pl.get("comment") or "")
            ):
                return await self.get_playlist(str(pl["id"]))
        return None

    async def create_playlist(self, name: str, track_ids: list[str]) -> str:
        body = await self.subsonic.call("createPlaylist", {"name": name, "songId": track_ids})
        return str(body["playlist"]["id"])

    async def replace_tracks(self, target_id: str, track_ids: list[str]) -> None:
        # createPlaylist with an existing playlistId replaces all of its songs in one call.
        await self.subsonic.call("createPlaylist", {"playlistId": target_id, "songId": track_ids})

    async def update_details(self, target_id: str, *, name: str, comment: str) -> None:
        await self.subsonic.call(
            "updatePlaylist",
            {
                "playlistId": target_id,
                "name": name,
                "comment": comment,
                "public": self.public,
            },
        )

    async def set_cover(self, target_id: str, image: bytes, content_type: str) -> None:
        await self.native.upload_playlist_image(target_id, image, content_type)

    async def start_scan(self) -> None:
        await self.subsonic.call("startScan")

    async def scanning(self) -> bool:
        body = await self.subsonic.call("getScanStatus")
        return bool((body.get("scanStatus") or {}).get("scanning"))
