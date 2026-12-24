"""Adding a Spotify playlist from a pasted link: parsing, API path, embed fallback, storing."""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select

from metaphora.core.models import SourcePlaylist, SourcePlaylistSummary
from metaphora.core.sync import SyncEngine
from metaphora.db.engine import Database
from metaphora.db.tables import Playlist
from metaphora.sources.spotify.auth import SpotifyAuth, Tokens
from metaphora.sources.spotify.link import (
    EmbedUnavailable,
    InvalidPlaylistLink,
    parse_embed,
    parse_playlist_ref,
)
from metaphora.sources.spotify.source import API, PlaylistUnavailable, SpotifySource
from tests.conftest import FakeSource, FakeTarget
from tests.test_spotify import MemKV, track

PID = "37i9dQZF1DX0H114mBUDhH"
EMBED = f"https://open.spotify.com/embed/playlist/{PID}"
FIXTURE = Path(__file__).parent / "fixtures" / "spotify_embed_playlist.html"


# ---- link parsing -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        f"https://open.spotify.com/playlist/{PID}",
        f"https://open.spotify.com/playlist/{PID}?si=abc123def456",
        f"  https://open.spotify.com/playlist/{PID}/?si=x&pt=y#frag  ",
        f"https://open.spotify.com/intl-en/playlist/{PID}?si=x",
        f"https://open.spotify.com/embed/playlist/{PID}",
        f"http://open.spotify.com/playlist/{PID}",
        f"spotify:playlist:{PID}",
        f"spotify:user:spotify:playlist:{PID}",
        PID,
    ],
)
def test_parse_playlist_ref_accepts_links_uris_and_ids(text: str) -> None:
    assert parse_playlist_ref(text) == PID


@pytest.mark.parametrize(
    "text",
    [
        "",
        "hello",
        f"https://evil.example/playlist/{PID}",
        f"https://open.spotify.com.evil.example/playlist/{PID}",
        f"https://open.spotify.com/album/{PID}",
        f"spotify:album:{PID}",
        "https://open.spotify.com/playlist/short",
        f"https://open.spotify.com/playlist/{PID}/../x",
    ],
)
def test_parse_playlist_ref_rejects_everything_else(text: str) -> None:
    with pytest.raises(InvalidPlaylistLink):
        parse_playlist_ref(text)


# ---- embed parser -------------------------------------------------------------------------


def test_parse_embed_reads_name_owner_cover_and_tracks() -> None:
    pl = parse_embed(FIXTURE.read_text(), PID)
    s = pl.summary
    assert (s.source_id, s.name, s.owner) == (PID, "GTAVI Radio: The Vault", "Spotify")
    assert s.track_count == len(pl.tracks) == 21
    assert s.image_url and s.image_url.startswith("https://i.scdn.co/image/")
    assert s.url == f"https://open.spotify.com/playlist/{PID}"
    first = pl.tracks[0]
    assert first.source_id == "2yc61Nbwi0fHPscKqf5VZm"
    assert first.title == "West Coast - Solomun Remix"
    assert first.artists == ("Lana Del Rey", "Solomun")  # no-break space stripped
    assert first.duration_ms == 487600
    assert first.url == "https://open.spotify.com/track/2yc61Nbwi0fHPscKqf5VZm"


def test_fixture_holds_playlist_data_only() -> None:
    # The saved page is trimmed to the playlist; the page's anonymous session token is not kept.
    assert "accessToken" not in FIXTURE.read_text()


def _page(entity: str) -> str:
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"state":{"data":{"entity":' + entity + "}}}}}</script>"
    )


@pytest.mark.parametrize(
    "cover",
    [
        '"x"',
        "[]",
        '{"sources": "x"}',
        '{"sources": [{"url": 5}, "junk", {"url": "http://i.scdn.co/a"}]}',
        '{"sources": [{"url": "https://evil.example/a.jpg"}]}',
        '{"sources": [{"url": "https://i.scdn.co/a", "width": "big", "height": null}]}',
    ],
)
def test_parse_embed_survives_odd_cover_shapes(cover: str) -> None:
    pl = parse_embed(
        _page(
            '{"type":"playlist","title":"P","coverArt":' + cover + ',"trackList":'
            '[{"uri":"spotify:track:abc","title":"T"}]}'
        ),
        PID,
    )
    assert len(pl.tracks) == 1
    assert pl.summary.image_url in (None, "https://i.scdn.co/a")


def test_parse_embed_same_title_twice_gets_distinct_ids() -> None:
    item = '{"title":"Same","subtitle":"X"}'
    pl = parse_embed(_page('{"type":"playlist","trackList":[' + item + "," + item + "]}"), PID)
    assert len({t.source_id for t in pl.tracks}) == 2


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html>nothing here</html>",
        '<script id="__NEXT_DATA__" type="application/json">{not json</script>',
        '<script id="__NEXT_DATA__" type="application/json">{"props": {}}</script>',
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"state":{"data":{"entity":{"type":"artist"}}}}}}</script>',
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"state":{"data":{"entity":{"type":"playlist","trackList":[]}}}}}}'
        "</script>",
    ],
)
def test_parse_embed_unreadable_page_is_a_clean_error(html: str) -> None:
    with pytest.raises(EmbedUnavailable):
        parse_embed(html, PID)


