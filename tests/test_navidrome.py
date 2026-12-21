from urllib.parse import parse_qs

import httpx
import respx

from metaphora.targets.navidrome.target import NavidromeTarget

URL = "http://nd:4533"


def ok(**body: object) -> httpx.Response:
    return httpx.Response(200, json={"subsonic-response": {"status": "ok", **body}})


@respx.mock
async def test_library_paging_and_playlist_calls() -> None:
    async with httpx.AsyncClient() as http:
        t = NavidromeTarget(http, URL, "arama", "pw")
        song = {
            "id": "1",
            "title": "T",
            "artist": "A",
            "duration": 100,
            "isrc": ["X"],
            "artists": [{"name": "A"}],
        }
        route = respx.post(f"{URL}/rest/search3").mock(
            side_effect=[
                ok(searchResult3={"song": [song] * 500}),
                ok(searchResult3={"song": [song]}),
            ]
        )
        tracks = [x async for x in t.library()]
        assert len(tracks) == 501 and tracks[0].isrcs == ("X",)
        second = parse_qs(route.calls[1].request.content.decode(), keep_blank_values=True)
        assert second["songOffset"] == ["500"] and second["query"] == [""]
        assert "t" in second and "s" in second and "p" not in second  # token auth only

        create = respx.post(f"{URL}/rest/createPlaylist").mock(
            return_value=ok(playlist={"id": "pl9"})
        )
        assert await t.create_playlist("Mix", ["1", "2", "2"]) == "pl9"
        sent = parse_qs(create.calls[0].request.content.decode())
        assert sent["songId"] == ["1", "2", "2"]

        respx.post(f"{URL}/rest/getPlaylist").mock(
            return_value=httpx.Response(
                200,
                json={
                    "subsonic-response": {
                        "status": "failed",
                        "error": {"code": 70, "message": "nf"},
                    }
                },
            )
        )
        assert await t.get_playlist("gone") is None


@respx.mock
async def test_cover_upload_logs_in_and_retries_on_401() -> None:
    async with httpx.AsyncClient() as http:
        t = NavidromeTarget(http, URL, "arama", "pw")
        login = respx.post(f"{URL}/auth/login").mock(
            side_effect=[
                httpx.Response(200, json={"token": "j1"}),
                httpx.Response(200, json={"token": "j2"}),
            ]
        )
        upload = respx.post(f"{URL}/api/playlist/pl9/image").mock(
            side_effect=[httpx.Response(401), httpx.Response(200, json={"status": "ok"})]
        )
        await t.set_cover("pl9", b"\xff\xd8", "image/jpeg")
        assert login.call_count == 2
        req = upload.calls[1].request
        assert req.headers["X-ND-Authorization"] == "Bearer j2"
        assert b'name="image"' in req.content
