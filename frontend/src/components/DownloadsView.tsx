import { Fragment, useState } from "react";
import { api, type AlbumGroup, type DownloadJob, type DownloadProgress } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { when } from "../lib/format";
import { State } from "./State";

const LABEL: Record<DownloadJob["status"], string> = {
  queued: "Queued",
  running: "Downloading",
  done: "Done",
  failed: "Failed",
  no_flac: "No FLAC",
  not_found: "Not found",
  not_streamable: "Not streamable on Tidal",
  needs_review: "Needs review",
  no_match: "No confident match",
  skipped: "Already in library",
  rate_limited: "Rate limited",
  blocked: "Refused (source settings)",
  cancelled: "Cancelled",
};

const CLASS: Record<DownloadJob["status"], string> = {
  queued: "badge muted",
  running: "badge active",
  done: "badge ok",
  failed: "badge bad",
  no_flac: "badge warn",
  not_found: "badge warn",
  not_streamable: "badge warn",
  needs_review: "badge warn",
  no_match: "badge warn",
  skipped: "badge muted",
  rate_limited: "badge warn",
  blocked: "badge warn",
  cancelled: "badge muted",
};

function sourceLabel(source: string): string {
  return source === "tidal" ? "Tidal" : source === "spotify" ? "Spotify" : source;
}

function qualityLabel(source: string, quality: string): string {
  if (source === "tidal") {
    if (quality === "high") return "FLAC 16-bit / 44.1 kHz";
    if (quality === "max") return "FLAC up to 24-bit / 192 kHz";
  }
  if (source === "spotify" && quality === "flac") return "FLAC (lossless)";
  return quality;
}

