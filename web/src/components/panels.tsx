import { useMemo, useState } from "react";
import { api } from "../api";
import { age as ageOf, clock, fixed, num, pct, price, qty, sign, signed, stat, NA } from "../format";
import { useFeedAge, useStore } from "../store";
import type { Armed, FeedEvent, Meeting, Position } from "../types";
import { Bar, BookChip, Curve, Empty, ErrorBox, Loading, Money, Panel, Spark, useFetch } from "./ui";

/* ---------- depth ladder and tape ---------- */
export function Depth() {
  const { snap, symbol } = useStore();
  const m = snap?.market && snap.market.symbol === symbol ? snap.market : null;
  const ageS = m?.book.age_s ?? null;
  const asks = (m?.book.asks ?? []).slice(0, 10), bids = (m?.book.bids ?? []).slice(0, 10);
  const cum = (rows: string[][]) => { let t = 0; return rows.map((r) => (t += num(r[1]))); };
  const aCum = cum(asks), bCum = cum(bids);
  const max = Math.max(1e-9, aCum[aCum.length - 1] ?? 0, bCum[bCum.length - 1] ?? 0);
  const row = (r: string[], c: number, side: "a" | "b") => (
    <tr key={r[0]} style={{ position: "relative" }}>
      <td className={side === "a" ? "down" : "up"}>{price(r[0])}</td><td>{qty(r[1])}</td>
      <td style={{ position: "relative" }}><span style={{ position: "absolute", right: 0, top: 1, bottom: 1, width: `${(c / max) * 100}%`, background: side === "a" ? "var(--down)" : "var(--up)", opacity: .18 }} />{qty(c)}</td>
    </tr>);
  return (
    <Panel className="p-depth" title={<span>DEPTH <span className="num" style={{ color: "var(--accent)" }}>{symbol}</span></span>} stale={ageS ?? (snap ? 999 : null)}
      right={<span className="num dim">spread {m?.book.spread_bps != null ? `${m.book.spread_bps.toFixed(2)} bps` : "—"}</span>}>
      {!m || (!asks.length && !bids.length) ? <Empty>No order book for {symbol} yet.</Empty> : (
        <table className="t"><thead><tr><th>Price</th><th>Size</th><th>Total</th></tr></thead>
          <tbody>{[...asks].reverse().map((r, i) => row(r, aCum[asks.length - 1 - i], "a"))}
            <tr><td colSpan={3} style={{ textAlign: "center", color: "var(--accent)" }}>{price(m.mark)} · mark</td></tr>
            {bids.map((r, i) => row(r, bCum[i], "b"))}</tbody></table>)}
    </Panel>
  );
}

export function Tape() {
  const { snap, symbol, tz } = useStore();
  const m = snap?.market && snap.market.symbol === symbol ? snap.market : null;
  const rows = [...(m?.tape ?? [])].reverse().slice(0, 40);
  const last = rows[0]?.ts;
  const ageS = last ? (Date.now() - last) / 1000 : null;
  return (
    <Panel className="p-tape" title="TIME & SALES" stale={ageS != null && ageS > 120 ? ageS : null} right={<span className="dim num">live prints</span>}>
      {!rows.length ? <Empty>No trades received for {symbol} yet.</Empty> : (
        <table className="t"><thead><tr><th>Time</th><th>Side</th><th>Size</th><th>Price</th></tr></thead>
          <tbody>{rows.map((r, i) => <tr key={i}><td>{clock(r.ts, tz)}</td><td className={r.side === "BUY" ? "up" : "down"}>{r.side}</td><td>{qty(r.qty)}</td><td>{price(r.price)}</td></tr>)}</tbody></table>)}
    </Panel>
  );
}

/* ---------- strategies ---------- */
export function Strategies() {
  const { snap } = useStore();
  const rows = snap?.strategies ?? [];
  const line = (r: (typeof rows)[number]) => (
    <tr key={r.id}>
      <td className="l"><b>{r.id}</b> <span className="dim">{r.kind === "AI" ? "AI book" : r.kind === "BENCHMARK" ? "benchmark" : "code only"}</span></td>
      <td className="l dim">{r.state}</td><td><Spark values={r.series} /></td>
      <td><Money v={r.net} /></td><td>{r.signals_today}</td><td className="dim">{r.stats.trades}</td>
    </tr>);
  return (
    <Panel className="p-strat" title="STRATEGIES" right={<span className="dim num">AGENT = AI book</span>}>
      {!snap ? <Loading /> : (
        <table className="t"><thead><tr><th>Setup</th><th className="l">State</th><th>Cum. net</th><th>Net</th><th>Sig/day</th><th>n</th></tr></thead>
          <tbody>
            <tr><td colSpan={6} className="l lbl" style={{ background: "var(--panel2)" }}>S1–S4 code-only shadow vs AI book</td></tr>
            {rows.filter((r) => r.id !== "S0").map(line)}
            <tr><td colSpan={6} className="l lbl" style={{ background: "var(--panel2)" }}>S0 benchmark (listed apart)</td></tr>
            {rows.filter((r) => r.id === "S0").map(line)}
          </tbody></table>)}
    </Panel>
  );
}

