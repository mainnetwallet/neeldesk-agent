import { useState } from "react";
import { api } from "../api";
import { age as ageOf, clock, dateTime, fixed, NA, num, pct, price, sign, signed, stat } from "../format";
import { BookChip, Curve, Empty, ErrorBox, Loading, Money, Panel, Spark, useFetch } from "../components/ui";
import { useStore } from "../store";

const Page = ({ children }: { children: React.ReactNode }) => <div style={{ display: "grid", gap: 4 }} className="page-wide">{children}</div>;
const Async = <T,>({ f, children, empty }: { f: ReturnType<typeof useFetch<T>>; children: (d: T) => React.ReactNode; empty?: string }) =>
  f.loading && !f.data ? <Loading /> : f.error && !f.data ? <ErrorBox>{f.error}</ErrorBox> : f.data == null ? <Empty>{empty ?? "Nothing yet."}</Empty> :
    <>{f.error && <div className="warn num" style={{ padding: "2px 8px" }} role="status">Refresh failed ({f.error}); showing the last data.</div>}{children(f.data)}</>;

/* ---------- scanner ---------- */
export function Scanner() {
  const f = useFetch<any>(() => api("/api/scanner"), [], 15000);
  const { setSymbol } = useStore();
  return <Page><Panel title="SCANNER" right={<span className="dim num">liquid, tight-spread USDⓈ-M perpetuals ranked by tradable movement</span>}>
    <Async f={f}>{(d) => !d.rows.length ? <Empty>The scanner has not found any symbol that passes the filters yet.</Empty> : (
      <table className="t"><thead><tr><th>#</th><th className="l">Symbol</th><th>Last</th><th>24h</th><th>Range</th><th>Spread bps</th><th>Quote vol (M)</th><th>Age d</th><th className="l">Status</th></tr></thead>
        <tbody>{d.rows.map((r: any, i: number) => (
          <tr key={r.symbol} onClick={() => { setSymbol(r.symbol); location.hash = "#/desk"; }} style={{ cursor: "pointer" }}>
            <td>{i + 1}</td><td className="l"><b>{r.symbol}</b></td><td>{price(r.last)}</td><td className={sign(r.change_pct)}>{signed(r.change_pct, 2)}%</td>
            <td>{pct(r.range_pct, 2)}</td><td>{fixed(r.spread_bps, 2)}</td><td>{fixed(num(r.quote_volume) / 1e6, 0)}</td><td>{r.age_days}</td>
            <td className="l">{d.held.includes(r.symbol) ? "held" : d.universe.includes(r.symbol) ? "watched" : ""}</td></tr>))}</tbody></table>)}</Async></Panel></Page>;
}

