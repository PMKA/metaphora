import type { SourceInfo } from "./api";
import { clockTime } from "./format";

export type QueueResult = {
  queued: number;
  reason?: string;
  paused_until?: string | null;
  paused_sources?: string[];
};

export type QueueNote = { text: string; resume?: boolean };

// What to show when POST /api/downloads added nothing: name the pause or the missing ready source.
export function queueNothingNote(res: QueueResult): QueueNote {
  if (res.reason === "paused") {
    return {
      text: `Downloads are paused${res.paused_until ? ` until ${clockTime(res.paused_until)}` : ""} — nothing was queued.`,
      resume: true,
    };
  }
  if (res.reason === "no_source_ready") {
    return { text: "No download source is ready — nothing was queued." };
  }
  return { text: "Nothing new to queue." };
}

// Why a source can't be used right now, in plain words: a pause deadline is shown in local
// clock time instead of the raw ISO timestamp the API's `detail` carries.
export function sourceNotReadyText(s: SourceInfo): string {
  const when = clockTime(s.paused_until);
  if (s.pause_reason === "rate_limit" || s.state === "rate_limited") {
    return `Rate-limited${when ? ` until ${when}` : ""}`;
  }
  if (s.pause_reason === "manual") {
    return `Paused by you${when ? ` until ${when}` : ""}`;
  }
  if (s.pause_reason === "legacy" || s.state === "paused") {
    return `Paused${when ? ` until ${when}` : ""}`;
  }
  return s.detail || s.state;
}