/* ---------- execution feed ---------- */
const sideOf = (m: string) => (/\b(LONG|BUY)\b/i.test(m) ? "up" : /\b(SHORT|SELL)\b/i.test(m) ? "down" : "");
export function ExecFeed() {
  const { snap, tz, book } = useStore();
  const rows = (snap?.feed ?? []).filter((e) => !e.book || e.book === book || e.level === "CRITICAL").slice(0, 40);
  return (
    <Panel className="p-feed" title="EXECUTION" right={<BookChip book={book} />}>
      {!rows.length ? <Empty>No orders or fills yet.</Empty> : (
        <table className="t"><tbody>{rows.map((e: FeedEvent, i) => (
          <tr key={i}><td className="dim">{clock(e.ts, tz)}</td><td className="l">{e.symbol.replace("USDT", "")}</td>
            <td className={`l ${e.level === "CRITICAL" ? "down" : e.level === "WARNING" ? "warn" : sideOf(e.message)}`} style={{ whiteSpace: "normal" }}>{e.kind}: {e.message}</td></tr>))}</tbody></table>)}
    </Panel>
  );
}

/* ---------- positions, orders, fills, logs ---------- */
export function Positions() {
  const { snap, book, tz, setSymbol } = useStore();
  const feedAge = useFeedAge();
  const [tab, setTab] = useState<"positions" | "orders" | "fills" | "logs">("positions");
  const b = snap?.books[book];
  const tabs = (["positions", "orders", "fills", "logs"] as const).map((t) => (
    <button key={t} className="btn" aria-pressed={tab === t} style={{ padding: "0 6px", minHeight: 18, ...(tab === t ? { borderColor: "var(--accent)", color: "var(--accent)" } : {}) }} onClick={() => setTab(t)}>{t}</button>));
  return (
    <Panel className="p-pos" stale={feedAge} title={<span>POSITIONS <BookChip book={book} /> <span className="dim">net of fees & funding</span></span>} right={<span style={{ display: "flex", gap: 2 }}>{tabs}</span>}>
      {!b ? <Loading /> : !b.available ? <Empty>The {book} book is not configured (no API key).</Empty> : b.account_ok === false ? <ErrorBox>{book} account unreadable: {b.error}</ErrorBox> :
        tab === "positions" ? <PositionTable positions={b.positions ?? []} onPick={setSymbol} totals={b} /> :
        tab === "orders" ? <Orders positions={b.positions ?? []} armed={b.armed ?? []} tz={tz} /> :
        tab === "fills" ? <Fills book={book} tz={tz} /> : <Logs tz={tz} />}
    </Panel>
  );
}

