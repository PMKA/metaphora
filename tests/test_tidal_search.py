"""Search tab: Tidal catalog search and queueing picks that no playlist contains."""

from __future__ import annotations

import asyncio
import gc
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from metaphora.acquire.albums import AlbumSelection
from metaphora.acquire.download import Downloader
from metaphora.acquire.tags import read_tags
from metaphora.acquire.tidal import (
    TidalApi,
    TidalAuth,
    TidalCatalog,
    TidalError,
    TidalRateLimited,
    parse_tidal_link,
)
from metaphora.api import routes
from metaphora.core.http import new_client
from metaphora.db.engine import Database, DbKeyValueStore
from metaphora.db.tables import AlbumGroup, Download, Track
from metaphora.services import Services
from tests.test_album_fill import TIDDL_PRELUDE, _album_env, _sql_app
from tests.test_api import setup_and_login
from tests.tidal_helpers import (
    FakeApi,
    make_settings,
    make_tagged_flac,
    tidal_album,
    tidal_track,
    wait_for,
    write_auth,
)

API_V1 = "https://api.tidal.com/v1"
ND = "http://nd:4533"


def v1_search_page() -> dict[str, Any]:
    """A /v1/search answer with two result types and more pages behind each."""
    artist = {"id": 9, "name": "Fake Artist"}
    return {
        "tracks": {
            "limit": 2,
            "offset": 0,
            "totalNumberOfItems": 300,
            "items": [
                {
                    "id": 201,
                    "title": "Hi-Res Song",
                    "duration": 301,
                    "isrc": "FAKE0000201",
                    "audioQuality": "LOSSLESS",
                    "audioModes": ["STEREO"],
                    "mediaMetadata": {"tags": ["LOSSLESS", "HIRES_LOSSLESS"]},
                    "artist": artist,
                    "artists": [artist],
                    "album": {"id": 200, "title": "Fake Album", "cover": "ab-cd"},
                },
                {
                    "id": 202,
                    "title": "Lossy Song",
                    "duration": 100,
                    "audioQuality": "HIGH",
                    "mediaMetadata": {"tags": []},
                    "artists": [artist],
                    "album": {"id": 200, "title": "Fake Album"},
                },
                {"title": "no id, dropped"},
            ],
        },
        "albums": {
            "totalNumberOfItems": 12,
            "items": [
                {
                    "id": 200,
                    "title": "Fake Album",
                    "numberOfTracks": 13,
                    "releaseDate": "1991-09-24",
                    "cover": "ab-cd",
                    "artists": [artist],
                }
            ],
        },
    }


# -- the Tidal client ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://tidal.com/track/123", ("track", "123")),
        ("http://www.tidal.com/album/77", ("album", "77")),
        ("https://listen.tidal.com/album/77/track/123", ("track", "123")),
        ("tidal.com/browse/track/123?u", ("track", "123")),
        ("  https://tidal.com/browse/album/77/  ", ("album", "77")),
        ("https://tidal.com/browse/playlist/abc", None),
        ("https://example.com/track/123", None),
        ("track 123", None),
    ],
)
def test_parse_tidal_link(text: str, expected: tuple[str, str] | None) -> None:
    assert parse_tidal_link(text) == expected


