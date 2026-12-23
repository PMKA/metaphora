"""Tidal API client, resolver (matcher reuse) and tiddl fetcher."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx
import pytest
import respx
from mutagen.flac import FLAC

from metaphora.acquire.tags import read_tags
from metaphora.acquire.tidal import (
    TidalApi,
    TidalAuth,
    TidalFetcher,
    TidalMatch,
    TidalRateLimited,
    TidalResolver,
    TidalTrack,
    TidalUnauthorized,
    is_tidal_auth_error,
    is_tidal_rate_limit,
)
from metaphora.core.matching import MatcherConfig
from tests.tidal_helpers import (
    FakeApi,
    make_settings,
    make_tagged_flac,
    make_track,
    tidal_track,
    ttl,
    write_auth,
    write_script,
)

TIDDL_CRASH = Path(__file__).parent / "fixtures" / "tiddl_crash_no_release_date.txt"

API_V1 = "https://api.tidal.com/v1"
API_V2 = "https://openapi.tidal.com/v2"


def v1_track(track_id: int = 111, **overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": track_id,
        "title": "Fake Song",
        "duration": 200,
        "isrc": "TIDALISRC",
        "trackNumber": 2,
        "volumeNumber": 1,
        "artist": {"id": 1, "name": "Fake Artist"},
        "artists": [{"id": 1, "name": "Fake Artist"}],
        "album": {"id": 9, "title": "Album", "cover": "a1-b2-c3"},
        "audioModes": ["STEREO"],
    }
    data.update(overrides)
    return data


def v1_album(
    album_id: int = 777,
    *,
    tracks: int = 2,
    volumes: int = 1,
    **overrides: object,
) -> dict[str, object]:
    """Album detail shape from GET /v1/albums/{id} (no items key)."""
    data: dict[str, object] = {
        "id": album_id,
        "title": "Fake Album",
        "numberOfTracks": tracks,
        "numberOfVolumes": volumes,
        "releaseDate": "2020-05-01",
        "cover": "a1-b2-c3",
        "artist": {"id": 1, "name": "Fake Artist"},
        "artists": [{"id": 1, "name": "Fake Artist"}],
        "audioQuality": "LOSSLESS",
    }
    data.update(overrides)
    return data


def v1_album_item(track_id: int = 601, **overrides: object) -> dict[str, object]:
    """One entry from GET /v1/albums/{id}/items: {item: <track>, type: "track"}."""
    fields: dict[str, object] = {
        "album": {"id": 777, "title": "Fake Album", "cover": "a1-b2-c3"},
    }
    fields.update(overrides)
    return {"item": v1_track(track_id, **fields), "type": "track"}


def v1_album_items_page(
    items: list[dict[str, object]],
    *,
    offset: int = 0,
    total: int | None = None,
    limit: int = 100,
) -> dict[str, object]:
    return {
        "limit": limit,
        "offset": offset,
        "totalNumberOfItems": len(items) if total is None else total,
        "items": items,
    }


# -- API client -------------------------------------------------------------------


async def test_api_uses_v2_isrc_lookup_then_v1_track_details(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl", token="SECRET-TOKEN-XYZ")
    auth = TidalAuth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            v2 = mock.get(f"{API_V2}/tracks").mock(
                return_value=httpx.Response(200, json={"data": [{"id": "111"}]})
            )
            v1 = mock.get(f"{API_V1}/tracks/111").mock(
                return_value=httpx.Response(200, json=v1_track())
            )
            tracks = await api.by_isrc("TIDALISRC")
    assert len(tracks) == 1
    track = tracks[0]
    assert track.id == "111" and track.title == "Fake Song"
    assert track.artists == ("Fake Artist",) and track.album == "Album"
    assert track.isrc == "TIDALISRC" and track.duration_s == 200
    assert track.cover_id == "a1-b2-c3"
    assert track.audio_modes == ("STEREO",) and not track.atmos_only
    assert v2.calls[0].request.headers["authorization"] == "Bearer SECRET-TOKEN-XYZ"
    assert v2.calls[0].request.headers["accept"] == "application/vnd.api+json"
    assert v2.calls[0].request.url.params["filter[isrc]"] == "TIDALISRC"
    assert v1.calls[0].request.url.params["countryCode"] == "NZ"


async def test_api_search_maps_results_and_appends_version(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/search").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "tracks": {
                            "items": [
                                v1_track(222, title="Fake Song", version="Live"),
                                v1_track(
                                    333, title="Other", isrc="OTHER", audioModes=["DOLBY_ATMOS"]
                                ),
                            ]
                        }
                    },
                )
            )
            tracks = await api.search("Fake Song Fake Artist", limit=5)
    assert [t.id for t in tracks] == ["222", "333"]
    assert tracks[0].title == "Fake Song (Live)"
    assert tracks[0].audio_modes == ("STEREO",) and not tracks[0].atmos_only
    assert tracks[1].title == "Other"
    assert tracks[1].audio_modes == ("DOLBY_ATMOS",) and tracks[1].atmos_only


async def test_api_album_merges_items_endpoint_into_tracks(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl", token="SECRET-TOKEN-XYZ")
    auth = TidalAuth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            detail = mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=2))
            )
            items = mock.get(f"{API_V1}/albums/777/items").mock(
                return_value=httpx.Response(
                    200,
                    json=v1_album_items_page(
                        [
                            v1_album_item(602, title="First Song", trackNumber=1),
                            v1_album_item(
                                603,
                                title="Second Song",
                                version="Live",
                                trackNumber=2,
                                isrc="TIDALISRC2",
                            ),
                        ]
                    ),
                )
            )
            album = await api.album("777")
    assert album is not None
    assert album.id == "777"
    assert album.title == "Fake Album"
    assert album.artist == "Fake Artist" and album.album_artist == "Fake Artist"
    assert album.year == "2020" and album.cover_id == "a1-b2-c3"
    assert album.track_total == 2 and len(album.tracks) == 2 and album.disc_total == 1
    first, second = album.tracks
    assert first.id == "602" and first.title == "First Song"
    assert first.artists == ("Fake Artist",) and first.artist == "Fake Artist"
    assert first.album == "Fake Album" and first.album_artist == "Fake Artist"
    assert first.album_id == "777" and first.cover_id == "a1-b2-c3"
    assert first.track_number == 1 and first.disc_number == 1
    assert first.album_date == "2020-05-01" and first.album_total == 2
    assert first.duration_s == 200 and first.isrc == "TIDALISRC"
    assert first.audio_modes == ("STEREO",)
    assert second.title == "Second Song (Live)" and second.isrc == "TIDALISRC2"
    assert detail.calls[0].request.url.params["countryCode"] == "NZ"
    request = items.calls[0].request
    assert request.headers["authorization"] == "Bearer SECRET-TOKEN-XYZ"
    assert request.url.params["countryCode"] == "NZ"
    assert request.url.params["limit"] == "100"
    assert request.url.params["offset"] == "0"


async def test_api_album_uses_release_artist_for_album_artist(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    detail = v1_album(
        777,
        tracks=1,
        artist={"id": 2, "name": "Various Artists"},
        artists=[{"id": 2, "name": "Various Artists"}],
    )
    page = v1_album_items_page(
        [
            v1_album_item(
                901,
                title="Song",
                artist={"id": 3, "name": "Track Artist"},
                artists=[{"id": 3, "name": "Track Artist"}],
            )
        ]
    )
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(return_value=httpx.Response(200, json=detail))
            mock.get(f"{API_V1}/albums/777/items").mock(return_value=httpx.Response(200, json=page))
            album = await api.album("777")
    assert album is not None and album.artist == "Various Artists"
    assert len(album.tracks) == 1
    track = album.tracks[0]
    assert track.artists == ("Track Artist",)
    assert track.album_artist == "Various Artists"


async def test_api_album_skips_items_that_are_not_tracks(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    page = v1_album_items_page(
        [
            v1_album_item(801, title="Song", trackNumber=1),
            {"item": v1_track(802, title="Video"), "type": "video"},
        ]
    )
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=1))
            )
            mock.get(f"{API_V1}/albums/777/items").mock(return_value=httpx.Response(200, json=page))
            album = await api.album("777")
    assert album is not None
    assert len(album.tracks) == 1 and album.track_total == 1
    assert [t.id for t in album.tracks] == ["801"]


async def test_api_album_paginates_items_past_one_hundred(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    first_page = [v1_album_item(1000 + i, title=f"Track {i}", trackNumber=i) for i in range(100)]
    second_page = [
        v1_album_item(1100 + i, title=f"Track {100 + i}", trackNumber=100 + i) for i in range(50)
    ]
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=150))
            )
            items = mock.get(f"{API_V1}/albums/777/items").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        json=v1_album_items_page(first_page, offset=0, total=150),
                    ),
                    httpx.Response(
                        200,
                        json=v1_album_items_page(second_page, offset=100, total=150),
                    ),
                ]
            )
            album = await api.album("777")
    assert album is not None
    assert album.track_total == 150 and len(album.tracks) == 150
    assert album.tracks[0].id == "1000" and album.tracks[99].id == "1099"
    assert album.tracks[100].id == "1100" and album.tracks[-1].id == "1149"
    assert album.tracks[-1].track_number == 149
    offsets = [c.request.url.params["offset"] for c in items.calls]
    limits = [c.request.url.params["limit"] for c in items.calls]
    assert offsets == ["0", "100"] and limits == ["100", "100"]


async def test_api_album_keeps_multi_disc_track_numbers(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    items = [
        v1_album_item(701, title="Disc One One", trackNumber=1, volumeNumber=1),
        v1_album_item(702, title="Disc One Two", trackNumber=2, volumeNumber=1),
        v1_album_item(703, title="Disc Two One", trackNumber=1, volumeNumber=2),
        v1_album_item(704, title="Disc Two Two", trackNumber=2, volumeNumber=2),
    ]
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=4, volumes=2))
            )
            mock.get(f"{API_V1}/albums/777/items").mock(
                return_value=httpx.Response(200, json=v1_album_items_page(items))
            )
            album = await api.album("777")
    assert album is not None
    assert album.track_total == 4 and len(album.tracks) == 4
    assert album.disc_total == 2
    assert [(t.disc_number, t.track_number) for t in album.tracks] == [
        (1, 1),
        (1, 2),
        (2, 1),
        (2, 2),
    ]
    assert [t.album_total for t in album.tracks] == [4, 4, 4, 4]


async def test_api_album_uses_items_total_when_number_of_tracks_under_counts(
    tmp_path: Path,
) -> None:
    """numberOfTracks/numberOfVolumes can be smaller than the real item list."""
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    items = [
        v1_album_item(711, title="One", trackNumber=1, volumeNumber=1),
        v1_album_item(712, title="Two", trackNumber=2, volumeNumber=1),
        v1_album_item(713, title="Three", trackNumber=1, volumeNumber=2),
        v1_album_item(714, title="Four", trackNumber=2, volumeNumber=2),
    ]
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=2, volumes=1))
            )
            mock.get(f"{API_V1}/albums/777/items").mock(
                return_value=httpx.Response(200, json=v1_album_items_page(items))
            )
            album = await api.album("777")
    assert album is not None
    assert len(album.tracks) == 4
    assert album.track_total == 4
    assert album.disc_total == 2
    assert [t.album_total for t in album.tracks] == [4, 4, 4, 4]


async def test_api_album_falls_back_to_metadata_counts_when_items_unavailable(
    tmp_path: Path,
) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=3, volumes=2))
            )
            mock.get(f"{API_V1}/albums/777/items").mock(
                return_value=httpx.Response(404, json={"status": 404})
            )
            album = await api.album("777")
    assert album is not None
    assert album.tracks == ()
    assert album.track_total == 3
    assert album.disc_total == 2


async def test_api_album_disc_total_counts_distinct_discs(tmp_path: Path) -> None:
    """A gap in volumeNumber does not invent discs: discs 1 and 3 are two discs."""
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    items = [
        v1_album_item(721, title="One", trackNumber=1, volumeNumber=1),
        v1_album_item(722, title="Two", trackNumber=1, volumeNumber=3),
    ]
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/777").mock(
                return_value=httpx.Response(200, json=v1_album(777, tracks=2, volumes=3))
            )
            mock.get(f"{API_V1}/albums/777/items").mock(
                return_value=httpx.Response(200, json=v1_album_items_page(items))
            )
            album = await api.album("777")
    assert album is not None
    assert album.track_total == 2
    assert album.disc_total == 2


async def test_api_album_returns_none_when_album_is_missing(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/albums/404").mock(
                return_value=httpx.Response(404, json={"status": 404})
            )
            album = await api.album("404")
    assert album is None


async def test_api_429_and_401_classification(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    auth = TidalAuth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/search").mock(return_value=httpx.Response(429, text="slow down"))
            with pytest.raises(TidalRateLimited):
                await api.search("x")
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V1}/search").mock(return_value=httpx.Response(401, text="expired"))
            with pytest.raises(TidalUnauthorized):
                await api.search("x")


async def test_api_refreshes_expired_token_with_tiddl(tmp_path: Path) -> None:
    tiddl_dir = tmp_path / "tiddl"
    write_auth(tiddl_dir, token="OLD", expires_at=ttl(-10), refresh_token="R1")
    script = write_script(
        tmp_path / "tiddl-bin",
        'printf \'{"token":"NEW","refresh_token":"R2","expires_at":%s,'
        '"user_id":"12345","country_code":"NZ"}\' "$(( $(date +%s) + 3600 ))" '
        '> "$TIDDL_PATH/auth.json"\n',
    )
    auth = TidalAuth(tiddl_dir)
    assert auth.state().status == "expired"
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http, bin_path=lambda: script, tiddl_dir=tiddl_dir)
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{API_V1}/search").mock(
                return_value=httpx.Response(200, json={"tracks": {"items": []}})
            )
            await api.search("x")
    assert route.calls[0].request.headers["authorization"] == "Bearer NEW"
    assert auth.state().status == "signed_in"


async def test_api_refreshes_forced_after_401(tmp_path: Path) -> None:
    tiddl_dir = tmp_path / "tiddl"
    write_auth(tiddl_dir, token="OLD", expires_at=ttl(3600), refresh_token="R1")
    script = write_script(
        tmp_path / "tiddl-bin",
        'printf \'{"token":"REFRESHED","refresh_token":"R2","expires_at":%s,'
        '"user_id":"12345","country_code":"NZ"}\' "$(( $(date +%s) + 3600 ))" '
        '> "$TIDDL_PATH/auth.json"\n',
    )
    auth = TidalAuth(tiddl_dir)
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http, bin_path=lambda: script, tiddl_dir=tiddl_dir)
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{API_V1}/search").mock(
                side_effect=[
                    httpx.Response(401, text="unauthorized"),
                    httpx.Response(200, json={"tracks": {"items": []}}),
                ]
            )
            await api.search("x")
    assert [c.request.headers["authorization"] for c in route.calls] == [
        "Bearer OLD",
        "Bearer REFRESHED",
    ]


async def test_api_token_never_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    write_auth(tmp_path / "tiddl", token="SUPERSECRET-TOKEN-9")
    auth = TidalAuth(tmp_path / "tiddl")
    caplog.set_level(logging.DEBUG)
    assert auth.state().status == "signed_in"
    async with httpx.AsyncClient() as http:
        api = TidalApi(auth, http)
        with respx.mock() as mock:
            mock.get(f"{API_V1}/search").mock(return_value=httpx.Response(401, text="no"))
            with pytest.raises(TidalUnauthorized):
                await api.search("x")
    assert "SUPERSECRET-TOKEN-9" not in caplog.text


def test_error_classifiers() -> None:
    assert is_tidal_rate_limit("API Error: Too many requests, 429/0")
    assert is_tidal_rate_limit("API Error: Abuse detected, 403/0 (track/1)")
    assert not is_tidal_rate_limit("Auth Token is missing. Use `tiddl auth login`")
    assert is_tidal_auth_error("Auth Token is missing. Use `tiddl auth login`")
    assert is_tidal_auth_error("401 Unauthorized")


def test_crash_traceback_is_not_a_rate_limit() -> None:
    # Real tiddl 3.4.4 output for a track without a release date: the traceback
    # prints source line 429 of tiddl's own code.
    text = TIDDL_CRASH.read_text(encoding="utf-8")
    assert re.search(r"\b429\b", text)
    assert not is_tidal_rate_limit(text)
    assert not is_tidal_auth_error(text)


@pytest.mark.parametrize(
    "line",
    [
        "│   429 │   │   template=TEMPLATE or │",
        "│ ❱ 403 │   │   retry_after = backoff(rate_limit) │",
        '│   401 │   raise ApiError("API Error: Too many requests, 429/0") │',
        '  File "client.py", line 429, in backoff',
        "Error: Invalid isoformat string: 'None' (track/429)",
        "ValueError: 403 is not a valid backoff",
        "Downloaded Too Many Requests  16-bit, 44.1 kHz",
        "Error Too Many Requests - Asset is not ready for playback",
        "API Error: Track not found, 404/429 (track/429)",
        "API Error: Not allowed for this track, 403/0 (track/1)",
    ],
)
def test_incidental_numbers_and_words_are_not_a_rate_limit(line: str) -> None:
    assert not is_tidal_rate_limit(f"Auth token expires in 0d 2h 46m\n{line}\nTotal downloads: 0")


@pytest.mark.parametrize(
    "line",
    [
        "API Error: Too many requests, 429/0 (track/1)",
        "ApiError: Slow down, 429/0",
        # The token refresh itself was throttled.
        "Error: 429 Client Error: Too Many Requests for url: "
        "https://auth.tidal.com/v1/oauth2/token (track/1)",
        # tiddl reports a refused stream request without its status and exits 0.
        "Error Fake Song - Too many requests",
        "Error Fake - Song - Abuse detected",
        # An edge block page instead of an answer about the track.
        "API Error: Response body does not contain valid json., 403/0 (track/1)",
    ],
)
def test_statuses_reported_by_tiddl_are_a_rate_limit(line: str) -> None:
    assert is_tidal_rate_limit(f"Auth token expires in 0d 2h 46m\n{line}\nTotal downloads: 0")


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("│    84 │   if res.status_code == 401: refresh_token() │", False),
        ("Downloaded Unauthorized  16-bit, 44.1 kHz", False),
        ("Error Unauthorized - Asset is not ready for playback", False),
        ("Can't stream Unauthorized (1)", False),
        ("Error: [Errno 2] No such file: '/x/A - Unauthorized.flac' (track/1)", False),
        ("FileNotFoundError: [Errno 2] No such file: '/x/Refresh Token.flac'", False),
        ("Exists A - Authentication", False),
        ("KeyError: 401", False),
        ("AssertionError: Refresh Token is missing. Use `tiddl auth login`", True),
        # What tiddl prints when Tidal refuses the token refresh.
        ("Error: 400 Client Error:  for url: https://auth.tidal.com/v1/oauth2/token", True),
        ("Error: 503 Server Error:  for url: https://auth.tidal.com/v1/oauth2/token", False),
        ("Error: 429 Client Error:  for url: https://auth.tidal.com/v1/oauth2/token", False),
        ("API Error: The token has expired, 401/11003 (track/1)", True),
        ("Error Fake Song - The token has expired", True),
    ],
)
def test_auth_error_needs_a_tiddl_message(line: str, expected: bool) -> None:
    assert is_tidal_auth_error(line) is expected


# -- resolver (matcher reuse) -------------------------------------------------------


async def test_resolver_isrc_hit_within_duration() -> None:
    track = make_track(isrc="ABC123", duration_ms=200_000)
    api = FakeApi(
        by_isrc={"ABC123": [tidal_track("111", isrc="ABC123", duration_s=200)]},
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert (out.match.provider_id, out.match.method, out.match.score) == ("111", "isrc", 100.0)


async def test_resolver_isrc_lookup_error_falls_through_to_search() -> None:
    from metaphora.acquire.tidal import TidalError

    class BadIsrcApi(FakeApi):
        async def by_isrc(self, isrc: str) -> list[TidalTrack]:
            raise TidalError("bad request", status=400)

    track = make_track(isrc="BAD-ISRC", title="Fake Song", duration_ms=200_000)
    api = BadIsrcApi(default_search=[tidal_track("222", title="Fake Song", duration_s=200)])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None and out.match.provider_id == "222"


async def test_resolver_isrc_duration_mismatch_falls_through_to_no_match() -> None:
    track = make_track(isrc="ABC123", duration_ms=200_000, title="Fake Song")
    api = FakeApi(
        by_isrc={"ABC123": [tidal_track("111", isrc="ABC123", duration_s=230)]},
        default_search=[tidal_track("222", duration_s=230, isrc="OTHER")],
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match"
    assert "different length" in out.reason
    assert [(r.track.id, r.reason) for r in out.rejected] == [
        ("111", "isrc_length_conflict"),
        ("222", "different length"),
    ]
    assert out.rejected[0].detail == "Tidal 230s vs Spotify 200.0s (+30.0s)"


async def test_resolver_refuses_isrc_length_conflict_coming_back_from_search() -> None:
    # The search fallback returns the same ISRC hit; the matcher's ISRC step must
    # not re-accept it after the ISRC lookup already refused it for length.
    track = make_track(
        isrc="GBGLW0500037", title="Wandering Eye", artists=["Fake Artist"], duration_ms=305_000
    )
    bad = tidal_track("395895944", title="Wandering Eye", isrc="GBGLW0500037", duration_s=590)
    api = FakeApi(by_isrc={"GBGLW0500037": [bad]}, default_search=[bad])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and out.match is None
    assert out.reason == "only ISRC-length-conflicting Tidal candidates"
    assert [(r.track.id, r.reason) for r in out.rejected] == [("395895944", "isrc_length_conflict")]
    assert api.calls == ["isrc:GBGLW0500037", "search:Wandering Eye Fake Artist"]


async def test_resolver_refuses_when_isrc_conflict_and_length_conflict_candidates_remain() -> None:
    track = make_track(isrc="ABC123", title="Fake Song", duration_ms=200_000)
    wrong_title = tidal_track("111", title="Other Song", isrc="ABC123", duration_s=200)
    wrong_length = tidal_track("112", title="Fake Song", isrc="ABC123", duration_s=230)
    api = FakeApi(
        by_isrc={"ABC123": [wrong_title, wrong_length]},
        default_search=[wrong_title, wrong_length],
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and out.match is None
    assert out.reason == "only ISRC-conflicting or length-conflicting Tidal candidates"
    assert [(r.track.id, r.reason) for r in out.rejected] == [
        ("111", "isrc_conflict"),
        ("112", "isrc_length_conflict"),
    ]


async def test_resolver_isrc_length_conflict_falls_through_to_matching_version() -> None:
    track = make_track(
        isrc="USCH38400020",
        title="Love Is A Battlefield",
        artists=["Fake Artist"],
        duration_ms=247_000,
        album="Album",
    )
    bad = tidal_track(
        "1395047",
        title="Love Is A Battlefield",
        isrc="USCH38400020",
        duration_s=323,
        album="Other Album",
    )
    good = tidal_track(
        "254869243",
        title="Love Is A Battlefield",
        isrc="OTHERISRC",
        duration_s=249,
        album="Album",
    )
    api = FakeApi(by_isrc={"USCH38400020": [bad]}, default_search=[bad, good])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert (out.match.provider_id, out.match.method) == ("254869243", "exact")
    assert [(r.track.id, r.reason) for r in out.rejected] == [("1395047", "isrc_length_conflict")]


@pytest.mark.parametrize(
    ("tidal_duration_s", "matched"),
    [(203, True), (204, False)],
)
async def test_resolver_isrc_length_tolerance_is_three_seconds(
    tidal_duration_s: int, matched: bool
) -> None:
    track = make_track(isrc="ABC123", duration_ms=200_000, title="Fake Song")
    hit = tidal_track("111", isrc="ABC123", duration_s=tidal_duration_s)
    api = FakeApi(by_isrc={"ABC123": [hit]}, default_search=[hit])
    out = await TidalResolver(api).resolve(track)
    if matched:
        assert out.status == "matched" and out.match is not None
        assert out.match.provider_id == "111"
    else:
        assert out.status == "no_match" and out.match is None
        assert [(r.track.id, r.reason) for r in out.rejected] == [("111", "isrc_length_conflict")]


# The r28 dense dry-resolve rows where an identical ISRC came back with a Tidal
# duration more than 5 s away from Spotify's. Fake Tidal with one same-ISRC hit
# (returned by both lookup and search); every one must refuse, not match.
ISRC_LENGTH_OUTLIERS = [
    ("Wandering Eye", "GBGLW0500037", 305_000, 590),
    ("Another Planet - Bruno's VIP Mix", "USUYG1498307", 348_750, 204),
    ("Love Is A Battlefield", "USCH38400020", 247_026, 323),
    ("Would I Lie To You?", "USCA29200183", 204_386, 277),
    ("Clock Ticker", "USLD91740204", 171_412, 236),
    ("Fifteen - Oxford Remix", "GB2LD0901382", 318_626, 353),
    ("Rivers Of Babylon", "DED167800019", 256_626, 224),
    ("D.A.N.C.E.", "FR0NT0700420", 209_986, 242),
    ("MMMBop", "USMR19786791", 237_453, 267),
    (
        "It Only Happens - (Duet With Doug Williams) [Live]",
        "AUMU07900069",
        280_746,
        259,
    ),
    ("December, 1963 (Oh What a Night!)", "USRH10175221", 197_146, 212),
    (
        "Ragga Bomb (with Ragga Twins) - Skrillex & Zomboy Remix",
        "USAT21404402",
        230_395,
        243,
    ),
    ("The raft", "NZDP00900004", 421_666, 433),
    ("I'm Real - Murder Remix", "USSM10106881", 262_133, 252),
    ("Gentle White Noise - Seamless", "SEXGF2200666", 173_500, 164),
    ("Bad and Boujee (feat. Lil Uzi Vert)", "QMCE31600796", 334_466, 343),
    ("Sober", "AUXN21507296", 194_664, 202),
    ("Paradise", "QT3F22407227", 129_516, 123),
    ("Lumberjack", "UKK761800701", 291_235, 285),
]


@pytest.mark.parametrize(
    ("title", "isrc", "duration_ms", "tidal_duration_s"),
    ISRC_LENGTH_OUTLIERS,
)
async def test_resolver_refuses_isrc_length_outliers(
    title: str, isrc: str, duration_ms: int, tidal_duration_s: int
) -> None:
    track = make_track(isrc=isrc, title=title, duration_ms=duration_ms)
    hit = tidal_track("9001", title=title, isrc=isrc, duration_s=tidal_duration_s)
    api = FakeApi(by_isrc={isrc: [hit]}, default_search=[hit])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and out.match is None
    assert out.reason == "only ISRC-length-conflicting Tidal candidates"
    assert [(r.track.id, r.reason) for r in out.rejected] == [("9001", "isrc_length_conflict")]


async def test_resolver_rejects_isrc_hit_with_different_title_and_falls_through() -> None:
    # An ISRC collision: Tidal has an unrelated track under the same code.
    track = make_track(
        isrc="COLLIDE01", title="The Bench", artists=["Fake Artist"], duration_ms=200_000
    )
    api = FakeApi(
        by_isrc={
            "COLLIDE01": [
                tidal_track(
                    "3713",
                    title="One Dollar Wednesdays",
                    artists=("Fake Artist",),
                    isrc="COLLIDE01",
                    duration_s=200,
                )
            ]
        },
        default_search=[
            tidal_track(
                "555", title="The Bench", artists=("Fake Artist",), isrc="OTHERISRC", duration_s=200
            )
        ],
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert (out.match.provider_id, out.match.method) == ("555", "exact")
    assert [(r.track.id, r.reason, r.detail) for r in out.rejected] == [
        ("3713", "isrc_conflict", "different title")
    ]
    assert api.calls == ["isrc:COLLIDE01", "search:The Bench Fake Artist"]


async def test_resolver_isrc_collision_is_never_matched_without_alternative() -> None:
    track = make_track(
        isrc="COLLIDE01", title="The Bench", artists=["Fake Artist"], duration_ms=200_000
    )
    api = FakeApi(
        by_isrc={
            "COLLIDE01": [
                tidal_track(
                    "3713",
                    title="One Dollar Wednesdays",
                    artists=("Fake Artist",),
                    isrc="COLLIDE01",
                    duration_s=200,
                )
            ]
        }
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "not_found" and out.match is None
    assert [(r.track.id, r.reason) for r in out.rejected] == [("3713", "isrc_conflict")]


async def test_resolver_search_cannot_reaccept_the_colliding_isrc_track() -> None:
    track = make_track(
        isrc="COLLIDE01", title="The Bench", artists=["Fake Artist"], duration_ms=200_000
    )
    colliding = tidal_track(
        "3713",
        title="One Dollar Wednesdays",
        artists=("Fake Artist",),
        isrc="COLLIDE01",
        duration_s=200,
    )
    api = FakeApi(
        by_isrc={"COLLIDE01": [colliding]},
        default_search=[
            colliding,
            tidal_track(
                "555", title="The Bench", artists=("Fake Artist",), isrc="OTHERISRC", duration_s=200
            ),
        ],
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert out.match.provider_id == "555"
    assert [(r.track.id, r.reason) for r in out.rejected] == [("3713", "isrc_conflict")]


async def test_resolver_refuses_when_search_only_returns_the_colliding_track() -> None:
    track = make_track(
        isrc="COLLIDE01", title="The Bench", artists=["Fake Artist"], duration_ms=200_000
    )
    colliding = tidal_track(
        "3713",
        title="One Dollar Wednesdays",
        artists=("Fake Artist",),
        isrc="COLLIDE01",
        duration_s=200,
    )
    api = FakeApi(by_isrc={"COLLIDE01": [colliding]}, default_search=[colliding])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and out.match is None
    assert "ISRC-conflicting" in out.reason
    assert [(r.track.id, r.reason) for r in out.rejected] == [("3713", "isrc_conflict")]


@pytest.mark.parametrize(
    ("src_title", "src_artists", "tidal_title", "tidal_artists"),
    [
        ("Tears (with Guest)", ("Fake Artist", "Guest"), "Tears", ("Fake Artist",)),
        (
            "Finesse",
            ("Fake Artist", "Guest", "Other"),
            "Finesse (feat. Guest, Other)",
            ("Fake Artist", "Guest", "Other"),
        ),
        ("Focus (feat. Guest)", ("Fake Artist", "Guest"), "Focus", ("Fake Artist",)),
    ],
)
async def test_resolver_accepts_isrc_hit_with_matching_title_variant(
    src_title: str,
    src_artists: tuple[str, ...],
    tidal_title: str,
    tidal_artists: tuple[str, ...],
) -> None:
    track = make_track(
        isrc="ABC123", title=src_title, artists=list(src_artists), duration_ms=200_000
    )
    api = FakeApi(
        by_isrc={
            "ABC123": [
                tidal_track(
                    "111",
                    title=tidal_title,
                    artists=tidal_artists,
                    isrc="ABC123",
                    duration_s=200,
                )
            ]
        }
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert (out.match.provider_id, out.match.method) == ("111", "isrc")
    assert out.rejected == ()


async def test_resolver_rejects_isrc_hit_from_different_artist() -> None:
    track = make_track(
        isrc="ABC123", title="Fake Song", artists=["Fake Artist"], duration_ms=200_000
    )
    api = FakeApi(
        by_isrc={
            "ABC123": [
                tidal_track(
                    "111",
                    title="Fake Song",
                    artists=("Someone Else",),
                    isrc="ABC123",
                    duration_s=200,
                )
            ]
        }
    )
    out = await TidalResolver(api).resolve(track)
    assert api.calls[:2] == ["isrc:ABC123", "search:Fake Song Fake Artist"]
    assert out.status == "not_found" and out.match is None
    assert [(r.track.id, r.reason, r.detail) for r in out.rejected] == [
        ("111", "isrc_conflict", "different artist")
    ]


async def test_resolver_rejects_isrc_hit_of_different_version() -> None:
    track = make_track(
        isrc="ABC123", title="Fake Song", artists=["Fake Artist"], duration_ms=200_000
    )
    api = FakeApi(
        by_isrc={
            "ABC123": [
                tidal_track(
                    "111",
                    title="Fake Song (Live)",
                    artists=("Fake Artist",),
                    isrc="ABC123",
                    duration_s=200,
                )
            ]
        }
    )
    out = await TidalResolver(api).resolve(track)
    assert api.calls[:2] == ["isrc:ABC123", "search:Fake Song Fake Artist"]
    assert out.status == "not_found" and out.match is None
    assert [(r.track.id, r.reason, r.detail) for r in out.rejected] == [
        ("111", "isrc_conflict", "different version")
    ]


async def test_resolver_skips_atmos_only_search_candidate_and_picks_next() -> None:
    track = make_track(isrc=None, title="Fake Song", duration_ms=200_000, album="Album")
    api = FakeApi(
        default_search=[
            # Would win the exact match (same album) if it were not Atmos-only.
            tidal_track(
                "237983578",
                title="Fake Song",
                duration_s=200,
                isrc="ATMOSISRC",
                audio_modes=("DOLBY_ATMOS",),
            ),
            tidal_track(
                "63648317",
                title="Fake Song",
                album="Other Album",
                duration_s=200,
                isrc="STEREOISRC",
                audio_modes=("STEREO",),
            ),
        ]
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert out.match.provider_id == "63648317"
    assert out.match.method == "exact"
    assert [(r.track.id, r.reason) for r in out.rejected] == [("237983578", "atmos_only")]


async def test_resolver_skips_atmos_only_isrc_hit_and_finds_normal_candidate() -> None:
    track = make_track(
        isrc="ABC123", title="Fake Song", artists=["Fake Artist"], duration_ms=200_000
    )
    api = FakeApi(
        by_isrc={
            "ABC123": [
                tidal_track(
                    "237983578",
                    title="Fake Song",
                    isrc="ABC123",
                    duration_s=200,
                    audio_modes=("DOLBY_ATMOS",),
                )
            ]
        },
        default_search=[
            tidal_track(
                "63648317",
                title="Fake Song",
                isrc="ABC123",
                duration_s=200,
                audio_modes=("STEREO",),
            )
        ],
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert out.match.provider_id == "63648317"
    assert [(r.track.id, r.reason) for r in out.rejected] == [("237983578", "atmos_only")]
    assert api.calls == ["isrc:ABC123", "search:Fake Song Fake Artist"]


async def test_resolver_refuses_when_only_atmos_candidates_exist() -> None:
    track = make_track(
        isrc="ABC123", title="Fake Song", artists=["Fake Artist"], duration_ms=200_000
    )
    atmos = tidal_track(
        "237983578",
        title="Fake Song",
        isrc="ABC123",
        duration_s=200,
        audio_modes=("DOLBY_ATMOS",),
    )
    api = FakeApi(by_isrc={"ABC123": [atmos]}, default_search=[atmos])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and out.match is None
    assert "Dolby Atmos" in out.reason
    assert [(r.track.id, r.reason) for r in out.rejected] == [("237983578", "atmos_only")]


async def test_resolver_keeps_candidate_with_stereo_and_atmos_modes() -> None:
    track = make_track(isrc=None, title="Fake Song", duration_ms=200_000)
    api = FakeApi(
        default_search=[
            tidal_track(
                "7001", title="Fake Song", duration_s=200, audio_modes=("STEREO", "DOLBY_ATMOS")
            )
        ]
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert out.match.provider_id == "7001"
    assert out.rejected == ()


async def test_resolver_exact_hit() -> None:
    track = make_track(isrc=None, title="Fake Song", duration_ms=200_000)
    api = FakeApi(default_search=[tidal_track("222", title="Fake Song", duration_s=200)])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert out.match.provider_id == "222" and out.match.method == "exact"


async def test_resolver_fuzzy_hit() -> None:
    track = make_track(isrc=None, title="Colour of the Night", duration_ms=200_000, album="Album")
    candidate = tidal_track("333", title="Color of the Night", duration_s=200, isrc="TID333")
    api = FakeApi(default_search=[candidate])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "matched" and out.match is not None
    assert out.match.provider_id == "333" and out.match.method == "fuzzy"
    assert out.match.score >= 90


async def test_resolver_refuses_live_version_cross_match() -> None:
    track = make_track(isrc=None, title="Fake Song (Live)", duration_ms=200_000)
    api = FakeApi(default_search=[tidal_track("444", title="Fake Song", duration_s=200)])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match"
    assert "different version" in out.reason


async def test_resolver_refuses_duration_mismatch_and_records_reason() -> None:
    track = make_track(isrc=None, title="Fake Song", duration_ms=200_000)
    api = FakeApi(default_search=[tidal_track("555", title="Fake Song", duration_s=230)])
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and "different length" in out.reason


async def test_resolver_refuses_ambiguous_candidates() -> None:
    track = make_track(
        isrc=None,
        title="Electric Feel",
        artists=["MGMT"],
        album="Oracular Spectacular",
        duration_ms=228_000,
    )
    api = FakeApi(
        default_search=[
            tidal_track(
                "601",
                title="Electric Feels",
                artists=("MGMT",),
                album="Oracular Spectacular",
                duration_s=228,
                isrc="I1",
            ),
            tidal_track(
                "602",
                title="Electric Eels",
                artists=("MGMT",),
                album="Oracular Spectacular",
                duration_s=228,
                isrc="I2",
            ),
        ]
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and "two close candidates" in out.reason
    assert [r.reason for r in out.rejected] == ["ambiguous", "ambiguous"]


async def test_resolver_refusal_records_rejected_candidates_with_reasons() -> None:
    track = make_track(isrc=None, title="Fake Song", artists=["Fake Artist"], duration_ms=200_000)
    api = FakeApi(
        default_search=[
            tidal_track("801", title="Fake Song", artists=("Other Artist",), isrc="I1"),
            tidal_track("802", title="Fake Song (Live)", artists=("Fake Artist",), isrc="I2"),
        ]
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match" and out.reason in {"different artist", "different version"}
    assert {r.track.id: (r.track.title, r.track.artist, r.reason) for r in out.rejected} == {
        "801": ("Fake Song", "Other Artist", "different artist"),
        "802": ("Fake Song (Live)", "Fake Artist", "different version"),
    }


async def test_resolver_refuses_low_score_candidates_with_reason() -> None:
    track = make_track(
        isrc=None, title="Colour of the Night", artists=["Fake Artist"], duration_ms=200_000
    )
    api = FakeApi(
        default_search=[
            tidal_track("803", title="Colour of the Dawn", artists=("Fake Artist",), duration_s=200)
        ]
    )
    out = await TidalResolver(api).resolve(track)
    assert out.status == "no_match"
    assert [(r.track.id, r.reason) for r in out.rejected] == [("803", "score too low")]


async def test_resolver_not_found_when_no_candidates() -> None:
    track = make_track(isrc=None, title="Nothing Here", artists=["Nobody"])
    out = await TidalResolver(FakeApi()).resolve(track)
    assert out.status == "not_found"
    assert "No Tidal search results" in out.reason


async def test_resolver_refuses_tracks_already_in_library() -> None:
    called = False

    async def has(_track: object) -> bool:
        nonlocal called
        called = True
        return True

    track = make_track(isrc=None)
    api = FakeApi(default_search=[tidal_track("700", title="Fake Song", duration_s=0)])
    out = await TidalResolver(
        api,
        MatcherConfig(fuzzy_min_score=90.0),
        library_has=has,  # type: ignore[arg-type]
    ).resolve(track)
    assert out.status == "already_in_library" and called
    assert api.calls == []


# -- fetcher (fake tiddl script) ----------------------------------------------------


FETCHER_PRELUDE = """dir=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-p" ]; then dir="$a"; fi
  prev="$a"
