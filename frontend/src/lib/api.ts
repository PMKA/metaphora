export type PluginInfo = {
  name: string;
  configured: boolean;
  ready: boolean;
  detail: string;
  account: string | null;
};

export type Status = {
  version: string;
  source: PluginInfo;
  target: PluginInfo;
  sync: {
    running: boolean;
    current_run: number | null;
    progress: { done: number; total: number; current: string } | null;
    schedule: Schedule | null;
    cooldown_until: string | null;
  };
  import_enabled: boolean;
  lidarr_enabled: boolean;
  redirect_uri: string;
};

export type ScheduleMode = "off" | "interval" | "daily";

export type Schedule = {
  mode: ScheduleMode;
  interval_minutes: number;
  times: string[];
  timezone: string;
  next_run_at: string | null;
};

export type Playlist = {
  id: string;
  name: string;
  description: string;
  owner: string;
  owned: boolean;
  url: string | null;
  image_url: string | null;
  enabled: boolean;
  present: boolean;
  status: string;
  error: string | null;
  total: number;
  matched: number;
  skipped: number;
  synced_at: string | null;
  target_id: string | null;
  auto_followed?: boolean;
  manual?: boolean;
};

export type Candidate = { id: string; label: string; score: number; duration: number | null };

export type Track = {
  position: number | null;
  id: string;
  title: string;
  artists: string[];
  album: string;
  duration_ms: number | null;
  isrc: string | null;
  url: string | null;
  method: "isrc" | "exact" | "fuzzy" | "override" | "none";
  score: number;
  reason: string;
  matched: string | null;
  target_id: string | null;
  ignored: boolean;
  candidates: Candidate[];
  links: { store: string; url: string }[];
  playlists: string[];
};

export type Run = {
  id: number;
  trigger: string;
  status: "running" | "ok" | "partial" | "failed";
  started_at: string;
  finished_at: string | null;
  playlists: number;
  tracks: number;
  matched: number;
  created: number;
  updated: number;
  covers: number;
  errors: number;
  error: string | null;
  log: { at: string; level: string; msg: string }[] | null;
};

export type ImportRow = {
  id: number;
  created_at: string;
  file_name: string;
  dest_path: string | null;
  artist: string;
  album: string;
  title: string;
  status: "imported" | "duplicate" | "needs_tags" | "failed";
  message: string;
};

export type LibraryHit = { id: string; label: string; duration: number | null };

export type DownloadAttempt = {
  source: string;
  status: string;
  reason: string;
};

export type DownloadJob = {
  id: string;
  source: "spotify" | "tidal" | string;
  title: string;
  artists: string[];
  quality: string;
  status:
    | "queued"
    | "running"
    | "done"
    | "failed"
    | "no_flac"
    | "not_found"
    | "not_streamable"
    | "needs_review"
    | "no_match"
    | "skipped"
    | "rate_limited"
    | "blocked"
    | "cancelled";
  error: string;
  file_name: string | null;
  bytes_done: number | null;
  bytes_total_est: number | null;
  bitrate: number | null;
  started_at: string | null;
  dest_path: string | null;
  provider_id: string | null;
  matched_by: string | null;
  match_score: number | null;
  matched_label: string | null;
  attempts: DownloadAttempt[];
  candidate_tried: { provider_id?: string; status?: string; reason?: string }[];
  alternatives: {
    provider_id: string;
    title?: string;
    artist?: string;
    album?: string;
    duration_s?: number | null;
    isrc?: string | null;
    quality?: string;
    same_recording?: boolean;
    reason?: string;
  }[];
  pinned: boolean;
  album_group_id?: number | null;
  album_title?: string | null;
  auto?: boolean;
  created_at: string;
  updated_at: string;
};

export type AlbumRelease = {
  album_id: string;
  title: string;
  artist: string;
  year: string | null;
  track_total: number;
  disc_total: number;
  is_compilation: boolean;
  is_single: boolean;
  is_matched: boolean;
  is_default: boolean;
};

export type AlbumTrack = {
  tidal_id: string;
  title: string;
  artist: string;
  track_number: number | null;
  disc_number: number | null;
  duration_s: number | null;
  isrc: string | null;
  in_library: boolean;
  missing: boolean;
  is_song: boolean;
};

