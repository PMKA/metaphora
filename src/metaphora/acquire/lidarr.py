"""Optional: hand missing albums to Lidarr, which then looks for them through the
indexers and download clients you've set up there.

Metaphora only adds the album to Lidarr's wanted list and asks it to search.
Experimental: Lidarr's API is not formally versioned for this use.
"""

from __future__ import annotations

from typing import Any

import httpx

from metaphora.core.http import HttpError, request
from metaphora.core.matching import artist_keys, fold


class LidarrError(HttpError):
    pass


class LidarrClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        url: str,
        api_key: str,
        root_folder: str,
        quality_profile_id: int | None = None,
        metadata_profile_id: int | None = None,
    ) -> None:
        self._http = http
        self.url = url.rstrip("/")
        self._key = api_key
        self.root_folder = root_folder
        self.quality_profile_id = quality_profile_id
        self.metadata_profile_id = metadata_profile_id

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = await request(
            self._http,
            method,
            f"{self.url}/api/v1{path}",
            headers={"X-Api-Key": self._key},
            **kwargs,
        )
        if resp.status_code >= 400:
            raise LidarrError(
                f"Lidarr {method} {path}: {resp.status_code} {resp.text[:200]}", resp.status_code
            )
        return resp.json() if resp.content else None

    async def _profiles(self) -> tuple[int, int]:
        q = self.quality_profile_id or (await self._call("GET", "/qualityprofile"))[0]["id"]
        m = self.metadata_profile_id or (await self._call("GET", "/metadataprofile"))[0]["id"]
        return int(q), int(m)

    async def want_album(self, artist: str, album: str) -> str:
        """Add the album to Lidarr's wanted list and start a search. Returns a short message."""
        results: list[dict[str, Any]] = await self._call(
            "GET", "/album/lookup", params={"term": f"{artist} {album}"}
        )
        keys = artist_keys([artist])
        wanted = fold(album)
        hit = next(
            (
                r
                for r in results
                if fold(r.get("title", "")) == wanted
                and artist_keys([(r.get("artist") or {}).get("artistName", "")]) & keys
            ),
            None,
        )
        if hit is None:
            raise LidarrError(f"Lidarr couldn't find '{album}' by {artist}.", 404)

        if hit.get("id"):
            await self._call(
                "PUT", "/album/monitor", json={"albumIds": [hit["id"]], "monitored": True}
            )
            await self._call(
                "POST", "/command", json={"name": "AlbumSearch", "albumIds": [hit["id"]]}
            )
            return f"'{hit['title']}' was already in Lidarr; it's now monitored and being searched."

        quality, metadata = await self._profiles()
        hit["monitored"] = True
        hit["addOptions"] = {"searchForNewAlbum": True}
        art = hit.setdefault("artist", {})
        art.update(
            {
                "qualityProfileId": quality,
                "metadataProfileId": metadata,
                "rootFolderPath": self.root_folder,
                "monitored": True,
                "addOptions": {"monitor": "none", "searchForMissingAlbums": False},
            }
        )
        await self._call("POST", "/album", json=hit)
        return f"Added '{hit['title']}' to Lidarr and started a search."
