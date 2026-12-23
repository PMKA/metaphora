import type { DownloadSettings, SourceInfo } from "../lib/api";
import { clockTime } from "../lib/format";

function orderedSources(settings: DownloadSettings | undefined): SourceInfo[] {
  return [...(settings?.source_list ?? [])].sort((a, b) => a.order - b.order);
}

export function autoTarget(
  settings: DownloadSettings | undefined,
): SourceInfo | undefined {
  const sources = orderedSources(settings);
  const mode = settings?.mode ?? "fallback";
  const enabled = sources.filter((s) => s.enabled);
  const active = mode === "single" ? enabled.slice(0, 1) : enabled;
  return active.find((s) => s.ready);
}

export function sourceSelectionText(
  settings: DownloadSettings | undefined,
  value: string,
  unresolved = false,
): string {
  const sources = orderedSources(settings);
  if (value && value !== "auto") {
    const picked = sources.find((s) => s.name === value);
    return `${picked?.label ?? value} only (no fallback)`;
  }
  const target = autoTarget(settings);
  if (target) return `Auto · ${target.label}${unresolved ? " (on download)" : ""}`;
  const mode = settings?.mode ?? "fallback";
  const enabled = sources.filter((s) => s.enabled);
  if (enabled.length === 0) return "Auto (no source enabled)";
  // Every source the Download order may use is paused: name the provider and the time.
  const active = mode === "single" ? enabled.slice(0, 1) : enabled;
  const paused = active.filter(
    (s) => s.paused_until && new Date(s.paused_until).getTime() > Date.now(),
  );
  if (paused.length > 0 && paused.length === active.length) {
    if (paused.length === 1) {
      return `Auto (${paused[0].label} paused until ${clockTime(paused[0].paused_until)})`;
    }
    const latest = Math.max(...paused.map((s) => new Date(s.paused_until as string).getTime()));
    return `Auto (paused until ${clockTime(new Date(latest).toISOString())})`;
  }
  return "Auto (no source ready)";
}

export type Candidate = {
  provider_id: string;
  title?: string;
  album?: string;
  duration_s?: number | null;
  quality?: string;
  reason?: string;
};

export function CandidateList({
  candidates,
  busy,
  onUse,
  onSkip,
}: {
  candidates: Candidate[];
  busy: boolean;
  onUse: (providerId: string) => void;
  onSkip: () => void;
}) {
  return (
    <span className="candidate-list">
      {candidates.map((a) => (
        <span className="candidate-row" key={a.provider_id}>
          <span className="candidate-label">
            {a.title || a.provider_id}
            {a.album ? ` · ${a.album}` : ""}
            {a.duration_s != null ? ` · ${a.duration_s} s` : ""}
            {a.quality ? ` · ${qualityText(a.quality)}` : ""}
            {a.reason ? ` · ${a.reason}` : ""}
          </span>
          <button
            type="button"
            className="linkish"
            disabled={busy}
            onClick={() => onUse(a.provider_id)}
          >
            Use this
          </button>
        </span>
      ))}
      <button type="button" className="linkish" disabled={busy} onClick={onSkip}>
        Skip
      </button>
    </span>
  );
}

export function qualityText(q?: string): string {
  if (!q) return "";
  const up = q.toUpperCase();
  if (up.includes("HIRES") || up.includes("HI_RES")) return "24-bit FLAC";
  if (up.includes("LOSSLESS")) return "16-bit FLAC";
  return q;
}

export function SourceSelect({
  settings,
  value,
  onChange,
  label,
  unresolved = false,
}: {
  settings: DownloadSettings | undefined;
  value: string;
  onChange: (value: string) => void;
  label: string;
  unresolved?: boolean;
}) {
  const sources = orderedSources(settings);
  const mode = settings?.mode ?? "fallback";
  const autoText = sourceSelectionText(settings, "auto", unresolved);
  const currentText = sourceSelectionText(settings, value, unresolved);
  return (
    <select
      className="field source-pick"
      aria-label={`${label} — ${currentText}`}
      title={`Source for this download: ${currentText} (Auto follows Download order)`}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    >
      <option value="auto">{autoText}</option>
      {sources.map((s) => {
        let why = "";
        if (!s.enabled) why = "disabled";
        else if (mode === "single" && !s.allowed) why = "not used in single-source mode";
        else if (s.paused_until) why = `paused until ${clockTime(s.paused_until)}`;
        else if (!s.ready) why = s.detail || s.state;
        return (
          <option key={s.name} value={s.name} disabled={why !== ""}>
            {why ? `${s.label} — ${why}` : `${s.label} only (no fallback)`}
          </option>
        );
      })}
    </select>
  );
}
