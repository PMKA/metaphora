from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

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
    auto_followed: bool = False
    manual: bool = False


class PlaylistPatch(BaseModel):
    enabled: bool


class PlaylistAdd(BaseModel):
    link: str = Field(min_length=1, max_length=500)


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
    quality: Literal["best", "flac", "ogg320", "ogg160", "aac", "high", "max"] | None = None
    retry: bool = False
    source: str | None = None
    # Album fill: True/False forces the choice; None follows the household album mode.
    include_albums: bool | None = None
    # Explicit release pick for a single row (Tidal album id).
    album_id: str | None = None


class DownloadAttemptOut(BaseModel):
    source: str
    status: str
    reason: str = ""


class DownloadOut(BaseModel):
    id: str
    source: str = "spotify"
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
    provider_id: str | None = None
    matched_by: str | None = None
    match_score: float | None = None
    matched_label: str | None = None
    attempts: list[DownloadAttemptOut] = []
    candidate_tried: list[dict[str, Any]] = []
    alternatives: list[dict[str, Any]] = []
    pinned: bool = False
    album_group_id: int | None = None
    album_title: str | None = None
    auto: bool = False
    created_at: datetime
    updated_at: datetime


class CandidateChoiceIn(BaseModel):
    provider_id: str | None = None
    skip: bool = False


class TidalStatusOut(BaseModel):
    enabled: bool
    healthy: bool
    paused_until: datetime | None = None
    pause_reason: str | None = None
    configured: bool = False
    signed_in: bool = False
    expired: bool = False
    binary: bool = False
    status: str = "missing_binary"
    detail: str = ""
    account: str | None = None
    country: str | None = None
    quality: str = "high"
    expires_at: datetime | None = None
    last_refreshed_at: datetime | None = None
    refresh_available: bool = False


class SpotifyStatusOut(BaseModel):
    enabled: bool
    healthy: bool
    paused_until: datetime | None = None
    pause_reason: str | None = None
    configured: bool = False
    signed_in: bool = False
    detail: str = ""
    account: str | None = None
    quality: str = "flac"


class SourceQualityOut(BaseModel):
    id: str
    label: str
    note: str = ""
    available: bool | None = None


class SourceOut(BaseModel):
    """One download source: settings, login/health state and its formats."""

    name: str
    label: str
    description: str = ""
    enabled: bool
    order: int
    quality: str
    qualities: list[SourceQualityOut] = []
    quality_verified: bool = False
    login: str = "none"
    state: str = "unknown"
    ready: bool = False
    configured: bool = False
    signed_in: bool = False
    expired: bool = False
    binary: bool = False
    detail: str = ""
    account: str | None = None
    country: str | None = None
    paused_until: datetime | None = None
    pause_reason: str | None = None
    hourly_cap: int | None = None
    expires_at: datetime | None = None
    last_refreshed_at: datetime | None = None
    refresh_available: bool = False
    allowed: bool = True


class SourceLoginOut(BaseModel):
    source: str
    state: str
    url: str | None = None
    code: str | None = None
    detail: str = ""
    started_at: datetime | None = None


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
    mode: str = "fallback"
    sources: list[str] = []
    source_list: list[SourceOut] = []
    spotify_enabled: bool = True
    tidal_enabled: bool = True
    tidal_quality: str = "high"
    tidal_hourly_cap: int = 100
    tidal_concurrency: int = 2
    album_mode: str = "ask"
    tidal: TidalStatusOut
    spotify: SpotifyStatusOut


class DownloadSettingsIn(BaseModel):
    quality: Literal["best", "flac", "ogg320", "ogg160", "aac"] | None = None
    auto: bool | None = None
    workers: int | None = Field(default=None, ge=1, le=3)
    max_auto: int | None = Field(default=None, ge=0)
    mode: Literal["fallback", "single"] | None = None
    sources: list[str] | None = None
    source_enabled: dict[str, bool] | None = None
    source_quality: dict[str, str] | None = None
    spotify_enabled: bool | None = None
    tidal_enabled: bool | None = None
    tidal_quality: Literal["high", "max"] | None = None
    tidal_concurrency: int | None = Field(default=None, ge=1, le=3)
    album_mode: Literal["song_only", "ask", "whole_album"] | None = None


class AlbumReleaseOut(BaseModel):
    album_id: str
    title: str
    artist: str = ""
    year: str | None = None
    track_total: int = 0
    disc_total: int = 0
    is_compilation: bool = False
    is_single: bool = False
    is_matched: bool = False
    is_default: bool = False


