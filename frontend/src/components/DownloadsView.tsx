import { api, type DownloadJob } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { when } from "../lib/format";

const LABEL: Record<DownloadJob["status"], string> = {
  queued: "Queued",
  running: "Downloading",
  done: "Done",
  failed: "Failed",
  no_flac: "No FLAC",
};

const CLASS: Record<DownloadJob["status"], string> = {
  queued: "dim",
  running: "status-running",
  done: "status-ok",
  failed: "status-failed",
  no_flac: "status-partial",
};

export function DownloadsView() {
  const jobs = useAsync(api.downloads, [], 2500);
  const list = jobs.data ?? [];
  const active = list.filter((j) => j.status === "queued" || j.status === "running").length;

  const retry = async (job: DownloadJob) => {
    await api.downloadQueue({ track_ids: [job.id] });
    await jobs.reload();
  };

  return (
    <div className="body single">
      <main className="main">
        <div className="page">
          <h1 className="page-title">Downloads</h1>
          <p className="page-sub">
            Tracks fetched from Spotify land in the import inbox, get tagged, then file into your
            library and slot into their playlists on the next sync.
            {active > 0 && (
              <>
                {" "}
                <span className="status-running">
                  {active} active — refreshing every few seconds.
                </span>
              </>
            )}
          </p>
          {jobs.error && !jobs.data && <p className="status-failed">{jobs.error}</p>}
          <table className="tbl">
            <thead>
              <tr>
                <th className="first">Track</th>
                <th>Quality</th>
                <th>Status</th>
                <th className="hide-sm">File / error</th>
                <th className="last hide-sm">Updated</th>
              </tr>
            </thead>
            <tbody>
              {list.map((j) => (
                <tr key={j.id}>
                  <td className="first">
                    <div className="t-title">{j.title}</div>
                    <div className="t-sub">{j.artists.join(", ")}</div>
                  </td>
                  <td className="tag">{j.quality}</td>
                  <td className={CLASS[j.status]}>
                    {LABEL[j.status]}{" "}
                    {j.status === "failed" && (
                      <button className="linkish" onClick={() => void retry(j)}>
                        retry
                      </button>
                    )}
                  </td>
                  <td className="hide-sm">
                    <div
                      className={`ellip ${j.status === "failed" ? "status-failed" : j.status === "no_flac" ? "status-partial" : "faint"}`}
                      style={{ maxWidth: 360 }}
                      title={j.status === "failed" || j.status === "no_flac" ? j.error : (j.file_name ?? "")}
                    >
                      {j.status === "failed"
                        ? j.error || "Download failed"
                        : j.status === "no_flac"
                          ? j.error || "No FLAC on Spotify"
                          : (j.file_name ?? "")}
                    </div>
                  </td>
                  <td className="last hide-sm nowrap dim" title={when(j.updated_at)}>
                    {when(j.updated_at)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {jobs.data && list.length === 0 && (
            <p className="page-sub" style={{ marginTop: 16 }}>
              No downloads yet. Queue one from the Missing tab.
            </p>
          )}
        </div>
      </main>
    </div>
  );
}
