"""Navidrome target plugin."""

from __future__ import annotations

from metaphora.core.plugins import PluginContext
from metaphora.targets.navidrome.target import NavidromeTarget

__all__ = ["NavidromeTarget", "NavidromeTargetFactory"]


def NavidromeTargetFactory(ctx: PluginContext) -> NavidromeTarget | None:
    s = ctx.settings
    if not (s.navidrome_url and s.navidrome_user and s.navidrome_password):
        return None
    return NavidromeTarget(
        ctx.http,
        s.navidrome_url,
        s.navidrome_user,
        s.navidrome_password.get_secret_value(),
        public=s.navidrome_public_playlists,
    )
