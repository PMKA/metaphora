import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx

from metaphora.sources.spotify.auth import TOKEN_URL, NotConnected, SpotifyAuth, Tokens
from metaphora.sources.spotify.source import API, SpotifySource, parse_track


class MemKV:
    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.d.get(key)

    async def set(self, key: str, value: str | None) -> None:
        if value is None:
            self.d.pop(key, None)
        else:
            self.d[key] = value


def track(tid: str, name: str, isrc: str = "USX1") -> dict:
    return {
        "type": "track",
        "id": tid,
        "name": name,
        "duration_ms": 1000,
        "artists": [{"name": "A"}, {"name": "B"}],
        "track_number": 6,
        "disc_number": 1,
        "album": {
            "name": "Al",
            "release_date": "2019-03-01",
            "total_tracks": 13,
            "artists": [{"name": "Album Artist"}],
        },
        "external_ids": {"isrc": isrc},
        "external_urls": {"spotify": f"https://x/{tid}"},
    }


@respx.mock
async def test_pkce_flow_and_refresh() -> None:
    kv = MemKV()
    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(http, kv, "cid", "http://127.0.0.1:8484/cb")
        url = await auth.begin()
        q = parse_qs(urlparse(url).query)
        assert q["code_challenge_method"] == ["S256"] and q["client_id"] == ["cid"]
        route = respx.post(TOKEN_URL).mock(
            return_value=httpx.Response(
                200, json={"access_token": "at1", "refresh_token": "rt1", "expires_in": 3600}
            )
        )
        await auth.complete("code", q["state"][0])
        sent = parse_qs(route.calls[0].request.content.decode())
        assert sent["grant_type"] == ["authorization_code"] and "code_verifier" in sent
        assert await auth.access_token() == "at1"

        # Reusing the state fails.
        with pytest.raises(NotConnected):
            await auth.complete("code", q["state"][0])

        # Expired token refreshes and keeps the old refresh token when none is returned.
        auth._cached = Tokens("old", "rt1", time.time() - 10)
        route.mock(
            return_value=httpx.Response(200, json={"access_token": "at2", "expires_in": 3600})
        )
        assert await auth.access_token() == "at2"
        assert json.loads(kv.d["spotify:tokens"])["refresh_token"] == "rt1"

        # Revoked refresh token disconnects.
        auth._cached.expires_at = 0
        route.mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
        with pytest.raises(NotConnected):
            await auth.access_token()
        assert "spotify:tokens" not in kv.d


@respx.mock
async def test_lists_playlists_and_items() -> None:
    kv = MemKV()
    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(http, kv, "cid", "x")
        auth._cached = Tokens("at", "rt", time.time() + 3600)
        await kv.set("spotify:tokens", auth._cached.to_json())
        src = SpotifySource(http, auth)
        respx.get(f"{API}/me").mock(return_value=httpx.Response(200, json={"id": "me"}))
        respx.get(f"{API}/me/playlists").mock(
            return_value=httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "p1",
                            "name": "Mine",
                            "owner": {"id": "me"},
                            "snapshot_id": "s",
                            "items": {"total": 3},
                            "images": [{"url": "https://i/1"}],
                        }
                    ],
                    "next": None,
                },
            )
        )
        page2 = f"{API}/playlists/p1/items?offset=2"
        respx.get(f"{API}/playlists/p1/items", params={"offset": "2"}).mock(
            return_value=httpx.Response(
                200, json={"items": [{"item": track("t3", "Three")}], "next": None}
            )
        )
        respx.get(f"{API}/playlists/p1/items").mock(
            return_value=httpx.Response(
                200,
                json={
                    "items": [
                        {"item": track("t1", "One")},
                        {"item": {"type": "episode", "id": "e1"}},
                        {"is_local": True, "item": {"type": "track", "id": None}},
                    ],
                    "next": page2,
                },
            )
        )
        pls = await src.list_playlists()
        assert pls[0].owned_by_user and pls[0].track_count == 3
        full = await src.get_playlist(pls[0])
        assert [t.source_id for t in full.tracks] == ["t1", "t3"]
        assert full.skipped == 2
        assert full.tracks[0].artists == ("A", "B") and full.tracks[0].isrc == "USX1"
        assert full.tracks[0].track_number == 6 and full.tracks[0].disc_number == 1
        assert full.tracks[0].album_artist == "Album Artist"
        assert full.tracks[0].album_date == "2019-03-01"
        assert full.tracks[0].album_total == 13

        respx.get(f"{API}/playlists/p1/images").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"url": "https://i/small", "width": 60, "height": 60},
                    {"url": "https://i/big", "width": 640, "height": 640},
                ],
            )
        )
        respx.get("https://i/big").mock(
            return_value=httpx.Response(
                200, content=b"JPEG", headers={"Content-Type": "image/jpeg"}
            )
        )
        assert await src.fetch_cover(pls[0]) == (b"JPEG", "image/jpeg")


def test_parse_track_keeps_release_date_precision() -> None:
    item = track("t1", "One")
    item["album"]["release_date"] = "2019"
    parsed = parse_track(item)
    assert parsed is not None
    assert parsed.album_date == "2019"
    item["album"] = {"name": "Al"}
    parsed = parse_track(item)
    assert parsed is not None
    assert parsed.album_date is None
    assert parsed.album_artist == ""
    assert parsed.album_total is None
