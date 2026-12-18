import { useState } from "react";
import { api } from "../api";
import { clock, fixed, pct, signed, sign } from "../format";
import { useFeedAge, useStore } from "../store";
import type { Book } from "../types";
import { KillDialog, LiveDialog } from "./dialogs";

export function TopBar() {
  const { snap, book, setBook, tz, now, connected, theme, toggleTheme, logout, guarded } = useStore();
  const [liveDlg, setLiveDlg] = useState(false);
  const [killDlg, setKillDlg] = useState(false);
  const age = useFeedAge();
  if (!snap) return <div className="lbl" style={{ padding: 8 }}>NEELDESK</div>;
  const st = snap.status, b = snap.books[book];
  const sw = st.switches;
  const state = st.kill.active ? `KILL ${st.kill.status}` : sw.paused ? "PAUSED" : "RUNNING";
  const toggle = (which: Book) => async () => {
    if (which === "LIVE" && !sw.live) { setLiveDlg(true); return; }
    await guarded(() => api("/api/switch", { body: { book: which, on: !(which === "PAPER" ? sw.paper : sw.live), ack: "" } })).catch(() => {});
  };
  return (
    <>
      {sw.live && (
        <div role="alert" data-testid="live-banner" style={{ background: "var(--live)", color: "#fff", textAlign: "center", padding: "2px 8px", fontFamily: "JetBrains Mono", fontSize: 12, letterSpacing: ".08em" }}>
          LIVE TRADING IS ON — REAL MONEY — NO LOSS LIMIT
        </div>)}
      <header style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "4px 14px", padding: "3px 10px", borderBottom: `2px solid ${sw.live ? "var(--live)" : "var(--line)"}`, background: "var(--panel)", minHeight: 34 }}>
        <span style={{ fontFamily: "JetBrains Mono", fontWeight: 600, letterSpacing: ".18em", color: "var(--accent)", fontSize: 14 }}>NEELDESK</span>
        <span className="chip" title="Exchange environment">{st.env.toUpperCase()}</span>
        <span style={{ display: "flex", gap: 4 }} role="group" aria-label="Trading switches">
          <button className="btn" aria-pressed={sw.paper} onClick={toggle("PAPER")} style={sw.paper ? { borderColor: "var(--accent)", color: "var(--accent)" } : {}}>PAPER {sw.paper ? "on" : "off"}</button>
          <button className="btn" aria-pressed={sw.live} onClick={toggle("LIVE")} style={sw.live ? { background: "var(--live)", color: "#fff", borderColor: "var(--live)" } : {}} data-testid="live-switch">LIVE {sw.live ? "ON" : "off"}</button>
        </span>
        <span style={{ display: "flex", gap: 2 }} role="tablist" aria-label="Book shown">
          {(["PAPER", "LIVE"] as Book[]).map((k) => (
            <button key={k} role="tab" aria-selected={book === k} className="btn" onClick={() => setBook(k)} style={book === k ? { borderColor: "var(--text)" } : { opacity: .6 }}>{k}</button>))}
        </span>
        <span className="num" data-testid="state">{state}</span>
        <span className="lbl">Equity <span className="num" style={{ color: "var(--text)" }}>{b.available && b.equity ? fixed(b.equity, 2) : "—"}</span> USDT</span>
        <span className="lbl">Day <span className={`num ${sign(b.day_pnl)}`}>{signed(b.day_pnl, 2)}</span></span>
        <span className="lbl">DD <span className="num" style={{ color: "var(--text)" }}>{pct(b.drawdown_pct, 2)}</span> <span title="worst in the last 7 days">/ {pct(b.max_drawdown_pct, 2)}</span></span>
        <span className="lbl" title="Every money figure is net of fees and funding">{book} · net</span>
        <span style={{ marginLeft: "auto", display: "flex", gap: 8, alignItems: "center" }}>
          <span className="lbl num" data-testid="conn" style={{ color: connected && !(age && age > 10) ? "var(--up)" : "var(--warn)" }}>
            {connected ? (age != null && age > 10 ? "STALE" : "LIVE FEED") : "OFFLINE"} · {st.latency_ms ? `${Math.round(st.latency_ms)}ms` : "—"}</span>
          <span className="num dim" title={tz}>{clock(now, tz)} {tz.split("/").pop()}</span>
          <button className="btn danger" onClick={() => setKillDlg(true)} data-testid="kill-button">Kill switch</button>
          <button className="btn" onClick={toggleTheme} aria-label="Toggle theme">{theme === "dark" ? "Light" : "Dark"}</button>
          <button className="btn" onClick={logout}>Log out</button>
        </span>
      </header>
      {liveDlg && <LiveDialog onClose={() => setLiveDlg(false)} />}
      {killDlg && <KillDialog onClose={() => setKillDlg(false)} />}
    </>
  );
}
