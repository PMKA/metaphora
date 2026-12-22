import { useEffect, useState } from "react";
import { api, type AutoStatus } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { when } from "../lib/format";

export function AutoCard() {
  const auto = useAsync(api.autoStatus, [], 10000);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [cap, setCap] = useState<string>("");
  const data = auto.data;

  useEffect(() => {
    if (data) setCap(String(data.max_per_run));
  }, [data?.max_per_run]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = async (body: {
    enabled?: boolean;
    paused?: boolean;
    follow_new_playlists?: boolean;
    max_per_run?: number;
  }) => {
    setBusy(true);
    setError(null);
    try {
      await api.saveAuto(body);
      await auto.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const unfollow = async (id: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.unfollowAutoPlaylist(id);
      await auto.reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const st: AutoStatus | undefined = data;
  const last = st?.last_run ?? null;
  const jobs = st?.auto_jobs ?? {};
  const waiting = st?.waiting ?? {};
  const waitingBits = [
    (waiting.needs_review ?? 0) > 0 && `${waiting.needs_review} needs review`,
    (waiting.failed ?? 0) > 0 && `${waiting.failed} failed`,
    (waiting.not_streamable ?? 0) > 0 && `${waiting.not_streamable} not streamable`,
  ].filter(Boolean);

  return (
    <div className="order-card auto-card">
      <h2 className="source-section-title">Auto</h2>
      <p className="dim">
        Each scheduled sync mirrors the followed playlists into Navidrome as usual. With
        auto-fetch on, it also queues, downloads and files tracks that are genuinely new —
        never the backlog that existed before auto was switched on.
      </p>
      {!st ? (
        <p className="dim">{auto.error ? auto.error : "Loading auto settings…"}</p>
      ) : (
        <>
          <label className="toggle" style={{ margin: "4px 0 0", marginLeft: 0 }}>
            <input
              type="checkbox"
              checked={st.enabled}
              disabled={busy}
              onChange={(e) => void save({ enabled: e.target.checked })}
            />{" "}
            <b>Auto-fetch new tracks</b>
            <span className="t-sub">
              {st.enabled
                ? st.since
                  ? ` — only tracks first seen after ${when(st.since)}`
                  : " — waiting for the first sync to set the baseline"
                : " — off (nothing is queued automatically)"}
            </span>
          </label>
          <label className="toggle" style={{ margin: "0", marginLeft: 0 }}>
            <input
              type="checkbox"
              checked={st.paused}
              disabled={busy}
              onChange={(e) => void save({ paused: e.target.checked })}
            />{" "}
            Pause auto
            <span className="t-sub">
              {" "}
              — stops auto-fetch only; a manual queue keeps downloading
            </span>
          </label>
          <label className="toggle" style={{ margin: "0", marginLeft: 0 }}>
            <input
              type="checkbox"
              checked={st.follow_new_playlists}
              disabled={busy}
              onChange={(e) => void save({ follow_new_playlists: e.target.checked })}
            />{" "}
            Follow new Spotify playlists automatically
            <span className="t-sub">
              {" "}
              — new playlists found on a sync are flagged as auto-followed and listed below;
              existing ones are never unfollowed, ever
            </span>
          </label>
          <label className="faint dl-opt">
            max{" "}
            <input
              type="number"
              className="field num-in"
              min={0}
              max={5000}
              value={cap}
              disabled={busy}
              onChange={(e) => setCap(e.target.value)}
              onBlur={() => {
                const value = Math.max(0, Number(cap) || 0);
                if (value !== st.max_per_run) void save({ max_per_run: value });
              }}
            />{" "}
            new songs per sync (0 = no per-run cap; album tracks added by the “Always whole
            album” rule are extra, and Tidal's {st.hourly_cap}/h cap still applies)
          </label>
          {error && <p className="callout bad">{error}</p>}

          <div className="auto-status">
            <div className="auto-status-grid">
              <div>
                <span className="stat-label">Last sync</span>
                <b>{st.last_sync_at ? when(st.last_sync_at) : "never"}</b>
              </div>
              <div>
                <span className="stat-label">Next sync</span>
                <b>{st.next_sync_at ? when(st.next_sync_at) : "not scheduled"}</b>
              </div>
              <div>
                <span className="stat-label">Last auto run</span>
                <b>
                  {last && last.at
                    ? `${last.queued} queued${
                        last.album_tracks > 0
                          ? ` + ${last.album_tracks} album track${last.album_tracks === 1 ? "" : "s"}`
                          : ""
                      }`
                    : "nothing yet"}
                </b>
                {last?.at && <span className="t-sub">{when(last.at)}</span>}
              </div>
              <div>
                <span className="stat-label">Auto jobs</span>
                <b>
                  {jobs.done ?? 0} done · {jobs.queued ?? 0} queued · {jobs.running ?? 0}{" "}
                  downloading · {jobs.failed ?? 0} failed · {jobs.refused ?? 0} refused
                </b>
                {(jobs.skipped ?? 0) > 0 && (
                  <span className="t-sub">{jobs.skipped} already in library</span>
                )}
              </div>
            </div>
            <div className="auto-waiting">
              {waitingBits.length > 0 ? (
                <>
                  <b>Waiting:</b> {waitingBits.join(" · ")}{" "}
                  <a href="#missing?review=1">open the Needs review filter</a>
                </>
              ) : (
                <span className="dim">Nothing waiting for review.</span>
              )}
            </div>
          </div>

          {(st.auto_followed_playlists ?? []).length > 0 && (
            <div className="auto-followed">
              <div className="menu-label">Auto-followed playlists</div>
              <ul className="order-list">
                {st.auto_followed_playlists.map((p) => (
                  <li key={p.id} className={`order-row${p.enabled ? "" : " off"}`}>
                    <span className="order-state" style={{ textAlign: "left" }}>
                      <b>{p.name}</b>
                      <span className="t-sub">
                        {" "}
                        · {p.total} tracks{p.owner ? ` · ${p.owner}` : ""}
                        {p.enabled ? "" : " · unfollowed"}
                      </span>
                    </span>
                    {p.enabled && (
                      <button
                        type="button"
                        className="btn sm"
                        disabled={busy}
                        onClick={() => void unfollow(p.id)}
                      >
                        Unfollow
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  );
}