function PositionTable({ positions, onPick, totals }: { positions: Position[]; onPick: (s: string) => void; totals: NonNullable<ReturnType<typeof useStore>["snap"]>["books"]["PAPER"] }) {
  if (!positions.length) return <Empty>No open positions. {totals.armed?.length ? `${totals.armed.length} plan(s) armed.` : "Nothing armed."}</Empty>;
  const margin = positions.reduce((a, p) => a + num(p.notional) / (p.leverage || 1), 0);
  return (
    <>
      <table className="t"><thead><tr><th>Symbol</th><th className="l">Side</th><th>Size</th><th>Entry</th><th>Mark</th><th>uPnL</th><th>Ret</th><th>Exposure</th><th>Stop</th><th>Risk</th><th className="l">Stop state</th></tr></thead>
        <tbody>{positions.map((p) => {
          const atStop = (num(p.stop) - num(p.entry)) * num(p.qty) * (p.direction === "LONG" ? 1 : -1);
          return (<tr key={p.id} onClick={() => onPick(p.symbol)} style={{ cursor: "pointer" }}>
            <td><b>{p.symbol.replace("USDT", "")}</b> <span className="dim">{p.setup}</span></td>
            <td className={`l ${p.direction === "LONG" ? "up" : "down"}`}>{p.direction}</td><td>{qty(p.qty)}</td><td>{price(p.entry)}</td><td>{price(p.mark)}</td>
            <td><Money v={p.upnl} /></td><td className={sign(p.return_pct)}>{signed(p.return_pct, 1)}%</td>
            <td><Bar pct={p.exposure_pct} /> <span className="dim">{p.exposure_pct.toFixed(0)}%</span></td><td>{price(p.stop)}</td>
            <td className="down">{signed(atStop, 2)}</td><td className={`l ${p.protection === "PROTECTED" ? "up" : "down"}`}>{p.protection === "PROTECTED" ? "protected" : p.protection.toLowerCase()}</td></tr>);
        })}</tbody></table>
      <div className="num" style={{ display: "flex", gap: 18, padding: "4px 8px", borderTop: "1px solid var(--line)", flexWrap: "wrap" }}>
        <span className="lbl">unrealised <Money v={totals.totals?.upnl} /></span>
        <span className="lbl">realised today <Money v={totals.realized_today} /></span>
        <span className="lbl">margin used <span style={{ color: "var(--text)" }}>{fixed(margin, 2)}</span></span>
        <span className="lbl">exposure <span style={{ color: "var(--text)" }}>{pct(totals.exposure_pct, 0)}</span> of equity</span>
      </div>
      <div style={{ display: "flex", gap: 6, padding: "2px 8px", flexWrap: "wrap" }}>
        {positions.flatMap((p) => p.recent_fills.map((f) => ({ ...f, s: p.symbol }))).sort((a, b) => b.ts - a.ts).slice(0, 4).map((f, i) => (
          <span key={i} className="chip num"><span className={f.side === "BUY" ? "up" : "down"}>{f.side}</span> {qty(f.qty)} {f.s.replace("USDT", "")} @ {price(f.price)}</span>))}
      </div>
    </>
  );
}

function Orders({ positions, armed, tz }: { positions: Position[]; armed: Armed[]; tz: string }) {
  const rows: { sym: string; kind: string; price: string; qty: string; state: string }[] = [];
  positions.forEach((p) => { rows.push({ sym: p.symbol, kind: "STOP (reduce-only)", price: p.stop, qty: p.qty, state: p.protection });
    p.targets.forEach((t, i) => rows.push({ sym: p.symbol, kind: `TAKE PROFIT ${i + 1}`, price: t.price, qty: t.qty, state: t.status || "OPEN" })); });
  armed.forEach((a) => rows.push({ sym: a.symbol, kind: `ARMED ${a.direction}`, price: a.zone ? `${a.zone[0]}–${a.zone[1]}` : "—", qty: "—", state: clock(a.created_ms, tz, false) }));
  return !rows.length ? <Empty>No working orders.</Empty> : (
    <table className="t"><thead><tr><th>Symbol</th><th className="l">Order</th><th>Price</th><th>Qty</th><th className="l">State</th></tr></thead>
      <tbody>{rows.map((r, i) => <tr key={i}><td>{r.sym}</td><td className="l">{r.kind}</td><td>{/[–]/.test(r.price) ? r.price : price(r.price)}</td><td>{r.qty === "—" ? "—" : qty(r.qty)}</td><td className="l">{r.state}</td></tr>)}</tbody></table>);
}

function Fills({ book, tz }: { book: string; tz: string }) {
  const { data, error, loading } = useFetch<any[]>(() => api(`/api/fills?book=${book}&limit=100`), [book], 4000);
  if (loading && !data) return <Loading />;
  if (error && !data) return <ErrorBox>{error}</ErrorBox>;
  if (!data?.length) return <Empty>No fills yet.</Empty>;
  return <table className="t"><thead><tr><th>Time</th><th>Symbol</th><th className="l">Side</th><th>Qty</th><th>Price</th><th>Fee</th></tr></thead>
    <tbody>{data.map((f, i) => <tr key={i}><td>{clock(f.ts, tz)}</td><td>{f.symbol}</td><td className={`l ${f.side === "BUY" ? "up" : "down"}`}>{f.side}</td><td>{qty(f.qty)}</td><td>{price(f.price)}</td><td>{fixed(f.fee, 4)}</td></tr>)}</tbody></table>;
}

