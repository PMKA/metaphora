import { Fragment, useEffect, useState } from "react";
import { api, type AlbumInfo, type AlbumTrack, type Track } from "../lib/api";
import { duration } from "../lib/format";
import { queueNothingNote } from "../lib/queue";

type DiscGroup = { disc: number; tracks: AlbumTrack[] };

function groupByDisc(tracks: AlbumTrack[]): DiscGroup[] {
  const groups = new Map<number, AlbumTrack[]>();
  for (const t of tracks) {
    const disc = t.disc_number ?? 1;
    const list = groups.get(disc);
    if (list) list.push(t);
    else groups.set(disc, [t]);
  }
  return [...groups.entries()].map(([disc, items]) => ({ disc, tracks: items }));
}

function discSuffix(discs: number): string {
  return discs > 1 ? ` · ${discs} discs` : "";
}

function mbText(mb: number): string {
  if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`;
  return `${Math.round(mb)} MB`;
}

function minutesText(minutes: number | null): string {
  if (minutes == null) return "";
  if (minutes < 1) return "under a minute";
  if (minutes < 60) return `≈ ${Math.round(minutes)} min`;
  const h = Math.floor(minutes / 60);
  const m = Math.round(minutes - h * 60);
  return `≈ ${h} h ${String(m).padStart(2, "0")} m`;
}

export function AlbumFillPanel({
  track,
  source,
  albumMode,
  onDone,
}: {
  track: Track;
  source?: string;
  albumMode?: string;
  onDone: (message?: string) => void;
}) {
  const [info, setInfo] = useState<AlbumInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | undefined>(undefined);
  const [includeAlbum, setIncludeAlbum] = useState(albumMode !== "song_only");

  useEffect(() => {
    let live = true;
    setLoading(true);
    setError(null);
    api
      .albumInfo(track.id, selected)
      .then((data) => {
        if (!live) return;
        setInfo(data);
        if (!selected && data.release) setSelected(data.release.album_id);
      })
      .catch((e) => {
        if (live) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => {
      live = false;
    };
  }, [track.id, selected]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    setIncludeAlbum(albumMode !== "song_only");
  }, [albumMode]);

  const queue = async (withAlbum: boolean) => {
    setBusy(true);
    setError(null);
    try {
      const res = await api.downloadQueue({
        track_ids: [track.id],
        source,
        include_albums: withAlbum,
        album_id: withAlbum ? selected : undefined,
      });
      if (res.queued === 0 && res.reason) {
        onDone(queueNothingNote(res).text);
        return;
      }
      const extra = res.album_tracks_queued ?? 0;
      const bits = [`Queued ${track.title}`];
      if (withAlbum && extra > 0)
        bits.push(`+ ${extra} album track${extra === 1 ? "" : "s"}`);
      else if (withAlbum) bits.push("(album tracks already queued or in the library)");
      onDone(bits.join(" "));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (loading && !info) return <div className="album-fill t-sub">Checking the matched release…</div>;
  if (error && !info) return <div className="album-fill t-sub status-failed">{error}</div>;
  if (!info) return null;
  if (info.decision === "already_in_library")
    return <div className="album-fill t-sub">This song is already in your library.</div>;
  if (info.decision !== "match" || !info.release) {
    const why = info.reason || "no confident Tidal match";
    return (
      <div className="album-fill t-sub">
        Album fill needs a Tidal match for this track
        {info.decision !== "match" ? ` (${info.decision}: ${why})` : ""}.
      </div>
    );
  }

  const release = info.release;
  const songOnly = albumMode === "song_only";
  const k = info.missing_excluding_song;
  const missingSuffix = k === 1 ? "track" : "tracks";
  const discGroups = groupByDisc(info.tracks);
  const multiDisc = discGroups.length > 1;

  return (
    <div className="album-fill">
      <div className="album-line">
        <span className="menu-label">Album</span>{" "}
        <b>
          {release.artist} — {release.title}
        </b>
        {release.year ? ` (${release.year})` : ""} · {release.track_total} track
        {release.track_total === 1 ? "" : "s"}
        {discSuffix(release.disc_total)} · {info.in_library} of {release.track_total}{" "}
        already in your library
        {release.is_compilation ? " · compilation" : ""}
        {release.is_single ? " · single" : ""}
      </div>
      {info.releases.length > 1 && (
        <label className="faint album-pick">
          Release:{" "}
          <select
            className="field"
            value={selected ?? release.album_id}
            onChange={(e) => {
              setSelected(e.target.value);
              setInfo(null);
            }}
            aria-label={`Release for ${track.title}`}
          >
            {info.releases.map((r) => (
              <option key={r.album_id} value={r.album_id}>
                {r.title}
                {r.year ? ` (${r.year})` : ""} · {r.track_total} track
                {r.track_total === 1 ? "" : "s"}
                {discSuffix(r.disc_total)}
                {r.is_compilation ? " · compilation" : ""}
                {r.is_single ? " · single" : ""}
                {r.is_matched ? " · matched" : ""}
              </option>
            ))}
          </select>
        </label>
      )}
      <div className="album-tracks">
        {discGroups.map((group) => (
          <Fragment key={group.disc}>
            {multiDisc && (
              <div className="album-disc">
                Disc {group.disc} · {group.tracks.length} track
                {group.tracks.length === 1 ? "" : "s"}
              </div>
            )}
            {group.tracks.map((t) => (
              <div key={t.tidal_id} className={`album-track${t.in_library ? " in" : ""}`}>
                <span className="album-pos">{t.track_number ?? "–"}</span>
                <span className="album-title">
                  {t.title}
                  {t.is_song ? " · this song" : ""}
                </span>
                <span className="dim">{duration((t.duration_s ?? 0) * 1000)}</span>
                <span className={t.in_library ? "badge ok" : "badge muted"}>
                  {t.in_library ? "in library" : t.is_song ? "queued" : "missing"}
                </span>
              </div>
            ))}
          </Fragment>
        ))}
      </div>
      {info.album_queued && (
        <div className="t-sub status-partial">
          This album is already queued — only missing tracks will be added.
        </div>
      )}
      {songOnly ? (
        <div className="album-actions">
          <span className="t-sub">
            Album mode is “Song only” (Setup → Albums); only the song will be queued.
          </span>
          <button type="button" className="btn sm primary" disabled={busy} onClick={() => queue(false)}>
            Queue song only
          </button>
        </div>
      ) : (
        <>
          <label className="album-check">
            <input
              type="checkbox"
              checked={includeAlbum}
              onChange={(e) => setIncludeAlbum(e.target.checked)}
            />{" "}
            Also download the album — {k} missing {missingSuffix}
          </label>
          <div className="album-cost t-sub">
            {k > 0
              ? `≈ ${mbText(info.est_mb)} · ${minutesText(info.est_minutes)} at Tidal's hourly cap`
              : "Every other track on this release is already in your library."}
          </div>
        </>
      )}
      {error && <div className="t-sub status-failed">{error}</div>}
      {!songOnly && (
        <div className="album-actions">
          <button
            type="button"
            className="btn sm primary"
            disabled={busy}
            onClick={() => queue(includeAlbum && k > 0)}
          >
            {busy
              ? "Queuing…"
              : includeAlbum && k > 0
                ? `Queue song + ${k} album ${missingSuffix}`
                : "Queue song"}
          </button>
          {includeAlbum && k > 0 && (
            <button
              type="button"
              className="btn sm"
              disabled={busy}
              onClick={() => queue(false)}
            >
              Queue song only
            </button>
          )}
        </div>
      )}
    </div>
  );
}