/* ---------- meetings ---------- */
export function Meetings() {
  const { tz } = useStore();
  const list = useFetch<any[]>(() => api("/api/meetings"), [], 8000);
  const [sel, setSel] = useState("");
  const one = useFetch<any>(() => (sel ? api(`/api/meetings/${sel}`) : Promise.resolve(null)), [sel]);
  return <Page><div style={{ display: "grid", gridTemplateColumns: "minmax(0,1fr) minmax(0,1.4fr)", gap: 4 }} className="meetings-grid">
    <Panel title="MEETINGS" right={<span className="dim num">newest first</span>}>
      <Async f={list} empty="No meetings yet.">{(rows) => !rows.length ? <Empty>No meetings yet. They start when a setup fires or the scanner nominates a candidate.</Empty> : (
        <table className="t"><thead><tr><th>Time</th><th className="l">Symbol</th><th className="l">Setup</th><th className="l">Result</th><th>Turns</th><th>Cost</th></tr></thead>
          <tbody>{rows.map((m) => <tr key={m.decision_id} onClick={() => setSel(m.decision_id)} style={{ cursor: "pointer", background: sel === m.decision_id ? "var(--panel2)" : undefined }}>
            <td>{dateTime(m.ts, tz)}</td><td className="l">{m.symbol}</td><td className="l">{m.setup}</td>
            <td className={`l ${m.status === "PLAN" ? "up" : m.status === "VETO" || m.status === "FAILED" ? "down" : "dim"}`}>{m.status}</td><td>{m.turns}</td>
            <td>{m.usage?.cost_usd && num(m.usage.cost_usd) > 0 ? fixed(m.usage.cost_usd, 3) : NA}</td></tr>)}</tbody></table>)}</Async></Panel>
    <Panel title="TRANSCRIPT">
      {!sel ? <Empty>Pick a meeting to read the full transcript, votes and plan.</Empty> : <Async f={one}>{(m) => (
        <div style={{ padding: 8 }}>
          <div className="num dim">{m.symbol} · {m.setup} · {m.status} · {m.outcome}</div>
          {m.plan && <pre className="num" style={{ whiteSpace: "pre-wrap", fontSize: 11, border: "1px solid var(--line)", padding: 6, margin: "6px 0" }}>{JSON.stringify(m.plan, null, 1)}</pre>}
          {m.transcript.map((t: any, i: number) => <div key={i} style={{ borderTop: "1px solid var(--line)", padding: "3px 0" }}>
            <span className="lbl" style={{ color: "var(--accent)" }}>{t.agent}</span> <span className="lbl">{t.stage} · {clock(t.ts, tz)}</span>
            <div style={{ whiteSpace: "pre-wrap", fontSize: 12 }}>{typeof t.content === "string" ? t.content : JSON.stringify(t.content, null, 1)}</div></div>)}
        </div>)}</Async>}
    </Panel></div></Page>;
}

/* ---------- journal ---------- */
export function Journal() {
  const { tz, book } = useStore();
  const [which, setWhich] = useState(book);
  const list = useFetch<any[]>(() => api(`/api/journal?book=${which}&limit=200`), [which], 8000);
  const [sel, setSel] = useState("");
  const one = useFetch<any>(() => (sel ? api(`/api/journal/${sel}`) : Promise.resolve(null)), [sel]);
  return <Page><div style={{ display: "grid", gridTemplateColumns: "minmax(0,1.3fr) minmax(0,1fr)", gap: 4 }} className="meetings-grid">
    <Panel title={<span>JOURNAL <BookChip book={which} /></span>} right={<span style={{ display: "flex", gap: 2 }}>{(["PAPER", "LIVE"] as const).map((b) => <button key={b} className="btn" style={{ minHeight: 18, padding: "0 6px", ...(b === which ? { borderColor: "var(--accent)" } : {}) }} onClick={() => setWhich(b)}>{b}</button>)}</span>}>
      <Async f={list}>{(rows) => !rows.length ? <Empty>No {which} trades yet.</Empty> : (
        <table className="t"><thead><tr><th>Opened</th><th className="l">Symbol</th><th className="l">Side</th><th className="l">Setup</th><th className="l">State</th><th>Entry</th><th>Exit</th><th>Net</th><th>R</th><th className="l">Why closed</th></tr></thead>
          <tbody>{rows.map((t) => <tr key={t.id} onClick={() => setSel(t.id)} style={{ cursor: "pointer", background: sel === t.id ? "var(--panel2)" : undefined }}>
            <td>{t.opened_ms ? dateTime(t.opened_ms, tz) : "—"}</td><td className="l">{t.symbol}</td><td className={`l ${t.direction === "LONG" ? "up" : "down"}`}>{t.direction}</td>
            <td className="l">{t.setup}</td><td className="l">{t.state}</td><td>{price(t.entry_avg)}</td><td>{t.exit_avg && num(t.exit_avg) ? price(t.exit_avg) : "—"}</td>
            <td><Money v={t.net} /></td><td className={sign(t.r)}>{t.closed_ms ? signed(t.r, 2) : "—"}</td><td className="l dim">{t.reason}</td></tr>)}</tbody></table>)}</Async></Panel>
    <Panel title="TRADE DETAIL">
      {!sel ? <Empty>Pick a trade to see its review, its meeting and every event.</Empty> : <Async f={one}>{(d) => (
        <div style={{ padding: 8, fontSize: 12 }}>
          <div className="num">{d.trade.symbol} {d.trade.direction} · {d.trade.state} · net <Money v={d.trade.net} /> (pessimistic <Money v={d.trade.net_pess} /> / optimistic <Money v={d.trade.net_opt} />) · fees {fixed(d.trade.fees, 4)} · funding {fixed(d.trade.funding, 4)}</div>
          <div className="lbl" style={{ marginTop: 6 }}>Review</div>
          {d.review ? <div><p style={{ margin: "2px 0" }}>{d.review.what_happened}</p><p className="dim" style={{ margin: "2px 0" }}>Thesis held: {String(d.review.thesis_held)}</p>
            <ul style={{ margin: 0, paddingLeft: 16 }}>{(d.review.observations ?? []).map((o: string, i: number) => <li key={i}>{o}</li>)}</ul></div> : <div className="dim">No review yet.</div>}
          <div className="lbl" style={{ marginTop: 6 }}>Events</div>
          <table className="t"><tbody>{d.events.map((e: any, i: number) => <tr key={i}><td className="dim">{clock(e.ts, tz)}</td><td className="l">{e.kind}</td><td className="l" style={{ whiteSpace: "normal" }}>{e.message}</td></tr>)}</tbody></table>
        </div>)}</Async>}
    </Panel></div></Page>;
}