async def test_search_catalog_parses_tracks_and_albums_and_pages(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(TidalAuth(tmp_path / "tiddl"), http)
        with respx.mock() as mock:
            route = mock.get(f"{API_V1}/search").respond(200, json=v1_search_page())
            found = await api.search_catalog("fake", limit=2, offset=4)
    params = route.calls[0].request.url.params
    assert params["query"] == "fake" and params["limit"] == "2" and params["offset"] == "4"
    assert params["types"] == "TRACKS,ALBUMS" and params["countryCode"]
    assert route.call_count == 1

    assert (found.tracks_total, found.albums_total) == (300, 12)
    hires, lossy = found.tracks
    assert (hires.id, hires.artist, hires.album_id) == ("201", "Fake Artist", "200")
    assert hires.hires and hires.flac
    assert not lossy.hires and not lossy.flac
    (album,) = found.albums
    assert (album.id, album.title, album.artist) == ("200", "Fake Album", "Fake Artist")
    assert (album.year, album.track_total, album.cover_id) == ("1991", 13, "ab-cd")


async def test_search_catalog_survives_missing_blocks(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(TidalAuth(tmp_path / "tiddl"), http)
        with respx.mock() as mock:
            mock.get(f"{API_V1}/search").respond(200, json={"tracks": None})
            assert await api.search_catalog("fake") == TidalCatalog()


async def test_search_catalog_rate_limit_is_classified(tmp_path: Path) -> None:
    write_auth(tmp_path / "tiddl")
    async with httpx.AsyncClient() as http:
        api = TidalApi(TidalAuth(tmp_path / "tiddl"), http)
        with respx.mock() as mock:
            mock.get(f"{API_V1}/search").respond(429, text="slow down")
            with pytest.raises(TidalRateLimited):
                await api.search_catalog("fake")


def test_atmos_only_track_has_no_flac() -> None:
    assert not tidal_track("1", audio_modes=("DOLBY_ATMOS",), audio_quality="LOSSLESS").flac
    assert tidal_track("1", audio_modes=("STEREO",), audio_quality="LOSSLESS").flac
    assert tidal_track("1").flac  # unknown is allowed; the download itself verifies


# -- the library marker ----------------------------------------------------------------


@respx.mock
async def test_album_in_library_needs_the_same_title_and_artist(tmp_path: Path) -> None:
    svc = Services(
        make_settings(tmp_path, navidrome_url=ND, navidrome_user="u", navidrome_password="p")
    )
    svc.http = new_client()
    albums = [{"id": "1", "name": "Fake Album", "artist": "Fake Artist"}]
    respx.post(f"{ND}/rest/search3").respond(
        200, json={"subsonic-response": {"status": "ok", "searchResult3": {"album": albums}}}
    )
    try:
        assert await svc.album_in_library("Fake Album", "Fake Artist")
        # Shares most letters with "Fake Artist" but is someone else.
        assert not await svc.album_in_library("Fake Album", "Frat Keasite")
        assert not await svc.album_in_library("Other Album", "Fake Artist")
    finally:
        await svc.http.aclose()


def _nd_songs(*songs: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200, json={"subsonic-response": {"status": "ok", "searchResult3": {"song": list(songs)}}}
    )


async def _presence(tmp_path: Path, tt: Any, album: str, artist: str) -> bool:
    svc = Services(
        make_settings(tmp_path, navidrome_url=ND, navidrome_user="u", navidrome_password="p")
    )
    svc.http = new_client()
    try:
        return await svc.album_presence_check()(tt, album, artist)
    finally:
        await svc.http.aclose()


LIB_SONG = {
    "id": "s1",
    "title": "Fake Song",
    "artist": "Fake Artist",
    "album": "Fake Album",
    "isrc": [],
}


@respx.mock
async def test_library_only_track_is_marked_by_title_artist_album(tmp_path: Path) -> None:
    """No downloads row and no ISRC on either side: the Navidrome copy still counts."""
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(LIB_SONG))
    tt = tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album")
    assert await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_isrc_match_handles_navidrome_isrc_list(tmp_path: Path) -> None:
    """Navidrome (OpenSubsonic) sends isrc as a list; it must match even when the album differs."""
    song = {**LIB_SONG, "album": "Some Compilation", "isrc": ["usfake0000001"]}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(song))
    tt = tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album")
    tt = replace(tt, isrc="USFAKE0000001")
    assert await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_other_isrc_is_not_a_match(tmp_path: Path) -> None:
    song = {**LIB_SONG, "title": "Other Song", "isrc": ["USFAKE0000002"]}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(song))
    tt = replace(
        tidal_track("1", title="Fake Song", artists=("Fake Artist",)), isrc="USFAKE0000001"
    )
    assert not await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_artist_is_compared_as_a_name_not_letter_by_letter(tmp_path: Path) -> None:
    """A different artist sharing letters (or a cover) never claims the library copy."""
    cover = {**LIB_SONG, "artist": "Frat Keasite"}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(cover))
    tt = tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album")
    assert not await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_version_and_other_album_are_not_a_match(tmp_path: Path) -> None:
    live = {**LIB_SONG, "title": "Fake Song (Live)"}
    other = {**LIB_SONG, "album": "Fake Album Live In Town"}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(live, other))
    tt = tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album")
    assert not await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_remaster_tag_and_edition_spelling_still_match(tmp_path: Path) -> None:
    song = {**LIB_SONG, "title": "Fake Song - 2009 Remaster", "album": "Fake Album (Remastered)"}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(song))
    tt = tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album")
    assert await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_match_beyond_the_first_page_of_search_results(tmp_path: Path) -> None:
    """A popular title floods the first search page; the real copy is on a later one."""
    filler = [
        {**LIB_SONG, "id": str(i), "artist": f"Someone {i}", "album": f"Album {i}"}
        for i in range(50)
    ]
    route = respx.post(f"{ND}/rest/search3").mock(
        side_effect=[_nd_songs(*filler), _nd_songs(LIB_SONG)]
    )
    tt = tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album")
    assert await _presence(tmp_path, tt, "Fake Album", "Fake Artist")
    assert route.call_count == 2


