import { useState } from "react";
import { api, type Run, type Schedule } from "../lib/api";
import { summary } from "./ScheduleControl";
import { useAsync } from "../lib/useAsync";
import { when } from "../lib/format";
import { State } from "./State";

export function RunsView({ running, schedule }: { running: boolean; schedule: Schedule | null }) {
  const runs = useAsync(api.runs, [running], running ? 3000 : undefined);
  const [open, setOpen] = useState<Run | null>(null);

  return (
    <div className="body single">
      <main className="main">
        <div className="page wide">
          <header className="page-head">
            <div>
              <div className="eyebrow">Activity</div>
              <h1 className="page-title">Sync history</h1>
              <p className="page-sub">
                Each run reads Spotify, matches against Navidrome and writes only what changed.
                {schedule && ` Schedule: ${summary(schedule)} Change it from the top bar.`}
              </p>
            </div>
          </header>
          {runs.loading && !runs.data ? (
            <State kind="loading" title="Loading sync history" />
          ) : runs.error && !runs.data ? (
            <State
              kind="error"
              title="Couldn't load sync history"
              text={runs.error}
              action={
                <button type="button" className="btn" onClick={() => void runs.reload()}>
                  Try again
                </button>
              }
            />
          ) : (runs.data ?? []).length === 0 ? (
            <State
              kind="empty"
              title="No syncs yet"
              text="Press Sync all now in the top bar to mirror your playlists into Navidrome for the first time."
            />
          ) : (
            <table className="tbl">
              <thead>
                <tr>
                  <th className="first">Started</th>
                  <th>Result</th>
                  <th className="hide-sm">Trigger</th>
                  <th className="num">Playlists</th>
                  <th className="num">Found</th>
                  <th className="num hide-sm">Created</th>
                  <th className="num hide-sm">Updated</th>
                  <th className="num hide-sm">Covers</th>
                  <th className="last" />
                </tr>
              </thead>
              <tbody>
                {(runs.data ?? []).map((r) => (
                  <RunRow
                    key={r.id}
                    r={r}
                    open={open?.id === r.id ? open : null}
                    onToggle={async () => setOpen(open?.id === r.id ? null : await api.run(r.id))}
                  />
                ))}
              </tbody>
            </table>
          )}
        </div>
      </main>
    </div>
  );
}

const RESULT: Record<Run["status"], string> = { ok: "Done", partial: "Done, with errors", failed: "Failed", running: "Running" };
const BADGE: Record<Run["status"], string> = {
  ok: "badge ok",
  partial: "badge warn",
  failed: "badge bad",
  running: "badge active",
};

function RunRow({ r, open, onToggle }: { r: Run; open: Run | null; onToggle: () => void }) {
  return (
    <>
      <tr>
        <td className="first nowrap">{when(r.started_at)}</td>
        <td>
          <span className={BADGE[r.status]}>{RESULT[r.status]}</span>
        </td>
        <td className="dim hide-sm">{r.trigger}</td>
        <td className="num" data-label="Playlists">{r.playlists}</td>
        <td className="num" data-label="Found">
          {r.matched} / {r.tracks}
        </td>
        <td className="num hide-sm">{r.created}</td>
        <td className="num hide-sm">{r.updated}</td>
        <td className="num hide-sm">{r.covers}</td>
        <td className="last">
          <button className="linkish" onClick={onToggle}>
            {open ? "hide log" : "log"}
          </button>
        </td>
      </tr>
      {open && (
        <tr className="log-row">
          <td colSpan={9} className="first last">
            <div className="log">
              {(open.log ?? []).map((l, i) => (
                <div key={i} className={l.level}>
                  {l.at.slice(11, 19)} {l.msg}
                </div>
              ))}
              {open.error && <div className="ERROR">{open.error}</div>}
            </div>
          </td>
        </tr>
      )}
    </>
  );
}