/* ---------- performance ---------- */
const statRow = (name: string, s: any) => <tr key={name}><td className="l">{name}</td><td>{s.trades}</td><td><Money v={s.net} /></td>
  <td>{s.win_rate == null ? NA : pct(s.win_rate, 1)}</td><td>{s.expectancy_r == null ? NA : signed(s.expectancy_r, 2)}</td><td>{s.profit_factor == null ? NA : fixed(s.profit_factor, 2)}</td>
  <td>{s.max_drawdown_r == null ? NA : fixed(s.max_drawdown_r, 2)}</td><td>{fixed(s.fees, 3)}</td><td>{fixed(s.funding, 3)}</td></tr>;
const Head = () => <thead><tr><th className="l">Group</th><th>n</th><th>Net</th><th>Win</th><th>Exp. R</th><th>PF</th><th>Max DD (R)</th><th>Fees</th><th>Funding</th></tr></thead>;

export function Performance() {
  const f = useFetch<any>(() => api("/api/performance"), [], 15000);
  return <Page><Async f={f}>{(d) => (<>
    <Panel title="AI vs CODE-ONLY" right={<span className="dim num">{d.ai_vs_code}</span>}>
      <table className="t"><thead><tr><th className="l">Book</th><th>Net (simulated, after costs)</th><th>Closed trades</th><th>Win rate</th><th>Expectancy R</th><th>Profit factor</th></tr></thead>
        <tbody>{d.strategies.filter((s: any) => s.id !== "S0").map((s: any) => <tr key={s.id}><td className="l"><b>{s.id}</b> <span className="dim">{s.kind}</span></td><td><Money v={s.net} /></td><td>{s.stats.trades}</td>
          <td>{stat(s.stats.win_rate, s.stats.trades, 1)}</td><td>{stat(s.stats.expectancy_r, s.stats.trades, 2)}</td><td>{stat(s.stats.profit_factor, s.stats.trades, 2)}</td></tr>)}
          <tr><td colSpan={6} className="l lbl" style={{ background: "var(--panel2)" }}>S0 benchmark (always-long channel breakout; listed apart)</td></tr>
          {d.strategies.filter((s: any) => s.id === "S0").map((s: any) => <tr key={s.id}><td className="l"><b>S0</b></td><td><Money v={s.net} /></td><td>{s.stats.trades}</td><td>{stat(s.stats.win_rate, s.stats.trades, 1)}</td><td>{stat(s.stats.expectancy_r, s.stats.trades, 2)}</td><td>{stat(s.stats.profit_factor, s.stats.trades, 2)}</td></tr>)}</tbody></table>
      <div className="num dim" style={{ padding: 6, fontSize: 11 }}>AI usage this run: {d.ai_usage_today.calls} calls · {d.ai_usage_today.input_tokens} in / {d.ai_usage_today.output_tokens} out tokens · cost {num(d.ai_usage_today.cost_usd) > 0 ? `${fixed(d.ai_usage_today.cost_usd, 2)} USD` : `${NA} (set AI_PRICE_IN_PER_MTOK / AI_PRICE_OUT_PER_MTOK)`}</div>
    </Panel>
    {(["PAPER", "LIVE"] as const).map((b) => { const x = d.books[b]; return (
      <Panel key={b} title={<span>{b} RESULTS <BookChip book={b} /> <span className="dim">net of fees and funding · never summed with the other book</span></span>}>
        {x.stats.trades === 0 ? <Empty>No closed {b} trades yet.</Empty> : (<>
          <div style={{ padding: 6 }}><Curve points={x.curve} height={90} /></div>
          <table className="t"><Head /><tbody>
            {statRow("All", x.stats)}
            {b === "PAPER" && statRow("pessimistic fills", x.pessimistic)}{b === "PAPER" && statRow("optimistic fills", x.optimistic)}
            {Object.entries(x.by_setup).map(([k, v]) => statRow(`setup ${k}`, v))}
            {Object.entries(x.by_symbol).map(([k, v]) => statRow(`symbol ${k}`, v))}
            {Object.entries(x.by_direction).map(([k, v]) => statRow(k, v))}
            {Object.entries(x.by_reason).map(([k, v]) => statRow(`closed by ${k}`, v))}</tbody></table>
          <div className="dim num" style={{ padding: 6, fontSize: 11 }}>Win rate, expectancy, profit factor and drawdown read n/a until there are {d.min_sample} closed trades.</div></>)}
      </Panel>); })}
    <Panel title="STRATEGY CURVES"><div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill,minmax(180px,1fr))", gap: 6, padding: 8 }}>
      {d.strategies.map((s: any) => <div key={s.id} style={{ border: "1px solid var(--line)", padding: 6 }}><div className="lbl">{s.id} {s.kind}</div><Spark values={s.series} w={150} h={36} /><div className="num"><Money v={s.net} /></div></div>)}</div></Panel>
  </>)}</Async></Page>;
}

