export type TextSize = "compact" | "default" | "large";

const KEY = "metaphora.textSize";

export function getTextSize(): TextSize {
  try {
    const stored = localStorage.getItem(KEY);
    if (stored === "compact" || stored === "default" || stored === "large") return stored;
  } catch {
    /* storage unavailable (private mode) */
  }
  return "default";
}

export function applyTextSize(size: TextSize): void {
  if (size === "default") delete document.documentElement.dataset.textSize;
  else document.documentElement.dataset.textSize = size;
  try {
    localStorage.setItem(KEY, size);
  } catch {
    /* storage unavailable */
  }
}
