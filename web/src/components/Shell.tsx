import { clock, pct, price, sign } from "../format";
import { useStore } from "../store";

export const PAGES = ["desk", "scanner", "meetings", "journal", "performance", "playbook", "backtest", "settings"] as const;
export type PageId = (typeof PAGES)[number];

export function Nav({ page, go }: { page: PageId; go: (p: PageId) => void }) {
  return (
    <nav className="rail" aria-label="Pages">
      {PAGES.map((p) => <a key={p} href={`#/${p}`} aria-current={page === p ? "page" : undefined} onClick={(e) => { e.preventDefault(); go(p); }}>{p}</a>)}
    </nav>
  );
}

export function Ticker() {
  const { snap, connected, tz, now, setSymbol } = useStore();
  if (!snap) return <div className="ticker dim">connecting…</div>;
  const st = snap.status;
  return (
    <div className="ticker" data-testid="ticker">
      <span style={{ color: connected ? "var(--up)" : "var(--warn)" }}>{connected ? "● WS" : "○ WS DOWN"}</span>
      <span className="dim">{st.feed_connected ? "exchange stream up" : "exchange stream DOWN"}</span>
      <span className="dim">user stream {st.has_keys ? (st.user_stream ? "up" : "—") : "n/a"}</span>
      {snap.ticker.length === 0 ? <span className="dim">no prices yet</span> : snap.ticker.map((t) => (
        <button key={t.symbol} onClick={() => setSymbol(t.symbol)} style={{ background: "none", border: 0, cursor: "pointer", padding: 0 }}>
          <span className="num">{t.symbol.replace("USDT", "")} {price(t.price)} <span className={sign(t.change_pct)}>{t.change_pct >= 0 ? "▲" : "▼"}{pct(Math.abs(t.change_pct), 2)}</span></span></button>))}
      <span style={{ marginLeft: "auto" }} className="dim">latency {st.latency_ms ? `${Math.round(st.latency_ms)} ms` : "—"} · clock offset {st.clock_offset_ms} ms · {clock(now, "UTC")} UTC</span>
      <span className="dim">{clock(now, tz)} {tz}</span>
    </div>
  );
}