@respx.mock
async def test_conflicting_isrc_is_a_different_recording(tmp_path: Path) -> None:
    """Same title, artist and album but another ISRC (a remaster): not the library copy."""
    song = {**LIB_SONG, "isrc": ["USFAKE0000002"]}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(song))
    tt = replace(
        tidal_track("1", title="Fake Song", artists=("Fake Artist",), album="Fake Album"),
        isrc="USFAKE0000001",
    )
    assert not await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_legacy_string_isrc_and_null_fields(tmp_path: Path) -> None:
    broken = {"id": "x", "title": None, "artist": None, "album": None}
    song = {**LIB_SONG, "album": "Elsewhere", "isrc": "usfake0000001"}
    respx.post(f"{ND}/rest/search3").mock(return_value=_nd_songs(broken, song))
    tt = replace(
        tidal_track("1", title="Fake Song", artists=("Fake Artist",)), isrc="USFAKE0000001"
    )
    assert await _presence(tmp_path, tt, "Fake Album", "Fake Artist")


@respx.mock
async def test_album_found_beyond_the_first_page(tmp_path: Path) -> None:
    svc = Services(
        make_settings(tmp_path, navidrome_url=ND, navidrome_user="u", navidrome_password="p")
    )
    svc.http = new_client()
    filler = [{"id": str(i), "name": f"Other {i}", "artist": "Someone"} for i in range(50)]
    hit = [{"id": "z", "name": "Fake Album", "artist": "Fake Artist"}]

    def page(albums: list[dict[str, str]]) -> httpx.Response:
        return httpx.Response(
            200,
            json={"subsonic-response": {"status": "ok", "searchResult3": {"album": albums}}},
        )

    respx.post(f"{ND}/rest/search3").mock(side_effect=[page(filler), page(hit)])
    try:
        assert await svc.album_in_library("Fake Album", "Fake Artist")
    finally:
        await svc.http.aclose()


# -- queueing a pick -------------------------------------------------------------------


def catalog_api() -> FakeApi:
    """Album 500 with three tracks (501-503); 503 is lossy only."""
    tracks = [
        tidal_track(
            str(501 + i),
            title=f"Song {i + 1}",
            album="Celebrity",
            album_id="500",
            isrc=f"CAT{501 + i}",
            duration_s=0,
            audio_quality="HIGH" if i == 2 else "LOSSLESS",
        )
        for i in range(3)
    ]
    album = tidal_album("500", "Celebrity", "Fake Artist", year="2001", tracks=tracks)
    return FakeApi(default_search=tracks, albums={"500": album})


async def _rows(db: Database) -> dict[str, Download]:
    async with db.session() as s:
        return {r.source_id: r for r in (await s.scalars(select(Download))).all()}


