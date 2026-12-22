import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { api, type MatchRow } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { ago, duration } from "../lib/format";
import { AlbumFillPanel } from "./AlbumFill";
import { State } from "./State";
import { CandidateList, SourceSelect, sourceSelectionText } from "./SourcePick";

const METHOD_LABEL: Record<string, string> = { isrc: "ISRC", exact: "Exact", fuzzy: "Fuzzy" };

function tidalDuration(seconds: number | null): string {
  if (seconds == null) return "";
  const s = Math.round(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function jobText(row: MatchRow): string {
  const st = row.job_status;
  if (row.in_library) return "In library";
  if (row.ignored) return "Skipped";
  if (!st) return "Not queued";
  if (st === "queued") return "Queued";
  if (st === "running") return "Downloading";
  if (st === "done") return "Downloaded";
  if (st === "failed") return "Download failed";
  if (st === "skipped") return "Already in library";
  if (st === "no_flac") return "No FLAC";
  if (st === "not_found" || st === "no_match") return "Not on Tidal";
  if (st === "not_streamable") return "Not streamable on Tidal";
  if (st === "needs_review") return "Needs review";
  if (st === "rate_limited") return "Rate limited";
  if (st === "blocked") return "Refused (source settings)";
  return st;
}

function jobClass(row: MatchRow): string {
  if (row.in_library) return "ok";
  if (row.ignored) return "muted";
  const st = row.job_status;
  if (st === "done") return "ok";
  if (st === "queued" || st === "running") return "active";
  if (st === "failed") return "bad";
  if (
    st === "no_flac" ||
    st === "not_found" ||
    st === "no_match" ||
    st === "not_streamable" ||
    st === "needs_review" ||
    st === "rate_limited" ||
    st === "blocked"
  )
    return "warn";
  return "muted";
}

function skippedSummary(r: {
  skipped_not_match: number;
  skipped_ignored: number;
  skipped_in_library: number;
  skipped_already_queued: number;
  skipped_same_tidal: number;
  skipped_other: number;
}): string {
  const bits = [
    r.skipped_already_queued > 0 && `${r.skipped_already_queued} already queued`,
    r.skipped_in_library > 0 && `${r.skipped_in_library} already in library`,
    r.skipped_same_tidal > 0 && `${r.skipped_same_tidal} duplicate Tidal track`,
    r.skipped_ignored > 0 && `${r.skipped_ignored} skipped`,
    r.skipped_not_match > 0 && `${r.skipped_not_match} refused`,
    r.skipped_other > 0 && `${r.skipped_other} rejected by queue checks`,
  ].filter(Boolean);
  return bits.join(", ");
}

export function MatchesView() {
  const rows = useAsync(api.matches, []);
  const missing = useAsync(api.missing, []);
  const status = useAsync(api.resolveStatus, [], 2000);
  const settings = useAsync(api.downloadSettings, []);
  const jobs = useAsync(api.downloads, [], 3000);
  const jobById = useMemo(
    () => new Map((jobs.data ?? []).map((j) => [j.id, j])),
    [jobs.data],
  );
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [reviewOnly, setReviewOnly] = useState(false);
  const [candidateBusy, setCandidateBusy] = useState(false);
  const [decision, setDecision] = useState("all");
  const [method, setMethod] = useState("all");
  const [reason, setReason] = useState("all");
  const [playlist, setPlaylist] = useState("all");
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [albumOpen, setAlbumOpen] = useState<string | null>(null);
  const wasRunning = useRef(false);

  const live = status.data;
  useEffect(() => {
    if (wasRunning.current && live && !live.running) {
      rows.reload();
      missing.reload();
      status.reload();
    }
    wasRunning.current = !!live?.running;
  }, [live?.running]); // eslint-disable-line react-hooks/exhaustive-deps

  const resolvedIds = useMemo(() => new Set((rows.data ?? []).map((r) => r.id)), [rows.data]);
  const pendingIds = useMemo(
    () => (missing.data ?? []).filter((t) => !resolvedIds.has(t.id)).map((t) => t.id),
    [missing.data, resolvedIds],
  );

  const playlists = useMemo(() => {
    const names = new Set<string>();
    for (const r of rows.data ?? []) for (const p of r.playlists) names.add(p);
    return [...names].sort((a, b) => a.localeCompare(b));
  }, [rows.data]);

  const reasons = useMemo(() => {
    const map = new Map<string, string>();
    for (const r of rows.data ?? []) {
      if (r.decision === "refuse" && r.reason_key) map.set(r.reason_key, r.reason_label || r.reason);
    }
    return [...map.entries()].sort((a, b) => a[1].localeCompare(b[1]));
  }, [rows.data]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (rows.data ?? []).filter((r) => {
      if (decision !== "all" && r.decision !== decision) return false;
      if (method !== "all" && r.method !== method) return false;
      if (reason !== "all" && r.reason_key !== reason) return false;
      if (playlist !== "all" && !r.playlists.includes(playlist)) return false;
      if (reviewOnly && jobById.get(r.id)?.status !== "needs_review") return false;
      if (!q) return true;
      return (
        r.title.toLowerCase().includes(q) ||
        r.artists.some((a) => a.toLowerCase().includes(q)) ||
        (r.tidal_title ?? "").toLowerCase().includes(q) ||
        (r.tidal_artist ?? "").toLowerCase().includes(q)
      );
    });
  }, [rows.data, decision, method, reason, playlist, query, reviewOnly, jobById]);

  const hasFilter =
    decision !== "all" ||
    method !== "all" ||
    reason !== "all" ||
    playlist !== "all" ||
    query.trim() !== "" ||
    reviewOnly;

  const chooseCandidate = async (trackId: string, providerId: string | null) => {
    setCandidateBusy(true);
    setError(null);
    setNote(null);
    try {
      await api.downloadCandidate(
        trackId,
        providerId ? { provider_id: providerId } : { skip: true },
      );
      jobs.reload();
      rows.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setCandidateBusy(false);
    }
  };
  const activeJob = (r: MatchRow) =>
    r.job_status === "queued" || r.job_status === "running" || r.job_status === "done";
  const eligible = useMemo(
    () =>
      filtered.filter(
        (r) =>
          r.decision === "match" &&
          !r.ignored &&
          !r.in_library &&
          !(r.job_status === "queued" || r.job_status === "running" || r.job_status === "done"),
      ),
    [filtered],
  );

  const counts = useMemo(() => {
    const list = rows.data ?? [];
    return {
      total: list.length,
      matches: list.filter((r) => r.decision === "match").length,
      refused: list.filter((r) => r.decision === "refuse").length,
      queued: list.filter((r) => r.decision === "match" && !r.ignored && !r.in_library && activeJob(r)).length,
      skipped: list.filter((r) => r.ignored).length,
    };
  }, [rows.data]);

  const startResolve = async () => {
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      await api.resolveStart();
      await status.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const queue = async (ids: string[], source?: string) => {
    if (ids.length === 0) return;
    setBusy(true);
    setConfirming(false);
    setError(null);
    setNote(null);
    try {
      const res = await api.matchQueue(ids, source);
      const skipped = skippedSummary(res);
      setNote(
        `Queued ${res.queued} track${res.queued === 1 ? "" : "s"}` +
          (skipped ? ` — skipped ${skipped}.` : ".") +
          (res.queued > 0 ? " Watch them on the Downloads tab." : ""),
      );
      await rows.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const toggleSkip = async (r: MatchRow) => {
    setError(null);
    try {
      await api.matchSkip(r.id, !r.ignored);
      await rows.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const unqueue = async (r: MatchRow) => {
    setError(null);
    try {
      await api.matchUnqueue(r.id);
      setNote("Removed from the download queue.");
      await rows.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const clearFilters = () => {
    setDecision("all");
    setMethod("all");
    setReason("all");
    setPlaylist("all");
    setQuery("");
  };

  const resolving = !!live?.running;
  const showProgress = Boolean(resolving || (live && live.total > 0 && live.last_error));
  const percent = live && live.total > 0 ? Math.min(100, Math.round((live.done / live.total) * 100)) : 0;

  return (
    <div className="body single">
      <main className="main">
        <div className="page wide">
          <header className="page-head">
            <div>
              <div className="eyebrow">Tidal</div>
              <h1 className="page-title">Matches</h1>
              <p className="page-sub">
                Resolve missing Spotify tracks against Tidal, review each decision, then queue the
                matches you trust. Queueing runs the normal download guards: already in your
                library, already queued, or the same Tidal track twice are all skipped.
              </p>
            </div>
          </header>

          {rows.data && rows.data.length > 0 && (
            <div className="stat-strip">
              <span className="stat-pill">
                <b>{counts.matches}</b> matched
              </span>
              <span className="stat-pill">
                <b>{counts.refused}</b> refused
              </span>
              <span className="stat-pill">
                <b>{counts.queued}</b> queued
              </span>
              <span className="stat-pill">
                <b>{counts.skipped}</b> skipped
              </span>
              {pendingIds.length > 0 && (
                <span className="stat-pill warn">
                  <b>{pendingIds.length}</b> not resolved yet
                </span>
              )}
            </div>
          )}

          <div className="action-bar panel">
            <div className="action-group">
              <button
                type="button"
                className="btn primary"
                disabled={busy || resolving || pendingIds.length === 0}
                title={
                  pendingIds.length === 0
                    ? "Every missing track already has a current Tidal decision"
                    : "Resolve missing tracks not yet checked against Tidal (runs in the background)"
                }
                onClick={() => void startResolve()}
              >
                {resolving ? "Resolving…" : "Resolve missing"}
                {!resolving && pendingIds.length > 0 && (
                  <span className="btn-count">{pendingIds.length}</span>
                )}
              </button>
              {eligible.length > 0 && !confirming && (
                <button
                  type="button"
                  className="btn"
                  disabled={busy}
                  onClick={() => setConfirming(true)}
                >
                  Queue {hasFilter ? "filtered " : ""}matches
                  <span className="btn-count">{eligible.length}</span>
                </button>
              )}
            </div>
            {confirming && (
              <div className="confirm-bar" role="group" aria-label="Confirm queueing">
                <span>
                  Queue <b>{eligible.length}</b> match{eligible.length === 1 ? "" : "es"}?
                </span>
                <button
                  type="button"
                  className="btn primary"
                  disabled={busy}
                  onClick={() => void queue(eligible.map((r) => r.id))}
                >
                  Confirm queue
                </button>
                <button type="button" className="btn quiet" onClick={() => setConfirming(false)}>
                  Cancel
                </button>
              </div>
            )}
            {pendingIds.length === 0 && rows.data && rows.data.length >= 0 && !resolving && !showProgress && (
              <span className="action-hint">All missing tracks have a current Tidal decision.</span>
            )}
          </div>

          {showProgress && live && (
            <div className={`panel resolve-panel${live.last_error ? " bad" : ""}`}>
              {resolving && (
                <>
                  <div className="resolve-row">
                    <span className="status-running">
                      {live.total > 0
                        ? `Resolving ${live.done} of ${live.total}`
                        : "Checking missing tracks…"}
                    </span>
                    {live.current && <span className="dim ellip">{live.current}</span>}
                  </div>
                  {live.total > 0 && (
                    <div className="progress-track" aria-label={`${percent}% resolved`}>
                      <i style={{ width: `${percent}%` }} />
                    </div>
                  )}
                  <p className="hint">Safe to leave — progress is saved as each track resolves.</p>
                </>
              )}
              {live.last_error && (
                <p className="callout bad">
                  {resolving ? "Last problem: " : "Stopped: "}
                  {live.last_error}
                </p>
              )}
              {!resolving && live.finished_at && live.total > 0 && (
                <p className="hint">
                  Last run: {live.done} of {live.total} resolved{live.errors > 0 ? `, ${live.errors} error(s)` : ""}{" "}
                  ({ago(live.finished_at)}).
                </p>
              )}
            </div>
          )}

          {error && (
            <p className="callout bad" role="alert">
              {error}
            </p>
          )}
          {note && <p className="callout ok">{note}</p>}

          {rows.loading && !rows.data ? (
            <State kind="loading" title="Loading matches" text="Reading stored Tidal decisions…" />
          ) : rows.error && !rows.data ? (
            <State
              kind="error"
              title="Couldn't load matches"
              text={rows.error}
              action={
                <button type="button" className="btn" onClick={() => void rows.reload()}>
                  Try again
                </button>
              }
            />
          ) : rows.data && rows.data.length === 0 ? (
            <State
              kind="empty"
              title="No Tidal matches yet"
              text="Resolve the missing tracks to see what Tidal offers for each one. Decisions are stored, so a later run only checks new missing tracks."
              action={
                <button
                  type="button"
                  className="btn primary"
                  disabled={busy || resolving || pendingIds.length === 0}
                  onClick={() => void startResolve()}
                >
                  {resolving ? "Resolving…" : "Resolve missing"}
                </button>
              }
            />
          ) : (
            <>
              <div className="filters">
                <select
                  className="field"
                  value={decision}
                  onChange={(e) => setDecision(e.target.value)}
                  aria-label="Filter by decision"
                >
                  <option value="all">All decisions</option>
                  <option value="match">Matches</option>
                  <option value="refuse">Refused</option>
                </select>
                <select
                  className="field"
                  value={method}
                  onChange={(e) => setMethod(e.target.value)}
                  aria-label="Filter by method"
                >
                  <option value="all">All methods</option>
                  <option value="isrc">ISRC</option>
                  <option value="exact">Exact</option>
                  <option value="fuzzy">Fuzzy</option>
                </select>
                <select
                  className="field"
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  aria-label="Filter by reason"
                >
                  <option value="all">All reasons</option>
                  {reasons.map(([key, label]) => (
                    <option key={key} value={key}>
                      {label}
                    </option>
                  ))}
                </select>
                <select
                  className="field"
                  value={playlist}
                  onChange={(e) => setPlaylist(e.target.value)}
                  aria-label="Filter by playlist"
                >
                  <option value="all">All playlists</option>
                  {playlists.map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
                <label className="faint dl-opt">
                  <input
                    type="checkbox"
                    checked={reviewOnly}
                    onChange={(e) => setReviewOnly(e.target.checked)}
                  />{" "}
                  Needs review
                </label>
                <input
                  className="field"
                  placeholder="Filter artist or title"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
                {hasFilter && (
                  <button type="button" className="linkish" onClick={clearFilters}>
                    clear filters
                  </button>
                )}
              </div>
              <p className="result-count">
                Showing {filtered.length} of {rows.data?.length ?? 0} decisions
              </p>

              {filtered.length === 0 ? (
                <State
                  kind="empty"
                  title="No decisions match these filters"
                  text="Clear a filter to see more of the resolve results."
                  action={
                    <button type="button" className="btn" onClick={clearFilters}>
                      Clear filters
                    </button>
                  }
                />
              ) : (
                <table className="tbl matches-tbl">
                  <thead>
                    <tr>
                      <th className="first">Spotify track</th>
                      <th>Tidal track</th>
                      <th>Method</th>
                      <th>Decision</th>
                      <th>Download</th>
                      <th className="last">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filtered.map((r) => (
                      <Fragment key={r.id}>
                      <tr className={r.ignored ? "ignored-row" : ""}>
                        <td className="first" data-label="Spotify">
                          <div className="t-title">{r.title}</div>
                          <div className="t-sub">
                            {r.artists.join(", ")}
                            {r.duration_ms != null && ` · ${duration(r.duration_ms)}`}
                            {r.album && ` · ${r.album}`}
                          </div>
                          {r.playlists.length > 0 && (
                            <div className="t-sub ellip" title={r.playlists.join(", ")}>
                              On {r.playlists.join(", ")}
                            </div>
                          )}
                        </td>
                        <td data-label="Tidal">
                          {r.decision === "match" && r.tidal_title ? (
                            <>
                              <div className="t-title">{r.tidal_title}</div>
                              <div className="t-sub">
                                {r.tidal_artist}
                                {r.tidal_duration_s != null && ` · ${tidalDuration(r.tidal_duration_s)}`}
                                {r.tidal_id && ` · #${r.tidal_id}`}
                              </div>
                            </>
                          ) : (
                            <span className="dim">—</span>
                          )}
                        </td>
                        <td data-label="Method">
                          {r.decision === "match" ? (
                            <div className="nowrap">
                              <span className={`badge method-${r.method || "none"}`}>
                                {METHOD_LABEL[r.method] ?? r.method ?? "match"}
                              </span>
                              {r.score != null && <span className="score-num">{r.score.toFixed(1)}</span>}
                            </div>
                          ) : (
                            <span className="dim">—</span>
                          )}
                        </td>
                        <td data-label="Decision">
                          <div className="nowrap">
                            <span className={`badge ${r.decision === "match" ? "ok" : "refuse"}`}>
                              {r.decision === "match" ? "Match" : "Refused"}
                            </span>
                          </div>
                          {r.decision === "refuse" && (
                            <div className="t-sub match-reason" title={r.reason}>
                              {r.reason_label || r.reason || "No close match"}
                            </div>
                          )}
                          {r.ignored && <div className="t-sub">Skipped by you</div>}
                        </td>
                        <td data-label="Download">
                          <span className={`badge job-${jobClass(r)}`}>{jobText(r)}</span>
                        </td>
                        <td className="last" data-label="Actions">
                          {!r.in_library && (
                            <div className="row-actions">
                              {r.decision === "match" && !r.ignored && !activeJob(r) && (
                                <>
                                  <SourceSelect
                                    settings={settings.data}
                                    value={picked[r.id] ?? "auto"}
                                    onChange={(v) =>
                                      setPicked((p) => ({ ...p, [r.id]: v }))
                                    }
                                    label={`Source for ${r.title}`}
                                  />
                                  <button
                                    type="button"
                                    className="linkish"
                                    disabled={busy}
                                    title={`Queue using ${sourceSelectionText(settings.data, picked[r.id] ?? "auto")}`}
                                    aria-label={`Queue ${r.title} using ${sourceSelectionText(settings.data, picked[r.id] ?? "auto")}`}
                                    onClick={() =>
                                      void queue(
                                        [r.id],
                                        picked[r.id] && picked[r.id] !== "auto"
                                          ? picked[r.id]
                                          : undefined,
                                      )
                                    }
                                  >
                                    queue
                                  </button>
                                </>
                              )}
                              {r.job_status === "queued" && (
                                <button
                                  type="button"
                                  className="linkish"
                                  disabled={busy}
                                  onClick={() => void unqueue(r)}
                                >
                                  unqueue
                                </button>
                              )}
                              {jobById.get(r.id)?.status === "needs_review" && (
                                <span className="status-partial">
                                  Not streamable on Tidal —{" "}
                                  {(jobById.get(r.id)?.alternatives ?? []).length} other{" "}
                                  {(jobById.get(r.id)?.alternatives ?? []).length === 1
                                    ? "version"
                                    : "versions"}
                                  <CandidateList
                                    candidates={jobById.get(r.id)?.alternatives ?? []}
                                    busy={candidateBusy}
                                    onUse={(pid) => chooseCandidate(r.id, pid)}
                                    onSkip={() => chooseCandidate(r.id, null)}
                                  />
                                </span>
                              )}
                              {r.decision === "match" && !r.ignored && (
                                <button
                                  type="button"
                                  className="linkish"
                                  onClick={() =>
                                    setAlbumOpen(albumOpen === r.id ? null : r.id)
                                  }
                                >
                                  {albumOpen === r.id ? "close album" : "album…"}
                                </button>
                              )}
                              <button
                                type="button"
                                className="linkish"
                                disabled={busy}
                                onClick={() => void toggleSkip(r)}
                              >
                                {r.ignored ? "unskip" : "skip"}
                              </button>
                            </div>
                          )}
                        </td>
                      </tr>
                      {albumOpen === r.id && (
                        <tr className="album-detail-row">
                          <td colSpan={6}>
                            <AlbumFillPanel
                              track={{
                                position: null,
                                id: r.id,
                                title: r.title,
                                artists: r.artists,
                                album: r.album,
                                duration_ms: r.duration_ms,
                                isrc: r.isrc,
                                url: null,
                                method: "none",
                                score: 0,
                                reason: "",
                                matched: null,
                                target_id: r.in_library ? "library" : null,
                                ignored: r.ignored,
                                candidates: [],
                                links: [],
                                playlists: r.playlists,
                              }}
                              source={
                                picked[r.id] && picked[r.id] !== "auto"
                                  ? picked[r.id]
                                  : undefined
                              }
                              albumMode={settings.data?.album_mode}
                              onDone={(msg) => {
                                setAlbumOpen(null);
                                rows.reload();
                                jobs.reload();
                                if (msg) setNote(msg);
                              }}
                            />
                          </td>
                        </tr>
                      )}
                      </Fragment>
                    ))}
                  </tbody>
                </table>
              )}
            </>
          )}
        </div>
      </main>
    </div>
  );
}