function Logs({ tz }: { tz: string }) {
  const { data, error, loading } = useFetch<any[]>(() => api("/api/logs?limit=150"), [], 4000);
  if (loading && !data) return <Loading />;
  if (error && !data) return <ErrorBox>{error}</ErrorBox>;
  if (!data?.length) return <Empty>No log entries yet.</Empty>;
  return <table className="t"><tbody>{data.map((e, i) => <tr key={i}><td className="dim">{clock(e.ts, tz)}</td><td className={e.level === "CRITICAL" ? "down" : e.level === "WARNING" ? "warn" : "dim"}>{e.level}</td>
    <td className="l">{e.book} {e.symbol}</td><td className="l" style={{ whiteSpace: "normal" }}>{e.kind}: {e.message}</td></tr>)}</tbody></table>;
}

/* ---------- session PnL ---------- */
export function SessionPnl() {
  const { snap, book } = useStore();
  const feedAge = useFeedAge();
  const b = snap?.books[book];
  const s = b?.session;
  const l = b?.ledger;
  return (
    <Panel className="p-session" stale={feedAge} title={<span>SESSION PNL <BookChip book={book} /></span>} right={<span className="dim num">UTC day · net of fees & funding</span>}>
      {!b ? <Loading /> : !b.available ? <Empty>The {book} book is not configured.</Empty> : (
        <div style={{ padding: "4px 10px", display: "flex", flexDirection: "column", gap: 4 }}>
          <div style={{ display: "flex", alignItems: "baseline", gap: 14, flexWrap: "wrap" }}>
            <span className={`num ${sign(b.day_pnl)}`} style={{ fontSize: 32, fontWeight: 600, lineHeight: "36px" }} data-testid="day-pnl">{signed(b.day_pnl, 2)}</span>
            <span className="dim">USDT</span>
            <span className="lbl">drawdown <span className="num" style={{ color: "var(--text)" }}>{pct(b.drawdown_pct, 2)}</span></span>
          </div>
          <div className="num dim" style={{ fontSize: 11 }}>realised today <Money v={b.realized_today} /> · unrealised <Money v={b.unrealized} /> <span>(shown apart; never summed with the other book)</span></div>
          <Curve points={b.curve ?? []} height={54} />
          <div style={{ display: "grid", gridTemplateColumns: "repeat(3,1fr)", gap: 4 }}>
            <Cell label="Win rate" v={s ? stat(s.win_rate, s.trades, 1) : NA} />
            <Cell label="Trades" v={String(s?.trades ?? 0)} />
            <Cell label="Profit factor" v={s ? stat(s.profit_factor, s.trades, 2) : NA} />
          </div>
          {book === "PAPER" && s?.net_pess !== undefined && <div className="num dim" style={{ fontSize: 11 }}>fill model today: pessimistic <Money v={s.net_pess} /> · optimistic <Money v={s.net_opt} /></div>}
          {l && (
            <div className="num" style={{ fontSize: 11, borderTop: "1px solid var(--line)", paddingTop: 3 }} data-testid="ledger">
              <span className="lbl">reconciliation vs exchange</span>: baseline {fixed(l.baseline, 2)} + realised {signed(l.realized, 2)} + fees {signed(l.fees, 2)} + funding {signed(l.funding, 2)} + unrealised {signed(l.unrealized, 2)}
              {num(l.transfers) !== 0 ? ` + transfers ${signed(l.transfers, 2)}` : ""} = {fixed(l.expected_equity, 2)} · exchange {fixed(l.exchange_equity, 2)}
              {l.flag ? <b className="down"> · DIFFERENCE {signed(l.difference, 2)} USDT</b> : <span className="up"> · matches</span>}
            </div>)}
        </div>)}
    </Panel>
  );
}
const Cell = ({ label, v }: { label: string; v: string }) => <div style={{ border: "1px solid var(--line)", padding: "2px 6px" }}><div className="lbl">{label}</div><div className="num">{v}</div></div>;

/* ---------- meeting, votes, armed plans ---------- */
const AGENTS: Record<string, string> = { head: "Head Trader", critic: "Critic", technical: "Technical", orderflow: "Order flow", derivatives: "Derivatives", news: "News", exposure: "Exposure", history: "History", bull: "Bull", bear: "Bear" };
function summarize(c: any): string {
  if (c == null) return "";
  if (typeof c === "string") return c;
  if (c.vote) return `${c.vote} · confidence ${num(c.confidence).toFixed(2)}${c.changed_from_first_view ? " · changed its mind" : ""}${c.why ? " — " + c.why : ""}`;
  if (c.plan !== undefined && c.reasoning) return `${c.reasoning}${c.plan ? "" : " → no plan"}`;
  const text = c.argument ?? c.summary ?? c.reasoning ?? c.premortem ?? c.what_happened ?? (c.answers ? c.answers.join(" · ") : "");
  return text || JSON.stringify(c).slice(0, 400);
}

