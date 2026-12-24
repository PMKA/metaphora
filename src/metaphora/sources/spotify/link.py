"""Pasted Spotify playlist links, and the public embed page used as a fallback.

Spotify's API refuses to list the tracks of some playlists (its own editorial ones). The public
embed page for the same playlist needs no sign-in and lists them, so it is read as a fallback.
The page is not an API: every field is read defensively and a page that does not look right is
an ``EmbedUnavailable``, never a crash.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlparse

from metaphora.core.models import SourcePlaylist, SourcePlaylistSummary, SourceTrack

EMBED_URL = "https://open.spotify.com/embed/playlist/{id}"
PLAYLIST_URL = "https://open.spotify.com/playlist/{id}"

_ID = r"[A-Za-z0-9]{22}"
_BARE = re.compile(rf"^{_ID}$")
_URI = re.compile(rf"^spotify:(?:user:[^:\s]+:)?playlist:({_ID})$")
_URL = re.compile(
    rf"^https?://open\.spotify\.com/(?:intl-[a-z]{{2,3}}(?:-[A-Za-z]{{2,4}})?/)?"
    rf"(?:embed/)?(?:user/[^/\s]+/)?playlist/({_ID})/?$"
)
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class InvalidPlaylistLink(ValueError):
    """The pasted text is not a Spotify playlist link."""


class EmbedUnavailable(RuntimeError):
    """The embed page could not be read as a playlist."""


def parse_playlist_ref(text: str) -> str:
    """The playlist id from a pasted link, ``spotify:playlist:<id>`` URI or bare id.

    Query strings (``?si=...``) and fragments are dropped. Only open.spotify.com links are
    accepted; the id is all that is kept, every request is built from it.
    """
    raw = (text or "").strip()
    for sep in ("?", "#"):
        raw = raw.split(sep, 1)[0]
    for pattern in (_URL, _URI, _BARE):
        m = pattern.match(raw)
        if m:
            return m.group(1) if pattern.groups else raw
    raise InvalidPlaylistLink(
        "That doesn't look like a Spotify playlist link. Paste an "
        "open.spotify.com/playlist/... link or a spotify:playlist:... URI."
    )


def _artists(subtitle: Any) -> tuple[str, ...]:
    # The embed joins artists with a comma and a no-break space.
    if not isinstance(subtitle, str):
        return ()
    return tuple(p for p in (s.replace("\xa0", " ").strip() for s in subtitle.split(",")) if p)


def _track(item: Any, index: int) -> SourceTrack | None:
    if not isinstance(item, dict) or item.get("entityType", "track") != "track":
        return None
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    uri = item.get("uri")
    m = re.fullmatch(r"spotify:track:([A-Za-z0-9]+)", uri) if isinstance(uri, str) else None
    artists = _artists(item.get("subtitle"))
    if m:
        track_id, url = m.group(1), f"https://open.spotify.com/track/{m.group(1)}"
    else:
        # No usable id: derive a stable one so a refresh keeps the same track row.
        key = f"{index}|{title}|{'|'.join(artists)}"
        digest = hashlib.sha1(key.encode()).hexdigest()[:22]
        track_id, url = f"embed:{digest}", None
    duration = item.get("duration")
    return SourceTrack(
        source_id=track_id,
        title=title.strip(),
        artists=artists,
        duration_ms=duration if isinstance(duration, int) and duration > 0 else None,
        url=url,
    )


def _size(source: dict[str, Any]) -> int:
    w, h = source.get("width"), source.get("height")
    return w * h if isinstance(w, int) and isinstance(h, int) else 0


def _cover(entity: dict[str, Any]) -> str | None:
    art = entity.get("coverArt")
    sources = art.get("sources") if isinstance(art, dict) else None
    if not isinstance(sources, list):
        return None
    urls = [s for s in sources if isinstance(s, dict) and isinstance(s.get("url"), str)]
    # Only Spotify's own image hosts: the URL comes from a page we do not control.
    urls = [s for s in urls if _is_spotify_image(s["url"])]
    if not urls:
        return None
    url: str = max(urls, key=_size)["url"]
    return url


def _is_spotify_image(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return url.startswith("https://") and host.endswith((".scdn.co", ".spotifycdn.com"))


def parse_embed(html: str, playlist_id: str) -> SourcePlaylist:
    """Read a playlist (name, owner, cover, tracks) from the embed page's HTML."""
    m = _NEXT_DATA.search(html or "")
    if not m:
        raise EmbedUnavailable("Spotify's public playlist page had no playlist data.")
    try:
        data = json.loads(m.group(1))
        entity = data["props"]["pageProps"]["state"]["data"]["entity"]
    except (ValueError, KeyError, TypeError) as exc:
        raise EmbedUnavailable("Spotify's public playlist page had no playlist data.") from exc
    if not isinstance(entity, dict) or entity.get("type") != "playlist":
        raise EmbedUnavailable("Spotify's public playlist page had no playlist data.")
    items = entity.get("trackList")
    if not isinstance(items, list) or not items:
        raise EmbedUnavailable("Spotify's public playlist page lists no tracks.")
    tracks: list[SourceTrack] = []
    skipped = 0
    for i, item in enumerate(items):
        t = _track(item, i)
        if t is None:
            skipped += 1
        else:
            tracks.append(t)
    name = entity.get("title") or entity.get("name")
    owner = entity.get("subtitle")
    summary = SourcePlaylistSummary(
        source_id=playlist_id,
        name=name.strip() if isinstance(name, str) and name.strip() else "Untitled",
        owner=owner.strip() if isinstance(owner, str) else "",
        owned_by_user=False,
        track_count=len(tracks),
        image_url=_cover(entity),
        url=PLAYLIST_URL.format(id=playlist_id),
    )
    return SourcePlaylist(summary, tracks, skipped)