/* ---------- playbook ---------- */
export function Playbook() {
  const { tz, guarded } = useStore();
  const f = useFetch<any>(() => api("/api/playbook"), [], 10000);
  const [msg, setMsg] = useState("");
  const act = (path: string, id: string) => async () => {
    setMsg("");
    try { await guarded(() => api(path, { body: { id } })); await f.reload(); } catch (e) { setMsg((e as Error).message); }
  };
  return <Page><Async f={f}>{(d) => (<>
    <Panel title="PLAYBOOK VERSIONS" right={<span className="dim num">a rule change needs {d.min_support}+ supporting closed trades, runs as a challenger first, and can be rolled back</span>}>
      {msg && <ErrorBox>{msg}</ErrorBox>}
      {!d.versions.length ? <Empty>No playbook yet. The agents work without one; versions appear when rules are proposed with supporting trades.</Empty> : (
        <table className="t"><thead><tr><th>Ver.</th><th className="l">Status</th><th>Created</th><th>Support</th><th className="l">Rules</th><th></th></tr></thead>
          <tbody>{d.versions.map((v: any) => <tr key={v.id}><td>{v.version}</td><td className={`l ${v.status === "ACTIVE" ? "up" : v.status === "CHALLENGER" ? "warn" : "dim"}`}>{v.status}</td><td>{dateTime(v.ts, tz)}</td><td>{v.support?.length ?? 0}</td>
            <td className="l" style={{ whiteSpace: "pre-wrap", maxWidth: 520 }}>{v.rules}</td>
            <td>{v.status === "CHALLENGER" && <button className="btn primary" onClick={act("/api/playbook/promote", v.id)}>Promote</button>}{v.status === "ARCHIVED" && <button className="btn" onClick={act("/api/playbook/rollback", v.id)}>Roll back to this</button>}</td></tr>)}</tbody></table>)}
    </Panel>
    <Panel title="LESSONS FROM TRADE REVIEWS">
      {!d.lessons.length ? <Empty>No reviews yet. Each closed trade gets one.</Empty> : <table className="t"><tbody>{d.lessons.map((l: any) => (
        <tr key={l.trade_id}><td className="dim">{dateTime(l.ts, tz)}</td><td className="l">{l.symbol} {l.setup}</td><td className={sign(l.r)}>{signed(l.r, 2)}R</td>
          <td className="l" style={{ whiteSpace: "normal" }}>{l.what_happened} {(l.observations ?? []).join(" · ")}</td></tr>))}</tbody></table>}
    </Panel></>)}</Async></Page>;
}

