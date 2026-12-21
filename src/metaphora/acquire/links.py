"""Search links to stores that sell downloads, for tracks the library doesn't have."""

from __future__ import annotations

from urllib.parse import quote_plus


def store_links(
    templates: dict[str, str], artists: list[str], title: str, album: str = ""
) -> list[dict[str, str]]:
    query = quote_plus(f"{artists[0] if artists else ''} {title}".strip())
    album_query = quote_plus(f"{artists[0] if artists else ''} {album}".strip())
    return [
        {"store": name, "url": tpl.format(query=query, album_query=album_query)}
        for name, tpl in templates.items()
    ]
