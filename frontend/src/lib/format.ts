export function duration(ms: number | null | undefined): string {
  if (ms == null) return "";
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

export function pct(matched: number, total: number): number {
  return total === 0 ? 0 : Math.round((matched / total) * 100);
}

const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

export function ago(iso: string | null | undefined): string {
  if (!iso) return "never";
  const diff = (new Date(iso).getTime() - Date.now()) / 1000;
  const abs = Math.abs(diff);
  if (abs < 45) return "just now";
  if (abs < 3600) return rtf.format(Math.round(diff / 60), "minute");
  if (abs < 86400) return rtf.format(Math.round(diff / 3600), "hour");
  return rtf.format(Math.round(diff / 86400), "day");
}

export function when(iso: string | null | undefined): string {
  if (!iso) return "";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

// HH:MM in the browser's local time (a pause deadline, a rate-limit window).
export function clockTime(iso: string | null | undefined): string {
  if (!iso) return "";
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function etaText(hours: number | null | undefined): string {
  if (hours == null) return "—";
  if (hours < 1) return `${Math.round(hours * 60)} min`;
  const whole = Math.floor(hours);
  const minutes = Math.round((hours - whole) * 60);
  if (whole < 48) return `${whole} h ${String(minutes).padStart(2, "0")} m`;
  return `${Math.floor(hours)} h`;
}

// Spotify descriptions carry HTML entities and links; show them as plain text only.
export function plainText(html: string): string {
  return new DOMParser().parseFromString(html, "text/html").body.textContent ?? "";
}

// Turn a raw API error into something a person can act on.
export function friendlyError(msg: string): string {
  if (/\b429\b/.test(msg) || /QUOTA_EXCEEDED|Too many requests/i.test(msg)) {
    return "Spotify is rate-limiting requests. Downloads still work, and syncs re-match from the playlists already stored until it clears.";
  }
  return msg;
}