export type AlbumInfo = {
  track_id: string;
  decision: string;
  reason: string;
  tidal_track_id: string | null;
  release: AlbumRelease | null;
  releases: AlbumRelease[];
  tracks: AlbumTrack[];
  in_library: number;
  missing: number;
  missing_excluding_song: number;
  est_mb: number;
  est_minutes: number | null;
  album_queued: boolean;
};

export type AlbumPlan = {
  songs: number;
  albums: number;
  album_tracks: number;
  in_library: number;
  est_mb: number;
  est_gb: number;
  est_minutes: number | null;
  skipped: number;
};

export type AlbumGroup = {
  id: number;
  tidal_album_id: string;
  title: string;
  artist: string;
  year: string | null;
  track_total: number;
  in_library: number;
  paused: boolean;
  cancelled: boolean;
  status: "active" | "paused" | "done" | "cancelled" | string;
  queued: number;
  running: number;
  done: number;
  failed: number;
  refused: number;
  skipped: number;
  cancelled_jobs: number;
  to_fetch: number;
  fetched: number;
  created_at: string;
  updated_at: string;
};

export type AutoPlaylist = {
  id: string;
  name: string;
  owner: string;
  url: string | null;
  total: number;
  enabled: boolean;
  synced_at: string | null;
};

export type AutoStatus = {
  enabled: boolean;
  paused: boolean;
  follow_new_playlists: boolean;
  since: string | null;
  max_per_run: number;
  hourly_cap: number;
  album_mode: "song_only" | "ask" | "whole_album" | string;
  last_sync_at: string | null;
  next_sync_at: string | null;
  last_run: { at: string | null; queued: number; albums: number; album_tracks: number } | null;
  auto_jobs: Record<string, number>;
  waiting: Record<string, number>;
  auto_followed_playlists: AutoPlaylist[];
};

export type TidalStatus = {
  enabled: boolean;
  healthy: boolean;
  paused_until: string | null;
  pause_reason: string | null;
  configured: boolean;
  signed_in: boolean;
  expired: boolean;
  binary: boolean;
  status: "ready" | "not_signed_in" | "expired" | "missing_binary" | string;
  detail: string;
  account: string | null;
  country: string | null;
  quality: string;
  expires_at: string | null;
  last_refreshed_at: string | null;
  refresh_available: boolean;
};

export type SpotifyStatus = {
  enabled: boolean;
  healthy: boolean;
  paused_until: string | null;
  pause_reason: string | null;
  configured?: boolean;
  signed_in?: boolean;
  detail?: string;
  account?: string | null;
  quality?: string;
};

export type SearchTrack = {
  tidal_id: string;
  title: string;
  artist: string;
  album: string;
  album_id: string;
  cover_url: string | null;
  duration_s: number | null;
  track_number: number | null;
  disc_number: number | null;
  flac: boolean;
  hires: boolean;
  available: boolean;
  in_library: boolean;
  status: string;
};

export type SearchAlbum = {
  album_id: string;
  title: string;
  artist: string;
  year: string | null;
  track_total: number;
  cover_url: string | null;
  in_library: boolean;
};

export type SearchAlbumDetail = SearchAlbum & { tracks: SearchTrack[] };

export type SearchResults = {
  tracks: SearchTrack[];
  albums: SearchAlbum[];
  tracks_total: number;
  albums_total: number;
  offset: number;
  limit: number;
};

export type TidalDownloadResult = {
  title: string;
  artist: string;
  queued: number;
  skipped_existing: number;
  skipped_library: number;
  skipped_no_flac: number;
  group_paused: boolean;
  reason: string;
  paused_until: string | null;
};

export type SourceQuality = {
  id: string;
  label: string;
  note: string;
  available: boolean | null;
};

