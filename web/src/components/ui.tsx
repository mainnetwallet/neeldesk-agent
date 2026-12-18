import { useEffect, useRef, useState, type ReactNode } from "react";
import { fixed, num, sign, signed } from "../format";
import type { Book } from "../types";

export function Panel({ title, right, children, stale, className = "", style }: {
  title: ReactNode; right?: ReactNode; children: ReactNode; stale?: number | null; className?: string; style?: React.CSSProperties;
}) {
  const isStale = stale != null && stale > 10;
  return (
    <section className={`panel ${isStale ? "stale" : ""} ${className}`} style={style} data-panel>
      <header>
        <span className="lbl" style={{ color: "var(--text)" }}>{title}</span>
        <span className="flex items-center gap-2">
          {isStale && <span className="stale-tag" data-testid="stale-tag">STALE {stale! >= 999 ? "no data" : `${Math.round(stale!)}s`}</span>}
          {right}
        </span>
      </header>
      <div className="body">{children}</div>
    </section>
  );
}

export function BookChip({ book }: { book: Book }) {
  return <span className={`chip ${book === "LIVE" ? "live" : "paper"}`}>{book}</span>;
}

/** A money figure: sign colour, tabular, net of fees and funding unless it says otherwise. */
export function Money({ v, d = 2, plus = true, cls = "" }: { v: string | number | null | undefined; d?: number; plus?: boolean; cls?: string }) {
  return <span className={`num ${sign(v)} ${cls}`}>{plus ? signed(v, d) : fixed(v, d)}</span>;
}

export function Spark({ values, w = 96, h = 22 }: { values: number[]; w?: number; h?: number }) {
  if (values.length < 2) return <svg width={w} height={h} aria-label="no history yet"><line x1="0" x2={w} y1={h / 2} y2={h / 2} stroke="var(--line)" strokeDasharray="2 3" /></svg>;
  const lo = Math.min(...values), hi = Math.max(...values), span = hi - lo || 1;
  const pts = values.map((v, i) => `${((i / (values.length - 1)) * (w - 2) + 1).toFixed(1)},${(h - 2 - ((v - lo) / span) * (h - 4)).toFixed(1)}`).join(" ");
  const last = values[values.length - 1];
  return (
    <svg width={w} height={h} aria-label="cumulative net PnL">
      <polyline points={pts} fill="none" stroke={last >= 0 ? "var(--up)" : "var(--down)"} strokeWidth="1.2" />
    </svg>
  );
}

export function Curve({ points, height = 64 }: { points: [number, string][]; height?: number }) {
  const ref = useRef<HTMLDivElement>(null);
  const [w, setW] = useState(300);
  useEffect(() => {
    if (!ref.current) return;
    const ro = new ResizeObserver(() => setW(ref.current?.clientWidth || 300));
    ro.observe(ref.current); setW(ref.current.clientWidth || 300);
    return () => ro.disconnect();
  }, []);
  const vals = points.map((p) => num(p[1])).filter((n) => !Number.isNaN(n));
  return (
    <div ref={ref} style={{ height }} data-testid="curve">
      {vals.length < 2 ? <div className="dim num" style={{ fontSize: 11, paddingTop: 20, textAlign: "center" }}>equity curve starts after the first snapshots</div> : (() => {
        const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
        const d = vals.map((v, i) => `${i ? "L" : "M"}${((i / (vals.length - 1)) * (w - 4) + 2).toFixed(1)},${(height - 4 - ((v - lo) / span) * (height - 8)).toFixed(1)}`).join("");
        return <svg width={w} height={height}><path d={d} fill="none" stroke="var(--accent)" strokeWidth="1.3" /></svg>;
      })()}
    </div>
  );
}

export function Bar({ pct, color = "var(--accent)" }: { pct: number; color?: string }) {
  const w = Math.max(0, Math.min(100, pct));
  return <span style={{ display: "inline-block", width: 56, height: 6, background: "var(--line)", verticalAlign: "middle" }}>
    <span style={{ display: "block", width: `${w}%`, height: "100%", background: color }} /></span>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="dim" style={{ padding: 12, fontSize: 12 }} data-testid="empty">{children}</div>;
}

export function ErrorBox({ children }: { children: ReactNode }) {
  return <div role="alert" className="down" style={{ padding: 12, fontSize: 12 }} data-testid="error">{children}</div>;
}

export function Loading({ what = "Loading" }: { what?: string }) {
  return <div className="dim" style={{ padding: 12, fontSize: 12 }} data-testid="loading">{what}…</div>;
}

export function Modal({ title, children, onClose }: { title: string; children: ReactNode; onClose?: () => void }) {
  useEffect(() => {
    const h = (e: KeyboardEvent) => e.key === "Escape" && onClose?.();
    window.addEventListener("keydown", h);
    return () => window.removeEventListener("keydown", h);
  }, [onClose]);
  return (
    <div className="modal-bg" role="dialog" aria-modal="true" aria-label={title}>
      <div className="modal"><div className="lbl" style={{ color: "var(--text)", marginBottom: 8 }}>{title}</div>{children}</div>
    </div>
  );
}

/** Hook for data that is fetched on a page, with loading and error states. */
export function useFetch<T>(load: () => Promise<T>, deps: unknown[] = [], every = 0) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let alive = true;
    const run = () => load().then((d) => { if (alive) { setData(d); setError(""); setLoading(false); } })
      .catch((e) => { if (alive) { setError(String(e.message ?? e)); setLoading(false); } });
    setData(null); setError(""); setLoading(true); run();
    const t = every ? setInterval(run, every) : undefined;
    return () => { alive = false; if (t) clearInterval(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return { data, error, loading, reload: () => load().then(setData) };
}
