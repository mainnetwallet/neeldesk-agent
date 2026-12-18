import { ColorType, CrosshairMode, createChart, LineStyle, type IChartApi, type IPriceLine, type ISeriesApi, type UTCTimestamp } from "lightweight-charts";
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { fixed, num, pct, price, sign, signed } from "../format";
import { useFeedAge, useStore } from "../store";
import type { SymbolView } from "../types";
import { Empty, Money, Panel } from "./ui";

const css = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";

export function ChartPanel({ symbols }: { symbols: string[] }) {
  const { snap, book, theme, symbol, setSymbol } = useStore();
  const age = useFeedAge();
  const [tf, setTf] = useState("15m");
  const [view, setView] = useState<SymbolView | null>(null);
  const [err, setErr] = useState("");
  const host = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<{ c: ISeriesApi<"Candlestick">; v: ISeriesApi<"Histogram">; e20: ISeriesApi<"Line">; e50: ISeriesApi<"Line">; vw: ISeriesApi<"Line"> } | null>(null);
  const lines = useRef<IPriceLine[]>([]);

  useEffect(() => {
    let alive = true;
    const load = () => api<SymbolView>(`/api/symbol/${symbol}?tf=${tf}`).then((v) => { if (alive) { setView(v); setErr(""); } })
      .catch((e) => alive && setErr(e.message));
    load(); const t = setInterval(load, 2000);
    return () => { alive = false; clearInterval(t); };
  }, [symbol, tf]);

  useEffect(() => {
    if (!host.current) return;
    const ch = createChart(host.current, {
      autoSize: true, layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: css("--dim"), fontFamily: "JetBrains Mono", fontSize: 11 },
      grid: { vertLines: { color: css("--line") }, horzLines: { color: css("--line") } },
      crosshair: { mode: CrosshairMode.Normal }, rightPriceScale: { borderColor: css("--line") },
      timeScale: { borderColor: css("--line"), timeVisible: true, secondsVisible: false },
    });
    const c = ch.addCandlestickSeries({ upColor: css("--up"), downColor: css("--down"), borderVisible: false, wickUpColor: css("--up"), wickDownColor: css("--down") });
    const v = ch.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "vol", color: css("--line") });
    ch.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    const e20 = ch.addLineSeries({ color: css("--accent"), lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    const e50 = ch.addLineSeries({ color: css("--warn"), lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    const vw = ch.addLineSeries({ color: css("--dim"), lineWidth: 1, lineStyle: LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
    chart.current = ch; series.current = { c, v, e20, e50, vw };
    return () => { ch.remove(); chart.current = null; series.current = null; lines.current = []; };
  }, [theme]);

  const pos = snap?.books[book].positions?.find((p) => p.symbol === symbol);
  const armed = snap?.books[book].armed?.filter((a) => a.symbol === symbol) ?? [];

  useEffect(() => {
    const s = series.current;
    if (!s || !view) return;
    const t = (ms: number) => Math.floor(ms / 1000) as UTCTimestamp;
    s.c.setData(view.candles.map((k) => ({ time: t(k[0]), open: k[1], high: k[2], low: k[3], close: k[4] })));
    s.v.setData(view.candles.map((k) => ({ time: t(k[0]), value: k[5], color: k[4] >= k[1] ? css("--up") + "55" : css("--down") + "55" })));
    s.e20.setData(view.ema20.map(([a, b]) => ({ time: t(a), value: b })));
    s.e50.setData(view.ema50.map(([a, b]) => ({ time: t(a), value: b })));
    s.vw.setData(view.vwap.map(([a, b]) => ({ time: t(a), value: b })));
    const step = view.candles.length > 1 ? view.candles[1][0] - view.candles[0][0] : 60_000;
    const bar = (ms: number) => { const first = view.candles[0]?.[0] ?? 0; return t(first + Math.floor((ms - first) / step) * step); };
    const marks = view.markers.filter((m) => m.book === book && view.candles.length && m.ts >= view.candles[0][0]).map((m) => ({
      time: bar(m.ts), position: (m.kind === "entry") === (m.direction === "LONG") ? ("belowBar" as const) : ("aboveBar" as const),
      shape: (m.kind === "entry") === (m.direction === "LONG") ? ("arrowUp" as const) : ("arrowDown" as const),
      color: m.kind === "entry" ? css("--accent") : num(m.net) >= 0 ? css("--up") : css("--down"),
      text: view.markers.length > 8 ? "" : m.kind === "entry" ? `${m.direction === "LONG" ? "buy" : "sell"} ${price(m.price)}` : `exit ${signed(m.net, 2)}`,
    })).sort((a, b) => (a.time as number) - (b.time as number));
    s.c.setMarkers(marks);
    for (const l of lines.current) s.c.removePriceLine(l);
    lines.current = [];
    const add = (p: string | number | undefined, title: string, color: string, style = LineStyle.Dashed) => {
      const n = num(p as string); if (!Number.isNaN(n) && n > 0) lines.current.push(s.c.createPriceLine({ price: n, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title }));
    };
    if (pos) { add(pos.entry, "entry", css("--accent"), LineStyle.Solid); add(pos.stop, "stop", css("--down")); pos.targets.forEach((x, i) => add(x.price, `tp${i + 1}`, css("--up"))); }
    armed.forEach((a) => { if (a.zone) { add(a.zone[0], "zone", css("--warn"), LineStyle.Dotted); add(a.zone[1], "zone", css("--warn"), LineStyle.Dotted); } });
  }, [view, book, pos?.entry, pos?.stop, armed.length, theme]);

  // the headline: the selected trade if there is one, otherwise the day
  const b = snap?.books[book];
  const headline = pos ? { label: `${pos.direction} ${pos.symbol} open, unrealised`, value: pos.upnl } : { label: `${book} day, net`, value: b?.day_pnl };
  const chips = useMemo(() => Array.from(new Set(symbols)).slice(0, 8), [symbols]);

  return (
    <Panel className="p-chart" title={<span>CHART <span className="num" style={{ color: "var(--accent)" }}>{symbol}</span> <span className="dim">{view?.regime ? `· regime ${view.regime}` : ""}</span></span>} stale={age}
      right={<span style={{ display: "flex", gap: 2 }}>{["1m", "5m", "15m", "1h", "4h", "1d"].map((x) => (
        <button key={x} className="btn" style={{ padding: "0 5px", minHeight: 18, ...(x === tf ? { borderColor: "var(--accent)", color: "var(--accent)" } : {}) }} onClick={() => setTf(x)} aria-pressed={x === tf}>{x}</button>))}</span>}>
      <div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
        <div style={{ display: "flex", gap: 2, padding: "2px 6px", flexWrap: "wrap", borderBottom: "1px solid var(--line)" }}>
          {chips.map((s) => <button key={s} className="btn" style={{ padding: "0 6px", minHeight: 18, ...(s === symbol ? { borderColor: "var(--accent)" } : { opacity: .7 }) }} onClick={() => setSymbol(s)}>{s.replace("USDT", "")}</button>)}
          <span className="num dim" style={{ marginLeft: "auto" }}>mark {price(view?.mark)} · funding {view?.funding?.rate != null ? pct(num(view.funding.rate) * 100, 4) : "—"}</span>
        </div>
        <div style={{ position: "relative", flex: 1, minHeight: 0 }}>
          <div ref={host} style={{ position: "absolute", inset: 0 }} data-testid="chart" />
          <div style={{ position: "absolute", left: 10, top: 6, pointerEvents: "none", zIndex: 2 }} data-testid="headline">
            <div className="lbl">{headline.label} · {book} · after fees and funding</div>
            <div className={`num ${sign(headline.value)}`} style={{ fontSize: 30, fontWeight: 600, lineHeight: "34px" }}>{b?.available ? signed(headline.value, 2) : "—"}<span className="dim" style={{ fontSize: 12 }}> USDT</span></div>
            <div className="num dim" style={{ fontSize: 11 }}>drawdown {pct(b?.drawdown_pct, 2)} · day <Money v={b?.day_pnl} /></div>
          </div>
          {err && <div className="down num" style={{ position: "absolute", right: 8, top: 6, fontSize: 11 }}>{err}</div>}
          {!view && !err && <Empty>Loading chart…</Empty>}
          {view && !view.candles.length && <Empty>No candles for {symbol} yet.</Empty>}
        </div>
      </div>
    </Panel>
  );
}
export { fixed };
