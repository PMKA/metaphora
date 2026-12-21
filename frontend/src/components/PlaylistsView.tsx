import { useEffect, useMemo, useState } from "react";
import { api, type Playlist } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { ago, pct, plainText } from "../lib/format";
import { coverAccent, FALLBACK_ACCENT } from "../lib/coverColor";
import { TrackTable } from "./TrackTable";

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

  if (!lists.loading && all.length === 0) {
    return (
      <div className="body single">
        <div className="empty">
          <h2>No playlists yet</h2>
          <p>
            {ready
              ? "Metaphora hasn't read your playlists yet. Load them now; nothing is written to Navidrome until you sync."
              : "Connect Spotify and Navidrome on the Setup tab first."}
          </p>
          {ready && (
            <button
              className="btn"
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
          )}
        </div>
      </div>
    );
  }

  const included = all.filter((p) => p.enabled && p.present);
  const totals = included.reduce((a, p) => [a[0] + p.matched, a[1] + p.total], [0, 0]);

  return (
    <div className="body">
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
}: {
  p: Playlist;
  syncing: boolean;
  onChange: (p: Playlist) => void;
  onSync: () => void;
}) {
  const tracks = useAsync(() => api.tracks(p.id), [p.id, p.synced_at]);
  const missing = p.total - p.matched;
  const synced = p.status === "synced";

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
          {p.error && <p className="pl-desc status-failed">{p.error}</p>}
          <div className="actions">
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
        </div>
      </section>
      {tracks.data && tracks.data.length > 0 ? (
        <TrackTable tracks={tracks.data} numbered onChanged={tracks.reload} />
      ) : (
        !tracks.loading && (
          <div className="empty">
            <p>Track matches show here after this playlist's first sync.</p>
          </div>
        )
      )}
    </>
  );
}