function Attempts({ job }: { job: DownloadJob }) {
  if (!job.attempts || job.attempts.length === 0) return null;
  const detail = job.attempts
    .map((a) => `${a.source}: ${a.status}${a.reason ? ` (${a.reason})` : ""}`)
    .join(" → ");
  return (
    <div className="t-sub attempts" title={detail}>
      {job.attempts.map((a, i) => (
        <span key={`${a.source}-${i}`} title={a.reason || undefined}>
          {i > 0 && " → "}
          {a.source}: <b>{a.status}</b>
        </span>
      ))}
    </div>
  );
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

function gb(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
}

function etaText(hours: number | null): string {
  if (hours == null) return "—";
  if (hours < 1) return `${Math.round(hours * 60)} min`;
  const whole = Math.floor(hours);
  const minutes = Math.round((hours - whole) * 60);
  if (whole < 48) return `${whole} h ${String(minutes).padStart(2, "0")} m`;
  return `${Math.floor(hours)} h`;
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
        job.status === "failed"
          ? "status-failed"
          : job.status === "skipped" || job.status === "blocked"
            ? "dim"
            : "status-partial"
      }`}
      style={{ maxWidth: 360 }}
      title={job.error}
    >
      {job.error ||
        (job.status === "no_flac"
          ? `No FLAC on ${sourceLabel(job.source)}`
          : job.status === "not_found"
            ? `Not found on ${sourceLabel(job.source)}`
            : job.status === "no_match"
              ? "No confident match"
              : job.status === "rate_limited"
                ? `Rate limited on ${sourceLabel(job.source)}`
                : job.status === "blocked"
                  ? "Refused by source settings"
                  : "Download failed")}
    </div>
  );
}

function BatchPanel({
  p,
  busy,
  onPause,
  onResume,
  clearBusy,
  onClearQueue,
}: {
  p: DownloadProgress | undefined;
  busy: boolean;
  onPause: () => void;
  onResume: () => void;
  clearBusy: boolean;
  onClearQueue: () => void;
}) {
  const [confirmClear, setConfirmClear] = useState(false);
  if (!p) return null;
  const remaining = p.queued + p.running;
  const settled = p.done + p.failed + p.refused + p.skipped;
  const pct = p.total > 0 ? Math.round((settled / p.total) * 100) : 0;
  const average = p.avg_mb_per_track;
  return (
    <section className="batch panel" aria-label="Batch progress">
      <div className="batch-head">
        <div>
          <div className="eyebrow">Download queue</div>
          <h2 className="batch-title">Batch progress</h2>
        </div>
        <div className="batch-controls">
          {p.queued > 0 && !confirmClear && (
            <button
              type="button"
              className="btn"
              disabled={busy || clearBusy}
              onClick={() => setConfirmClear(true)}
            >
              Clear queue <span className="btn-count">{p.queued}</span>
            </button>
          )}
          {p.paused ? (
            <button type="button" className="btn primary" disabled={busy} onClick={onResume}>
              Resume downloads
            </button>
          ) : (
            <button type="button" className="btn" disabled={busy} onClick={onPause}>
              Pause for 1 h
            </button>
          )}
        </div>
      </div>

      {confirmClear && (
        <div className="confirm-bar" role="group" aria-label="Confirm clearing the queue">
          <span>
            Cancel <b>{p.queued}</b> queued download{p.queued === 1 ? "" : "s"}? Running downloads
            finish; cancelled rows stay in the list.
          </span>
          <button
            type="button"
            className="btn primary"
            disabled={clearBusy}
            onClick={() => {
              setConfirmClear(false);
              onClearQueue();
            }}
          >
            Confirm cancel {p.queued} queued
          </button>
          <button type="button" className="btn quiet" onClick={() => setConfirmClear(false)}>
            Keep queue
          </button>
        </div>
      )}

      {p.paused && (
        <p className="callout warn">
          Queue paused{p.paused_until ? ` until ${new Date(p.paused_until).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : ""}
          {p.tidal_paused_until && p.spotify_paused_until ? " (Tidal and Spotify)" : p.tidal_paused_until ? " (Tidal)" : p.spotify_paused_until ? " (Spotify)" : ""}.
          Downloads in progress finish their current track; nothing queued is lost.
        </p>
      )}

      <div className="batch-bar">
        <div className="progress-track" aria-label={`${pct}% of the queue settled`}>
          <i style={{ width: `${pct}%` }} />
        </div>
        <span className="dl-progress-text">
          {settled} of {p.total} settled · {pct}%
        </span>
      </div>

      <div className="batch-stats">
        <div className="stat-card">
          <span className="stat-label">Queued</span>
          <b className="stat-value">{p.queued}</b>
        </div>
        <div className="stat-card">
          <span className="stat-label">Downloading</span>
          <b className="stat-value status-running">{p.running}</b>
        </div>
        <div className="stat-card">
          <span className="stat-label">Done</span>
          <b className="stat-value status-ok">{p.done}</b>
        </div>
        <div className="stat-card">
          <span className="stat-label">Refused</span>
          <b className="stat-value status-partial">{p.refused}</b>
          <span className="stat-sub">no match, no FLAC or source blocked</span>
        </div>
        <div className="stat-card">
          <span className="stat-label">Failed</span>
          <b className="stat-value status-failed">{p.failed}</b>
        </div>
        <div className="stat-card">
          <span className="stat-label">Rate</span>
          <b className="stat-value">{p.per_hour.toFixed(1)}<small>/h</small></b>
          <span className="stat-sub">{p.done_last_hour} in the last hour</span>
        </div>
        <div className="stat-card">
          <span className="stat-label">ETA</span>
          <b className="stat-value">{etaText(p.eta_hours)}</b>
          <span className="stat-sub">
            {remaining > 0 ? `${remaining} track${remaining === 1 ? "" : "s"} left` : "queue clear"}
          </span>
        </div>
        <div className="stat-card">
          <span className="stat-label">Downloaded</span>
          <b className="stat-value">{gb(p.bytes_done_total)}</b>
          <span className="stat-sub">
            {average != null ? `${average.toFixed(1)} MB/track` : "no finished tracks yet"}
            {p.est_remaining_gb != null && remaining > 0 ? ` · ~${p.est_remaining_gb.toFixed(2)} GB to go` : ""}
          </span>
        </div>
      </div>

      {p.last_error && (
        <p className="callout bad batch-error" title={p.last_error}>
          <b>Last error{p.last_error_title ? ` · ${p.last_error_title}` : ""}:</b> {p.last_error}
          {p.last_error_at ? ` (${when(p.last_error_at)})` : ""}
        </p>
      )}
    </section>
  );
}