async def test_queue_one_track_with_a_chosen_quality(db: Database, tmp_path: Path) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        out = await dl.enqueue_tidal("track", "502", quality="max")
        assert out is not None and out.queued == 1
        rows = await _rows(db)
        assert list(rows) == ["tidal:502"] and rows["tidal:502"].quality == "max"
        # The same pick again adds nothing.
        again = await dl.enqueue_tidal("track", "502", quality="max")
        assert again is not None and (again.queued, again.skipped_existing) == (0, 1)
        assert len(await _rows(db)) == 1
    finally:
        await fetcher.close()


async def test_queue_defaults_to_the_setup_quality(db: Database, tmp_path: Path) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        await dl.enqueue_tidal("track", "501")
        assert (await _rows(db))["tidal:501"].quality == await dl.source_quality("tidal")
    finally:
        await fetcher.close()


async def test_queue_album_skips_library_and_non_flac_tracks(db: Database, tmp_path: Path) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api(), library_titles={"Song 1"})
    try:
        out = await dl.enqueue_tidal("album", "500")
        assert out is not None
        assert (out.queued, out.skipped_library, out.skipped_no_flac) == (1, 1, 1)
        assert set(await _rows(db)) == {"tidal:502"}
        async with db.session() as s:
            (group,) = (await s.scalars(select(AlbumGroup))).all()
        assert (group.title, group.artist, group.track_total) == ("Celebrity", "Fake Artist", 3)
    finally:
        await fetcher.close()


async def test_lossy_only_track_is_never_queued(db: Database, tmp_path: Path) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        out = await dl.enqueue_tidal("track", "503")
        assert out is not None and (out.queued, out.skipped_no_flac) == (0, 1)
        assert await _rows(db) == {}
    finally:
        await fetcher.close()


async def test_track_without_a_loadable_album_is_still_queued(db: Database, tmp_path: Path) -> None:
    api = catalog_api()
    api.albums = {}
    dl, fetcher, _ = await _album_env(db, tmp_path, api=api)
    try:
        out = await dl.enqueue_tidal("track", "501")
        assert out is not None and (out.queued, out.title) == (1, "Song 1")
        async with db.session() as s:
            (group,) = (await s.scalars(select(AlbumGroup))).all()
        assert group.title == "Celebrity"
        assert await dl.enqueue_tidal("track", "999") is None
        assert await dl.enqueue_tidal("album", "999") is None
    finally:
        await fetcher.close()


async def test_track_missing_from_its_album_listing_is_still_queued(
    db: Database, tmp_path: Path
) -> None:
    api = catalog_api()
    album = api.albums["500"]
    api.albums = {"500": replace(album, tracks=album.tracks[1:])}
    dl, fetcher, _ = await _album_env(db, tmp_path, api=api)
    try:
        out = await dl.enqueue_tidal("track", "501")
        assert out is not None and out.queued == 1
        assert set(await _rows(db)) == {"tidal:501"}
    finally:
        await fetcher.close()


async def test_pick_downloads_and_files_and_a_failure_does_not_stall_it(
    db: Database, tmp_path: Path
) -> None:
    """No Track row exists for either pick; the first fails, the second is filed."""
    flac = make_tagged_flac(
        tmp_path / "pick.flac",
        title="Song 2",
        artist="Fake Artist",
        album="Celebrity",
        isrc="CAT502",
        tracknumber="2/3",
    )
    args = tmp_path / "args.txt"
    body = (
        f"echo \"$ARGS\" >> '{args}'\n"
        'case "$ARGS" in */track/501*) echo "Error: something broke" >&2; exit 1;; esac\n'
        f"cp '{flac}' \"$dir/Fake Artist - Song 2.flac\"\n"
    )
    dl, fetcher, settings = await _album_env(db, tmp_path, api=catalog_api(), tiddl_body=body)
    script = tmp_path / "tiddl-bin"
    # TIDDL_PRELUDE consumes the arguments, so keep a copy first.
    script.write_text(script.read_text().replace(TIDDL_PRELUDE, 'ARGS="$*"\n' + TIDDL_PRELUDE))
    try:
        await dl.enqueue_tidal("track", "501", quality="high")
        await dl.enqueue_tidal("track", "502", quality="max")
        async with db.session() as s:
            assert (await s.scalars(select(Track))).all() == []
        await dl.start()
        try:
            done = await wait_for(db, "tidal:502", "done", source="tidal", timeout=8.0)
        finally:
            await dl.stop()
        assert (await _rows(db))["tidal:501"].status == "failed"
        assert done.file_name
        tags = read_tags(settings.inbox_dir / done.file_name)
        assert tags is not None
        assert (tags.title, tags.album, tags.isrc) == ("Song 2", "Celebrity", "CAT502")
        lines = args.read_text().splitlines()
        assert any("-q high" in line and "/track/501" in line for line in lines)
        assert any("-q max" in line and "/track/502" in line for line in lines)
        assert await dl.pause_state("tidal") is None
    finally:
        await fetcher.close()


