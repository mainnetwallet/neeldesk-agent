export type Book = "PAPER" | "LIVE";

export interface Position {
  id: string; symbol: string; direction: "LONG" | "SHORT"; setup: string; state: string; protection: string;
  qty: string; entry: string; mark: string | null; stop: string; targets: { price: string; qty: string; status: string }[];
  upnl: string; realized: string; fees: string; funding: string; return_pct: number; notional: string;
  exposure_pct: number; leverage: number; opened_ms: number; bars: number;
  recent_fills: { ts: number; side: string; qty: string; price: string }[];
}
export interface Armed { id: string; symbol: string; direction: string; setup: string; state: string; zone: number[] | null;
  created_ms: number; reason: string; note: string; expires_ms: number | null; }
export interface Session { trades: number; net: string; win_rate: number | null; profit_factor: number | null; min_sample: number;
  net_pess?: string; net_opt?: string; }
export interface Ledger { since: number; baseline: string; realized: string; fees: string; funding: string; transfers: string; other: string;
  unrealized: string; expected_equity: string; exchange_equity: string; difference: string; other_assets: string[]; flag: boolean; }
export interface BookState {
  book: Book; available: boolean; account_ok?: boolean; error?: string; basis?: string;
  equity?: string; wallet?: string | null; available_balance?: string | null; unrealized?: string; realized_today?: string;
  day_pnl?: string; drawdown_pct?: number; max_drawdown_pct?: number; curve?: [number, string][];
  positions?: Position[]; armed?: Armed[]; exposure_pct?: number; totals?: { upnl: string; notional: string };
  session?: Session; all_protected?: boolean; foreign?: string[]; foreign_instance?: boolean; reconciled?: boolean;
  fill_model?: Record<string, string | number>; ledger?: Ledger;
}
export interface Strategy { id: string; kind: string; state: string; net: string; series: number[]; signals_today: number;
  stats: { trades: number; win_rate: number | null; profit_factor: number | null; expectancy_r: number | null }; }
export interface FeedEvent { ts: number; level: string; kind: string; book: string; symbol: string; message: string; }
export interface Meeting { decision_id: string; ts: number; symbol: string; setup: string; status: string; outcome: string;
  books: string[]; votes: Record<string, any>; pre_votes?: Record<string, any>; plan: any; usage?: any;
  transcript: { ts: number; agent: string; stage: string; content: any }[]; ended_ms?: number; }
export interface Status {
  ts: number; env: string; tz: string; instance: string; feed_connected: boolean; feed_age_s: number | null;
  latency_ms: number; clock_offset_ms: number; user_stream: boolean; banned_until: number; used_weight: number;
  switches: { paper: boolean; live: boolean; mode: string; paused: boolean };
  kill: { active: boolean; status: string; source?: string; ts?: number };
  live_blocker: string; preflight: { passed?: boolean; ts?: number; problem: string };
  ai: { configured: boolean; usage: { calls: number; input_tokens: number; output_tokens: number; cost_usd: string }; model: string };
  allow_live: boolean; has_keys: boolean; version: string;
}
export interface Snapshot {
  status: Status; ticker: { symbol: string; price: string; change_pct: number }[];
  books: Record<Book, BookState>; strategies: Strategy[]; feed: FeedEvent[]; meeting: Meeting | null; universe: string[];
  market?: MarketPush | null;
}
export interface SymbolView {
  symbol: string; tf: string; candles: number[][]; ema20: [number, number][]; ema50: [number, number][]; vwap: [number, number][];
  book: { bids: string[][]; asks: string[][]; spread_bps: number | null; age_s: number | null };
  regime?: string; tape: { ts: number; side: string; price: string; qty: string }[]; mark: string | null; funding: any; tfs: string[];
  markers: { ts: number; kind: "entry" | "exit"; book: string; direction: string; price: string; net?: string }[];
}

export interface MarketPush {
  symbol: string; mark: string | null; funding: { rate: string; next_time: number } | null;
  book: { bids: string[][]; asks: string[][]; spread_bps: number | null; age_s: number | null };
  tape: { ts: number; side: string; price: string; qty: string }[];
}