function AlbumGroupRow({
  group,
  busy,
  onPause,
  onResume,
  onCancel,
}: {
  group: AlbumGroup;
  busy: boolean;
  onPause: (id: number) => void;
  onResume: (id: number) => void;
  onCancel: (id: number) => void;
}) {
  const pct = group.to_fetch > 0 ? Math.round((group.fetched / group.to_fetch) * 100) : 0;
  const bits = [
    `${group.to_fetch} of ${group.track_total} to fetch`,
    `${group.in_library} already in library`,
    group.fetched > 0 && `${group.fetched} done`,
    group.running > 0 && `${group.running} downloading`,
    group.queued > 0 && `${group.queued} queued`,
    group.failed > 0 && `${group.failed} failed`,
    group.refused > 0 && `${group.refused} refused`,
    group.skipped > 0 && `${group.skipped} already in library`,
    group.cancelled_jobs > 0 && `${group.cancelled_jobs} cancelled`,
  ].filter(Boolean);
  const badge =
    group.status === "paused"
      ? "badge warn"
      : group.status === "cancelled"
        ? "badge muted"
        : group.status === "done"
          ? "badge ok"
          : "badge active";
  return (
    <tr className={`album-group-row ${group.status}`}>
      <td colSpan={4}>
        <div className="album-group-head">
          <div className="album-group-main">
            <div className="t-title">
              Album · {group.artist ? `${group.artist} — ` : ""}
              {group.title}
              {group.year ? ` (${group.year})` : ""}
              <span className={`${badge} album-group-badge`}>
                {group.status === "active" ? "Downloading" : group.status}
              </span>
            </div>
            <div className="t-sub">{bits.join(" · ")}</div>
            <div className="progress-track" aria-label={`${pct}% of the album settled`}>
              <i style={{ width: `${pct}%` }} />
            </div>
          </div>
          <div className="batch-controls">
            {group.status === "paused" ? (
              <button
                type="button"
                className="btn sm primary"
                disabled={busy}
                onClick={() => onResume(group.id)}
              >
                Resume
              </button>
            ) : (
              !group.cancelled && (
                <button
                  type="button"
                  className="btn sm"
                  disabled={busy || group.status === "done"}
                  onClick={() => onPause(group.id)}
                >
                  Pause
                </button>
              )
            )}
            <button
              type="button"
              className="btn sm"
              disabled={busy || group.cancelled || group.status === "done"}
              onClick={() => onCancel(group.id)}
            >
              Cancel
            </button>
          </div>
        </div>
      </td>
    </tr>
  );
}