async def _set_row(db: Database, tidal_id: str, **values: Any) -> None:
    async with db.session() as s:
        row = await s.get(Download, (f"tidal:{tidal_id}", "tidal"))
        assert row is not None
        for name, value in values.items():
            setattr(row, name, value)


def _pick_details(row: Download) -> tuple[Any, ...]:
    return (
        row.chosen_candidate_id,
        row.provider_id,
        row.quality,
        row.pinned,
        row.album_group_id,
        row.album,
        row.album_artist,
        row.album_date,
        row.album_total,
        row.track_number,
        row.isrc,
        row.title,
        row.artists,
        row.url,
    )


@pytest.mark.parametrize("status", ["failed", "not_streamable", "cancelled"])
async def test_retry_requeues_a_pick_as_it_was(db: Database, tmp_path: Path, status: str) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        setup = await dl.source_quality("tidal")
        chosen = "max" if setup == "high" else "high"
        for tidal_id in ("501", "502"):
            await dl.enqueue_tidal("track", tidal_id, quality=chosen)
        before = _pick_details((await _rows(db))["tidal:501"])
        await _set_row(db, "501", status=status, error="broke")
        assert await dl.enqueue(["tidal:501"], retry=True, retry_source="tidal") == 1
        row = (await _rows(db))["tidal:501"]
        assert (row.status, row.error) == ("queued", "")
        assert _pick_details(row) == before
        assert row.chosen_candidate_id == "501" and row.quality == chosen
    finally:
        await fetcher.close()


async def test_retry_keeps_a_version_chosen_in_review(db: Database, tmp_path: Path) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        await dl.enqueue_tidal("track", "501")
        await _set_row(db, "501", status="failed", chosen_candidate_id="952", provider_id="952")
        assert await dl.enqueue(["tidal:501"], retry=True, retry_source="tidal") == 1
        row = (await _rows(db))["tidal:501"]
        assert (row.chosen_candidate_id, row.provider_id) == ("952", "952")
    finally:
        await fetcher.close()


@pytest.mark.parametrize("status", ["queued", "running", "done", "skipped"])
async def test_active_or_settled_picks_are_not_requeued(
    db: Database, tmp_path: Path, status: str
) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        for tidal_id in ("501", "502"):
            await dl.enqueue_tidal("track", tidal_id)
        await _set_row(db, "501", status=status)
        assert await dl.enqueue(["tidal:501"], retry=True, retry_source="tidal") == 0
        out = await dl.enqueue_tidal("track", "501")
        assert out is not None and (out.queued, out.skipped_existing) == (0, 1)
        rows = await _rows(db)
        assert rows["tidal:501"].status == status and len(rows) == 2
    finally:
        await fetcher.close()


async def test_only_a_retry_requeues_a_pick_through_the_normal_queue(
    db: Database, tmp_path: Path
) -> None:
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        await dl.enqueue_tidal("track", "501")
        await _set_row(db, "501", status="failed")
        assert await dl.enqueue(["tidal:501"]) == 0
        # A playlist song whose track is gone has no details to run from.
        async with db.session() as s:
            s.add(Download(source_id="gone", source="tidal", url="u", title="x", status="failed"))
        assert await dl.enqueue(["gone"], retry=True, retry_source="tidal") == 0
    finally:
        await fetcher.close()


