"""Spotify source plugin."""

from __future__ import annotations

from metaphora.core.plugins import PluginContext
from metaphora.sources.spotify.auth import NotConnected, SpotifyAuth
from metaphora.sources.spotify.source import SpotifySource

__all__ = ["NotConnected", "SpotifyAuth", "SpotifySource", "SpotifySourceFactory"]


def SpotifySourceFactory(ctx: PluginContext) -> SpotifySource | None:
    s = ctx.settings
    if not s.spotify_client_id:
        return None
    auth = SpotifyAuth(ctx.http, ctx.kv, s.spotify_client_id, s.redirect_uri)
    return SpotifySource(
        ctx.http, auth, include_liked=s.spotify_include_liked, market=s.spotify_market
    )
