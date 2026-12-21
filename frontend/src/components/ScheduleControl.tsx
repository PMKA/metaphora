import { useEffect, useRef, useState } from "react";
import { api, type Schedule, type ScheduleMode } from "../lib/api";
import { ago } from "../lib/format";

function clock(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

export function describe(s: Schedule): string {
  if (s.mode === "off") return "Scheduled syncs off";
  if (!s.next_run_at) return "No sync scheduled";
  const next = new Date(s.next_run_at);
  const soon = next.getTime() - Date.now() < 12 * 3600 * 1000;
  return `Next sync ${soon ? ago(s.next_run_at) : next.toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" })}`;
}

export function summary(s: Schedule): string {
  if (s.mode === "off") return "Off. Only manual syncs.";
  if (s.mode === "interval") {
    const h = s.interval_minutes / 60;
    return `Every ${Number.isInteger(h) ? `${h} hour${h === 1 ? "" : "s"}` : `${s.interval_minutes} minutes`}.`;
  }
  return `Every day at ${s.times.join(", ")} (${s.timezone}).`;
}

export function ScheduleControl({ schedule, onSaved }: { schedule: Schedule; onSaved: () => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className="sched" ref={ref}>
      <button
        className="sched-trigger"
        aria-expanded={open}
        title={schedule.next_run_at ? `${summary(schedule)} Next: ${clock(schedule.next_run_at)}` : summary(schedule)}
        onClick={() => setOpen(!open)}
      >
        {describe(schedule)}
      </button>
      {open && (
        <ScheduleEditor
          schedule={schedule}
          onDone={(saved) => {
            setOpen(false);
            if (saved) onSaved();
          }}
        />
      )}
    </div>
  );
}

function ScheduleEditor({ schedule, onDone }: { schedule: Schedule; onDone: (saved: boolean) => void }) {
  const [mode, setMode] = useState<ScheduleMode>(schedule.mode);
  const [hours, setHours] = useState(String(+(schedule.interval_minutes / 60).toFixed(2)));
  const [times, setTimes] = useState<string[]>(schedule.times.length ? schedule.times : ["03:00"]);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const addTime = () => {
    if (draft && !times.includes(draft)) setTimes([...times, draft].sort());
    setDraft("");
  };

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const minutes = Math.round(parseFloat(hours) * 60);
      await api.setSchedule({
        mode,
        interval_minutes: Number.isFinite(minutes) ? minutes : 0,
        times: mode === "daily" ? (draft && !times.includes(draft) ? [...times, draft] : times) : [],
      });
      onDone(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="sched-panel" role="dialog" aria-label="Sync schedule">
      <div className="sched-head">Sync schedule</div>
      <label className="sched-opt">
        <input type="radio" name="mode" checked={mode === "off"} onChange={() => setMode("off")} />
        Off, manual syncs only
      </label>
      <label className="sched-opt">
        <input type="radio" name="mode" checked={mode === "interval"} onChange={() => setMode("interval")} />
        Every
        <input
          className="field num-in"
          type="number"
          min={0.1}
          step={0.5}
          value={hours}
          onFocus={() => setMode("interval")}
          onChange={(e) => setHours(e.target.value)}
        />
        hours
      </label>
      <label className="sched-opt">
        <input type="radio" name="mode" checked={mode === "daily"} onChange={() => setMode("daily")} />
        Every day at set times
      </label>
      {mode === "daily" && (
        <div className="sched-times">
          {times.map((t) => (
            <span key={t} className="time-chip">
              {t}
              <button aria-label={`Remove ${t}`} onClick={() => setTimes(times.filter((x) => x !== t))}>
                ×
              </button>
            </span>
          ))}
          <span className="time-add">
            <input
              className="field"
              type="time"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && addTime()}
            />
            <button className="linkish" disabled={!draft} onClick={addTime}>
              add
            </button>
          </span>
          <div className="sched-note">Times are in {schedule.timezone}.</div>
        </div>
      )}
      {error && <div className="sched-note status-failed">{error}</div>}
      <div className="sched-actions">
        <button className="btn quiet" onClick={() => onDone(false)}>
          Cancel
        </button>
        <button className="btn primary" disabled={saving} onClick={save}>
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
    </div>
  );
}