async def test_retry_after_the_album_was_cancelled_uses_a_live_group(
    db: Database, tmp_path: Path
) -> None:
    """A row left in a cancelled group would be cancelled again by the next throttle."""
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        for tidal_id in ("501", "502"):
            first = await dl.enqueue_tidal("track", tidal_id)
        assert first is not None and first.group_id is not None
        await _set_row(db, "501", status="failed")
        await dl.cancel_album_group(first.group_id)
        assert await dl.enqueue(["tidal:501", "tidal:502"], retry=True, retry_source="tidal") == 2
        rows = await _rows(db)
        group_ids = {r.album_group_id for r in rows.values()}
        assert len(group_ids) == 1 and first.group_id not in group_ids
        async with db.session() as s:
            group = await s.get(AlbumGroup, group_ids.pop())
        assert group is not None and not group.cancelled
        assert (group.tidal_album_id, group.title, group.track_total) == ("500", "Celebrity", 3)
    finally:
        await fetcher.close()


@pytest.mark.parametrize("status", ["failed", "cancelled"])
@pytest.mark.parametrize("sibling", ["queued", "running"])
async def test_search_requeues_a_failed_pick_while_a_sibling_is_active(
    db: Database, tmp_path: Path, status: str, sibling: str
) -> None:
    """Pressing Queue is a clear request, so it also brings back a cancelled track."""
    dl, fetcher, _ = await _album_env(db, tmp_path, api=catalog_api())
    try:
        for tidal_id in ("501", "502"):
            await dl.enqueue_tidal("track", tidal_id, quality="high")
        await _set_row(db, "501", status=status, error="broke")
        await _set_row(db, "502", status=sibling)
        out = await dl.enqueue_tidal("track", "501", quality="max")
        assert out is not None and (out.queued, out.skipped_existing) == (1, 0)
        rows = await _rows(db)
        assert (rows["tidal:501"].status, rows["tidal:501"].quality) == ("queued", "max")
        assert rows["tidal:501"].album_group_id == rows["tidal:502"].album_group_id
        assert rows["tidal:502"].status == sibling
    finally:
        await fetcher.close()


@pytest.mark.parametrize("auto", [False, True])
async def test_album_fill_leaves_cancelled_tracks_of_a_live_group_alone(
    db: Database, tmp_path: Path, auto: bool
) -> None:
    api = catalog_api()
    dl, fetcher, _ = await _album_env(db, tmp_path, api=api)
    try:
        await dl.enqueue_tidal("album", "500")
        await _set_row(db, "501", status="cancelled")
        only = frozenset({"501", "502"})
        selection = AlbumSelection(album=api.albums["500"], only=only)
        (out,) = await dl.enqueue_albums([selection], auto=auto)
        assert (out.queued, out.skipped_existing) == (0, 2)
        assert (await _rows(db))["tidal:501"].status == "cancelled"
    finally:
        await fetcher.close()


# -- the HTTP API ----------------------------------------------------------------------


class SearchApp:
    """The real app over a fake Tidal catalog, with the download worker stopped."""

    def __init__(self, tmp_path: Path, api: FakeApi) -> None:
        self.api = api
        self.client, _ = _sql_app(tmp_path, api)

    def __enter__(self) -> SearchApp:
        self.client.__enter__()
        self.headers = {"X-CSRF-Token": str(setup_and_login(self.client)["csrf_token"])}
        self.svc: Services = self.client.app.state.services  # type: ignore[attr-defined]
        self.call(self.downloader.stop)
        assert self.svc.tidal is not None
        self.svc.tidal.api = self.api  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: Any) -> None:
        self.client.__exit__(*exc)

    @property
    def downloader(self) -> Downloader:
        assert self.svc.downloader is not None
        return self.svc.downloader

    def call(self, fn: Any, *args: Any) -> Any:
        assert self.client.portal is not None
        return self.client.portal.call(fn, *args)

    def pause(self, reason: str) -> None:
        async def write() -> None:
            store = DbKeyValueStore(self.svc.db, prefix="dl:")
            until = datetime.now(UTC) + timedelta(hours=1)
            await store.set("tidal:paused_until", until.isoformat())
            await store.set("tidal:pause_reason", reason)

        self.call(write)

    def search(self, q: str, **params: Any) -> httpx.Response:
        return self.client.get("/api/search", params={"q": q, **params})

    def queue(self, kind: str, tidal_id: str, **body: Any) -> httpx.Response:
        return self.client.post(
            "/api/downloads/tidal",
            json={"type": kind, "tidal_id": tidal_id, **body},
            headers=self.headers,
        )