export function MeetingPanel() {
  const { snap, tz } = useStore();
  const m: Meeting | null = snap?.meeting ?? null;
  return (
    <Panel className="p-meeting" title="MEETING" right={m ? <span className="num"><span className={m.status === "RUNNING" ? "warn" : m.status === "PLAN" ? "up" : "dim"}>{m.status}</span> · {m.symbol}</span> : null}>
      {!snap ? <Loading /> : !m ? <Empty>No meeting yet. A meeting starts when a setup fires or the scanner nominates a candidate.</Empty> : (
        <div style={{ padding: "2px 8px" }}>
          <div className="dim num" style={{ fontSize: 11 }}>{clock(m.ts, tz)} · {m.setup} · {m.books.join("+")} · {m.outcome || "in progress"}</div>
          {m.transcript.slice(-14).map((t, i) => (
            <div key={i} style={{ borderTop: "1px solid var(--line)", padding: "2px 0" }}>
              <span className="lbl" style={{ color: "var(--accent)" }}>{AGENTS[t.agent] ?? t.agent}</span> <span className="lbl">{t.stage}</span>
              <div style={{ fontSize: 12, wordBreak: "break-word" }}>{summarize(t.content).slice(0, 360)}</div>
            </div>))}
        </div>)}
    </Panel>
  );
}

export function Votes() {
  const { snap } = useStore();
  const m = snap?.meeting;
  const votes = m?.votes ?? {};
  const keys = Object.keys(votes);
  const vetoed = m?.status === "VETO";
  const critic = m?.transcript.filter((t) => t.agent === "critic").slice(-1)[0]?.content;
  return (
    <Panel className="p-votes" title="VOTES & VETO" right={vetoed ? <span className="down num">VETO</span> : null}>
      {!m ? <Empty>No votes yet.</Empty> : !keys.length ? <Empty>{m.status === "RUNNING" ? "Votes are not in yet." : "This meeting reached no vote."}</Empty> : (
        <table className="t"><thead><tr><th>Agent</th><th className="l">Vote</th><th>Conf.</th><th className="l">Changed</th></tr></thead>
          <tbody>{keys.map((k) => { const v = votes[k]; return (
            <tr key={k}><td>{AGENTS[k] ?? k}</td><td className={`l ${v.vote === "LONG" ? "up" : v.vote === "SHORT" ? "down" : "dim"}`}>{v.vote}</td>
              <td>{num(v.confidence).toFixed(2)}</td><td className="l dim">{v.changed_from_first_view ? "yes" : "no"}</td></tr>); })}</tbody></table>)}
      {critic && <div style={{ padding: "2px 8px", fontSize: 11 }} className={critic.veto ? "down" : "dim"}>Critic: {critic.veto ? `VETO — ${(critic.reasons ?? []).join("; ")}` : "no veto"}</div>}
    </Panel>
  );
}

export function ArmedPlans() {
  const { snap, book, tz } = useStore();
  const feedAge = useFeedAge();
  const b = snap?.books[book];
  const armed = b?.armed ?? [];
  const lossAtStop = (b?.positions ?? []).reduce((a, p) => a + (num(p.stop) - num(p.entry)) * num(p.qty) * (p.direction === "LONG" ? 1 : -1), 0);
  return (
    <Panel className="p-armed" stale={feedAge} title={<span>ARMED PLANS & EXPOSURE <BookChip book={book} /></span>}>
      {!b ? <Loading /> : (
        <>
          <div className="num" style={{ padding: "2px 8px", fontSize: 11 }}>exposure {pct(b.exposure_pct, 0)} of equity · loss if every stop hits <span className="down">{signed(lossAtStop, 2)}</span> (before slippage)</div>
          {!armed.length ? <Empty>No armed plans.</Empty> : (
            <table className="t"><thead><tr><th>Symbol</th><th className="l">Side</th><th>Zone</th><th className="l">Armed</th></tr></thead>
              <tbody>{armed.map((a) => <tr key={a.id}><td>{a.symbol}</td><td className={`l ${a.direction === "LONG" ? "up" : "down"}`}>{a.direction}</td>
                <td>{a.zone ? `${a.zone[0]}–${a.zone[1]}` : "—"}</td><td className="l dim">{clock(a.created_ms, tz, false)} {ageOf(a.created_ms)}</td></tr>)}</tbody></table>)}
        </>)}
    </Panel>
  );
}
export { useFeedAge, useMemo };
