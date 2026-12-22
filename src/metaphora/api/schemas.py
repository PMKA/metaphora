from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class PluginInfo(BaseModel):
    name: str
    configured: bool
    ready: bool = False
    detail: str = ""
    account: str | None = None


class ScheduleOut(BaseModel):
    mode: Literal["off", "interval", "daily"]
    interval_minutes: int
    times: list[str]
    timezone: str
    next_run_at: datetime | None


class ScheduleIn(BaseModel):
    mode: Literal["off", "interval", "daily"]
    interval_minutes: int = 360
    times: list[str] = []
    timezone: str | None = None


class SyncProgress(BaseModel):
    done: int
    total: int
    current: str


class SyncInfo(BaseModel):
    running: bool
    current_run: int | None
    progress: SyncProgress | None
    schedule: ScheduleOut | None
    cooldown_until: datetime | None = None


class Status(BaseModel):
    version: str
    source: PluginInfo
    target: PluginInfo
    sync: SyncInfo
    import_enabled: bool
    lidarr_enabled: bool
    redirect_uri: str


class PlaylistOut(BaseModel):
    id: str
    name: str
    description: str
    owner: str
    owned: bool
    url: str | None
    image_url: str | None
    enabled: bool
    present: bool
    status: str
    error: str | None
    total: int
    matched: int
    skipped: int
    synced_at: datetime | None
    target_id: str | None


class PlaylistPatch(BaseModel):
    enabled: bool


class StoreLink(BaseModel):
    store: str
    url: str


class TrackOut(BaseModel):
    position: int | None = None
    id: str
    title: str
    artists: list[str]
    album: str
    duration_ms: int | None
    isrc: str | None
    url: str | None
    method: str
    score: float
    reason: str
    matched: str | None
    target_id: str | None
    ignored: bool = False
    candidates: list[dict[str, Any]] = []
    links: list[StoreLink] = []
    playlists: list[str] = []


class OverrideIn(BaseModel):
    target_id: str | None = None
    ignored: bool = False


class SyncRequest(BaseModel):
    playlists: list[str] | None = None
    offline: bool = False


class DownloadRequest(BaseModel):
    track_ids: list[str] | None = None
    playlist_ids: list[str] | None = None
    quality: Literal["best", "flac", "ogg320", "ogg160", "aac"] | None = None


class DownloadOut(BaseModel):
    id: str
    title: str
    artists: list[str]
    quality: str
    status: str
    error: str
    file_name: str | None
    bytes_done: int | None = None
    bytes_total_est: int | None = None
    bitrate: int | None = None
    started_at: datetime | None = None
    dest_path: str | None = None
    created_at: datetime
    updated_at: datetime


class DownloadSettingsOut(BaseModel):
    quality: str
    auto: bool
    enabled: bool
    healthy: bool
    qualities: list[str]
    workers: int
    max_auto: int
    gap_seconds: float
    paused_until: datetime | None = None


class DownloadSettingsIn(BaseModel):
    quality: Literal["best", "flac", "ogg320", "ogg160", "aac"] | None = None
    auto: bool | None = None
    workers: int | None = Field(default=None, ge=1, le=3)
    max_auto: int | None = Field(default=None, ge=0)


class RunOut(BaseModel):
    id: int
    trigger: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    playlists: int
    tracks: int
    matched: int
    created: int
    updated: int
    covers: int
    errors: int
    error: str | None
    log: list[dict[str, Any]] | None = None


class ImportOut(BaseModel):
    id: int
    created_at: datetime
    file_name: str
    dest_path: str | None
    artist: str
    album: str
    title: str
    status: str
    message: str


class PasteBack(BaseModel):
    url: str


class LidarrWant(BaseModel):
    artist: str
    album: str


class LibraryHit(BaseModel):
    id: str
    label: str
    duration: int | None


class AuthState(BaseModel):
    needs_setup: bool
    authenticated: bool
    pending_totp: bool = False
    username: str | None = None
    csrf_token: str | None = None
    enrolled: bool = False


class SetupIn(BaseModel):
    token: str
    username: str
    password: str


class SetupOut(BaseModel):
    next: Literal["totp"] = "totp"
    csrf_token: str
    totp_secret: str
    otpauth_uri: str


class TotpSecretOut(BaseModel):
    username: str
    totp_secret: str
    otpauth_uri: str


class LoginIn(BaseModel):
    username: str
    password: str


class LoginOut(BaseModel):
    next: Literal["totp"] = "totp"
    csrf_token: str


class TotpIn(BaseModel):
    code: str


class TotpOut(BaseModel):
    csrf_token: str
    username: str
    recovery_codes: list[str] | None = None
    recovery_codes_left: int


class AccountOut(BaseModel):
    username: str
    recovery_codes_left: int
    created_at: datetime


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


class PasswordOnlyIn(BaseModel):
    password: str


class RecoveryCodesOut(BaseModel):
    recovery_codes: list[str]


class SettingsOut(BaseModel):
    spotify_client_id: str | None
    navidrome_url: str | None
    navidrome_user: str | None
    navidrome_password_set: bool
    secret_key_source: str
    import_layout: str
    import_multidisc: Literal["flat", "subfolder"]
    import_subdir: str
    import_nd_dedup: bool


class SettingsIn(BaseModel):
    spotify_client_id: str | None = None
    navidrome_url: str | None = None
    navidrome_user: str | None = None
    navidrome_password: str | None = None
    import_layout: str | None = None
    import_multidisc: Literal["flat", "subfolder"] | None = None
    import_subdir: str | None = None
    import_nd_dedup: bool | None = None


class ImportPreviewIn(BaseModel):
    layout: str | None = None
    multidisc: Literal["flat", "subfolder"] | None = None
    subdir: str | None = None


class ImportPreviewOut(BaseModel):
    path: str