/* ---------- backtest ---------- */
export function Backtest() {
  const f = useFetch<any[]>(() => api("/api/backtests"), [], 5000);
  const [start, setStart] = useState("2025-01");
  const [end, setEnd] = useState("2025-06");
  const [top, setTop] = useState(10);
  const [msg, setMsg] = useState("");
  const run = async () => { setMsg(""); try { await api("/api/backtest/run", { body: { start, end, top_n: top } }); await f.reload(); } catch (e) { setMsg((e as Error).message); } };
  return <Page>
    <Panel title="RUN A BACKTEST" right={<span className="dim num">public historical data; fee, funding and PROXY slippage included</span>}>
      <div style={{ display: "flex", gap: 8, padding: 8, flexWrap: "wrap", alignItems: "center" }}>
        <label className="lbl">From <input value={start} onChange={(e) => setStart(e.target.value)} style={{ width: 90 }} aria-label="start month" /></label>
        <label className="lbl">To <input value={end} onChange={(e) => setEnd(e.target.value)} style={{ width: 90 }} aria-label="end month" /></label>
        <label className="lbl">Top N <input type="number" value={top} onChange={(e) => setTop(+e.target.value)} style={{ width: 60 }} /></label>
        <button className="btn primary" onClick={run}>Run</button>{msg && <span className="down">{msg}</span>}</div></Panel>
    <Panel title="RESULTS"><Async f={f}>{(rows) => !rows.length ? <Empty>No backtests yet.</Empty> : (<div>{rows.map((r) => (
      <div key={r.id} style={{ borderTop: "1px solid var(--line)", padding: 8 }}>
        <div className="num"><b>{r.params ? `${r.params.start} → ${r.params.end}` : r.start ? `${r.start} → ${r.end}` : r.id}</b> · <span className={r.status === "DONE" ? "up" : r.status === "FAILED" ? "down" : "warn"}>{r.status}</span> {r.error && <span className="down">{r.error}</span>}</div>
        {r.result && <pre className="num" style={{ whiteSpace: "pre-wrap", fontSize: 11, margin: "4px 0", maxHeight: 260, overflow: "auto" }}>{JSON.stringify(r.result.summary ?? r.result, null, 1)}</pre>}
      </div>))}</div>)}</Async></Panel></Page>;
}