def test_parse_embed_skips_bad_items_and_survives_missing_fields() -> None:
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"state":{"data":{"entity":{"type":"playlist","title":"P",'
        '"trackList":['
        '{"uri":"spotify:track:abc","title":"Ok","subtitle":"A, B","duration":1000},'
        '{"uri":"spotify:episode:zzz","title":"Pod","entityType":"episode"},'
        '{"title":""},'
        '"junk",'
        '{"title":"No id","subtitle":"X"}'
        "]}}}}}}</script>"
    )
    pl = parse_embed(html, PID)
    assert [t.title for t in pl.tracks] == ["Ok", "No id"]
    assert pl.skipped == 3
    assert pl.tracks[1].source_id.startswith("embed:")
    assert pl.summary.image_url is None and pl.summary.owner == ""


# ---- SpotifySource: API path and fallback --------------------------------------------------


def _source(http: httpx.AsyncClient) -> SpotifySource:
    kv = MemKV()
    auth = SpotifyAuth(http, kv, "cid", "x")
    auth._cached = Tokens("at", "rt", time.time() + 3600)
    return SpotifySource(http, auth)


def _mock_me() -> None:
    respx.get(f"{API}/me").mock(return_value=httpx.Response(200, json={"id": "me"}))


@respx.mock
async def test_lookup_uses_the_api_for_playlists_the_user_can_read() -> None:
    _mock_me()
    respx.get(f"{API}/playlists/{PID}").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": PID,
                "name": "Friend Mix",
                "owner": {"id": "f", "display_name": "Friend"},
                "items": {"total": 7},
                "snapshot_id": "snap",
                "images": [{"url": "https://i.scdn.co/image/cover"}],
                "external_urls": {"spotify": f"https://open.spotify.com/playlist/{PID}"},
            },
        )
    )
    embed = respx.get(EMBED).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as http:
        s = await _source(http).lookup_playlist(f"https://open.spotify.com/playlist/{PID}?si=zz")
    assert (s.source_id, s.name, s.owner, s.track_count) == (PID, "Friend Mix", "Friend", 7)
    assert s.image_url == "https://i.scdn.co/image/cover" and not s.owned_by_user
    assert not embed.called


@respx.mock
async def test_lookup_falls_back_to_the_embed_page_when_the_api_says_404() -> None:
    _mock_me()
    respx.get(f"{API}/playlists/{PID}").mock(return_value=httpx.Response(404))
    respx.get(EMBED).mock(return_value=httpx.Response(200, text=FIXTURE.read_text()))
    async with httpx.AsyncClient() as http:
        s = await _source(http).lookup_playlist(f"spotify:playlist:{PID}")
    assert s.name == "GTAVI Radio: The Vault" and s.track_count == 21


@respx.mock
@pytest.mark.parametrize("status", [403, 404])
async def test_get_playlist_falls_back_to_embed_when_items_is_refused(status: int) -> None:
    items = respx.get(f"{API}/playlists/{PID}/items").mock(return_value=httpx.Response(status))
    respx.get(EMBED).mock(return_value=httpx.Response(200, text=FIXTURE.read_text()))
    summary = SourcePlaylistSummary(PID, "GTAVI Radio: The Vault", "", "Spotify", False, 21)
    async with httpx.AsyncClient() as http:
        pl = await _source(http).get_playlist(summary)
    assert items.called
    assert len(pl.tracks) == 21 and pl.summary is summary


@respx.mock
async def test_get_playlist_uses_api_items_when_they_work() -> None:
    respx.get(f"{API}/playlists/p1/items").mock(
        return_value=httpx.Response(
            200, json={"items": [{"item": track("t1", "One")}], "next": None}
        )
    )
    embed = respx.get("https://open.spotify.com/embed/playlist/p1").mock(
        return_value=httpx.Response(200, text=FIXTURE.read_text())
    )
    summary = SourcePlaylistSummary("p1", "Mine", "", "me", True, 1)
    async with httpx.AsyncClient() as http:
        pl = await _source(http).get_playlist(summary)
    assert [t.source_id for t in pl.tracks] == ["t1"]
    assert not embed.called


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404),
        httpx.Response(200, text="<html>no data</html>"),
        httpx.ConnectError("boom"),
    ],
)
async def test_both_sources_failing_is_a_clear_error_not_a_crash(response: object) -> None:
    _mock_me()
    respx.get(f"{API}/playlists/{PID}").mock(return_value=httpx.Response(404))
    respx.get(EMBED).mock(side_effect=[response, response, response])
    async with httpx.AsyncClient() as http:
        with pytest.raises(PlaylistUnavailable) as err:
            await _source(http).lookup_playlist(PID)
    assert "private or removed" in str(err.value)


@respx.mock
async def test_invalid_link_makes_no_request() -> None:
    async with httpx.AsyncClient() as http:
        with pytest.raises(InvalidPlaylistLink):
            await _source(http).lookup_playlist("https://example.com/x")
    assert not respx.calls


