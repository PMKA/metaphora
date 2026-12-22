"""Matching source tracks to tracks already in the target library.

The rule is *never guess*. A match is made in this order, and the first step that
finds exactly one recording wins:

1. **ISRC**: the library file's ISRC tag equals the source's ISRC.
2. **Exact**: normalised title and artist are equal and the durations agree.
3. **Fuzzy**: close title and artist, same version (live, remix, acoustic...),
   durations agree, and the best candidate clearly beats the runner-up.

Anything else is left unmatched, with the closest candidates attached so a person
can choose one in the UI.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from rapidfuzz import fuzz, process

from metaphora.core.models import Candidate, LibraryTrack, MatchMethod, MatchResult, SourceTrack

# Words that mean "a different recording". If one title has them and the other
# doesn't, the tracks never match automatically.
VERSION_WORDS = frozenset(
    {
        "live", "acoustic", "remix", "rmx", "mix", "edit", "instrumental", "demo", "unplugged",
        "karaoke", "acapella", "cappella", "orchestral", "rework", "dub", "extended", "session",
        "sessions", "reprise", "sped", "slowed", "piano", "stripped", "radio", "club", "vip",
    }
)  # fmt: skip

_BRACKETS = re.compile(r"[\(\[\{]([^\)\]\}]*)[\)\]\}]")
_DASH_SUFFIX = re.compile(r"\s+-\s+(.+)$")
_FEAT = re.compile(r"\b(feat|ft|featuring|with)\b\.?.*$")
_REMASTER = re.compile(r"^(\d{4}\s+)?(digital(ly)?\s+)?remaster(ed)?(\s+version)?(\s+\d{4})?$")
_NOISE = re.compile(
    r"^(explicit|clean|album version|single version|original version|original mix|mono|stereo|"
    r"bonus track|deluxe( edition)?|remastered|\d{4} version)$"
)
_ARTIST_SPLIT = re.compile(
    r"\s*(?:;|/|,|\s&\s|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bx\b|\bvs\.?\b)\s*"
)
_NON_WORD = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")


def fold(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse spaces."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = text.replace("&", " and ").replace("’", "'").replace("'", "")
    text = _NON_WORD.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def _is_noise(fragment: str) -> bool:
    f = fold(fragment)
    return not f or bool(_REMASTER.match(f) or _NOISE.match(f) or _FEAT.match(f))


def clean_title(title: str) -> str:
    """Drop remaster tags, 'feat.' credits and similar noise; keep version words."""

    def keep_bracket(m: re.Match[str]) -> str:
        return "" if _is_noise(m.group(1)) else f" {m.group(1)} "

    t = _BRACKETS.sub(keep_bracket, title)
    while (m := _DASH_SUFFIX.search(t)) and _is_noise(m.group(1)):
        t = t[: m.start()]
    t = fold(t)
    return _FEAT.sub("", t).strip()


def version_words(title: str) -> frozenset[str]:
    return frozenset(w for w in clean_title(title).split() if w in VERSION_WORDS)


def artist_keys(names: Iterable[str]) -> frozenset[str]:
    """All the ways an artist string can be looked up: whole and split into parts."""
    keys: set[str] = set()
    for name in names:
        if not name:
            continue
        whole = fold(name)
        keys.add(_strip_the(whole))
        for part in _ARTIST_SPLIT.split(name.casefold()):
            p = _strip_the(fold(part))
            if p:
                keys.add(p)
    keys.discard("")
    return frozenset(keys)


def _strip_the(name: str) -> str:
    return name[4:] if name.startswith("the ") else name


def _duration_ok(src: SourceTrack, lib: LibraryTrack, tolerance_s: float) -> bool | None:
    """True/False when both durations are known, None when one is missing."""
    if src.duration_ms is None or lib.duration_s is None:
        return None
    return abs(src.duration_ms / 1000 - lib.duration_s) <= tolerance_s


def _duration_gap(src: SourceTrack, lib: LibraryTrack) -> float:
    if src.duration_ms is None or lib.duration_s is None:
        return 999.0
    return abs(src.duration_ms / 1000 - lib.duration_s)


@dataclass(frozen=True, slots=True)
class MatcherConfig:
    exact_duration_tolerance_s: float = 3.0
    fuzzy_duration_tolerance_s: float = 5.0
    fuzzy_min_score: float = 90.0
    fuzzy_min_artist: float = 85.0
    fuzzy_min_margin: float = 3.0
    candidates_kept: int = 3


@dataclass(frozen=True, slots=True)
class _Entry:
    track: LibraryTrack
    title: str
    artists: frozenset[str]
    album: str
    versions: frozenset[str]


class LibraryIndex:
    """In-memory index of the target library, rebuilt at the start of each sync."""

    def __init__(self, tracks: Iterable[LibraryTrack]) -> None:
        self._entries: list[_Entry] = []
        self._by_isrc: dict[str, list[_Entry]] = defaultdict(list)
        self._by_title: dict[str, list[_Entry]] = defaultdict(list)
        self._by_id: dict[str, LibraryTrack] = {}
        for t in tracks:
            e = _Entry(
                track=t,
                title=clean_title(t.title),
                artists=artist_keys(t.all_artists),
                album=fold(t.album),
                versions=version_words(t.title),
            )
            self._entries.append(e)
            self._by_id[t.target_id] = t
            for isrc in t.isrcs:
                if isrc.strip():
                    self._by_isrc[isrc.strip().upper()].append(e)
            self._by_title[e.title].append(e)
        self._titles = [e.title for e in self._entries]

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, target_id: str) -> LibraryTrack | None:
        return self._by_id.get(target_id)


class Matcher:
    def __init__(self, index: LibraryIndex, config: MatcherConfig | None = None) -> None:
        self.index = index
        self.config = config or MatcherConfig()

    def match(self, src: SourceTrack) -> MatchResult:
        return self._by_isrc(src) or self._exact(src) or self._fuzzy(src)

    # -- steps ---------------------------------------------------------------

    def _pick(self, src: SourceTrack, entries: list[_Entry]) -> _Entry:
        """Choose among copies of the same recording: same album first, then duration."""
        album = fold(src.album)
        return min(entries, key=lambda e: (e.album != album, _duration_gap(src, e.track)))

    def _by_isrc(self, src: SourceTrack) -> MatchResult | None:
        if not src.isrc:
            return None
        entries = self.index._by_isrc.get(src.isrc.strip().upper())
        if not entries:
            return None
        best = self._pick(src, entries)
        return MatchResult(src, MatchMethod.ISRC, best.track, 100.0)

    def isrc_sanity_problem(self, src: SourceTrack, track: LibraryTrack) -> str:
        """Why an ISRC hit looks like a different recording ('' when it agrees).

        ISRCs collide in practice: a wrong track can carry the source's code. An ISRC
        hit therefore also has to agree on title, artist and version words: the same
        artist threshold as the fuzzy matcher and the title-only similarity threshold
        (fuzzy_min_score), which is stricter than the fuzzy matcher's composite score.
        """
        entry = _Entry(
            track=track,
            title=clean_title(track.title),
            artists=artist_keys(track.all_artists),
            album=fold(track.album),
            versions=version_words(track.title),
        )
        src_artists = artist_keys(src.artists)
        if src_artists and entry.artists:
            artist_sim = max(
                (fuzz.token_sort_ratio(a, b) for a in src_artists for b in entry.artists),
                default=0.0,
            )
            if artist_sim < self.config.fuzzy_min_artist:
                return "different artist"
        if entry.versions != version_words(src.title):
            return "different version"
        src_title = clean_title(src.title)
        title_sim = max(
            fuzz.ratio(src_title, entry.title), fuzz.token_sort_ratio(src_title, entry.title)
        )
        if title_sim < self.config.fuzzy_min_score:
            return "different title"
        return ""

    def _exact(self, src: SourceTrack) -> MatchResult | None:
        title = clean_title(src.title)
        src_artists = artist_keys(src.artists)
        versions = version_words(src.title)
        tol = self.config.exact_duration_tolerance_s
        hits = [
            e
            for e in self.index._by_title.get(title, ())
            if e.artists & src_artists
            and e.versions == versions
            and _duration_ok(src, e.track, tol) is not False
        ]
        if not hits:
            return None
        best = self._pick(src, hits)
        return MatchResult(src, MatchMethod.EXACT, best.track, 100.0)

    def _score(
        self,
        src: SourceTrack,
        src_title: str,
        src_artists: frozenset[str],
        e: _Entry,
    ) -> tuple[float, float]:
        title_sim = max(fuzz.ratio(src_title, e.title), fuzz.token_sort_ratio(src_title, e.title))
        artist_sim = max(
            (fuzz.token_sort_ratio(a, b) for a in src_artists for b in e.artists), default=0.0
        )
        album_sim = fuzz.token_sort_ratio(fold(src.album), e.album) if src.album and e.album else 50
        return 0.55 * title_sim + 0.35 * artist_sim + 0.10 * album_sim, artist_sim

    def _fuzzy(self, src: SourceTrack) -> MatchResult:
        cfg = self.config
        src_title = clean_title(src.title)
        src_artists = artist_keys(src.artists)
        versions = version_words(src.title)
        if not src_title or not self.index._titles:
            return MatchResult(src, MatchMethod.NONE, reason="nothing to compare")

        pool = process.extract(
            src_title, self.index._titles, scorer=fuzz.ratio, limit=50, score_cutoff=70
        )
        scored: list[tuple[float, _Entry, str]] = []
        for _title, _s, i in pool:
            e = self.index._entries[i]
            score, artist_sim = self._score(src, src_title, src_artists, e)
            problem = ""
            if artist_sim < cfg.fuzzy_min_artist:
                problem = "different artist"
            elif e.versions != versions:
                problem = "different version"
            else:
                ok = _duration_ok(src, e.track, cfg.fuzzy_duration_tolerance_s)
                if ok is False:
                    problem = "different length"
                elif ok is None and score < 95:
                    problem = "length unknown"
            scored.append((score, e, problem))
        scored.sort(key=lambda x: x[0], reverse=True)

        def candidates_with_reasons(*, ambiguous: bool) -> tuple[Candidate, ...]:
            out: list[Candidate] = []
            for s, e, problem in scored[: cfg.candidates_kept]:
                if problem:
                    why = problem
                elif ambiguous and s >= cfg.fuzzy_min_score:
                    why = "ambiguous"
                elif s < cfg.fuzzy_min_score:
                    why = "score too low"
                else:
                    why = ""
                out.append(Candidate(e.track, round(s, 1), why))
            return tuple(out)

        good = [(s, e) for s, e, p in scored if not p and s >= cfg.fuzzy_min_score]
        if not good:
            reason = scored[0][2] if scored and scored[0][2] else "no close match"
            return MatchResult(
                src,
                MatchMethod.NONE,
                candidates=candidates_with_reasons(ambiguous=False),
                reason=reason,
            )

        best_score, best = good[0]
        rivals = [
            (s, e) for s, e in good[1:] if not (e.title == best.title and e.artists & best.artists)
        ]
        if rivals and best_score - rivals[0][0] < cfg.fuzzy_min_margin:
            return MatchResult(
                src,
                MatchMethod.NONE,
                candidates=candidates_with_reasons(ambiguous=True),
                reason="two close candidates",
            )
        same = [e for s, e in good if e.title == best.title and e.artists & best.artists]
        chosen = self._pick(src, same) if len(same) > 1 else best
        return MatchResult(
            src,
            MatchMethod.FUZZY,
            chosen.track,
            round(best_score, 1),
            candidates_with_reasons(ambiguous=False),
        )