/* ---------- settings ---------- */
export function Settings() {
  const { snap, guarded, tz, book } = useStore();
  const f = useFetch<any>(() => api("/api/settings"), []);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [msg, setMsg] = useState("");
  const [pre, setPre] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const st = snap?.status;
  const post = async (path: string, body?: unknown, ok = "Done.") => { setMsg(""); try { await guarded(() => api(path, { body: body ?? {} })); setMsg(ok); await f.reload(); } catch (e) { setMsg((e as Error).message); } };
  return <Page>
    <Panel title="CONTROLS">
      {!snap ? <Loading /> : <div style={{ padding: 8, display: "grid", gap: 8 }}>
        <div className="num">Mode: <select value={st!.switches.mode} onChange={(e) => post("/api/mode", { mode: e.target.value })} aria-label="Book mode"><option value="mirror">mirror (one meeting, plan to every enabled book)</option><option value="independent">independent (a meeting per book)</option></select></div>
        <div><button className="btn" onClick={() => post("/api/pause", { paused: !st!.switches.paused })}>{st!.switches.paused ? "Resume new entries" : "Pause new entries"}</button>{" "}
          <span className="dim">Open positions stay managed and protected while paused.</span></div>
        <div>Kill switch: <span className="num">{st!.kill.active ? `ACTIVE (${st!.kill.status})` : "off"}</span>{" "}
          {st!.kill.active && <button className="btn" onClick={() => post("/api/kill/reset", {}, "Kill switch reset. LIVE stays off.")}>Reset (asks for your password)</button>}</div>
        <div><button className="btn danger" onClick={() => confirm("Close every LIVE position and turn LIVE off?") && post("/api/close-all-live", {}, "LIVE closed.")}>Close all LIVE and switch it off</button></div>
        <div className="dim">Environment {st!.env} · instance {st!.instance} · config {st!.version} · display time zone {tz} · showing {book}</div>
      </div>}
    </Panel>
    <Panel title="PREFLIGHT (read-only; required within 24 h before LIVE)" right={<span className={st?.preflight.passed ? "up num" : "warn num"}>{st?.preflight.ts ? `${st.preflight.passed ? "passed" : "failed"} ${ageOf(st.preflight.ts)} ago` : "never run"}</span>}>
      <div style={{ padding: 8 }}>
        {st?.preflight.problem && <div className="warn num" style={{ marginBottom: 6 }}>{st.preflight.problem}</div>}
        <button className="btn primary" disabled={busy} onClick={async () => { setBusy(true); try { setPre(await api("/api/preflight", { method: "POST", body: {} })); } catch (e) { setMsg((e as Error).message); } setBusy(false); }}>{busy ? "Running…" : "Run preflight"}</button>
        {pre && <table className="t" style={{ marginTop: 6 }}><tbody>{pre.checks.map((c: any, i: number) => <tr key={i}><td className={`l ${c.status === "PASS" ? "up" : c.status === "WARN" ? "warn" : "down"}`}>{c.status}</td><td className="l">{c.name}</td><td className="l dim" style={{ whiteSpace: "normal" }}>{c.detail}</td></tr>)}</tbody></table>}
      </div>
    </Panel>
    <Panel title="SETTINGS" right={msg ? <span className="num warn">{msg}</span> : null}>
      <Async f={f}>{(d) => (
        <div style={{ padding: 8 }}>
          <div className="dim" style={{ marginBottom: 6 }}>Changes to protection settings ask for your password and invalidate the preflight. Everything else is set in <span className="num">.env</span> and needs a restart. Secrets are never shown here.</div>
          <table className="t"><thead><tr><th className="l">Setting</th><th className="l">Value</th><th className="l">Kind</th></tr></thead><tbody>
            {Object.entries(d.editable).map(([k, v]: [string, any]) => (
              <tr key={k}><td className="l">{k}</td><td className="l">{d.choices[k] ? <select value={draft[k] ?? String(v.value)} onChange={(e) => setDraft({ ...draft, [k]: e.target.value })}>{d.choices[k].map((c: string) => <option key={c}>{c}</option>)}</select>
                : <input value={draft[k] ?? String(v.value)} onChange={(e) => setDraft({ ...draft, [k]: e.target.value })} style={{ width: 160 }} aria-label={k} />}</td><td className="l dim">{v.protection ? "protection" : "operational"}</td></tr>))}</tbody></table>
          <button className="btn primary" style={{ marginTop: 6 }} disabled={!Object.keys(draft).length} onClick={async () => { await post("/api/settings", { changes: draft }, "Saved."); setDraft({}); }}>Save changes</button>
          <div className="lbl" style={{ marginTop: 10 }}>Differences from the defaults in .env</div>
          <table className="t"><tbody>{Object.entries(d.overrides).map(([k, v]) => <tr key={k}><td className="l">{k}</td><td className="l num">{String(v)}</td></tr>)}</tbody></table>
        </div>)}</Async>
    </Panel></Page>;
}
export { Empty };
