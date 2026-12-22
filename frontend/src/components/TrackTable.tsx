import { useState } from "react";
import { api, type LibraryHit, type Track } from "../lib/api";
import { duration } from "../lib/format";

const METHOD_LABEL: Record<Track["method"], string> = {
  isrc: "ISRC",
  exact: "exact",
  fuzzy: "close",
  override: "chosen",
  none: "missing",
};

export function TrackTable({
  tracks,
  numbered,
  showPlaylists,
  onChanged,
  extraAction,
  extraPanel,
  selectable,
  selected,
  onToggleSelect,
  onToggleAll,
  menuOpenId,
  onMenuOpenChange,
}: {
  tracks: Track[];
  numbered?: boolean;
  showPlaylists?: boolean;
  onChanged: () => void;
  extraAction?: (t: Track) => React.ReactNode;
  extraPanel?: (t: Track) => React.ReactNode;
  selectable?: boolean;
  selected?: Set<string>;
  onToggleSelect?: (id: string, checked: boolean) => void;
  onToggleAll?: (checked: boolean) => void;
  menuOpenId?: string | null;
  onMenuOpenChange?: (id: string | null) => void;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const [menuOpen, setMenuOpen] = useState<string | null>(null);
  const openMenu = menuOpenId !== undefined ? menuOpenId : menuOpen;
  const setOpenMenu = (id: string | null) => {
    if (onMenuOpenChange) onMenuOpenChange(id);
    if (menuOpenId === undefined) setMenuOpen(id);
  };
  const selectableTracks = tracks.filter((t) => !t.target_id);
  const allSelected =
    selectableTracks.length > 0 &&
    selectableTracks.every((t) => selected?.has(t.id));
  return (
    <table className="tbl">
      <thead>
        <tr>
          {selectable && (
            <th className="sel">
              <input
                type="checkbox"
                checked={allSelected}
                onChange={(e) => onToggleAll?.(e.target.checked)}
                aria-label="Select all missing tracks"
              />
            </th>
          )}
          {numbered && <th className="num first">#</th>}
          <th className={numbered || selectable ? "" : "first"}>Title</th>
          <th className="hide-sm">Album</th>
          {showPlaylists && <th className="hide-sm">On</th>}
          <th className="num">Time</th>
          <th className="last">In library</th>
        </tr>
      </thead>
      <tbody>
        {tracks.map((t, i) => {
          const missing = !t.target_id;
          return (
            <tr key={`${t.id}-${i}`} className={missing ? "missing" : ""}>
              {selectable && (
                <td className="sel">
                  {missing && (
                    <input
                      type="checkbox"
                      checked={!!selected?.has(t.id)}
                      onChange={(e) => onToggleSelect?.(t.id, e.target.checked)}
                      aria-label={`Select ${t.title}`}
                    />
                  )}
                </td>
              )}
              {numbered && <td className="num first">{(t.position ?? i) + 1}</td>}
              <td className={numbered || selectable ? "" : "first"}>
                <div className="t-title">{t.title}</div>
                <div className="t-sub">{t.artists.join(", ")}</div>
                {t.album && <div className="t-sub only-sm">{t.album}</div>}
                {open === t.id && (
                  <Picker
                    track={t}
                    onDone={() => {
                      setOpen(null);
                      onChanged();
                    }}
                  />
                )}
              </td>
              <td className="dim hide-sm">
                <div className="ellip">{t.album}</div>
              </td>
              {showPlaylists && (
                <td className="faint hide-sm">
                  <div className="ellip" title={t.playlists.join(", ")}>
                    {t.playlists.join(", ")}
                  </div>
                </td>
              )}
              <td className="num">{duration(t.duration_ms)}</td>
              <td className="last">
                {missing ? (
                  <>
                    <div className="row-status nowrap">
                      <span className={`tag ${t.ignored ? "ignored" : "none"}`}>{t.ignored ? "ignored" : "missing"}</span>
                      {t.reason && !t.ignored && t.reason !== "no close match" && (
                        <span className="t-sub row-reason"> · {t.reason}</span>
                      )}
                    </div>
                    <div className="row-actions">
                      {extraAction?.(t)}
                      <details className="menu" open={openMenu === t.id}>
                        <summary
                          onClick={(e) => {
                            e.preventDefault();
                            setOpenMenu(openMenu === t.id ? null : t.id);
                          }}
                        >
                          More
                        </summary>
                        <div className="menu-panel">
                          {t.links.length > 0 && <div className="menu-label">Buy or rip</div>}
                          {t.links.map((l) => (
                            <a key={l.store} href={l.url} target="_blank" rel="noreferrer">
                              {l.store}
                            </a>
                          ))}
                          {extraPanel && openMenu === t.id && extraPanel(t)}
                          <button
                            type="button"
                            className="menu-item"
                            onClick={() => setOpen(open === t.id ? null : t.id)}
                          >
                            {open === t.id ? "Close picker" : "Choose from library…"}
                          </button>
                        </div>
                      </details>
                    </div>
                  </>
                ) : (
                  <div className="nowrap" title={t.matched ?? ""}>
                    <span className={`tag ${t.method}`}>{METHOD_LABEL[t.method]}</span>
                    {t.method === "fuzzy" && <span className="faint"> {Math.round(t.score)}</span>}
                    {t.method === "override" && (
                      <>
                        {" "}
                        <button
                          className="linkish"
                          onClick={async () => {
                            await api.clearOverride(t.id);
                            onChanged();
                          }}
                        >
                          undo
                        </button>
                      </>
                    )}
                  </div>
                )}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function Picker({ track, onDone }: { track: Track; onDone: () => void }) {
  const [q, setQ] = useState(`${track.artists[0] ?? ""} ${track.title}`);
  const [hits, setHits] = useState<LibraryHit[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const choose = async (id: string) => {
    await api.override(track.id, { target_id: id });
    onDone();
  };

  return (
    <div className="picker">
      {track.candidates.length > 0 && (
        <>
          <div className="t-sub">Closest in your library</div>
          {track.candidates.map((c) => (
            <div key={c.id} className="picker-row">
              <span className="score">{Math.round(c.score)}</span>
              <span style={{ flex: 1 }}>{c.label}</span>
              <button className="linkish" onClick={() => choose(c.id)}>
                use this
              </button>
            </div>
          ))}
        </>
      )}
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          try {
            setHits(await api.searchLibrary(q));
            setError(null);
          } catch (err) {
            setError(err instanceof Error ? err.message : String(err));
          }
        }}
      >
        <input className="field" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search your library" />
      </form>
      {error && <div className="t-sub status-failed">{error}</div>}
      {hits?.length === 0 && <div className="t-sub">Nothing in your library matches that.</div>}
      {hits?.map((h) => (
        <div key={h.id} className="picker-row">
          <span className="score">{h.duration ? duration(h.duration * 1000) : ""}</span>
          <span style={{ flex: 1 }}>{h.label}</span>
          <button className="linkish" onClick={() => choose(h.id)}>
            use this
          </button>
        </div>
      ))}
      <div className="picker-row">
        <button
          className="linkish"
          onClick={async () => {
            await api.override(track.id, { ignored: true });
            onDone();
          }}
        >
          Don't look for this track again
        </button>
      </div>
    </div>
  );
}