export type SourceInfo = {
  name: string;
  label: string;
  description: string;
  enabled: boolean;
  order: number;
  quality: string;
  qualities: SourceQuality[];
  quality_verified: boolean;
  login: "device_code" | "oauth" | string;
  state: string;
  ready: boolean;
  configured: boolean;
  signed_in: boolean;
  expired: boolean;
  binary: boolean;
  detail: string;
  account: string | null;
  country: string | null;
  paused_until: string | null;
  pause_reason: string | null;
  hourly_cap: number | null;
  expires_at: string | null;
  last_refreshed_at: string | null;
  refresh_available: boolean;
  allowed: boolean;
};

export type SourceLogin = {
  source: string;
  state: string;
  url: string | null;
  code: string | null;
  detail: string;
  started_at: string | null;
};

export type DownloadSources = {
  mode: "fallback" | "single" | string;
  single_source: string | null;
  sources: SourceInfo[];
};

export type DownloadSettings = {
  quality: string;
  auto: boolean;
  enabled: boolean;
  healthy: boolean;
  qualities: string[];
  workers: number;
  max_auto: number;
  gap_seconds: number;
  paused_until: string | null;
  mode: "fallback" | "single" | string;
  sources: string[];
  source_list: SourceInfo[];
  spotify_enabled: boolean;
  tidal_enabled: boolean;
  tidal_quality: string;
  tidal_hourly_cap: number;
  tidal_concurrency: number;
  album_mode: "song_only" | "ask" | "whole_album" | string;
  tidal: TidalStatus;
  spotify: SpotifyStatus;
};

export type TidalTest = {
  ok: boolean;
  status: string;
  detail: string;
  account: string | null;
  country: string | null;
};

export type TidalMatch = {
  provider_id: string;
  title: string;
  artist: string;
  album: string;
  duration_s: number | null;
  isrc: string | null;
  method: string;
  score: number;
  label: string;
};

export type DownloadPreview = {
  id: string;
  title: string;
  artists: string[];
  album: string;
  duration_ms: number | null;
  isrc: string | null;
  decision: "match" | "not_found" | "no_match" | "already_in_library" | "duplicate_job" | "error" | string;
  reason: string;
  tidal: TidalMatch | null;
};

export type MatchRow = {
  id: string;
  title: string;
  artists: string[];
  album: string;
  duration_ms: number | null;
  isrc: string | null;
  playlists: string[];
  decision: "match" | "refuse" | string;
  method: string;
  score: number | null;
  reason: string;
  reason_key: string;
  reason_label: string;
  tidal_id: string | null;
  tidal_title: string | null;
  tidal_artist: string | null;
  tidal_duration_s: number | null;
  tidal_isrc: string | null;
  resolver_version: number;
  resolved_at: string;
  ignored: boolean;
  in_library: boolean;
  job_status: string | null;
  job_source: string | null;
  job_provider_id: string | null;
};

export type MatchQueueResult = {
  queued: number;
  skipped_not_match: number;
  skipped_ignored: number;
  skipped_in_library: number;
  skipped_already_queued: number;
  skipped_same_tidal: number;
  skipped_other: number;
};

export type ResolveStatus = {
  running: boolean;
  total: number;
  done: number;
  errors: number;
  current: string;
  started_at: string | null;
  finished_at: string | null;
  last_error: string;
};

export type DownloadProgress = {
  queued: number;
  running: number;
  done: number;
  failed: number;
  refused: number;
  skipped: number;
  total: number;
  done_last_hour: number;
  per_hour: number;
  eta_hours: number | null;
  bytes_done_total: number;
  avg_mb_per_track: number | null;
  est_remaining_gb: number | null;
  paused: boolean;
  paused_until: string | null;
  tidal_paused_until: string | null;
  spotify_paused_until: string | null;
  tidal_pause_reason: string | null;
  spotify_pause_reason: string | null;
  last_error: string;
  last_error_title: string | null;
  last_error_at: string | null;
};

export type PauseState = {
  paused: boolean;
  paused_until: string | null;
  tidal_paused_until: string | null;
  spotify_paused_until: string | null;
  tidal_pause_reason: string | null;
  spotify_pause_reason: string | null;
};

export type AuthState = {
  needs_setup: boolean;
  authenticated: boolean;
  pending_totp: boolean;
  username: string | null;
  csrf_token: string | null;
  enrolled: boolean;
};

