import { useMemo, useState } from "react";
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

  const rows = useMemo(() => {
    const list = [...(missing.data ?? [])];
    const key = (t: Track) =>
      sort === "artist" ? `${t.artists[0] ?? ""} ${t.album}` : sort === "title" ? t.title : String(999 - t.playlists.length);
    return list.sort((a, b) => key(a).localeCompare(key(b)));
  }, [missing.data, sort]);

  const albums = new Set(rows.map((t) => `${t.artists[0]}\u0000${t.album}`)).size;
  const jobById = new Map<string, DownloadJob>((jobs.data ?? []).map((j) => [j.id, j]));
  const dlEnabled = settings.data?.enabled ?? false;

  const downloadOne = async (t: Track) => {
    await api.downloadQueue({ track_ids: [t.id] });
    jobs.reload();
  };

  const downloadAll = async () => {
    setBusy(true);
    try {
      await api.downloadQueue({});
      jobs.reload();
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
            {rows.length} tracks across {albums} albums, from the playlists you sync. Buy or rip them, drop the files in
            the import folder, and they join their playlists on the next sync.{dlEnabled && (
              <>
                {" "}
                Or download them from Spotify at{" "}
                <select
                  className="field"
                  style={{ padding: "2px 6px" }}
                  value={settings.data?.quality ?? "flac"}
                  onChange={async (e) => {
                    await api.setDownloadSettings({ quality: e.target.value });
                    settings.reload();
                  }}
                  aria-label="Download quality"
                >
                  {(settings.data?.qualities ?? ["flac"]).map((q) => (
                    <option key={q} value={q}>
                      {q}
                    </option>
                  ))}
                </select>{" "}
                <button className="linkish" disabled={busy || rows.length === 0} onClick={downloadAll}>
                  {busy ? "queuing…" : "download all missing"}
                </button>{" "}
                <label className="faint" style={{ marginLeft: 8 }}>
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
              </>
            )}
            {dlEnabled && settings.data && !settings.data.healthy && (
              <span className="status-failed"> · downloader unhealthy: check the spotify-lossless binary</span>
            )}
            {" · "}Sort by{" "}
            {(["artist", "title", "playlists"] as const).map((k, i) => (
              <span key={k}>
                {i > 0 && " · "}
                <button className="linkish" style={sort === k ? { color: "var(--text)" } : undefined} onClick={() => setSort(k)}>
                  {k === "playlists" ? "most playlists" : k}
                </button>
              </span>
            ))}
          </p>
        </div>
        {rows.length > 0 ? (
          <TrackTable
            tracks={rows}
            showPlaylists
            onChanged={missing.reload}
            extraAction={(t) => (
              <>
                {dlEnabled &&
                  (() => {
                    const job = jobById.get(t.id);
                    if (job && (job.status === "queued" || job.status === "running"))
                      return <span className="faint"> {job.status === "queued" ? "queued…" : "downloading…"}</span>;
                    if (job?.status === "done") return <span className="faint"> in inbox, filing soon</span>;
                    if (job?.status === "failed")
                      return (
                        <span className="status-failed" title={job.error}>
                          {" "}
                          failed — retry
                        </span>
                      );
                    return (
                      <button className="linkish" onClick={() => downloadOne(t)}>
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
              <p>Nothing is missing. Every track in your synced playlists is in your library.</p>
            </div>
          )
        )}
      </main>
    </div>
  );
}