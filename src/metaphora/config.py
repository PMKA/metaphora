"""Settings, read from environment variables (prefix METAPHORA_) or a .env file."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from metaphora.core.schedule import Schedule

DEFAULT_STORE_LINKS = {
    "Qobuz": "https://www.qobuz.com/search?q={query}",
    "Bandcamp": "https://bandcamp.com/search?q={query}&item_type=t",
    "7digital": "https://www.7digital.com/search?q={query}",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="METAPHORA_", env_file=".env", env_nested_delimiter="__", extra="ignore"
    )

    # Server
    host: str = "0.0.0.0"
    port: int = 8484
    base_url: str = Field(
        default="http://127.0.0.1:8484",
        description="Address people open Metaphora at. Used to build the Spotify redirect URI.",
    )
    data_dir: Path = Path("/data")
    log_level: str = "INFO"
    ui_password: SecretStr | None = Field(
        default=None, description="Legacy Basic-auth password (superseded by DB users)."
    )
    secret_key: SecretStr | None = Field(
        default=None,
        description=(
            "Key for encrypting stored UI credentials and TOTP seeds. If unset, one is "
            "generated into the data directory."
        ),
    )

    # Plugins
    source: str = "spotify"
    target: str = "navidrome"

    # Spotify
    spotify_client_id: str | None = None
    spotify_redirect_uri: str | None = Field(
        default=None, description="Defaults to {base_url}/api/auth/spotify/callback."
    )
    spotify_include_liked: bool = False
    spotify_market: str | None = None

    # Navidrome
    navidrome_url: str | None = None
    navidrome_user: str | None = None
    navidrome_password: SecretStr | None = None
    navidrome_public_playlists: bool = False
    navidrome_playlist_prefix: str = ""

    # Sync
    sync_interval_minutes: int = Field(
        default=360,
        ge=0,
        description="Starting schedule: minutes between syncs, 0 for off. Change it in the UI.",
    )
    sync_times: str = Field(
        default="", description="Starting schedule as times of day, e.g. '03:00,15:30'."
    )
    timezone: str = Field(
        default_factory=lambda: os.environ.get("TZ") or "UTC",
        description="Time zone for daily sync times. Defaults to TZ.",
    )
    sync_on_start: bool = False
    fuzzy_min_score: float = 90.0

    # Import inbox
    inbox_dir: Path | None = None
    library_dir: Path | None = None
    import_subdir: str = ""
    import_settle_seconds: float = 20.0
    import_delete_duplicates: bool = False
    import_layout: str = Field(
        default="{artist}/{album}{album_year}/{trackpad}{title}{ext}",
        description=(
            "Destination layout template. Placeholders: {artist} {album} {year} "
            "{album_year} {track} {trackpad} {disc} {title} {ext}. "
            "e.g. {artist}/{album}/{title}{ext} for year-in-tags-only."
        ),
    )
    import_multidisc: Literal["flat", "subfolder"] = Field(
        default="flat",
        description="'flat' keeps D-NN prefixes; 'subfolder' puts disc>1 tracks in CDn/.",
    )
    import_nd_dedup: bool = Field(
        default=True,
        description="Check the Navidrome library (ISRC, then title+artist+album) before filing.",
    )

    # Spotify downloads (spotify-lossless binary)
    download_enabled: bool = Field(
        default=True, description="Master switch for downloading missing tracks from Spotify."
    )
    download_workers: int = Field(
        default=1, ge=1, le=3, description="Concurrent download jobs (each uses ~440-600 MB)."
    )
    download_gap_seconds: float = Field(
        default=2.5, ge=0, le=60, description="Pause between download jobs to pace Spotify."
    )
    download_auto_limit: int = Field(
        default=50, ge=0, description="Max tracks auto-queued per sync; 0 means unlimited."
    )
    download_quality: Literal["best", "flac", "ogg320", "ogg160", "aac"] = Field(
        default="flac", description="Default quality tier for downloads."
    )
    download_auto: bool = Field(
        default=False, description="Also queue every missing track after each sync."
    )
    download_bin: Path | None = Field(
        default=None, description="spotify-lossless binary; defaults to the bundled one."
    )
    download_credentials: Path | None = Field(
        default=None,
        description="spotify-lossless credentials; default {data_dir}/spotify-credentials.json.",
    )
    download_timeout: float = Field(default=1800.0, gt=0)
    download_proxy: str | None = Field(
        default=None,
        description="Proxy for downloads, e.g. http://192.168.1.50:8888 (PIA VPN LXC).",
    )

    # Download providers
    download_sources: str = Field(
        default="tidal,spotify",
        description="Provider order for resolving/downloading missing tracks.",
    )
    download_source_mode: Literal["fallback", "single"] = Field(
        default="fallback",
        description=(
            "'fallback' tries enabled sources in order; 'single' allows only the "
            "first enabled source and refuses the others."
        ),
    )
    spotify_download_enabled: bool = Field(
        default=True, description="Allow Spotify as a download source."
    )
    tidal_enabled: bool = Field(
        default=True, description="Allow Tidal as a download source (needs a tiddl session)."
    )
    tidal_quality: Literal["high", "max"] = Field(
        default="high",
        description="Tidal quality: high = FLAC 16/44.1, max = up to 24/192 when offered.",
    )
    tiddl_path: Path | None = Field(
        default=None,
        description="tiddl config dir (auth.json, config.toml); defaults to $TIDDL_PATH.",
    )
    tiddl_bin: Path | None = Field(
        default=None, description="tiddl binary; defaults to tiddl on PATH."
    )
    tidal_country: str | None = Field(
        default=None, description="Tidal country code; defaults to the session's country."
    )
    tidal_hourly_cap: int = Field(
        default=100, ge=0, description="Soft cap on Tidal download attempts per hour."
    )
    tidal_gap_seconds: float = Field(
        default=5.0, ge=0, le=300, description="Minimum gap between Tidal download starts."
    )
    tidal_concurrency: int = Field(
        default=2,
        ge=1,
        le=3,
        description=(
            "Concurrent Tidal (tiddl) download jobs, within the worker pool; the hourly "
            "cap and gap stay Tidal-wide."
        ),
    )

    # Missing tracks
    store_links: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_STORE_LINKS))

    # Lidarr (optional)
    lidarr_url: str | None = None
    lidarr_api_key: SecretStr | None = None
    lidarr_root_folder: str | None = None
    lidarr_quality_profile_id: int | None = None
    lidarr_metadata_profile_id: int | None = None

    @field_validator(
        "ui_password",
        "secret_key",
        "spotify_client_id",
        "spotify_redirect_uri",
        "navidrome_url",
        "navidrome_user",
        "navidrome_password",
        mode="before",
    )
    @classmethod
    def _blank_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("base_url", "navidrome_url", "lidarr_url")
    @classmethod
    def _no_trailing_slash(cls, v: str | None) -> str | None:
        return v.rstrip("/") if v else v

    def default_schedule(self) -> Schedule:
        if self.sync_times.strip():
            times = tuple(t for t in self.sync_times.replace(" ", "").split(",") if t)
            return Schedule("daily", self.sync_interval_minutes or 360, times, self.timezone)
        if self.sync_interval_minutes > 0:
            return Schedule("interval", self.sync_interval_minutes, (), self.timezone)
        return Schedule("off", 360, (), self.timezone)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "metaphora.db"

    @property
    def redirect_uri(self) -> str:
        return self.spotify_redirect_uri or f"{self.base_url}/api/auth/spotify/callback"

    @property
    def import_enabled(self) -> bool:
        return self.inbox_dir is not None and self.library_dir is not None

    @property
    def lidarr_enabled(self) -> bool:
        return bool(self.lidarr_url and self.lidarr_api_key and self.lidarr_root_folder)

    @property
    def download_source_order(self) -> list[str]:
        """Known provider names from ``download_sources``, in order, without duplicates."""
        order: list[str] = []
        for raw in self.download_sources.replace(" ", "").split(","):
            name = raw.strip().lower()
            if name in ("tidal", "spotify") and name not in order:
                order.append(name)
        return order

    @property
    def tiddl_dir(self) -> Path:
        if self.tiddl_path is not None:
            return self.tiddl_path
        env = os.environ.get("TIDDL_PATH")
        return Path(env) if env else self.data_dir / "tiddl"
