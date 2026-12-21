import { useMemo, useState } from "react";
import { api, type Track } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { TrackTable } from "./TrackTable";

export function MissingView({ lidarr }: { lidarr: boolean }) {
  const missing = useAsync(api.missing, []);
  const [sort, setSort] = useState<"artist" | "title" | "playlists">("artist");
  const [sent, setSent] = useState<Record<string, string>>({});

  const rows = useMemo(() => {
    const list = [...(missing.data ?? [])];
    const key = (t: Track) =>
      sort === "artist" ? `${t.artists[0] ?? ""} ${t.album}` : sort === "title" ? t.title : String(999 - t.playlists.length);
    return list.sort((a, b) => key(a).localeCompare(key(b)));
  }, [missing.data, sort]);

  const albums = new Set(rows.map((t) => `${t.artists[0]}\u0000${t.album}`)).size;

  return (
    <div className="body single">
      <main className="main">
        <div className="page" style={{ maxWidth: "none", paddingBottom: 0 }}>
          <h1 className="page-title">Missing from your library</h1>
          <p className="page-sub">
            {rows.length} tracks across {albums} albums, from the playlists you sync. Buy or rip them, drop the files in
            the import folder, and they join their playlists on the next sync.{" "}
            Sort by{" "}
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
            extraAction={
              lidarr
                ? (t) => {
                    const key = `${t.artists[0]}\u0000${t.album}`;
                    return sent[key] ? (
                      <span className="faint" title={sent[key]}>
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
                  }
                : undefined
            }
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