export type SetupResult = {
  next: "totp";
  csrf_token: string;
  totp_secret: string;
  otpauth_uri: string;
};

export type TotpSecret = { username: string; totp_secret: string; otpauth_uri: string };

export type TotpResult = {
  csrf_token: string;
  username: string;
  recovery_codes: string[] | null;
  recovery_codes_left: number;
};

export type AccountInfo = { username: string; recovery_codes_left: number; created_at: string };

export type UiSettings = {
  spotify_client_id: string | null;
  navidrome_url: string | null;
  navidrome_user: string | null;
  navidrome_password_set: boolean;
  secret_key_source: string;
  import_layout: string;
  import_multidisc: "flat" | "subfolder";
  import_subdir: string;
  import_nd_dedup: boolean;
  tidal_status: string;
  tidal_signed_in: boolean;
  tidal_account: string | null;
  tidal_country: string | null;
};

let csrfToken: string | null = null;

export function setCsrfToken(token: string | null) {
  csrfToken = token;
}

export interface DownloadQueueResult {
  queued: number;
  album_tracks_queued?: number;
  albums_queued?: number;
  album_tracks_in_library?: number;
  // "" when the queue was usable; "paused" or "no_source_ready" when nothing could be tried.
  reason?: string;
  paused_until?: string | null;
  paused_sources?: string[];
  job_id?: string | null;
  total?: number;
}

export interface EnqueueStatus {
  job_id: string;
  status: "running" | "done" | "failed";
  total: number;
  processed: number;
  queued: number;
  error: string;
  result: DownloadQueueResult | null;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  const res = await fetch(`/api${path}`, {
    method,
    credentials: "same-origin",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const data = await res.json();
      detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, detail);
  }
  return res.status === 204 ? (undefined as T) : ((await res.json()) as T);
}

