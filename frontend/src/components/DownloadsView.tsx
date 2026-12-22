import { api, type DownloadJob } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { when } from "../lib/format";

const LABEL: Record<DownloadJob["status"], string> = {
  queued: "Queued",
  running: "Downloading",
  done: "Done",
  failed: "Failed",
  no_flac: "No FLAC",
  not_found: "Not on Tidal",
  no_match: "No confident match",
  skipped: "Already in library",
};

const CLASS: Record<DownloadJob["status"], string> = {
  queued: "dim",
  running: "status-running",
  done: "status-ok",
  failed: "status-failed",
  no_flac: "status-partial",
  not_found: "status-partial",
  no_match: "status-partial",
  skipped: "dim",
};

function sourceLabel(source: string): string {
  return source === "tidal" ? "Tidal" : "Spotify";
}

function MatchInfo({ job }: { job: DownloadJob }) {
  if (!job.provider_id) return null;
  const detail = [
    `${sourceLabel(job.source)} track ${job.provider_id}`,
    job.matched_by ? `matched by ${job.matched_by}` : null,
    job.match_score != null ? `score ${job.match_score.toFixed(1)}` : null,
    job.matched_label,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <div className="t-sub" title={detail}>
      {sourceLabel(job.source)} track {job.provider_id}
      {job.matched_by ? ` · ${job.matched_by}` : ""}
      {job.match_score != null ? ` · ${job.match_score.toFixed(1)}` : ""}
      {job.matched_label ? ` · ${job.matched_label}` : ""}
    </div>
  );
}

function mb(bytes: number): string {
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${bytes} B`;
}

function elapsed(startedAt: string | null): string {
  if (!startedAt) return "";
  const secs = Math.max(0, Math.round((Date.now() - new Date(startedAt).getTime()) / 1000));
  return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
}

function Stages({ download, tagging, filing }: { download: boolean; tagging: boolean; filing: boolean }) {
  const step = (label: string, cls: string) => <span className={`dl-stage ${cls}`}>{label}</span>;
  return (
    <div className="dl-stages">
      {step("Download", download ? "done" : "")}
      {step("Tag", tagging ? (filing ? "done" : "active") : "")}
      {step("File", filing ? "done" : "")}
    </div>
  );
}

function Progress({ job }: { job: DownloadJob }) {
  if (job.status === "queued") return <span className="dim">Waiting…</span>;
  if (job.status === "running") {
    const done = job.bytes_done ?? 0;
    const total = job.bytes_total_est;
    const pct = total && total > 0 ? Math.min(100, Math.round((done / total) * 100)) : null;
    return (
      <div>
        <div className="dl-progress">
          <div className="progress-bar">
            <i style={{ width: `${pct ?? 0}%` }} />
          </div>
          <span className="dl-progress-text">
            {pct !== null && total
              ? `${mb(done)} / ~${mb(total)} · ${pct}%`
              : `${mb(done)} downloaded`}
            {job.started_at && <> · {elapsed(job.started_at)}</>}
            {job.bitrate && <span className="faint"> · {(job.bitrate / 1_000_000).toFixed(1)} Mbps</span>}
          </span>
        </div>
        <Stages download tagging={false} filing={false} />
      </div>
    );
  }
  if (job.status === "done") {
    if (job.dest_path) {
      return (
        <div>
          <div className="ellip" style={{ maxWidth: 360 }} title={job.dest_path}>
            Filed → {job.dest_path}
          </div>
          <div className="dl-progress">
            {job.bytes_done != null && <span className="t-sub">{mb(job.bytes_done)}</span>}
            <Stages download tagging filing />
          </div>
        </div>
      );
    }
    return (
      <div>
        <div className="dl-progress">
          <div className="progress-bar"><i style={{ width: "100%" }} /></div>
          <span className="dl-progress-text">
            downloaded{job.bytes_done != null ? ` ${mb(job.bytes_done)}` : ""} — tagging and filing…
          </span>
        </div>
        <Stages download tagging filing={false} />
      </div>
    );
  }
  return (
    <div
      className={`ellip ${
        job.status === "failed" ? "status-failed" : job.status === "skipped" ? "dim" : "status-partial"
      }`}
      style={{ maxWidth: 360 }}
      title={job.error}
    >
      {job.error ||
        (job.status === "no_flac"
          ? `No FLAC on ${sourceLabel(job.source)}`
          : job.status === "not_found"
            ? `Not on ${sourceLabel(job.source)}`
            : job.status === "no_match"
              ? "No confident match"
              : "Download failed")}
    </div>
  );
}

export function DownloadsView() {
  const jobs = useAsync(api.downloads, [], 2000);
  const dlSettings = useAsync(api.downloadSettings, [], 10000);
  const tidalPaused = dlSettings.data?.tidal?.paused_until ?? null;
  const spotifyPaused = dlSettings.data?.spotify?.paused_until ?? null;
  const list = jobs.data ?? [];
  const active = list.filter((j) => j.status === "queued" || j.status === "running").length;

  const retry = async (job: DownloadJob) => {
    await api.downloadQueue({ track_ids: [job.id], retry: true });
    await jobs.reload();
  };
  const retryable = (job: DownloadJob) =>
    job.status === "failed" ||
    job.status === "not_found" ||
    job.status === "no_match" ||
    job.status === "no_flac";

  return (
    <div className="body single">
      <main className="main">
        <div className="page">
          <h1 className="page-title">Downloads</h1>
          <p className="page-sub">
            Tracks fetched from Tidal (FLAC) or Spotify land in the import inbox, get tagged, then
            file into your library and slot into their playlists on the next sync.
            {active > 0 && (
              <>
                {" "}
                <span className="status-running">
                  {active} active — refreshing every couple of seconds.
                </span>
              </>
            )}
          </p>
          {tidalPaused && (
            <p className="status-partial">
              Tidal is rate limiting downloads. Tidal jobs are paused and resume about{" "}
              {new Date(tidalPaused).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })};
              Spotify jobs (when enabled) keep running.
            </p>
          )}
          {spotifyPaused && (
            <p className="status-partial">
              Spotify is throttling downloads. Spotify jobs are paused and resume about{" "}
              {new Date(spotifyPaused).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })};
              nothing is lost.
            </p>
          )}
          {jobs.error && !jobs.data && <p className="status-failed">{jobs.error}</p>}
          <table className="tbl">
            <thead>
              <tr>
                <th className="first">Track</th>
                <th>Status</th>
                <th className="hide-sm">Progress / result</th>
                <th className="last hide-sm">Updated</th>
              </tr>
            </thead>
            <tbody>
              {list.map((j) => (
                <tr key={`${j.id}-${j.source}`}>
                  <td className="first">
                    <div className="t-title">{j.title}</div>
                    <div className="t-sub">
                      {j.artists.join(", ")} · <span className="tag">{sourceLabel(j.source)}</span>{" "}
                      <span className="tag">{j.quality}</span>
                    </div>
                    <MatchInfo job={j} />
                  </td>
                  <td className={CLASS[j.status]}>
                    {LABEL[j.status]}{" "}
                    {retryable(j) && (
                      <button type="button" className="linkish" onClick={() => void retry(j)}>
                        retry
                      </button>
                    )}
                  </td>
                  <td className="hide-sm show-card">
                    <Progress job={j} />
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
