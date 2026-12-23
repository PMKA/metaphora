import { useEffect, useMemo, useState } from "react";
import { ApiError, api, type AlbumPlan, type DownloadJob, type Track } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { clockTime, etaText } from "../lib/format";
import { queueNothingNote, sourceNotReadyText, type QueueNote } from "../lib/queue";
import { AlbumFillPanel } from "./AlbumFill";
import { TrackTable } from "./TrackTable";
import { State } from "./State";
import { CandidateList, SourceSelect, sourceSelectionText } from "./SourcePick";

type Note = QueueNote;

export function MissingView({ lidarr }: { lidarr: boolean }) {
  const missing = useAsync(api.missing, []);
  const settings = useAsync(api.downloadSettings, [], 10000);
  const jobs = useAsync(api.downloads, [], 3000);
  const progress = useAsync(api.downloadProgress, [], 3000);
  const [sort, setSort] = useState<"artist" | "title" | "playlists">("artist");
  const [sent, setSent] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [resumeBusy, setResumeBusy] = useState(false);
  const initialParams = new URLSearchParams(location.hash.split("?")[1] ?? "");
  const [playlistFilter, setPlaylistFilter] = useState(initialParams.get("playlist") ?? "all");
  const [query, setQuery] = useState(initialParams.get("q") ?? "");
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [reviewOnly, setReviewOnly] = useState(initialParams.get("review") === "1");
  const [candidateBusy, setCandidateBusy] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [menuOpenId, setMenuOpenId] = useState<string | null>(null);
  const [bulkPlan, setBulkPlan] = useState<AlbumPlan | null>(null);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [queuing, setQueuing] = useState<{ done: number; total: number } | null>(null);
  const onQueuing = (done: number, total: number) => setQueuing({ done, total });
  const [note, setNote] = useState<Note | null>(null);
  const noteText = (text: string | null) => setNote(text ? { text } : null);
  // A bulk queue request can outlive the browser's patience while the server keeps
  // working: a network/timeout error is not a refusal, so say it may still be queuing.
  const queueErrorNote = (e: unknown): Note => {
    if (e instanceof ApiError) return { text: `Could not queue downloads: ${e.message}` };
    return {
      text: "Still queuing on the server — the browser stopped waiting. Check the Downloads tab in a moment.",
    };
  };
  const pickOf = (id: string) => picked[id] ?? "auto";
  const chosenSource = (id: string) => {
    const value = pickOf(id);
    return value === "auto" ? undefined : value;
  };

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
    if (reviewOnly) params.set("review", "1");
    const qs = params.toString();
    history.replaceState(null, "", qs ? `#missing?${qs}` : "#missing");
  }, [playlistFilter, query, reviewOnly]);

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
      if (
        reviewOnly &&
        !(jobs.data ?? []).some((j) => j.id === t.id && j.status === "needs_review")
      )
        return false;
      if (!q) return true;
      return (
        t.title.toLowerCase().includes(q) ||
        t.album.toLowerCase().includes(q) ||
        t.artists.some((a) => a.toLowerCase().includes(q))
      );
    });
  }, [rows, playlistFilter, query, reviewOnly, jobs.data]);

  const albums = new Set(filtered.map((t) => `${t.artists[0]}\u0000${t.album}`)).size;
  const jobsByTrack = new Map<string, DownloadJob[]>();
  for (const j of jobs.data ?? []) {
    const list = jobsByTrack.get(j.id) ?? [];
    list.push(j);
    jobsByTrack.set(j.id, list);
  }
  for (const list of jobsByTrack.values()) {
    list.sort((a, b) => (a.updated_at < b.updated_at ? 1 : -1));
  }
  const jobById = new Map<string, DownloadJob>();
  for (const [id, list] of jobsByTrack) {
    const primary = list.find((j) => j.status === "queued" || j.status === "running" || j.status === "done");
    jobById.set(id, primary ?? list[0]);
  }
  const dlEnabled = settings.data?.enabled ?? false;
  const dlSourceList = [...(settings.data?.source_list ?? [])].sort((a, b) => a.order - b.order);
  const dlEnabledSources = dlSourceList.filter((s) => s.enabled);
  const dlSingleMode = settings.data?.mode === "single";
  const dlChain = dlEnabledSources.length
    ? dlSingleMode
      ? `${dlEnabledSources[0].label} only (single-source mode)`
      : dlEnabledSources.map((s) => s.label).join(" → ")
    : "no enabled source";
  const dlActiveSources = dlSingleMode ? dlEnabledSources.slice(0, 1) : dlEnabledSources;
  const dlNotReady = dlActiveSources.filter((s) => !s.ready);
  const dlHealthy = dlActiveSources.some((s) => s.ready);
  const hasFilter = playlistFilter !== "all" || query.trim() !== "" || reviewOnly;
  const prog = progress.data;
  // Only claim downloads are paused when every source the download order can use is paused;
  // a paused provider with a usable fallback still queues.
  const pausedActive = dlActiveSources.filter(
    (s) => s.paused_until !== null && new Date(s.paused_until).getTime() > Date.now(),
  );
  const pausedLabels = pausedActive.map((s) => s.label);
  const pausedUntilMs = Math.max(
    0,
    ...pausedActive.map((s) => (s.paused_until ? new Date(s.paused_until).getTime() : 0)),
  );
  const pausedUntil = pausedUntilMs > 0 ? new Date(pausedUntilMs).toISOString() : null;
  const pausedNow = dlActiveSources.length > 0 && pausedActive.length === dlActiveSources.length;

  const resumeDownloads = async () => {
    setResumeBusy(true);
    try {
      await api.resumeDownloads("all");
      noteText(null);
      progress.reload();
      settings.reload();
      jobs.reload();
    } catch (e) {
      noteText(`Could not resume downloads: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setResumeBusy(false);
    }
  };

  const chooseCandidate = async (trackId: string, providerId: string | null) => {
    setCandidateBusy(true);
    setNote(null);
    try {
      await api.downloadCandidate(
        trackId,
        providerId ? { provider_id: providerId } : { skip: true },
      );
      jobs.reload();
    } catch (e) {
      noteText(e instanceof Error ? e.message : String(e));
    } finally {
      setCandidateBusy(false);
    }
  };

  const jobDetail = (job: DownloadJob): string =>
    [
      `${job.source === "tidal" ? "Tidal" : "Spotify"} ${job.status}`,
      job.provider_id ? `track ${job.provider_id}` : null,
      job.matched_by ? `matched by ${job.matched_by}` : null,
      job.match_score != null ? `score ${job.match_score.toFixed(1)}` : null,
      job.matched_label,
      job.error,
    ]
      .filter(Boolean)
      .join(" · ");

  const downloadOne = async (t: Track, source?: string, retry = false) => {
    setNote(null);
    const albumMode = settings.data?.album_mode ?? "ask";
    if (!retry && albumMode === "ask") {
      // Ask each time: open the row's More panel with the album offer.
      setMenuOpenId(t.id);
      return;
    }
    try {
      const res = await api.downloadQueue({
        track_ids: [t.id],
        source,
        retry,
        include_albums: !retry && albumMode === "whole_album",
      });
      jobs.reload();
      progress.reload();
      if (res.queued === 0 && res.reason) setNote(queueNothingNote(res));
    } catch (e) {
      noteText(e instanceof Error ? e.message : String(e));
    }
  };

  const toggleSelect = (id: string, checked: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
    setBulkPlan(null);
  };
  const toggleAll = (checked: boolean) => {
    setSelected(
      checked ? new Set(filtered.filter((t) => !t.target_id).map((t) => t.id)) : new Set(),
    );
    setBulkPlan(null);
  };
  const selectedIds = [...selected].filter((id) => filtered.some((t) => t.id === id));

  const queueSelectedSongs = async () => {
    if (selectedIds.length === 0) return;
    setBulkBusy(true);
    setNote(null);
    setBulkPlan(null);
    try {
      const res = await api.downloadQueue({ track_ids: selectedIds, include_albums: false }, onQueuing);
      jobs.reload();
      progress.reload();
      setSelected(new Set());
      setNote(
        res.queued > 0
          ? { text: `Queued ${res.queued} song${res.queued === 1 ? "" : "s"}.` }
          : queueNothingNote(res),
      );
    } catch (e) {
      setNote(queueErrorNote(e));
    } finally {
      setBulkBusy(false);
      setQueuing(null);
    }
  };

  const planSelectedAlbums = async () => {
    if (selectedIds.length === 0) return;
    setBulkBusy(true);
    setNote(null);
    try {
      setBulkPlan(await api.albumPlan(selectedIds));
    } catch (e) {
      noteText(e instanceof Error ? e.message : String(e));
    } finally {
      setBulkBusy(false);
    }
  };

  const confirmSelectedAlbums = async () => {
    if (selectedIds.length === 0) return;
    setBulkBusy(true);
    setNote(null);
    try {
      const res = await api.downloadQueue({ track_ids: selectedIds, include_albums: true }, onQueuing);
      jobs.reload();
      progress.reload();
      setBulkPlan(null);
      setSelected(new Set());
      const extra = res.album_tracks_queued ?? 0;
      const albums = res.albums_queued ?? 0;
      setNote(
        res.queued === 0 && extra === 0 && res.reason
          ? queueNothingNote(res)
          : {
              text:
                `Queued ${res.queued} song${res.queued === 1 ? "" : "s"}` +
                (extra > 0
                  ? ` + ${extra} album track${extra === 1 ? "" : "s"} from ${albums} album${albums === 1 ? "" : "s"}.`
                  : " (no extra album tracks were needed)."),
            },
      );
    } catch (e) {
      setNote(queueErrorNote(e));
    } finally {
      setBulkBusy(false);
      setQueuing(null);
    }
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

  const downloadAll = async () => {
    if (filtered.length === 0) return;
    setBusy(true);
    setNote(null);
    try {
      // Bulk "Download all missing" queues songs only; whole-album fill is a
      // deliberate choice (the selection bar's "Queue songs + albums").
      const res = await api.downloadQueue(
        {
          track_ids: filtered.map((t) => t.id),
          include_albums: false,
        },
        onQueuing,
      );
      jobs.reload();
      progress.reload();
      if (res.queued > 0) {
        setNote({
          text: `Queued ${res.queued} track${res.queued === 1 ? "" : "s"}. Progress is shown above; details on the Downloads tab.`,
        });
        return;
      }
      const tally = { done: 0, noFlac: 0, refused: 0, active: 0 };
      for (const t of filtered) {
        const st = jobById.get(t.id)?.status;
        if (st === "done") tally.done += 1;
        else if (st === "no_flac") tally.noFlac += 1;
        else if (st === "not_found" || st === "no_match") tally.refused += 1;
        else if (st === "queued" || st === "running") tally.active += 1;
      }
      const bits = [
        tally.done > 0 && `${tally.done} already downloaded`,
        tally.noFlac > 0 && `${tally.noFlac} have no FLAC at the provider`,
        tally.refused > 0 && `${tally.refused} had no confident match`,
        tally.active > 0 && `${tally.active} already in the queue`,
      ].filter(Boolean);
      if (res.reason === "paused") {
        setNote({
          text:
            `Downloads are paused${res.paused_until ? ` until ${clockTime(res.paused_until)}` : ""} — nothing was queued` +
            (bits.length ? ` (${bits.join(", ")}).` : "."),
          resume: true,
        });
      } else if (res.reason === "no_source_ready") {
        setNote({
          text: `No download source is ready — nothing was queued${bits.length ? ` (${bits.join(", ")})` : ""}.`,
        });
      } else {
        setNote({ text: `Nothing new to queue${bits.length ? ` — ${bits.join(", ")}` : ""}.` });
      }
      if (tally.done > 0) await rematch();
    } catch (e) {
      setNote(queueErrorNote(e));
    } finally {
      setBusy(false);
      setQueuing(null);
    }
  };

  return (
    <div className="body single">
      <main className="main">
        <div className="page wide" style={{ paddingBottom: 0 }}>
          <header className="page-head">
            <div>
              <div className="eyebrow">Library gap</div>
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
                    Or download them — <b>{dlChain}</b>. Tracks without a confident match are left
                    alone.
                  </>
                )}
                {dlEnabled && settings.data && !dlHealthy && (
                  <span className="status-failed">
                    {" "}
                    ·{" "}
                    {dlSingleMode
                      ? `single-source mode: ${dlEnabledSources[0]?.label ?? "no source"} not ready`
                      : "no download source ready"}
                    {dlNotReady
                      .map((s) => ` (${s.label}: ${sourceNotReadyText(s)})`)
                      .join("")}
                  </span>
                )}
              </p>
            </div>
          </header>
          {dlEnabled && (pausedActive.length > 0 || (prog && prog.total > 0)) && (
            <div className="dl-live">
              {pausedNow && (
                <p className="callout warn dl-pause">
                  Downloads paused{pausedUntil ? ` until ${clockTime(pausedUntil)}` : ""}
                  {pausedLabels.length ? ` (${pausedLabels.join(" and ")})` : ""}. Nothing new is
                  queued until they resume.{" "}
                  <button
                    type="button"
                    className="btn sm primary"
                    disabled={resumeBusy}
                    onClick={() => void resumeDownloads()}
                  >
                    {resumeBusy ? "Resuming…" : "Resume downloads"}
                  </button>
                </p>
              )}
              {!pausedNow && pausedActive.length > 0 && (
                <p className="t-sub dl-partial">
                  {pausedLabels.join(" and ")} paused
                  {pausedUntil ? ` until ${clockTime(pausedUntil)}` : ""} — other sources are
                  still tried.
                </p>
              )}
              {prog && prog.total > 0 && (
                <div className="dl-strip" aria-label="Download progress">
                  <span>
                    <b>{prog.queued}</b> queued
                  </span>
                  <span>
                    <b className={prog.running > 0 ? "status-running" : undefined}>{prog.running}</b>{" "}
                    downloading
                  </span>
                  <span>
                    <b>{prog.done}</b> done
                  </span>
                  <span className={prog.failed > 0 ? "status-failed" : undefined}>
                    <b>{prog.failed}</b> failed
                  </span>
                  {prog.refused > 0 && (
                    <span className="status-partial">
                      <b>{prog.refused}</b> refused
                    </span>
                  )}
                  {prog.queued + prog.running > 0 && (
                    <span>
                      ETA <b>{prog.eta_hours != null ? etaText(prog.eta_hours) : "—"}</b>
                    </span>
                  )}
                  <span className="faint">Details on the Downloads tab</span>
                </div>
              )}
            </div>
          )}
          {dlEnabled && (
            <div className="dl-bar">
              <button
                type="button"
                className="btn primary"
                disabled={busy || filtered.length === 0}
                onClick={downloadAll}
              >
                {busy ? (queuing && queuing.total > 0 ? `Queuing ${queuing.done} of ${queuing.total}…` : "Queuing…") : hasFilter ? `Download ${filtered.length} filtered` : "Download all missing"}
              </button>
              <label className="faint dl-opt">
                <input
                  type="checkbox"
                  checked={reviewOnly}
                  onChange={(e) => setReviewOnly(e.target.checked)}
                />{" "}
                Needs review
              </label>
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
            </div>
          )}
          {dlEnabled && selectedIds.length > 0 && (
            <div className="select-bar panel" aria-label="Bulk actions">
              <b>{selectedIds.length} selected</b>
              {bulkBusy && queuing && queuing.total > 0 && (
                <span className="faint">
                  Queuing {queuing.done} of {queuing.total}…
                </span>
              )}
              <button
                type="button"
                className="btn sm"
                disabled={bulkBusy}
                onClick={() => void queueSelectedSongs()}
              >
                Queue songs
              </button>
              <button
                type="button"
                className="btn sm primary"
                disabled={bulkBusy}
                onClick={() => void planSelectedAlbums()}
              >
                Queue songs + albums
              </button>
              <button
                type="button"
                className="linkish"
                onClick={() => {
                  setSelected(new Set());
                  setBulkPlan(null);
                }}
              >
                clear selection
              </button>
              {bulkPlan && (
                <div className="bulk-plan">
                  <div>
                    Queue <b>{bulkPlan.songs}</b> song{bulkPlan.songs === 1 ? "" : "s"}
                    {bulkPlan.album_tracks > 0
                      ? ` + ${bulkPlan.album_tracks} album track${bulkPlan.album_tracks === 1 ? "" : "s"} (${bulkPlan.albums} album${bulkPlan.albums === 1 ? "" : "s"})`
                      : " (every album track is already in the library or queued)"}
                    {bulkPlan.in_library > 0
                      ? ` · ${bulkPlan.in_library} already in your library`
                      : ""}
                  </div>
                  <div className="t-sub">
                    ≈ {bulkPlan.est_gb >= 1 ? `${bulkPlan.est_gb} GB` : `${Math.round(bulkPlan.est_mb)} MB`}
                    {bulkPlan.est_minutes != null
                      ? ` · ≈ ${bulkPlan.est_minutes < 1 ? "under a minute" : `${Math.round(bulkPlan.est_minutes)} min`} at Tidal's hourly cap`
                      : ""}
                    {bulkPlan.skipped > 0 ? ` · ${bulkPlan.skipped} without a Tidal match skipped` : ""}
                  </div>
                  <div className="row">
                    <button
                      type="button"
                      className="btn sm primary"
                      disabled={bulkBusy}
                      onClick={() => void confirmSelectedAlbums()}
                    >
                      Confirm — queue songs + albums
                    </button>
                    <button type="button" className="linkish" onClick={() => setBulkPlan(null)}>
                      cancel
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
          {note && (
            <p className="page-sub" style={{ marginTop: 4 }}>
              {note.text}
              {note.resume && (
                <>
                  {" "}
                  <button
                    type="button"
                    className="btn sm"
                    disabled={resumeBusy}
                    onClick={() => void resumeDownloads()}
                  >
                    {resumeBusy ? "Resuming…" : "Resume downloads"}
                  </button>
                </>
              )}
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
        {missing.loading && !missing.data ? (
          <State kind="loading" title="Loading missing tracks" text="Reading your synced playlists…" />
        ) : missing.error && !missing.data ? (
          <State
            kind="error"
            title="Couldn't load missing tracks"
            text={missing.error}
            action={
              <button type="button" className="btn" onClick={() => void missing.reload()}>
                Try again
              </button>
            }
          />
        ) : filtered.length > 0 ? (
          <TrackTable
            tracks={filtered}
            showPlaylists
            onChanged={missing.reload}
            selectable={dlEnabled}
            selected={selected}
            onToggleSelect={toggleSelect}
            onToggleAll={toggleAll}
            menuOpenId={menuOpenId}
            onMenuOpenChange={setMenuOpenId}
            extraPanel={(t) =>
              dlEnabled ? (
                <AlbumFillPanel
                  track={t}
                  source={chosenSource(t.id)}
                  albumMode={settings.data?.album_mode}
                  onDone={(msg) => {
                    jobs.reload();
                    setMenuOpenId(null);
                    if (msg) noteText(msg);
                  }}
                />
              ) : null
            }
            extraAction={(t) => (
              <>
                {dlEnabled &&
                  (() => {
                    const job = jobById.get(t.id);
                    const srcTag = job ? (
                      <span className="tag" title={jobDetail(job)}>
                        {job.source === "tidal" ? "Tidal" : "Spotify"}
                        {job.pinned ? " · chosen" : ""}
                      </span>
                    ) : null;
                    if (!job)
                      return (
                        <span className="row-download">
                          <SourceSelect
                            settings={settings.data}
                            value={pickOf(t.id)}
                            onChange={(v) => setPicked((p) => ({ ...p, [t.id]: v }))}
                            label={`Source for ${t.title}`}
                            unresolved
                          />
                          <button
                            type="button"
                            className="btn sm"
                            disabled={!t.url}
                            title={
                              !t.url
                                ? "No track link stored"
                                : `Download using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`
                            }
                            aria-label={`Download ${t.title} using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`}
                            onClick={() => downloadOne(t, chosenSource(t.id))}
                          >
                            download
                          </button>
                          {!t.url && <span className="t-sub status-partial">no track link stored</span>}
                        </span>
                      );
                    const matchText = job.provider_id ? (
                      <span
                        className="t-sub"
                        title={jobDetail(job)}
                        style={{ marginLeft: 4 }}
                      >
                        #{job.provider_id}
                        {job.matched_by ? ` · ${job.matched_by}` : ""}
                        {job.match_score != null ? ` · ${job.match_score.toFixed(1)}` : ""}
                      </span>
                    ) : null;
                    if (job.status === "queued" || job.status === "running")
                      return (
                        <span className="faint">
                          {" "}
                          {srcTag} {job.status === "queued" ? "queued…" : "downloading…"}
                          {matchText}
                        </span>
                      );
                    if (job.status === "done") {
                      // Filed into the library already; the row stays "missing" until a re-match
                      // finds it in Navidrome, so offer to run that now.
                      return job.dest_path ? (
                        <span className="faint">
                          {" "}
                          {srcTag} filed — waiting to be matched{" "}
                          {matchText}
                          <button type="button" className="linkish" disabled={rematching} onClick={rematch}>
                            {rematching ? "matching…" : "match now"}
                          </button>
                        </span>
                      ) : (
                        <span className="faint"> {srcTag} in inbox, being filed</span>
                      );
                    }
                    if (job.status === "needs_review") {
                      return (
                        <span className="status-partial" title={jobDetail(job)}>
                          {" "}
                          {srcTag} <b>Not streamable on Tidal</b> — {job.alternatives.length}{" "}
                          other {job.alternatives.length === 1 ? "version" : "versions"}
                          <CandidateList
                            candidates={job.alternatives}
                            busy={candidateBusy}
                            onUse={(pid) => chooseCandidate(t.id, pid)}
                            onSkip={() => chooseCandidate(t.id, null)}
                          />
                        </span>
                      );
                    }
                    if (job.status === "not_streamable") {
                      return (
                        <span className="status-partial" title={jobDetail(job)}>
                          {" "}
                          {srcTag} <b>Not streamable on Tidal</b> — licensed elsewhere{" "}
                          <SourceSelect
                            settings={settings.data}
                            value={pickOf(t.id)}
                            onChange={(v) => setPicked((p) => ({ ...p, [t.id]: v }))}
                            label={`Source for ${t.title}`}
                            unresolved
                          />{" "}
                          <button
                            type="button"
                            className="linkish"
                            title={`Retry using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`}
                            aria-label={`Retry ${t.title} using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`}
                            onClick={() => {
                              const pickedSource = chosenSource(t.id);
                              void downloadOne(t, pickedSource, pickedSource === undefined);
                            }}
                          >
                            retry
                          </button>
                        </span>
                      );
                    }
                    if (
                      job.status === "no_flac" ||
                      job.status === "not_found" ||
                      job.status === "no_match"
                    ) {
                      const why =
                        job.status === "no_flac"
                          ? `no FLAC on ${job.source === "tidal" ? "Tidal" : "Spotify"}`
                          : job.status === "not_found"
                            ? `not on ${job.source === "tidal" ? "Tidal" : "Spotify"}`
                            : "no confident match";
                      return (
                        <span className="status-partial" title={jobDetail(job)}>
                          {" "}
                          {srcTag} {why}{" "}
                          <SourceSelect
                            settings={settings.data}
                            value={pickOf(t.id)}
                            onChange={(v) => setPicked((p) => ({ ...p, [t.id]: v }))}
                            label={`Source for ${t.title}`}
                            unresolved
                          />{" "}
                          <button
                            type="button"
                            className="linkish"
                            title={`Retry using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`}
                            aria-label={`Retry ${t.title} using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`}
                            onClick={() => {
                              const pickedSource = chosenSource(t.id);
                              void downloadOne(t, pickedSource, pickedSource === undefined);
                            }}
                          >
                            retry
                          </button>
                        </span>
                      );
                    }
                    if (job.status === "skipped")
                      return (
                        <span className="faint" title={jobDetail(job)}>
                          {" "}
                          {srcTag} already in library
                        </span>
                      );
                    return (
                      <span>
                        {" "}
                        {srcTag}{" "}
                        <SourceSelect
                          settings={settings.data}
                          value={pickOf(t.id)}
                          onChange={(v) => setPicked((p) => ({ ...p, [t.id]: v }))}
                          label={`Source for ${t.title}`}
                          unresolved
                        />{" "}
                        <button
                          type="button"
                          className="btn sm status-failed"
                          title={`Retry using ${sourceSelectionText(settings.data, pickOf(t.id), true)} · ${jobDetail(job)}`}
                          aria-label={`Retry ${t.title} using ${sourceSelectionText(settings.data, pickOf(t.id), true)}`}
                          onClick={() => {
                            const pickedSource = chosenSource(t.id);
                            void downloadOne(t, pickedSource, pickedSource === undefined);
                          }}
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
                          title={jobDetail(job)}
                        >
                          {" "}
                          {job.error || "Download failed"}
                        </span>
                      </span>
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
            <State
              kind="empty"
              title={hasFilter ? "No missing tracks match this filter" : "Nothing is missing"}
              text={
                hasFilter
                  ? "Clear the playlist filter or search to see the rest."
                  : "Every track in your synced playlists is in your library."
              }
              action={
                hasFilter ? (
                  <button
                    type="button"
                    className="btn"
                    onClick={() => {
                      setPlaylistFilter("all");
                      setQuery("");
                    }}
                  >
                    Clear filter
                  </button>
                ) : undefined
              }
            />
          )
        )}
      </main>
    </div>
  );
}