export const api = {
  authState: async () => {
    const state = await call<AuthState>("GET", "/auth/state");
    setCsrfToken(state.csrf_token);
    return state;
  },
  setup: async (body: { token: string; username: string; password: string }) => {
    const result = await call<SetupResult>("POST", "/auth/setup", body);
    setCsrfToken(result.csrf_token);
    return result;
  },
  setupTotpSecret: () => call<TotpSecret>("GET", "/auth/setup/totp-secret"),
  login: async (body: { username: string; password: string }) => {
    const result = await call<{ next: "totp"; csrf_token: string }>("POST", "/auth/login", body);
    setCsrfToken(result.csrf_token);
    return result;
  },
  loginTotp: async (code: string) => {
    const result = await call<TotpResult>("POST", "/auth/login/totp", { code });
    setCsrfToken(result.csrf_token);
    return result;
  },
  logout: async () => {
    await call<void>("POST", "/auth/logout");
    setCsrfToken(null);
  },
  account: () => call<AccountInfo>("GET", "/account"),
  changePassword: (current_password: string, new_password: string) =>
    call<void>("POST", "/account/password", { current_password, new_password }),
  resetTotp: (password: string) =>
    call<TotpSecret>("POST", "/account/totp/reset", { password }),
  confirmTotp: (code: string) =>
    call<{ recovery_codes: string[] }>("POST", "/account/totp/confirm", { code }),
  regenerateRecoveryCodes: (password: string) =>
    call<{ recovery_codes: string[] }>("POST", "/account/recovery-codes", { password }),
  settings: () => call<UiSettings>("GET", "/settings"),
  saveSettings: (body: {
    spotify_client_id?: string;
    navidrome_url?: string;
    navidrome_user?: string;
    navidrome_password?: string;
    import_layout?: string;
    import_multidisc?: "flat" | "subfolder";
    import_subdir?: string;
    import_nd_dedup?: boolean;
  }) => call<UiSettings>("PUT", "/settings", body),
  importPreview: (body: {
    layout?: string;
    multidisc?: "flat" | "subfolder";
    subdir?: string;
  }) => call<{ path: string }>("POST", "/settings/import-preview", body),
  status: () => call<Status>("GET", "/status"),
  playlists: () => call<Playlist[]>("GET", "/playlists"),
  refreshPlaylists: () => call<Playlist[]>("POST", "/playlists/refresh"),
  addPlaylist: (link: string) => call<Playlist>("POST", "/playlists/add", { link }),
  setEnabled: (id: string, enabled: boolean) => call<Playlist>("PATCH", `/playlists/${encodeURIComponent(id)}`, { enabled }),
  tracks: (id: string) => call<Track[]>("GET", `/playlists/${encodeURIComponent(id)}/tracks`),
  missing: () => call<Track[]>("GET", "/missing"),
  sync: (playlists?: string[], offline = false) =>
    call<{ started: boolean }>("POST", "/sync", { playlists: playlists ?? null, offline }),
  runs: () => call<Run[]>("GET", "/runs"),
  setSchedule: (s: { mode: ScheduleMode; interval_minutes: number; times: string[] }) =>
    call<Schedule>("PUT", "/schedule", s),
  run: (id: number) => call<Run>("GET", `/runs/${id}`),
  imports: () => call<ImportRow[]>("GET", "/imports"),
  override: (trackId: string, body: { target_id?: string; ignored?: boolean }) =>
    call<void>("PUT", `/tracks/${encodeURIComponent(trackId)}/override`, body),
  clearOverride: (trackId: string) => call<void>("DELETE", `/tracks/${encodeURIComponent(trackId)}/override`),
  searchLibrary: (q: string) => call<LibraryHit[]>("GET", `/library/search?q=${encodeURIComponent(q)}`),
  spotifyLogin: () => call<{ url: string }>("GET", "/auth/spotify/login"),
  spotifyPasteBack: (url: string) => call<void>("POST", "/auth/spotify/complete", { url }),
  spotifyDisconnect: () => call<void>("POST", "/auth/spotify/disconnect"),
  lidarrWant: (artist: string, album: string) => call<{ message: string }>("POST", "/lidarr/want", { artist, album }),
  searchTidal: (q: string, offset = 0) =>
    call<SearchResults>("GET", `/search?q=${encodeURIComponent(q)}&offset=${offset}`),
  searchAlbum: (id: string) =>
    call<SearchAlbumDetail>("GET", `/search/albums/${encodeURIComponent(id)}`),
  downloadTidal: (body: { type: "track" | "album"; tidal_id: string; quality?: string }) =>
    call<TidalDownloadResult>("POST", "/downloads/tidal", body),
  downloads: () => call<DownloadJob[]>("GET", "/downloads"),
  // Big lists are queued in the background (the POST answers at once with a job id);
  // poll it here so callers still get the final counts, with optional progress.
  downloadQueue: async (
    body: {
      track_ids?: string[];
      playlist_ids?: string[];
      quality?: string;
      retry?: boolean;
      source?: string;
      include_albums?: boolean;
      album_id?: string;
    },
    onProgress?: (processed: number, total: number) => void,
  ): Promise<DownloadQueueResult> => {
    const first = await call<DownloadQueueResult>("POST", "/downloads", body);
    if (!first.job_id) return first;
    onProgress?.(0, first.total ?? 0);
    let blips = 0;
    for (;;) {
      await new Promise((r) => setTimeout(r, 1000));
      let st: EnqueueStatus;
      try {
        st = await call<EnqueueStatus>("GET", `/downloads/enqueue/${first.job_id}`);
      } catch (e) {
        // A proxy blip (502/504/network) must not read as a failed queue run.
        if (e instanceof ApiError && e.status >= 400 && e.status < 500) throw e;
        if (++blips > 30) throw e;
        continue;
      }
      onProgress?.(st.processed, st.total);
      if (st.status === "failed") throw new ApiError(500, st.error || "Queuing failed");
      if (st.status === "done" && st.result) return st.result;
    }
  },
  albumInfo: (track_id: string, album_id?: string) =>
    call<AlbumInfo>("POST", "/downloads/album/info", { track_id, album_id: album_id ?? null }),
  albumPlan: (track_ids: string[]) =>
    call<AlbumPlan>("POST", "/downloads/albums/plan", { track_ids }),
  albumGroups: () => call<AlbumGroup[]>("GET", "/downloads/album-groups"),
  pauseAlbumGroup: (id: number) =>
    call<AlbumGroup>("POST", `/downloads/album-groups/${id}/pause`),
  resumeAlbumGroup: (id: number) =>
    call<AlbumGroup>("POST", `/downloads/album-groups/${id}/resume`),
  cancelAlbumGroup: (id: number) =>
    call<AlbumGroup>("POST", `/downloads/album-groups/${id}/cancel`),
  downloadPreview: (track_ids: string[]) =>
    call<DownloadPreview[]>("POST", "/downloads/preview", { track_ids }),
  downloadCandidate: (track_id: string, body: { provider_id?: string; skip?: boolean }) =>
    call<{ queued: number }>("POST", `/downloads/${track_id}/candidate`, body),
  downloadSettings: () => call<DownloadSettings>("GET", "/downloads/settings"),
  downloadSources: () => call<DownloadSources>("GET", "/downloads/sources"),
  setDownloadSettings: (s: {
    quality?: string;
    auto?: boolean;
    workers?: number;
    max_auto?: number;
    mode?: "fallback" | "single";
    sources?: string[];
    source_enabled?: Record<string, boolean>;
    source_quality?: Record<string, string>;
    spotify_enabled?: boolean;
    tidal_enabled?: boolean;
    tidal_quality?: "high" | "max";
    tidal_concurrency?: number;
    album_mode?: "song_only" | "ask" | "whole_album";
  }) => call<DownloadSettings>("PUT", "/downloads/settings", s),
  sourceLoginStart: (source: string) =>
    call<SourceLogin>("POST", `/downloads/sources/${encodeURIComponent(source)}/login`),
  sourceLoginState: (source: string) =>
    call<SourceLogin>("GET", `/downloads/sources/${encodeURIComponent(source)}/login`),
  sourceLoginCancel: (source: string) =>
    call<SourceLogin>("POST", `/downloads/sources/${encodeURIComponent(source)}/login/cancel`),
  tidalTest: () => call<TidalTest>("POST", "/downloads/tidal/test"),
  matches: () => call<MatchRow[]>("GET", "/matches"),
  matchSkip: (trackId: string, ignored: boolean) =>
    call<void>("PATCH", `/matches/${encodeURIComponent(trackId)}`, { ignored }),
  matchQueue: (track_ids?: string[], source?: string) =>
    call<MatchQueueResult>("POST", "/matches/queue", {
      ...(track_ids ? { track_ids } : {}),
      ...(source ? { source } : {}),
    }),
  matchUnqueue: (trackId: string) =>
    call<{ removed: number }>("POST", `/matches/${encodeURIComponent(trackId)}/unqueue`),
  resolveStart: (track_ids?: string[], force = false) =>
    call<{ started: boolean }>("POST", "/resolve", { track_ids: track_ids ?? null, force }),
  resolveStatus: () => call<ResolveStatus>("GET", "/resolve/status"),
  downloadProgress: () => call<DownloadProgress>("GET", "/downloads/progress"),
  cancelDownload: (trackId: string, source: string) =>
    call<{ cancelled: number }>(
      "POST",
      `/downloads/${encodeURIComponent(trackId)}/cancel`,
      { source },
    ),
  cancelQueuedDownloads: () =>
    call<{ cancelled: number }>("POST", "/downloads/cancel-queued"),
  pauseDownloads: (source: "tidal" | "spotify" | "all" = "all", minutes = 60) =>
    call<PauseState>("POST", "/downloads/pause", { source, minutes }),
  resumeDownloads: (source: "tidal" | "spotify" | "all" = "all") =>
    call<PauseState>("POST", "/downloads/resume", { source }),
  autoStatus: () => call<AutoStatus>("GET", "/auto"),
  saveAuto: (body: {
    enabled?: boolean;
    paused?: boolean;
    follow_new_playlists?: boolean;
    max_per_run?: number;
  }) => call<AutoStatus>("PUT", "/auto", body),
  unfollowAutoPlaylist: (id: string) =>
    call<AutoStatus>("POST", `/auto/playlists/${encodeURIComponent(id)}/unfollow`),
};
