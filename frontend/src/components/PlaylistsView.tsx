import { useEffect, useMemo, useState } from "react";
import { api, type DownloadJob, type DownloadSettings, type Playlist } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { ago, friendlyError, pct, plainText } from "../lib/format";
import { coverAccent, FALLBACK_ACCENT } from "../lib/coverColor";
import { TrackTable } from "./TrackTable";
import { State } from "./State";

export function PlaylistsView({ syncing, ready, onSync }: { syncing: boolean; ready: boolean; onSync: () => void }) {
  const lists = useAsync(api.playlists, [syncing], syncing ? 3000 : undefined);
  const [selected, setSelected] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  const [refreshing, setRefreshing] = useState(false);

  const all = lists.data ?? [];
  const shown = useMemo(() => {
    const f = filter.trim().toLowerCase();
    return f ? all.filter((p) => p.name.toLowerCase().includes(f) || p.owner.toLowerCase().includes(f)) : all;
  }, [all, filter]);
  const current = all.find((p) => p.id === selected) ?? shown[0];

  useEffect(() => {
    void coverAccent(current?.image_url ?? null).then((c) =>
      document.documentElement.style.setProperty("--accent", c || FALLBACK_ACCENT),
    );
  }, [current?.image_url]);

  if (lists.loading && !lists.data) {
    return (
      <div className="body single">
        <main className="main">
          <div className="page">
            <State kind="loading" title="Loading playlists" text="Reading your Spotify playlists…" />
          </div>
        </main>
      </div>
    );
  }

  if (lists.error && !lists.data) {
    return (
      <div className="body single">
        <main className="main">
          <div className="page">
            <State
              kind="error"
              title="Couldn't load playlists"
              text={lists.error}
              action={
                <button type="button" className="btn" onClick={() => void lists.reload()}>
                  Try again
                </button>
              }
            />
          </div>
        </main>
      </div>
    );
  }

  if (!lists.loading && all.length === 0) {
    return (
      <div className="body single">
        <main className="main">
          <div className="page">
            <State
              kind="empty"
              title="No playlists yet"
              text={
                ready
                  ? "Metaphora hasn't read your playlists yet. Load them now; nothing is written to Navidrome until you sync."
                  : "Connect Spotify and Navidrome on the Setup tab first."
              }
              action={
                ready ? (
                  <button
                    className="btn primary"
                    disabled={refreshing}
                    onClick={async () => {
                      setRefreshing(true);
                      try {
                        lists.setData(await api.refreshPlaylists());
                      } finally {
                        setRefreshing(false);
                      }
                    }}
                  >
                    {refreshing ? "Loading…" : "Load playlists"}
                  </button>
                ) : undefined
              }
            />
          </div>
        </main>
      </div>
    );
  }

  const included = all.filter((p) => p.enabled && p.present);
  const totals = included.reduce((a, p) => [a[0] + p.matched, a[1] + p.total], [0, 0]);

  return (
    <div className={`body${selected ? " has-selection" : ""}`}>
      <aside className="sidebar">
        <div className="sidebar-head">
          <span>
            {included.length} of {all.length} synced · {pct(totals[0], totals[1])}% found
          </span>
          <span className="spacer" />
          <button
            className="btn quiet"
            title="Read the playlist list from Spotify again"
            disabled={refreshing}
            onClick={async () => {
              setRefreshing(true);
              try {
                lists.setData(await api.refreshPlaylists());
              } finally {
                setRefreshing(false);
              }
            }}
          >
            {refreshing ? "…" : "Refresh"}
          </button>
        </div>
        <input className="filter" placeholder="Filter" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <ul className="pl-list" role="listbox">
          {shown.map((p) => (
            <PlaylistRow key={p.id} p={p} selected={p.id === current?.id} onSelect={() => setSelected(p.id)} />
          ))}
        </ul>
      </aside>
      <main className="main">
        {current && (
          <PlaylistDetail
            key={current.id}
            p={current}
            syncing={syncing}
            onChange={(next) => lists.setData(all.map((x) => (x.id === next.id ? next : x)))}
            onSync={onSync}
            onRefresh={() => lists.reload()}
            onBack={() => setSelected(null)}
          />
        )}
      </main>
    </div>
  );
}