class AlbumTrackOut(BaseModel):
    tidal_id: str
    title: str
    artist: str = ""
    track_number: int | None = None
    disc_number: int | None = None
    duration_s: int | None = None
    isrc: str | None = None
    in_library: bool = False
    missing: bool = True
    is_song: bool = False


class AlbumInfoIn(BaseModel):
    track_id: str
    album_id: str | None = None


class AlbumInfoOut(BaseModel):
    track_id: str
    decision: str = "match"
    reason: str = ""
    tidal_track_id: str | None = None
    release: AlbumReleaseOut | None = None
    releases: list[AlbumReleaseOut] = []
    tracks: list[AlbumTrackOut] = []
    in_library: int = 0
    missing: int = 0
    missing_excluding_song: int = 0
    est_mb: float = 0.0
    est_minutes: float | None = None
    album_queued: bool = False


class AlbumPlanIn(BaseModel):
    track_ids: list[str] = []


class AlbumPlanOut(BaseModel):
    songs: int = 0
    albums: int = 0
    album_tracks: int = 0
    in_library: int = 0
    est_mb: float = 0.0
    est_gb: float = 0.0
    est_minutes: float | None = None
    skipped: int = 0


TidalId = Annotated[str, Field(pattern=r"^[0-9]{1,20}$")]


class SearchTrackOut(BaseModel):
    tidal_id: str
    title: str
    artist: str = ""
    album: str = ""
    album_id: str = ""
    cover_url: str | None = None
    duration_s: int | None = None
    track_number: int | None = None
    disc_number: int | None = None
    flac: bool = True
    hires: bool = False
    available: bool = True
    in_library: bool = False
    status: str = ""  # the download's status when this track was already queued


class SearchAlbumOut(BaseModel):
    album_id: str
    title: str
    artist: str = ""
    year: str | None = None
    track_total: int = 0
    cover_url: str | None = None
    in_library: bool = False


class SearchOut(BaseModel):
    """One page of results; ``limit`` and ``offset`` apply to tracks and albums alike."""

    tracks: list[SearchTrackOut] = []
    albums: list[SearchAlbumOut] = []
    tracks_total: int = 0
    albums_total: int = 0
    offset: int = 0
    limit: int = 0


class SearchAlbumDetailOut(SearchAlbumOut):
    tracks: list[SearchTrackOut] = []


class TidalDownloadIn(BaseModel):
    type: Literal["track", "album"]
    tidal_id: TidalId
    quality: Literal["high", "max"] | None = None  # None: the quality chosen in Setup


class TidalDownloadOut(BaseModel):
    title: str = ""
    artist: str = ""
    queued: int = 0
    skipped_existing: int = 0
    skipped_library: int = 0
    skipped_no_flac: int = 0
    group_paused: bool = False  # the album is paused in Downloads, so its jobs wait
    reason: str = ""  # "paused" when Tidal is paused and nothing was queued
    paused_until: datetime | None = None


class DownloadQueueOut(BaseModel):
    """Result of POST /api/downloads; ``reason`` says why nothing could be queued."""

    queued: int
    album_tracks_queued: int = 0
    albums_queued: int = 0
    album_tracks_in_library: int = 0
    # "" (normal), "paused" (every active source is paused) or "no_source_ready".
    reason: str = ""
    paused_until: datetime | None = None
    paused_sources: list[str] = []
    # Set when the list was big enough to queue in the background (HTTP 202): the
    # counts above are then zero; poll GET /api/downloads/enqueue/{job_id}.
    job_id: str | None = None
    total: int = 0


class EnqueueJobOut(BaseModel):
    """Progress of a background bulk enqueue."""

    job_id: str
    status: Literal["running", "done", "failed"]
    total: int
    processed: int = 0
    queued: int = 0
    error: str = ""
    # Filled when status == "done": the same fields POST /api/downloads returns inline.
    result: DownloadQueueOut | None = None


class AlbumGroupOut(BaseModel):
    id: int
    tidal_album_id: str
    title: str
    artist: str = ""
    year: str | None = None
    track_total: int = 0
    in_library: int = 0
    paused: bool = False
    cancelled: bool = False
    status: str = "active"
    queued: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0
    refused: int = 0
    skipped: int = 0
    cancelled_jobs: int = 0
    to_fetch: int = 0
    fetched: int = 0
    created_at: datetime
    updated_at: datetime


class AutoPlaylistOut(BaseModel):
    id: str
    name: str
    owner: str = ""
    url: str | None = None
    total: int = 0
    enabled: bool = False
    synced_at: datetime | None = None


