import { Fragment, useRef, useState } from "react";
import {
  api,
  type SearchAlbum,
  type SearchAlbumDetail,
  type SearchResults,
  type SearchTrack,
  type SourceQuality,
  type TidalDownloadResult,
} from "../lib/api";
import { clockTime, duration, friendlyError } from "../lib/format";
import { useAsync } from "../lib/useAsync";
import { State } from "./State";

const FALLBACK_QUALITIES: SourceQuality[] = ["high", "max"].map((id) => ({
  id,
  label: id,
  note: "",
  available: null,
}));

// The Setup labels are full sentences, too long for a row.
const SHORT_LABEL: Record<string, string> = { high: "High · 16-bit", max: "Max · 24-bit" };

const MAX_OFFSET = 1000; // the API refuses to page further
const ALBUM_PAUSED = "this album is paused in Downloads";

const errorText = (err: unknown) =>
  friendlyError(err instanceof Error ? err.message : String(err));

const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

function resultText(res: TidalDownloadResult, kind: "track" | "album"): string {
  if (res.reason === "paused") {
    const until = clockTime(res.paused_until);
    return `Tidal downloads are paused${until ? ` until ${until}` : ""}. Nothing was queued.`;
  }
  if (kind === "track") {
    if (res.queued) return res.group_paused ? `Queued, but ${ALBUM_PAUSED}` : "Queued";
    if (res.skipped_library) return "Already in your library";
    if (res.skipped_no_flac) return "No FLAC on Tidal";
    return "Already in Downloads";
  }
  const parts = [
    res.queued ? `Queued ${plural(res.queued, "track")}` : "Nothing new to queue",
    res.skipped_library ? `${res.skipped_library} already in library` : "",
    res.skipped_existing ? `${res.skipped_existing} already in Downloads` : "",
    res.skipped_no_flac ? `${res.skipped_no_flac} without FLAC` : "",
    res.queued && res.group_paused ? ALBUM_PAUSED : "",
  ];
  return parts.filter(Boolean).join(" · ");
}

function QueueControl({
  kind,
  id,
  name,
  qualities,
  defaultQuality,
  blocked,
}: {
  kind: "track" | "album";
  id: string;
  name: string;
  qualities: SourceQuality[];
  defaultQuality: string;
  blocked?: string;
}) {
  // Empty until the user picks one, so a default that loads late still applies.
  const [picked, setPicked] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ text: string; bad?: boolean } | null>(null);

  if (blocked) return <span className="badge muted">{blocked}</span>;

  const quality = picked || defaultQuality;
  const queue = async () => {
    setBusy(true);
    setNote(null);
    try {
      const res = await api.downloadTidal({ type: kind, tidal_id: id, quality });
      setNote({ text: resultText(res, kind) });
    } catch (err) {
      setNote({ text: errorText(err), bad: true });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="search-queue">
      <select
        className="field"
        aria-label={`Quality for ${name}`}
        value={quality}
        disabled={busy || !quality}
        onChange={(e) => setPicked(e.target.value)}
      >
        {qualities.map((q) => (
          <option key={q.id} value={q.id} disabled={q.available === false} title={q.label}>
            {SHORT_LABEL[q.id] ?? q.label}
          </option>
        ))}
      </select>
      <button
        type="button"
        className="btn"
        aria-label={`Queue ${name}`}
        disabled={busy || !quality}
        onClick={() => void queue()}
      >
        {busy ? "Queuing…" : "Queue"}
      </button>
      {note && (
        <span className={note.bad ? "status-failed" : "faint"} role="status">
          {note.text}
        </span>
      )}
    </div>
  );
}

function Cover({ url }: { url: string | null }) {
  return url ? (
    <img className="thumb" src={url} alt="" loading="lazy" />
  ) : (
    <div className="thumb" />
  );
}

type QualityProps = { qualities: SourceQuality[]; defaultQuality: string };

function TrackRow({
  track,
  inAlbum = false,
  ...quality
}: { track: SearchTrack; inAlbum?: boolean } & QualityProps) {
  const blocked = !track.flac ? "No FLAC" : !track.available ? "Not available" : undefined;
  const sub = [
    track.artist,
    inAlbum ? "" : track.album,
    track.duration_s ? duration(track.duration_s * 1000) : "",
  ];
  return (
    <div className="search-row">
      {inAlbum ? (
        <span className="album-pos">{track.track_number ?? ""}</span>
      ) : (
        <Cover url={track.cover_url} />
      )}
      <div className="search-main">
        <div className="t-title">
          {track.title} {track.hires && <span className="badge muted">24-bit</span>}{" "}
          {track.in_library && <span className="badge ok">In library</span>}{" "}
          {track.status && <span className="badge active">Download: {track.status}</span>}
        </div>
        <div className="t-sub">{sub.filter(Boolean).join(" · ")}</div>
      </div>
      <QueueControl
        kind="track"
        id={track.tidal_id}
        name={track.title}
        blocked={blocked}
        {...quality}
      />
    </div>
  );
}