function PlaylistRow({ p, selected, onSelect }: { p: Playlist; selected: boolean; onSelect: () => void }) {
  const done = p.status === "synced";
  const percent = pct(p.matched, p.total);
  return (
    <li
      className={`pl-item${p.enabled && p.present ? "" : " off"}`}
      role="option"
      aria-selected={selected}
      onClick={onSelect}
    >
      {p.image_url ? <img className="thumb" src={p.image_url} alt="" loading="lazy" /> : <div className="thumb" />}
      <div style={{ minWidth: 0 }}>
        <div className="pl-name">{p.name}</div>
        <div className="pl-meta">
          {!p.present ? "gone from Spotify" : p.status === "error" ? "failed last sync" : `${p.total} tracks${p.owned ? "" : ` · ${p.owner}`}`}
        </div>
      </div>
      <div className={`pl-pct${done && percent === 100 ? " full" : ""}`}>{done ? `${percent}%` : "–"}</div>
    </li>
  );
}

function PlaylistDetail({
  p,
  syncing,
  onChange,
  onSync,
  onRefresh,
  onBack,
}: {
  p: Playlist;
  syncing: boolean;
  onChange: (p: Playlist) => void;
  onSync: () => void;
  onRefresh: () => void;
  onBack: () => void;
}) {
  const tracks = useAsync(() => api.tracks(p.id), [p.id, p.synced_at]);
  const missing = p.total - p.matched;
  const synced = p.status === "synced";
  const [jobs, setJobs] = useState<DownloadJob[]>([]);
  const [dl, setDl] = useState<DownloadSettings | null>(null);
  const [queueing, setQueueing] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    void api.downloadSettings().then(setDl).catch(() => undefined);
  }, []);

  const refreshJobs = async () => {
    try {
      setJobs(await api.downloads());
    } catch {
      /* keep the last known jobs */
    }
  };

  useEffect(() => {
    void refreshJobs();
  }, [p.id]);

  const jobById = useMemo(() => {
    const map = new Map<string, DownloadJob>();
    for (const j of [...jobs].sort((a, b) => (a.updated_at < b.updated_at ? -1 : 1))) {
      map.set(j.id, j);
    }
    return map;
  }, [jobs]);
  const missingTracks = useMemo(
    () => (tracks.data ?? []).filter((t) => !t.target_id && !t.ignored),
    [tracks.data],
  );
  const counts = useMemo(() => {
    let active = 0;
    let done = 0;
    let noFlac = 0;
    let refused = 0;
    let failed = 0;
    let none = 0;
    for (const t of missingTracks) {
      const st = jobById.get(t.id)?.status;
      if (st === "queued" || st === "running") active += 1;
      else if (st === "done") done += 1;
      else if (st === "no_flac") noFlac += 1;
      else if (st === "not_found" || st === "no_match") refused += 1;
      else if (st === "failed") failed += 1;
      else none += 1;
    }
    return { active, done, noFlac, refused, failed, none };
  }, [missingTracks, jobById]);

  useEffect(() => {
    if (counts.active === 0) return;
    const timer = setInterval(() => void refreshJobs(), 2000);
    return () => clearInterval(timer);
  }, [counts.active]);

  // The importer rescans and rematches this playlist once the files land; refresh the
  // playlist and its track list a little later so the new matches show up.
  useEffect(() => {
    if (counts.active > 0 || counts.done === 0) return;
    const timer = setTimeout(() => {
      void refreshJobs();
      tracks.reload();
      onRefresh();
    }, 12000);
    return () => clearTimeout(timer);
  }, [counts.active, counts.done]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <>
      <section className="pl-head">
        {p.image_url ? <img src={p.image_url} alt="" /> : <div className="ph" />}
        <div>
          <div className="eyebrow">{p.owned ? "Your playlist" : `Playlist by ${p.owner}`}</div>
          <h1 className="pl-title">{p.name}</h1>
          {p.description && <p className="pl-desc">{plainText(p.description)}</p>}
          <div className="stats">
            <div className="stat">
              <b>{synced ? `${p.matched} / ${p.total}` : p.total}</b>
              <span>{synced ? "in your library" : "tracks on Spotify"}</span>
            </div>
            {synced && (
              <div className="stat">
                <b>{missing}</b>
                <span>missing</span>
              </div>
            )}
            {p.skipped > 0 && (
              <div className="stat">
                <b>{p.skipped}</b>
                <span>podcasts or local files</span>
              </div>
            )}
            <div className="stat">
              <b>{ago(p.synced_at)}</b>
              <span>last synced</span>
            </div>
          </div>
          {synced && (
            <div className="meter" aria-label={`${pct(p.matched, p.total)}% found`}>
              <i style={{ width: `${pct(p.matched, p.total)}%` }} />
            </div>
          )}
          {p.error && <p className="pl-desc status-failed">{friendlyError(p.error)}</p>}
          <div className="actions">
            <button className="btn quiet only-sm" onClick={onBack}>
              ← Playlists
            </button>
            <button
              className="btn"
              disabled={syncing || !p.enabled || !p.present}
              onClick={async () => {
                await api.sync([p.id]);
                onSync();
              }}
            >
              Sync this playlist
            </button>
            {dl?.enabled &&
              (dl.tidal?.healthy || dl.spotify?.healthy) &&
              missingTracks.length > 0 && (
              <button
                className="btn primary"
                disabled={queueing || counts.active > 0 || !p.enabled || !p.present}
                onClick={async () => {
                  setQueueing(true);
                  setNote(null);
                  try {
                    const { queued } = await api.downloadQueue({ playlist_ids: [p.id] });
                    await refreshJobs();
                    if (queued > 0) {
                      setNote(`Queued ${queued} track${queued === 1 ? "" : "s"}. This playlist is re-matched when they're filed.`);
                    } else {
                      // Nothing new to fetch (already downloaded, no FLAC, or failed earlier):
                      // still re-match the playlist so tracks that were filed show up.
                      const bits = [
                        counts.done > 0 && `${counts.done} already downloaded`,
                        counts.noFlac > 0 && `${counts.noFlac} have no FLAC at the provider`,
                        counts.refused > 0 && `${counts.refused} had no confident match`,
                        counts.failed > 0 && `${counts.failed} failed earlier (use retry on the Downloads tab)`,
                      ].filter(Boolean);
                      setNote(`Nothing new to download${bits.length ? ` — ${bits.join(", ")}` : ""}. Re-matching this playlist…`);
                      await api.sync([p.id], true);
                      onSync();
                    }
                  } catch (e) {
                    setNote(e instanceof Error ? e.message : "Something went wrong");
                  } finally {
                    setQueueing(false);
                  }
                }}
              >
                {queueing
                  ? "Queueing…"
                  : counts.active > 0
                    ? `Downloading ${counts.done + counts.noFlac + counts.refused + counts.failed} / ${missingTracks.length}…`
                    : "Download missing & sync"}
              </button>
            )}
            {p.url && (
              <a className="btn quiet" href={p.url} target="_blank" rel="noreferrer">
                Open in Spotify
              </a>
            )}
            <label className="toggle">
              <input
                type="checkbox"
                checked={p.enabled}
                onChange={async (e) => onChange(await api.setEnabled(p.id, e.target.checked))}
              />
              Include in sync
            </label>
          </div>
          {note && (
            <p className="page-sub" style={{ marginTop: 8 }}>
              {note}
            </p>
          )}
          {missingTracks.length > 0 &&
            (counts.active > 0 || counts.done > 0 || counts.noFlac > 0 || counts.failed > 0) && (
              <p className="page-sub" style={{ marginTop: 8 }}>
                {counts.active > 0 && `${counts.active} downloading`}
                {counts.done > 0 &&
                  `${counts.active > 0 ? " · " : ""}${counts.done} filed${
                    counts.active === 0 ? " — rematching this playlist…" : ""
                  }`}
                {counts.noFlac > 0 && ` · ${counts.noFlac} no FLAC on Spotify`}
                {counts.failed > 0 && ` · ${counts.failed} failed`}
                {counts.none > 0 && counts.active === 0 && ` · ${counts.none} not queued`}
              </p>
            )}
        </div>
      </section>
      {tracks.data && tracks.data.length > 0 ? (
        <TrackTable tracks={tracks.data} numbered onChanged={tracks.reload} />
      ) : tracks.loading && !tracks.data ? (
        <State kind="loading" title="Loading tracks" />
      ) : (
        !tracks.loading && (
          <State
            kind="empty"
            title="No track matches yet"
            text="Track matches show here after this playlist's first sync."
          />
        )
      )}
    </>
  );
}