class AutoLastRunOut(BaseModel):
    at: datetime | None = None
    queued: int = 0
    albums: int = 0
    album_tracks: int = 0


class AutoStatusOut(BaseModel):
    enabled: bool = False
    paused: bool = False
    follow_new_playlists: bool = False
    since: datetime | None = None
    max_per_run: int = 50
    hourly_cap: int = 100
    album_mode: str = "ask"
    last_sync_at: datetime | None = None
    next_sync_at: datetime | None = None
    last_run: AutoLastRunOut | None = None
    auto_jobs: dict[str, int] = {}
    waiting: dict[str, int] = {}
    auto_followed_playlists: list[AutoPlaylistOut] = []


class AutoSettingsIn(BaseModel):
    enabled: bool | None = None
    paused: bool | None = None
    follow_new_playlists: bool | None = None
    max_per_run: int | None = Field(default=None, ge=0)


class DownloadSourcesOut(BaseModel):
    mode: str = "fallback"
    single_source: str | None = None
    sources: list[SourceOut] = []


class TidalMatchOut(BaseModel):
    provider_id: str
    title: str
    artist: str
    album: str = ""
    duration_s: int | None = None
    isrc: str | None = None
    method: str
    score: float
    label: str


class DownloadPreviewOut(BaseModel):
    id: str
    title: str
    artists: list[str]
    album: str
    duration_ms: int | None
    isrc: str | None
    decision: str
    reason: str = ""
    tidal: TidalMatchOut | None = None


class DownloadPreviewIn(BaseModel):
    track_ids: list[str]


class TidalTestOut(BaseModel):
    ok: bool
    status: str
    detail: str
    account: str | None = None
    country: str | None = None


class MatchOut(BaseModel):
    id: str
    title: str
    artists: list[str]
    album: str
    duration_ms: int | None
    isrc: str | None
    playlists: list[str] = []
    decision: str
    method: str = ""
    score: float | None = None
    reason: str = ""
    reason_key: str = ""
    reason_label: str = ""
    tidal_id: str | None = None
    tidal_title: str | None = None
    tidal_artist: str | None = None
    tidal_duration_s: int | None = None
    tidal_isrc: str | None = None
    resolver_version: int
    resolved_at: datetime
    ignored: bool = False
    in_library: bool = False
    job_status: str | None = None
    job_source: str | None = None
    job_provider_id: str | None = None


class MatchIgnoredIn(BaseModel):
    ignored: bool = True


class MatchQueueIn(BaseModel):
    track_ids: list[str] | None = None
    source: str | None = None


class MatchQueueOut(BaseModel):
    queued: int
    skipped_not_match: int = 0
    skipped_ignored: int = 0
    skipped_in_library: int = 0
    skipped_already_queued: int = 0
    skipped_same_tidal: int = 0
    skipped_other: int = 0


class UnqueueOut(BaseModel):
    removed: int


class ResolveRequest(BaseModel):
    track_ids: list[str] | None = None
    force: bool = False


class ResolveStatusOut(BaseModel):
    running: bool
    total: int
    done: int
    errors: int
    current: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_error: str = ""


class DownloadProgressOut(BaseModel):
    queued: int
    running: int
    done: int
    failed: int
    refused: int
    skipped: int
    total: int
    done_last_hour: int
    per_hour: float
    eta_hours: float | None = None
    bytes_done_total: int
    avg_mb_per_track: float | None = None
    est_remaining_gb: float | None = None
    paused: bool = False
    paused_until: datetime | None = None
    tidal_paused_until: datetime | None = None
    spotify_paused_until: datetime | None = None
    tidal_pause_reason: str | None = None
    spotify_pause_reason: str | None = None
    last_error: str = ""
    last_error_title: str | None = None
    last_error_at: datetime | None = None


class PauseIn(BaseModel):
    source: Literal["tidal", "spotify", "all"] = "all"
    minutes: int = Field(default=60, ge=1, le=7 * 24 * 60)


class ResumeIn(BaseModel):
    source: Literal["tidal", "spotify", "all"] = "all"


class PauseOut(BaseModel):
    paused: bool = False
    paused_until: datetime | None = None
    tidal_paused_until: datetime | None = None
    spotify_paused_until: datetime | None = None
    tidal_pause_reason: str | None = None
    spotify_pause_reason: str | None = None


class CancelRowIn(BaseModel):
    source: str


class CancelOut(BaseModel):
    cancelled: int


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
    tidal_status: str = "missing_binary"
    tidal_signed_in: bool = False
    tidal_account: str | None = None
    tidal_country: str | None = None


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
