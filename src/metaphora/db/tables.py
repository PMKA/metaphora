"""SQLite schema. Change it only together with a new Alembic migration."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """SQLite drops the timezone; store UTC and hand back aware datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSON, list[Any]: JSON}


class KeyValue(Base):
    __tablename__ = "kv"
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Playlist(Base):
    __tablename__ = "playlists"
    source_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    name: Mapped[str] = mapped_column(String(500))
    description: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str] = mapped_column(String(200), default="")
    owned_by_user: Mapped[bool] = mapped_column(Boolean, default=True)
    url: Mapped[str | None] = mapped_column(String(500))
    image_url: Mapped[str | None] = mapped_column(String(1000))
    snapshot: Mapped[str | None] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    present: Mapped[bool] = mapped_column(Boolean, default=True)
    target_id: Mapped[str | None] = mapped_column(String(200))
    cover_hash: Mapped[str | None] = mapped_column(String(64))
    total: Mapped[int] = mapped_column(Integer, default=0)
    matched: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="new")
    error: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # True when a sync discovered this playlist while auto-follow was on.
    auto_followed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # True when the user added it by pasting a link. A sync of the account's own playlists
    # neither marks such a playlist gone nor drops it from the run.
    manual: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class PlaylistTrack(Base):
    __tablename__ = "playlist_tracks"
    playlist_id: Mapped[str] = mapped_column(
        ForeignKey("playlists.source_id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    track_id: Mapped[str] = mapped_column(String(200), index=True)


class Track(Base):
    """A source track and the outcome of matching it."""

    __tablename__ = "tracks"
    source_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    title: Mapped[str] = mapped_column(String(500))
    artists: Mapped[list[Any]] = mapped_column(JSON, default=list)
    album: Mapped[str] = mapped_column(String(500), default="")
    album_artist: Mapped[str | None] = mapped_column(String(500))
    album_date: Mapped[str | None] = mapped_column(String(32))
    album_total: Mapped[int | None] = mapped_column(Integer)
    track_number: Mapped[int | None] = mapped_column(Integer)
    disc_number: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    isrc: Mapped[str | None] = mapped_column(String(32), index=True)
    url: Mapped[str | None] = mapped_column(String(500))
    target_id: Mapped[str | None] = mapped_column(String(200))
    method: Mapped[str] = mapped_column(String(16), default="none")
    score: Mapped[float] = mapped_column(default=0.0)
    reason: Mapped[str] = mapped_column(String(200), default="")
    matched_label: Mapped[str | None] = mapped_column(String(1000))
    candidates: Mapped[list[Any]] = mapped_column(JSON, default=list)
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Override(Base):
    """A person's decision about a track: use this library track, or ignore it."""

    __tablename__ = "overrides"
    source_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    target_id: Mapped[str | None] = mapped_column(String(200))
    ignored: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    playlists: Mapped[int] = mapped_column(Integer, default=0)
    tracks: Mapped[int] = mapped_column(Integer, default=0)
    matched: Mapped[int] = mapped_column(Integer, default=0)
    created: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    covers: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    log: Mapped[list[Any]] = mapped_column(JSON, default=list)


class Import(Base):
    __tablename__ = "imports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    file_name: Mapped[str] = mapped_column(String(1000))
    dest_path: Mapped[str | None] = mapped_column(String(2000))
    artist: Mapped[str] = mapped_column(String(500), default="")
    album: Mapped[str] = mapped_column(String(500), default="")
    title: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text, default="")


class Download(Base):
    """A track queued for download from a provider (Tidal or Spotify).

    Rows are keyed by ``(source_id, source)`` so the same Spotify track can have
    a Tidal attempt and a fallback Spotify attempt. Files land in the import
    inbox, so the existing importer files them into the library and the next
    sync slots them into their playlists.
    """

    __tablename__ = "downloads"
    source_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    source: Mapped[str] = mapped_column(
        String(16), primary_key=True, default="spotify", server_default="spotify", index=True
    )
    url: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(500))
    artists: Mapped[list[Any]] = mapped_column(JSON, default=list)
    quality: Mapped[str] = mapped_column(String(16), default="flac")
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    file_name: Mapped[str | None] = mapped_column(String(1000))
    bytes_done: Mapped[int | None] = mapped_column(Integer)
    bytes_total_est: Mapped[int | None] = mapped_column(Integer)
    bitrate: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    provider_id: Mapped[str | None] = mapped_column(String(200))
    matched_by: Mapped[str | None] = mapped_column(String(16))
    match_score: Mapped[float | None] = mapped_column()
    matched_label: Mapped[str | None] = mapped_column(String(500))
    # Per-source outcome chain for this track: [{"source", "status", "reason"}]
    attempts: Mapped[list[Any]] = mapped_column(JSON, default=list)
    # True when a person picked this source for the job (no fallback allowed).
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    # Tidal candidate ids tried (and why each was refused), newest last.
    candidate_tried: Mapped[list[Any]] = mapped_column(JSON, default=list)
    # Other versions offered for review after the chosen copy could not be streamed.
    alternatives: Mapped[list[Any]] = mapped_column(JSON, default=list)
    # A person picked this exact Tidal candidate ("Use this").
    chosen_candidate_id: Mapped[str | None] = mapped_column(String(64))
    # Album fill: the album group this row belongs to (null for ordinary song jobs).
    album_group_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # Snapshot of the Tidal album track's own metadata, so an album child job
    # (which has no row in ``tracks``) can be verified and tagged on its own.
    album: Mapped[str] = mapped_column(String(500), default="", server_default="")
    album_artist: Mapped[str | None] = mapped_column(String(500))
    album_date: Mapped[str | None] = mapped_column(String(32))
    album_total: Mapped[int | None] = mapped_column(Integer)
    track_number: Mapped[int | None] = mapped_column(Integer)
    disc_number: Mapped[int | None] = mapped_column(Integer)
    isrc: Mapped[str | None] = mapped_column(String(32))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    # True when the automatic sync fetcher queued this job.
    auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class AlbumGroup(Base):
    """One album being fetched as a group of track jobs (album fill)."""

    __tablename__ = "album_groups"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tidal_album_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(500), default="")
    artist: Mapped[str] = mapped_column(String(500), default="")
    year: Mapped[str | None] = mapped_column(String(16))
    track_total: Mapped[int] = mapped_column(Integer, default=0)
    in_library: Mapped[int] = mapped_column(Integer, default=0)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ResolveResult(Base):
    """The latest Tidal resolve decision for one Spotify track.

    Written by the app's preview/resolve paths and by the bulk dry-resolve
    script, so a re-run only has to touch tracks that are new or stale. The
    row is keyed by the Spotify track id; ``ignored`` is the person's skip
    flag and is kept when the resolver rewrites a row.
    """

    __tablename__ = "resolve_results"
    source_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    decision: Mapped[str] = mapped_column(String(16))  # match | refuse
    method: Mapped[str] = mapped_column(String(16), default="")
    score: Mapped[float | None] = mapped_column()
    reason: Mapped[str] = mapped_column(String(200), default="")
    tidal_id: Mapped[str | None] = mapped_column(String(200))
    tidal_title: Mapped[str | None] = mapped_column(String(500))
    tidal_artist: Mapped[str | None] = mapped_column(String(500))
    tidal_duration_s: Mapped[int | None] = mapped_column(Integer)
    tidal_isrc: Mapped[str | None] = mapped_column(String(32))
    resolver_version: Mapped[int] = mapped_column(Integer, default=0)
    resolved_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    ignored: Mapped[bool] = mapped_column(Boolean, default=False)


class User(Base):
    """A UI/API user: password hash, encrypted TOTP secret and hashed recovery codes."""

    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(100), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    totp_secret: Mapped[str] = mapped_column(Text)
    recovery_codes: Mapped[list[Any]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Session(Base):
    """A browser session; the cookie holds the token, only its hash is stored."""

    __tablename__ = "sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    pending: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Setting(Base):
    """UI-managed settings that override env values; secrets are encrypted."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