function AlbumRow({ album, ...quality }: { album: SearchAlbum } & QualityProps) {
  const [open, setOpen] = useState(false);
  const [detail, setDetail] = useState<SearchAlbumDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  const toggle = async () => {
    setOpen(!open);
    if (open || detail) return;
    setError(null);
    try {
      setDetail(await api.searchAlbum(album.album_id));
    } catch (err) {
      setError(errorText(err));
    }
  };

  const sub = [
    album.artist,
    album.year,
    album.track_total ? plural(album.track_total, "track") : "",
  ];
  return (
    <Fragment>
      <div className="search-row">
        <Cover url={album.cover_url} />
        <div className="search-main">
          <div className="t-title">
            {album.title} {album.in_library && <span className="badge ok">In library</span>}
          </div>
          <div className="t-sub">{sub.filter(Boolean).join(" · ")}</div>
          <button
            type="button"
            className="linkish"
            aria-expanded={open}
            onClick={() => void toggle()}
          >
            {open ? "Hide tracks" : "Show tracks"}
          </button>
        </div>
        <QueueControl kind="album" id={album.album_id} name={album.title} {...quality} />
      </div>
      {open && (
        <div className="search-album">
          {error && <p className="status-failed">{error}</p>}
          {!error && !detail && <p className="faint">Loading tracks…</p>}
          {detail?.tracks.map((t) => (
            <TrackRow key={t.tidal_id} track={t} inAlbum {...quality} />
          ))}
        </div>
      )}
    </Fragment>
  );
}

function merge<T>(old: T[], more: T[], id: (item: T) => string): T[] {
  const seen = new Set(old.map(id));
  return [...old, ...more.filter((item) => !seen.has(id(item)))];
}

export function SearchView() {
  const settings = useAsync(api.downloadSettings, []);
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResults | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Only the newest request may update the page.
  const latest = useRef(0);

  const tidal = settings.data?.source_list?.find((s) => s.name === "tidal");
  const quality: QualityProps = {
    qualities: tidal?.qualities.length ? tidal.qualities : FALLBACK_QUALITIES,
    // Empty while the Setup choice is loading, which keeps Queue disabled.
    defaultQuality: tidal?.quality || (settings.data || settings.error ? "high" : ""),
  };

  const run = async (q: string, offset: number) => {
    const ticket = ++latest.current;
    setBusy(true);
    setError(null);
    try {
      const page = await api.searchTidal(q, offset);
      if (ticket !== latest.current) return;
      setQuery(q);
      setResults((old) =>
        offset > 0 && old
          ? {
              ...page,
              tracks: merge(old.tracks, page.tracks, (t) => t.tidal_id),
              albums: merge(old.albums, page.albums, (a) => a.album_id),
            }
          : page,
      );
    } catch (err) {
      if (ticket === latest.current) setError(errorText(err));
    } finally {
      if (ticket === latest.current) setBusy(false);
    }
  };

  const empty = results && results.tracks.length === 0 && results.albums.length === 0;
  const next = results ? results.offset + results.limit : 0;
  const more =
    results && next <= MAX_OFFSET && next < Math.max(results.tracks_total, results.albums_total);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1 className="page-title">Search</h1>
          <p className="page-sub">
            Find any song or album on Tidal and download it as FLAC, even if none of your playlists
            has it. You can also paste a Tidal track or album link.
          </p>
        </div>
      </div>
      <form
        className="filters"
        role="search"
        onSubmit={(e) => {
          e.preventDefault();
          if (text.trim()) void run(text.trim(), 0);
        }}
      >
        <input
          className="field"
          type="search"
          maxLength={300}
          aria-label="Search Tidal"
          placeholder="Song, album, artist or Tidal link"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        <button type="submit" className="btn primary" disabled={busy || !text.trim()}>
          {busy ? "Searching…" : "Search"}
        </button>
      </form>

      {error && <State kind="error" title="Search failed" text={error} />}
      {empty && !error && (
        <State kind="empty" title="Nothing found" text={`Tidal has no match for “${query}”.`} />
      )}
      {/* Keyed by query so a new search starts with fresh rows. */}
      {results && !empty && (
        <Fragment key={query}>
          {results.tracks.length > 0 && (
            <section className="search-section">
              <h2>Tracks</h2>
              {results.tracks.map((t) => (
                <TrackRow key={t.tidal_id} track={t} {...quality} />
              ))}
            </section>
          )}
          {results.albums.length > 0 && (
            <section className="search-section">
              <h2>Albums</h2>
              {results.albums.map((a) => (
                <AlbumRow key={a.album_id} album={a} {...quality} />
              ))}
            </section>
          )}
          {more && (
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => void run(query, next)}
            >
              More results
            </button>
          )}
        </Fragment>
      )}
    </div>
  );
}