def test_api_search_needs_a_session(tmp_path: Path) -> None:
    client, _ = _sql_app(tmp_path, catalog_api())
    with client:
        assert client.get("/api/search", params={"q": "x"}).status_code == 401


def test_api_search_marks_library_queue_and_flac(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:

        async def has_album(title: str, artist: str) -> bool:
            return (title, artist) == ("Celebrity", "Fake Artist")

        async def has_track(tt: Any, album: str, artist: str) -> bool:
            return bool(tt.id == "501")

        app.svc.album_in_library = has_album  # type: ignore[method-assign]
        app.svc.album_presence_check = lambda: has_track  # type: ignore[method-assign]
        assert app.queue("track", "502").status_code == 202

        body = app.search("song", offset=20).json()
        assert body["offset"] == 20 and body["tracks_total"] == 3 and body["albums_total"] == 1
        assert "catalog:song:20" in app.api.calls
        tracks = {t["tidal_id"]: t for t in body["tracks"]}
        assert tracks["501"]["in_library"] and not tracks["502"]["in_library"]
        assert tracks["502"]["status"] == "queued" and tracks["501"]["status"] == ""
        assert tracks["501"]["flac"] and not tracks["503"]["flac"]
        assert tracks["501"]["album_id"] == "500"
        (album,) = body["albums"]
        assert album["in_library"] and album["track_total"] == 3 and album["year"] == "2001"


def test_api_search_opens_pasted_links(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        track = app.search("https://tidal.com/browse/track/502").json()
        assert [t["tidal_id"] for t in track["tracks"]] == ["502"] and track["albums"] == []
        album = app.search("https://tidal.com/album/500").json()
        assert [a["album_id"] for a in album["albums"]] == ["500"] and album["tracks"] == []
        gone = app.search("https://tidal.com/album/999").json()
        assert gone["albums"] == [] and gone["albums_total"] == 0
        assert app.search("https://tidal.com/playlist/abc").status_code == 400
        assert not any(c.startswith("catalog:") for c in app.api.calls)
        assert app.search("   ").status_code == 422


def test_api_album_view_lists_tracks(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        body = app.client.get("/api/search/albums/500").json()
        assert body["title"] == "Celebrity"
        assert [t["title"] for t in body["tracks"]] == ["Song 1", "Song 2", "Song 3"]
        assert app.client.get("/api/search/albums/999").status_code == 404
        assert app.client.get("/api/search/albums/x..y").status_code == 422


def test_api_queue_track_then_album(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        one = app.queue("track", "501", quality="max")
        assert one.status_code == 202, one.text
        assert one.json()["queued"] == 1 and one.json()["title"] == "Song 1"
        rest = app.queue("album", "500", quality="high").json()
        assert (rest["queued"], rest["skipped_existing"], rest["skipped_no_flac"]) == (1, 1, 1)
        assert rest["title"] == "Celebrity"
        jobs = {j["id"]: j for j in app.client.get("/api/downloads").json()}
        assert {k: j["quality"] for k, j in jobs.items()} == {
            "tidal:501": "max",
            "tidal:502": "high",
        }
        assert len(app.client.get("/api/downloads/album-groups").json()) == 1


def test_api_queue_rejects_bad_input(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        assert app.queue("track", "501", quality="low").status_code == 422
        assert app.queue("playlist", "501").status_code == 422
        assert app.queue("track", "../albums/500").status_code == 422
        assert app.queue("track", "999").status_code == 404
        assert app.client.get("/api/downloads").json() == []


def test_api_queue_respects_a_paused_tidal(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        app.pause("manual")
        body = app.queue("track", "501").json()
        assert body["queued"] == 0 and body["reason"] == "paused" and body["paused_until"]
        assert app.client.get("/api/downloads").json() == []
        # A person's download pause does not stop them searching.
        assert app.search("song").status_code == 200


def test_api_failed_pick_can_be_retried_from_downloads_and_search(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        for tidal_id in ("501", "502"):
            assert app.queue("track", tidal_id, quality="max").json()["queued"] == 1

        def status() -> str:
            jobs = {j["id"]: j for j in app.client.get("/api/downloads").json()}
            return str(jobs["tidal:501"]["status"])

        app.call(partial(_set_row, app.svc.db, "501", status="failed"))
        retried = app.client.post(
            "/api/downloads",
            json={"track_ids": ["tidal:501"], "retry": True, "source": "tidal"},
            headers=app.headers,
        )
        assert retried.status_code == 202 and retried.json()["queued"] == 1
        assert status() == "queued"

        app.call(partial(_set_row, app.svc.db, "501", status="failed"))
        again = app.queue("track", "501").json()
        assert (again["queued"], again["skipped_existing"]) == (1, 0)
        assert status() == "queued"


def test_api_queue_says_when_the_album_is_paused(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        assert app.queue("track", "501").json()["group_paused"] is False
        (group,) = app.client.get("/api/downloads/album-groups").json()
        app.call(app.downloader.pause_album_group, group["id"])
        body = app.queue("track", "502").json()
        assert body["queued"] == 1 and body["group_paused"] is True


def test_api_search_stays_quiet_while_tidal_is_rate_limited(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        app.pause("rate_limit")
        app.api.calls.clear()
        assert app.search("song").status_code == 429
        assert app.client.get("/api/search/albums/500").status_code == 429
        assert app.api.calls == []


@pytest.mark.parametrize(
    ("error", "status"), [(TidalRateLimited("slow down"), 429), (TidalError("broken"), 502)]
)
def test_api_search_errors_never_pause_downloads(
    tmp_path: Path, error: TidalError, status: int
) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:

        async def fail(*_a: Any, **_k: Any) -> Any:
            raise error

        app.api.search_catalog = fail  # type: ignore[method-assign]
        app.api.track = fail  # type: ignore[method-assign]
        app.api.album = fail  # type: ignore[method-assign]
        assert app.search("song").status_code == status
        assert app.client.get("/api/search/albums/500").status_code == status
        assert app.queue("track", "501").status_code == status
        assert app.call(app.downloader.pause_state, "tidal") is None


def test_api_queue_refuses_when_tidal_may_not_be_used(tmp_path: Path) -> None:
    """A pick queued for a disabled source would wait forever."""
    with SearchApp(tmp_path, catalog_api()) as app:
        app.call(app.downloader.set_source_enabled, "tidal", False)
        refused = app.queue("track", "501")
        assert refused.status_code == 400 and "Download order" in refused.json()["detail"]
        assert app.client.get("/api/downloads").json() == []
        assert app.search("song").status_code == 200


def test_api_search_needs_downloads_enabled(tmp_path: Path) -> None:
    with SearchApp(tmp_path, catalog_api()) as app:
        app.svc.downloader = None
        assert app.search("song").status_code == 400
        assert app.api.calls == []


@pytest.mark.filterwarnings("error")
def test_api_search_answers_when_the_library_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes, "SEARCH_LIBRARY_TIMEOUT_S", 0.05)
    api = catalog_api()
    api.default_search = [tidal_track(str(600 + i)) for i in range(12)]
    with SearchApp(tmp_path, api) as app:

        async def slow(*_a: Any) -> bool:
            await asyncio.sleep(30)
            return True

        app.svc.album_presence_check = lambda: slow  # type: ignore[method-assign]
        body = app.search("song").json()
        assert len(body["tracks"]) == 12
        assert not any(t["in_library"] for t in body["tracks"])
        gc.collect()
