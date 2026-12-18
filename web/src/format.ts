export const NA = "n/a";

export function num(x: string | number | null | undefined): number {
  const n = typeof x === "string" ? parseFloat(x) : (x ?? NaN);
  return Number.isFinite(n) ? (n as number) : NaN;
}

/** Fixed decimals with a thousands separator; empty values read as an em dash, never as 0. */
export function fixed(x: string | number | null | undefined, d = 2): string {
  const n = num(x);
  if (Number.isNaN(n)) return "—";
  return n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
}

export function signed(x: string | number | null | undefined, d = 2): string {
  const n = num(x);
  if (Number.isNaN(n)) return "—";
  return (n > 0 ? "+" : n < 0 ? "−" : "") + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
}

export function pct(x: number | null | undefined, d = 1): string {
  return x == null || Number.isNaN(x) ? NA : `${x.toFixed(d)}%`;
}

export function sign(x: string | number | null | undefined): "up" | "down" | "dim" {
  const n = num(x);
  return n > 0 ? "up" : n < 0 ? "down" : "dim";
}

/** Price with sensible precision for its size. */
export function price(x: string | number | null | undefined): string {
  const n = num(x);
  if (Number.isNaN(n)) return "—";
  const d = n >= 1000 ? 2 : n >= 100 ? 3 : n >= 1 ? 4 : n >= 0.01 ? 5 : 7;
  return n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
}

export function qty(x: string | number | null | undefined): string {
  const n = num(x);
  if (Number.isNaN(n)) return "—";
  return n.toLocaleString("en-US", { maximumFractionDigits: n >= 100 ? 1 : 4 });
}

/** A statistic that needs a sample: n/a below the minimum, with the sample size shown. */
export function stat(value: number | null | undefined, n: number, d = 2, min = 30): string {
  return n < min || value == null ? `${NA} (n=${n})` : `${value.toFixed(d)} (n=${n})`;
}

export function age(ms: number | null | undefined, now = Date.now()): string {
  if (!ms) return "—";
  const s = Math.max(0, Math.round((now - ms) / 1000));
  if (s < 90) return `${s}s`;
  if (s < 5400) return `${Math.round(s / 60)}m`;
  return `${Math.round(s / 3600)}h`;
}

export function clock(ms: number, tz: string, seconds = true): string {
  return fmtTime(ms, tz, { hour: "2-digit", minute: "2-digit", ...(seconds ? { second: "2-digit" } : {}), hour12: false });
}

export function dateTime(ms: number, tz: string): string {
  return fmtTime(ms, tz, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
}

function fmtTime(ms: number, tz: string, opts: Intl.DateTimeFormatOptions): string {
  try {
    return new Intl.DateTimeFormat("en-GB", { timeZone: tz || "UTC", ...opts }).format(new Date(ms));
  } catch {
    return new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", ...opts }).format(new Date(ms));
  }
}

export const isStale = (age_s: number | null | undefined, limit = 10): boolean => age_s == null || age_s > limit;