@respx.mock
async def test_cover_falls_back_to_the_summary_image() -> None:
    respx.get(f"{API}/playlists/{PID}/images").mock(return_value=httpx.Response(404))
    respx.get("https://i.scdn.co/image/c").mock(
        return_value=httpx.Response(200, content=b"IMG", headers={"Content-Type": "image/jpeg"})
    )
    summary = SourcePlaylistSummary(
        PID, "X", "", "o", False, 1, image_url="https://i.scdn.co/image/c"
    )
    async with httpx.AsyncClient() as http:
        assert await _source(http).fetch_cover(summary) == (b"IMG", "image/jpeg")


# ---- engine: storing, dedupe, sync survival -----------------------------------------------


class LinkSource(FakeSource):
    """FakeSource that also knows playlists the account does not list (like Spotify's own)."""

    def __init__(self) -> None:
        super().__init__()
        self.hidden: dict[str, SourcePlaylist] = {}

    async def lookup_playlist(self, ref: str) -> SourcePlaylistSummary:
        pid = parse_playlist_ref(ref)
        if pid not in self.hidden:
            raise PlaylistUnavailable("nope")
        self.playlists.setdefault(pid, self.hidden[pid])
        return self.hidden[pid].summary

    async def list_playlists(self) -> list[SourcePlaylistSummary]:
        return [p.summary for k, p in self.playlists.items() if k not in self.hidden]


def _vault() -> SourcePlaylist:
    return parse_embed(FIXTURE.read_text(), PID)


async def _rows(db: Database) -> list[Playlist]:
    async with db.session() as s:
        return list((await s.scalars(select(Playlist))).all())


async def test_add_playlist_stores_it_with_artwork_and_the_manual_flag(db: Database) -> None:
    source = LinkSource()
    source.hidden[PID] = _vault()
    engine = SyncEngine(db, source, FakeTarget([]))
    await engine.add_playlist(f"https://open.spotify.com/playlist/{PID}?si=1")
    (row,) = await _rows(db)
    assert (row.source_id, row.name, row.owner) == (PID, "GTAVI Radio: The Vault", "Spotify")
    assert row.manual and row.enabled and row.present
    assert row.total == 21 and row.image_url and row.status == "new"


async def test_add_playlist_twice_refreshes_instead_of_duplicating(db: Database) -> None:
    source = LinkSource()
    source.hidden[PID] = _vault()
    engine = SyncEngine(db, source, FakeTarget([]))
    await engine.add_playlist(PID)
    async with db.session() as s:
        row = await s.get(Playlist, PID)
        assert row is not None
        row.enabled, row.name = False, "stale"
    await engine.add_playlist(f"spotify:playlist:{PID}")
    rows = await _rows(db)
    assert len(rows) == 1
    assert rows[0].name == "GTAVI Radio: The Vault" and rows[0].enabled


async def test_added_playlist_survives_a_sync_of_the_account_list(db: Database) -> None:
    source = LinkSource()
    source.add("mine", "Mine", [])
    source.hidden[PID] = _vault()
    engine = SyncEngine(db, source, FakeTarget([]))
    await engine.add_playlist(PID)
    summaries = await engine.refresh_playlists()
    by_id = {r.source_id: r for r in await _rows(db)}
    assert by_id[PID].present and by_id[PID].manual and by_id["mine"].present
    assert PID in {s.source_id for s in summaries}  # still part of the run


async def test_ordinary_playlist_missing_from_the_list_is_still_marked_gone(db: Database) -> None:
    source = LinkSource()
    source.add("mine", "Mine", [])
    engine = SyncEngine(db, source, FakeTarget([]))
    await engine.refresh_playlists()
    del source.playlists["mine"]
    await engine.refresh_playlists()
    (row,) = await _rows(db)
    assert not row.present and not row.manual


async def test_add_playlist_unknown_to_spotify_stores_nothing(db: Database) -> None:
    engine = SyncEngine(db, LinkSource(), FakeTarget([]))
    with pytest.raises(PlaylistUnavailable):
        await engine.add_playlist(PID)
    assert await _rows(db) == []


async def test_re_adding_clears_a_stale_error(db: Database) -> None:
    source = LinkSource()
    source.hidden[PID] = _vault()
    engine = SyncEngine(db, source, FakeTarget([]))
    await engine.add_playlist(PID)
    async with db.session() as s:
        row = await s.get(Playlist, PID)
        assert row is not None
        row.status, row.error = "error", "boom"
    await engine.add_playlist(PID)
    (row,) = await _rows(db)
    assert row.status == "new" and row.error is None


async def test_added_playlist_syncs_like_any_other(db: Database) -> None:
    source = LinkSource()
    source.hidden[PID] = _vault()
    target = FakeTarget([])
    engine = SyncEngine(db, source, target)
    await engine.add_playlist(PID)
    await engine.run()
    (row,) = await _rows(db)
    assert row.status == "synced" and row.total == 21 and row.matched == 0
