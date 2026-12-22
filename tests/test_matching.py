from metaphora.core.matching import LibraryIndex, Matcher, artist_keys, clean_title, version_words
from metaphora.core.models import LibraryTrack, MatchMethod, SourceTrack


def lib(
    tid: str,
    title: str,
    artist: str,
    album: str = "",
    dur: int | None = 200,
    isrc: str | None = None,
) -> LibraryTrack:
    return LibraryTrack(tid, title, artist, (artist,), album, artist, dur, (isrc,) if isrc else ())


def src(
    title: str, *artists: str, album: str = "", ms: int | None = 200_000, isrc: str | None = None
) -> SourceTrack:
    return SourceTrack("sp1", title, artists, album, ms, isrc)


def test_clean_title_drops_noise_keeps_versions() -> None:
    assert clean_title("Come Together - Remastered 2009") == "come together"
    assert clean_title("Song (2015 Remaster)") == "song"
    assert clean_title("Song (feat. Someone)") == "song"
    assert clean_title("Song - Live at Wembley") == "song live at wembley"
    assert clean_title("Beyoncé – Halo [Explicit]") == "beyonce halo"
    assert version_words("Song - Acoustic") == {"acoustic"}
    assert version_words("Song (Remastered)") == frozenset()


def test_artist_keys_split_and_the() -> None:
    keys = artist_keys(["The Beatles"])
    assert "beatles" in keys
    keys = artist_keys(["Calvin Harris feat. Rihanna"])
    assert {"calvin harris", "rihanna"} <= keys
    assert "simon and garfunkel" in artist_keys(["Simon & Garfunkel"])


def test_isrc_wins_even_when_title_differs() -> None:
    m = Matcher(LibraryIndex([lib("a", "Totally different", "X", isrc="gbaye0601498")]))
    r = m.match(src("Song", "Y", isrc="GBAYE0601498"))
    assert r.method is MatchMethod.ISRC and r.track and r.track.target_id == "a"


def test_isrc_sanity_problem_checks_title_artist_and_version() -> None:
    m = Matcher(LibraryIndex([]))
    source = src("Fake Song (feat. Guest)", "Fake Artist", "Guest", isrc="ABC123")
    assert m.isrc_sanity_problem(source, lib("a", "Fake Song", "Fake Artist")) == ""
    assert (
        m.isrc_sanity_problem(source, lib("a", "Fake Song", "Other Artist")) == "different artist"
    )
    assert (
        m.isrc_sanity_problem(source, lib("a", "Fake Song (Live)", "Fake Artist"))
        == "different version"
    )
    assert (
        m.isrc_sanity_problem(source, lib("a", "One Dollar Wednesdays", "Fake Artist"))
        == "different title"
    )


def test_exact_match_and_album_preference() -> None:
    m = Matcher(
        LibraryIndex(
            [
                lib("comp", "Come Together", "The Beatles", "Best Of"),
                lib("orig", "Come Together (Remastered)", "Beatles", "Abbey Road"),
            ]
        )
    )
    r = m.match(src("Come Together - Remastered 2009", "The Beatles", album="Abbey Road"))
    assert r.method is MatchMethod.EXACT and r.track and r.track.target_id == "orig"


def test_exact_rejects_wrong_duration_and_version() -> None:
    m = Matcher(
        LibraryIndex([lib("a", "Song", "Artist", dur=320), lib("b", "Song (Live)", "Artist")])
    )
    r = m.match(src("Song", "Artist"))
    assert not r.matched


def test_fuzzy_match_typo() -> None:
    m = Matcher(LibraryIndex([lib("a", "Dont Stop Me Now", "Queen")]))
    r = m.match(src("Don't Stop Me Now", "Queen"))
    assert r.matched and r.track and r.track.target_id == "a"


def test_fuzzy_refuses_other_artist() -> None:
    m = Matcher(LibraryIndex([lib("a", "Hallelujah", "Leonard Cohen")]))
    r = m.match(src("Hallelujah", "Jeff Buckley"))
    assert not r.matched
    assert r.candidates and r.candidates[0].track.target_id == "a"


def test_fuzzy_refuses_ambiguous() -> None:
    m = Matcher(
        LibraryIndex(
            [
                lib("a", "Into the Night Pt 1", "Band"),
                lib("b", "Into the Night Pt 2", "Band"),
            ]
        )
    )
    r = m.match(src("Into the Night Pt. 3", "Band"))
    assert not r.matched


def test_empty_library() -> None:
    r = Matcher(LibraryIndex([])).match(src("Song", "Artist"))
    assert not r.matched and r.method is MatchMethod.NONE
