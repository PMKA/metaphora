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

export type DownloadJob = {
  id: string;
  title: string;
  artists: string[];
  quality: string;
  status: "queued" | "running" | "done" | "failed";
  error: string;
  file_name: string | null;
  created_at: string;
  updated_at: string;
};

export type DownloadSettings = {
  quality: string;
  auto: boolean;
  enabled: boolean;
  healthy: boolean;
  qualities: string[];
};

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`/api${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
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
  status: () => call<Status>("GET", "/status"),
  playlists: () => call<Playlist[]>("GET", "/playlists"),
  refreshPlaylists: () => call<Playlist[]>("POST", "/playlists/refresh"),
  setEnabled: (id: string, enabled: boolean) => call<Playlist>("PATCH", `/playlists/${encodeURIComponent(id)}`, { enabled }),
  tracks: (id: string) => call<Track[]>("GET", `/playlists/${encodeURIComponent(id)}/tracks`),
  missing: () => call<Track[]>("GET", "/missing"),
  sync: (playlists?: string[]) => call<{ started: boolean }>("POST", "/sync", { playlists: playlists ?? null }),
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
  downloads: () => call<DownloadJob[]>("GET", "/downloads"),
  downloadQueue: (body: { track_ids?: string[]; playlist_ids?: string[]; quality?: string }) =>
    call<{ queued: number }>("POST", "/downloads", body),
  downloadSettings: () => call<DownloadSettings>("GET", "/downloads/settings"),
  setDownloadSettings: (s: { quality?: string; auto?: boolean }) =>
    call<DownloadSettings>("PUT", "/downloads/settings", s),
};
