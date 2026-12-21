// Picks one usable accent colour from a cover image: the most common saturated
// hue, nudged to stay readable on a dark background. Falls back to amber.
const cache = new Map<string, string>();
export const FALLBACK_ACCENT = "#d9a441";

export async function coverAccent(url: string | null): Promise<string> {
  if (!url) return FALLBACK_ACCENT;
  const hit = cache.get(url);
  if (hit) return hit;
  try {
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.src = url;
    await img.decode();
    const size = 32;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = size;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return FALLBACK_ACCENT;
    ctx.drawImage(img, 0, 0, size, size);
    const data = ctx.getImageData(0, 0, size, size).data;
    const buckets = new Map<number, { n: number; s: number; l: number }>();
    for (let i = 0; i < data.length; i += 4) {
      const [h, s, l] = rgbToHsl(data[i], data[i + 1], data[i + 2]);
      if (s < 0.25 || l < 0.15 || l > 0.85) continue;
      const key = Math.round(h / 15);
      const b = buckets.get(key) ?? { n: 0, s: 0, l: 0 };
      b.n++;
      b.s += s;
      b.l += l;
      buckets.set(key, b);
    }
    let best: [number, { n: number; s: number; l: number }] | null = null;
    for (const entry of buckets) if (!best || entry[1].n > best[1].n) best = entry;
    if (!best || best[1].n < 12) {
      cache.set(url, FALLBACK_ACCENT);
      return FALLBACK_ACCENT;
    }
    const hue = best[0] * 15;
    const sat = Math.min(0.7, Math.max(0.4, best[1].s / best[1].n));
    const color = `hsl(${hue} ${Math.round(sat * 100)}% 62%)`;
    cache.set(url, color);
    return color;
  } catch {
    return FALLBACK_ACCENT;
  }
}

function rgbToHsl(r: number, g: number, b: number): [number, number, number] {
  r /= 255;
  g /= 255;
  b /= 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min;
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h = 0;
  if (max === r) h = (g - b) / d + (g < b ? 6 : 0);
  else if (max === g) h = (b - r) / d + 2;
  else h = (r - g) / d + 4;
  return [h * 60, s, l];
}
