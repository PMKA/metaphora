import { useEffect, useMemo, useState } from "react";
import { api, type DownloadJob, type Track } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { TrackTable } from "./TrackTable";

export function MissingView({ lidarr }: { lidarr: boolean }) {
  const missing = useAsync(api.missing, []);
  const settings = useAsync(api.downloadSettings, []);
  const jobs = useAsync(api.downloads, []);
  const [sort, setSort] = useState<"artist" | "title" | "playlists">("artist");
  const [sent, setSent] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const initialParams = new URLSearchParams(location.hash.split("?")[1] ?? "");
  const [playlistFilter, setPlaylistFilter] = useState(initialParams.get("playlist") ?? "all");
  const [query, setQuery] = useState(initialParams.get("q") ?? "");

  useEffect(() => {
    const data = settings.data;
    if (data && data.quality !== "flac") {
      void api.setDownloadSettings({ quality: "flac" }).then(() => settings.reload());
    }
  }, [settings.data]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const params = new URLSearchParams();
    if (playlistFilter !== "all") params.set("playlist", playlistFilter);
    if (query.trim()) params.set("q", query.trim());
    const qs = params.toString();
    history.replaceState(null, "", qs ? `#missing?${qs}` : "#missing");
  }, [playlistFilter, query]);

  const rows = useMemo(() => {
    const list = [...(missing.data ?? [])];
    const key = (t: Track) =>
      sort === "artist"
        ? `${t.artists[0] ?? ""} ${t.album}`
        : sort === "title"
          ? t.title
          : String(999 - t.playlists.length);
    return list.sort((a, b) => key(a).localeCompare(key(b)));
  }, [missing.data, sort]);

  const playlistCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const t of rows) {
      for (const p of t.playlists) counts.set(p, (counts.get(p) ?? 0) + 1);
    }
    return [...counts.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }, [rows]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return rows.filter((t) => {
      if (playlistFilter !== "all" && !t.playlists.includes(playlistFilter)) return false;
      if (!q) return true;
      return (
        t.title.toLowerCase().includes(q) ||
        t.album.toLowerCase().includes(q) ||
        t.artists.some((a) => a.toLowerCase().includes(q))
      );
    });
  }, [rows, playlistFilter, query]);

  const albums = new Set(filtered.map((t) => `${t.artists[0]}\u0000${t.album}`)).size;
  const jobById = new Map<string, DownloadJob>((jobs.data ?? []).map((j) => [j.id, j]));
  const dlEnabled = settings.data?.enabled ?? false;
  const hasFilter = playlistFilter !== "all" || query.trim() !== "";

  const downloadOne = async (t: Track) => {
    await api.downloadQueue({ track_ids: [t.id] });
    jobs.reload();
  };

  const [rematching, setRematching] = useState(false);
  const rematch = async () => {
    setRematching(true);
    try {
      await api.sync(undefined, true);
      // The offline re-match takes a few seconds; look again afterwards.
      setTimeout(() => {
        missing.reload();
        jobs.reload();
        setRematching(false);
      }, 6000);
    } catch {
      setRematching(false);
    }
  };

  const [note, setNote] = useState<string | null>(null);
  const downloadAll = async () => {
    if (filtered.length === 0) return;
    setBusy(true);
    setNote(null);
    try {
      const { queued } = await api.downloadQueue({ track_ids: filtered.map((t) => t.id) });
      jobs.reload();
      if (queued > 0) {
        setNote(`Queued ${queued} track${queued === 1 ? "" : "s"}. Watch them on the Downloads tab.`);
      } else {
        const tally = { done: 0, noFlac: 0, active: 0 };
        for (const t of filtered) {
          const st = jobById.get(t.id)?.status;
          if (st === "done") tally.done += 1;
          else if (st === "no_flac") tally.noFlac += 1;
          else if (st === "queued" || st === "running") tally.active += 1;
        }
        const bits = [
          tally.done > 0 && `${tally.done} already downloaded`,
          tally.noFlac > 0 && `${tally.noFlac} have no FLAC on Spotify`,
          tally.active > 0 && `${tally.active} already in the queue`,
        ].filter(Boolean);
        setNote(`Nothing new to queue${bits.length ? ` — ${bits.join(", ")}` : ""}.`);
        if (tally.done > 0) await rematch();
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="body single">
      <main className="main">
        <div className="page" style={{ maxWidth: "none", paddingBottom: 0 }}>
          <h1 className="page-title">Missing from your library</h1>
          <p className="page-sub">
            {filtered.length === rows.length
              ? `${rows.length} tracks across ${albums} albums`
              : `${filtered.length} of ${rows.length} tracks across ${albums} albums`}
            , from the playlists you sync.{" "}
            <span className="hide-sm">
              Buy or rip them, drop the files in the import folder, and they join their playlists on the next
              sync.
            </span>
            {dlEnabled && (
              <>
                {" "}
                Or download them from Spotify — <b>FLAC only</b>
                <span className="hide-sm"> (tracks Spotify doesn't serve in FLAC are marked "no FLAC on Spotify")</span>.
              </>
            )}
            {dlEnabled && settings.data && !settings.data.healthy && (
              <span className="status-failed"> · downloader unhealthy: check the spotify-lossless binary</span>
            )}
          </p>
          {dlEnabled && (
            <div className="dl-bar">
              <button
                type="button"
                className="btn primary"
                disabled={busy || filtered.length === 0}
                onClick={downloadAll}
              >
                {busy ? "Queuing…" : hasFilter ? `Download ${filtered.length} filtered` : "Download all missing"}
              </button>
              <label className="faint dl-opt">
                <input
                  type="number"
                  className="field num-in"
                  min={1}
                  max={3}
                  title="Concurrent downloads (the VM allows up to 3)"
                  value={settings.data?.workers ?? 1}
                  onChange={async (e) => {
                    const value = Math.min(3, Math.max(1, Number(e.target.value) || 1));
                    await api.setDownloadSettings({ workers: value });
                    settings.reload();
                  }}
                />{" "}
                at a time
              </label>
              <label className="faint dl-opt">
                <input
                  type="checkbox"
                  checked={settings.data?.auto ?? false}
                  onChange={async (e) => {
                    await api.setDownloadSettings({ auto: e.target.checked });
                    settings.reload();
                  }}
                />{" "}
                auto-download after each sync
              </label>
              {settings.data?.auto && (
                <label className="faint dl-opt">
                  max{" "}
                  <input
                    type="number"
                    className="field num-in"
                    min={0}
                    max={5000}
                    value={settings.data.max_auto}
                    onChange={async (e) => {
                      const value = Math.max(0, Number(e.target.value) || 0);
                      await api.setDownloadSettings({ max_auto: value });
                      settings.reload();
                    }}
                  />{" "}
                  per sync
                </label>
              )}
            </div>
          )}
          {note && (
            <p className="page-sub" style={{ marginTop: 4 }}>
              {note}
              {rematching && " Matching the library…"}
            </p>
          )}
          <div className="sort-row faint">
            Sort by{" "}
            {(["artist", "title", "playlists"] as const).map((k) => (
              <button
                key={k}
                className={`chip${sort === k ? " on" : ""}`}
                onClick={() => setSort(k)}
              >
                {k === "playlists" ? "most playlists" : k}
              </button>
            ))}
          </div>
          <div className="filters">
            <select
              className="field"
              value={playlistFilter}
              onChange={(e) => setPlaylistFilter(e.target.value)}
              aria-label="Filter by playlist"
            >
              <option value="all">All playlists ({rows.length})</option>
              {playlistCounts.map(([name, count]) => (
                <option key={name} value={name}>
                  {name} ({count})
                </option>
              ))}
            </select>
            <input
              className="field"
              placeholder="Filter artist, title or album"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            {hasFilter && (
              <button
                type="button"
                className="linkish"
                onClick={() => {
                  setPlaylistFilter("all");
                  setQuery("");
                }}
              >
                clear filter
              </button>
            )}
          </div>
        </div>
        {filtered.length > 0 ? (
          <TrackTable
            tracks={filtered}
            showPlaylists
            onChanged={missing.reload}
            extraAction={(t) => (
              <>
                {dlEnabled &&
                  (() => {
                    const job = jobById.get(t.id);
                    if (job && (job.status === "queued" || job.status === "running"))
                      return <span className="faint"> {job.status === "queued" ? "queued…" : "downloading…"}</span>;
                    if (job?.status === "done") {
                      // Filed into the library already; the row stays "missing" until a re-match
                      // finds it in Navidrome, so offer to run that now.
                      return job.dest_path ? (
                        <span className="faint">
                          {" "}
                          filed — waiting to be matched{" "}
                          <button type="button" className="linkish" disabled={rematching} onClick={rematch}>
                            {rematching ? "matching…" : "match now"}
                          </button>
                        </span>
                      ) : (
                        <span className="faint"> in inbox, being filed</span>
                      );
                    }
                    if (job?.status === "no_flac")
                      return (
                        <span className="status-partial" title={job.error}>
                          {" "}
                          no FLAC on Spotify
                        </span>
                      );
                    if (job?.status === "failed")
                      return (
                        <span>
                          {" "}
                          <button
                            type="button"
                            className="linkish status-failed"
                            title={job.error}
                            onClick={() => downloadOne(t)}
                          >
                            retry
                          </button>
                          <span
                            className="t-sub status-failed"
                            style={{
                              display: "inline-block",
                              maxWidth: 200,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                              verticalAlign: "bottom",
                            }}
                            title={job.error}
                          >
                            {" "}
                            {job.error || "Download failed"}
                          </span>
                        </span>
                      );
                    return (
                      <button type="button" className="linkish" onClick={() => downloadOne(t)}>
                        download
                      </button>
                    );
                  })()}
                {lidarr &&
                  (() => {
                    const key = `${t.artists[0]}\u0000${t.album}`;
                    return sent[key] ? (
                      <span className="faint" title={sent[key]}>
                        {" "}
                        sent to Lidarr
                      </span>
                    ) : (
                      <button
                        className="linkish"
                        onClick={async () => {
                          try {
                            const r = await api.lidarrWant(t.artists[0] ?? "", t.album);
                            setSent((s) => ({ ...s, [key]: r.message }));
                          } catch (e) {
                            setSent((s) => ({ ...s, [key]: e instanceof Error ? e.message : "failed" }));
                          }
                        }}
                      >
                        want album in Lidarr
                      </button>
                    );
                  })()}
              </>
            )}
          />
        ) : (
          !missing.loading && (
            <div className="empty">
              <p>
                {hasFilter
                  ? "No missing tracks match this filter."
                  : "Nothing is missing. Every track in your synced playlists is in your library."}
              </p>
            </div>
          )
        )}
      </main>
    </div>
  );
}