export function DownloadsView() {
  const jobs = useAsync(api.downloads, [], 2000);
  const progress = useAsync(api.downloadProgress, [], 3000);
  const dlSettings = useAsync(api.downloadSettings, [], 10000);
  const albumGroups = useAsync(api.albumGroups, [], 2500);
  const [groupBusy, setGroupBusy] = useState(false);
  const [pauseBusy, setPauseBusy] = useState(false);
  const [pauseError, setPauseError] = useState<string | null>(null);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [pendingCancel, setPendingCancel] = useState<DownloadJob | null>(null);
  const tidalPaused = dlSettings.data?.tidal?.paused_until ?? null;
  const spotifyPaused = dlSettings.data?.spotify?.paused_until ?? null;
  const tidalPauseReason = dlSettings.data?.tidal?.pause_reason ?? null;
  const spotifyPauseReason = dlSettings.data?.spotify?.pause_reason ?? null;
  const list = jobs.data ?? [];
  const active = list.filter((j) => j.status === "queued" || j.status === "running").length;

  const retry = async (job: DownloadJob) => {
    await api.downloadQueue({ track_ids: [job.id], retry: true, source: job.source });
    await jobs.reload();
  };
  const retryable = (job: DownloadJob) =>
    job.status === "failed" ||
    job.status === "not_found" ||
    job.status === "not_streamable" ||
    job.status === "no_match" ||
    job.status === "no_flac" ||
    job.status === "rate_limited" ||
    job.status === "blocked" ||
    (job.status === "cancelled" && job.album_group_id == null);

  const groupAction = async (fn: (id: number) => Promise<AlbumGroup>, id: number) => {
    setGroupBusy(true);
    try {
      await fn(id);
      await albumGroups.reload();
      await jobs.reload();
      await progress.reload();
    } finally {
      setGroupBusy(false);
    }
  };

  const pause = async () => {
    setPauseBusy(true);
    setPauseError(null);
    try {
      await api.pauseDownloads("all", 60);
      await progress.reload();
      await dlSettings.reload();
    } catch (e) {
      setPauseError(e instanceof Error ? e.message : String(e));
    } finally {
      setPauseBusy(false);
    }
  };

  const reloadAfterCancel = async () => {
    await jobs.reload();
    await progress.reload();
    await albumGroups.reload();
  };

  const cancelRow = async (job: DownloadJob) => {
    setCancelBusy(true);
    setCancelError(null);
    try {
      await api.cancelDownload(job.id, job.source);
      setPendingCancel(null);
      await reloadAfterCancel();
    } catch (e) {
      setCancelError(e instanceof Error ? e.message : String(e));
    } finally {
      setCancelBusy(false);
    }
  };

  const clearQueue = async () => {
    setCancelBusy(true);
    setCancelError(null);
    try {
      await api.cancelQueuedDownloads();
      await reloadAfterCancel();
    } catch (e) {
      setCancelError(e instanceof Error ? e.message : String(e));
    } finally {
      setCancelBusy(false);
    }
  };

  const resume = async () => {
    setPauseBusy(true);
    setPauseError(null);
    try {
      await api.resumeDownloads("all");
      await progress.reload();
      await dlSettings.reload();
    } catch (e) {
      setPauseError(e instanceof Error ? e.message : String(e));
    } finally {
      setPauseBusy(false);
    }
  };

  return (
    <div className="body single">
      <main className="main">
        <div className="page wide">
          <header className="page-head">
            <div>
              <div className="eyebrow">Tidal · Spotify</div>
              <h1 className="page-title">Downloads</h1>
              <p className="page-sub">
                Tracks fetched from Tidal (FLAC) or Spotify land in the import inbox, get tagged,
                then file into your library and slot into their playlists on the next sync.
                {active > 0 && (
                  <>
                    {" "}
                    <span className="status-running">
                      {active} active — refreshing every couple of seconds.
                    </span>
                  </>
                )}
              </p>
            </div>
          </header>

          <BatchPanel
            p={progress.data}
            busy={pauseBusy}
            onPause={() => void pause()}
            onResume={() => void resume()}
            clearBusy={cancelBusy}
            onClearQueue={() => void clearQueue()}
          />
          {pauseError && (
            <p className="callout bad" role="alert">
              {pauseError}
            </p>
          )}
          {cancelError && (
            <p className="callout bad" role="alert">
              {cancelError}
            </p>
          )}
          {pendingCancel && (
            <div
              className="confirm-bar"
              role="group"
              aria-label="Confirm cancelling a queued download"
            >
              <span>
                Cancel <b>1</b> queued download: {pendingCancel.title} (
                {sourceLabel(pendingCancel.source)})? Running jobs are not touched and the row stays
                as Cancelled.
              </span>
              <button
                type="button"
                className="btn primary"
                disabled={cancelBusy}
                onClick={() => void cancelRow(pendingCancel)}
              >
                Confirm cancel 1 queued
              </button>
              <button
                type="button"
                className="btn quiet"
                onClick={() => setPendingCancel(null)}
              >
                Keep it
              </button>
            </div>
          )}

          {(tidalPaused || spotifyPaused) && !progress.data?.paused && (
            <div className="panel">
              {tidalPaused && (
                <p className="callout warn">
                  {tidalPauseReason === "rate_limit" ? (
                    <>
                      Tidal is rate limiting downloads. Tidal jobs are paused and resume about{" "}
                      {new Date(tidalPaused).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                      })}
                      ; Spotify jobs (when enabled) keep running.
                    </>
                  ) : (
                    <>
                      Tidal is paused{tidalPauseReason === "manual" ? " by you" : ""} until{" "}
                      {new Date(tidalPaused).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                      })}
                      ; Tidal jobs wait. Spotify jobs (when enabled) keep running.
                    </>
                  )}
                </p>
              )}
              {spotifyPaused && (
                <p className="callout warn">
                  {spotifyPauseReason === "rate_limit" ? (
                    <>
                      Spotify is throttling downloads. Spotify jobs are paused and resume about{" "}
                      {new Date(spotifyPaused).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                      })}
                      ; nothing is lost.
                    </>
                  ) : (
                    <>
                      Spotify is paused{spotifyPauseReason === "manual" ? " by you" : ""} until{" "}
                      {new Date(spotifyPaused).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                      })}
                      ; Spotify jobs wait until you resume.
                    </>
                  )}
                </p>
              )}
            </div>
          )}

          {jobs.loading && !jobs.data ? (
            <State kind="loading" title="Loading downloads" text="Reading the download queue…" />
          ) : jobs.error && !jobs.data ? (
            <State
              kind="error"
              title="Couldn't load the download queue"
              text={jobs.error}
              action={
                <button type="button" className="btn" onClick={() => void jobs.reload()}>
                  Try again
                </button>
              }
            />
          ) : list.length === 0 ? (
            <State
              kind="empty"
              title="No downloads yet"
              text="Queue tracks from the Matches tab (Tidal resolves) or from a missing playlist track. They appear here with live progress."
            />
          ) : (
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
                {(albumGroups.data ?? []).map((g) => {
                  const children = list.filter((j) => j.album_group_id === g.id);
                  return (
                    <Fragment key={`group-${g.id}`}>
                      <AlbumGroupRow
                        group={g}
                        busy={groupBusy}
                        onPause={(id) => void groupAction(api.pauseAlbumGroup, id)}
                        onResume={(id) => void groupAction(api.resumeAlbumGroup, id)}
                        onCancel={(id) => void groupAction(api.cancelAlbumGroup, id)}
                      />
                      {children.map((j) => renderJobRow(j, true))}
                    </Fragment>
                  );
                })}
                {list
                  .filter(
                    (j) =>
                      j.album_group_id == null ||
                      !(albumGroups.data ?? []).some((g) => g.id === j.album_group_id),
                  )
                  .map((j) => renderJobRow(j, false))}
              </tbody>
            </table>
          )}
        </div>
      </main>
    </div>
  );

  function renderJobRow(j: DownloadJob, child: boolean) {
    return (
                  <tr key={`${j.id}-${j.source}`} className={child ? "album-child-row" : ""}>
                    <td className="first">
                      <div className="t-title">{j.title}</div>
                      <div className="t-sub">
                        {j.artists.join(", ")} ·{" "}
                        <span className="badge muted">
                          {sourceLabel(j.source)}
                          {j.pinned ? " · chosen" : ""}
                        </span>{" "}
                        <span className="badge muted">{qualityLabel(j.source, j.quality)}</span>
                      </div>
                      <Attempts job={j} />
                      <MatchInfo job={j} />
                    </td>
                    <td>
                      <span className={CLASS[j.status]}>{LABEL[j.status]}</span>{" "}
                      {retryable(j) && (
                        <button type="button" className="linkish" onClick={() => void retry(j)}>
                          retry
                        </button>
                      )}
                      {j.status === "queued" && (
                        <button
                          type="button"
                          className="linkish"
                          onClick={() => setPendingCancel(j)}
                        >
                          cancel
                        </button>
                      )}
                    </td>
                    <td className="show-card">
                      <Progress job={j} />
                    </td>
                    <td className="last hide-sm nowrap dim" title={when(j.updated_at)}>
                      {when(j.updated_at)}
                    </td>
                  </tr>
    );
  }
}