done
mkdir -p "$dir"
"""


def make_fetcher(
    tmp_path: Path,
    script_body: str,
    *,
    proxy: str | None = None,
) -> tuple[TidalFetcher, Path]:
    tiddl_dir = tmp_path / "tiddl"
    write_auth(tiddl_dir)
    script = write_script(tmp_path / "fake-tiddl", FETCHER_PRELUDE + script_body)
    settings = make_settings(
        tmp_path,
        tiddl_path=tiddl_dir,
        tiddl_bin=script,
        download_proxy=proxy,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(404)))
    return TidalFetcher(settings, http=http), script


async def test_fetcher_happy_path_tags_verify_and_progress(tmp_path: Path) -> None:
    source = make_tagged_flac(tmp_path / "src.flac", isrc="TIDALISRC")
    args_file = tmp_path / "args.txt"
    env_file = tmp_path / "env.txt"
    fetcher, _ = make_fetcher(
        tmp_path,
        f"printf '%s\\n' \"$@\" > '{args_file}'\n"
        f"env | grep -E '^(TIDDL_PATH|HTTPS_PROXY)=' | sort > '{env_file}'\n"
        f"cp '{source}' \"$dir/Fake Artist - Fake Song.flac\"\n"
        "sleep 0.8\n",
        proxy="http://10.0.0.5:8888",
    )
    track = make_track(duration_ms=100)
    match = TidalMatch("49841214", "isrc", 100.0, tidal_track("49841214"))
    progress: list[tuple[int, int | None, int | None]] = []

    async def on_progress(done: int, total: int | None, bitrate: int | None) -> None:
        progress.append((done, total, bitrate))

    result = await fetcher.download(track, match, "high", tmp_path / "stage", on_progress)
    assert result.status == "done" and result.path is not None
    assert result.path.exists()
    tags = read_tags(result.path)
    assert tags is not None
    assert tags.title == "Fake Song" and tags.artist == "Fake Artist"
    assert tags.isrc == "SPOTIFYISRC"  # Spotify ISRC wins for library dedup
    assert result.got_isrc == "SPOTIFYISRC" and result.expected_isrc == "SPOTIFYISRC/TIDALISRC"
    assert result.sample_rate == 8000 and result.bits == 16
    assert any(done > 0 for done, _total, _bitrate in progress)
    assert progress[-1][1] == 1_411_200 * 100 // 8000
    args = args_file.read_text().splitlines()
    assert args[args.index("-q") + 1] == "high"
    assert args[args.index("url") + 1] == "https://tidal.com/track/49841214"
    assert "{item.artist} - {item.title}" in args
    env = env_file.read_text()
    # Each download runs in its own tiddl home (linked to the shared session files).
    assert f"TIDDL_PATH={tmp_path / 'stage.tiddl'}" in env
    assert "HTTPS_PROXY=http://10.0.0.5:8888" in env
    await fetcher.close()


async def test_fetcher_accepts_matching_tidal_isrc_when_spotify_has_none(tmp_path: Path) -> None:
    source = make_tagged_flac(tmp_path / "src.flac", isrc="TIDALISRC")
    fetcher, _ = make_fetcher(tmp_path, f"cp '{source}' \"$dir/Fake Song.flac\"\n")
    track = make_track(isrc=None, duration_ms=100)
    match = TidalMatch("49841214", "exact", 100.0, tidal_track("49841214"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage")
    assert result.status == "done" and result.path is not None
    tags = read_tags(result.path)
    assert tags is not None and tags.isrc == "TIDALISRC"
    await fetcher.close()


async def test_fetcher_aac_output_marked_no_flac_and_deleted(tmp_path: Path) -> None:
    source = make_tagged_flac(tmp_path / "src.flac")
    fetcher, _ = make_fetcher(tmp_path, f"cp '{source}' \"$dir/Fake Song.m4a\"\n")
    track = make_track(duration_ms=100)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage")
    assert result.status == "no_flac"
    assert "AAC" in result.reason
    assert list((tmp_path / "stage").rglob("*.m4a")) == []
    assert not (tmp_path / "stage" / "Fake Song.m4a").exists()
    await fetcher.close()


@pytest.mark.parametrize(
    ("tag_title", "tag_isrc", "expected_reason"),
    [
        ("Wrong Song", "TIDALISRC", "title mismatch"),
        ("Fake Song", "COMPLETELYOTHER", "ISRC mismatch"),
    ],
)
async def test_fetcher_rejects_wrong_flac_and_removes_it(
    tmp_path: Path, tag_title: str, tag_isrc: str, expected_reason: str
) -> None:
    source = make_tagged_flac(tmp_path / "src.flac", title=tag_title, isrc=tag_isrc)
    fetcher, _ = make_fetcher(tmp_path, f"cp '{source}' \"$dir/Fake Artist - Fake Song.flac\"\n")
    track = make_track(duration_ms=100)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage")
    assert result.status == "no_match"
    assert expected_reason in result.reason
    assert "ISRC" in result.reason  # expected vs got ISRCs logged even on a refusal
    assert not any((tmp_path / "stage").rglob("*.flac"))
    await fetcher.close()


async def test_fetcher_rejects_duration_mismatch(tmp_path: Path) -> None:
    source = make_tagged_flac(tmp_path / "src.flac")
    fetcher, _ = make_fetcher(tmp_path, f"cp '{source}' \"$dir/Fake Artist - Fake Song.flac\"\n")
    track = make_track(duration_ms=30_000)  # fixture is 0.1 s
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage")
    assert result.status == "no_match"
    assert "duration mismatch" in result.reason
    assert not any((tmp_path / "stage").rglob("*.flac"))
    await fetcher.close()


async def test_fetcher_classifies_rate_limit_and_cant_stream(tmp_path: Path) -> None:
    fetcher, _ = make_fetcher(tmp_path, "echo 'API Error: Too many requests, 429/0' >&2\nexit 1\n")
    track = make_track(duration_ms=100)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage1")
    assert result.status == "rate_limited"
    await fetcher.close()

    fetcher2, _ = make_fetcher(tmp_path, 'echo "Can\'t stream Fake Song (1)"\n')
    result2 = await fetcher2.download(track, match, "high", tmp_path / "stage2")
    assert result2.status == "not_streamable"
    await fetcher2.close()


async def test_fetcher_crash_after_download_fails_only_that_track(tmp_path: Path) -> None:
    fetcher, _ = make_fetcher(tmp_path, f"cat '{TIDDL_CRASH}'\nexit 1\n")
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(make_track(), match, "high", tmp_path / "stage")
    assert result.status == "failed"
    assert result.reason == "ValueError: Invalid isoformat string: 'None'"
    await fetcher.close()


async def test_fetcher_reads_coloured_output(tmp_path: Path) -> None:
    # FORCE_COLOR and friends make tiddl emit colour codes even into a pipe.
    script = "printf '\\033[31mAPI Error:\\033[0m Too many requests, 429/0 (track/1)\\n'\nexit 1\n"
    fetcher, _ = make_fetcher(tmp_path, script)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(make_track(), match, "high", tmp_path / "stage")
    assert result.status == "rate_limited"
    assert result.reason == "API Error: Too many requests, 429/0 (track/1)"
    await fetcher.close()


async def test_fetcher_refused_stream_request_is_a_rate_limit(tmp_path: Path) -> None:
    # tiddl wraps its messages at the terminal width, which would split this one.
    script = (
        'echo "Error A Long Title - Too many requests" | fold -s -w "${COLUMNS:-24}"\n'
        "echo 'Total downloads: 0'\n"
    )
    fetcher, _ = make_fetcher(tmp_path, script)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1"))
    result = await fetcher.download(make_track(), match, "high", tmp_path / "stage")
    assert result.status == "rate_limited"
    assert result.reason == "Error A Long Title - Too many requests"
    await fetcher.close()


async def test_fetcher_cover_failure_is_best_effort(tmp_path: Path) -> None:
    source = make_tagged_flac(tmp_path / "src.flac")
    fetcher, _ = make_fetcher(tmp_path, f"cp '{source}' \"$dir/Fake Song.flac\"\n")
    track = make_track(duration_ms=100)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1", cover_id="a1-b2-c3"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage")
    assert result.status == "done" and result.path is not None
    assert FLAC(result.path).pictures == []
    await fetcher.close()


async def test_fetcher_embeds_cover_when_available(tmp_path: Path) -> None:
    source = make_tagged_flac(tmp_path / "src.flac")
    tiddl_dir = tmp_path / "tiddl"
    write_auth(tiddl_dir)
    script = write_script(
        tmp_path / "fake-tiddl",
        FETCHER_PRELUDE + f"cp '{source}' \"$dir/Fake Song.flac\"\n",
    )
    settings = make_settings(tmp_path, tiddl_path=tiddl_dir, tiddl_bin=script)
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=b"\xff\xd8jpeg"))
    )
    fetcher = TidalFetcher(settings, http=http)
    track = make_track(duration_ms=100)
    match = TidalMatch("1", "isrc", 100.0, tidal_track("1", cover_id="a1-b2-c3"))
    result = await fetcher.download(track, match, "high", tmp_path / "stage")
    assert result.status == "done" and result.path is not None
    assert len(FLAC(result.path).pictures) == 1
    await fetcher.close()
