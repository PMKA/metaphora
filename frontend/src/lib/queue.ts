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
