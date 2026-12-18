import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, ApiError, setCsrf } from "./api";
import type { Book, Snapshot } from "./types";

export interface Ctx {
  snap: Snapshot | null; connected: boolean; lastMsg: number; error: string; now: number;
  book: Book; setBook: (b: Book) => void; tz: string; symbol: string; setSymbol: (s: string) => void;
  theme: "dark" | "light"; toggleTheme: () => void;
  guarded: <T>(fn: () => Promise<T>) => Promise<T | undefined>;
  reauthOpen: boolean; closeReauth: (ok: boolean) => void;
  logout: () => void;
}
const C = createContext<Ctx>(null as unknown as Ctx);
export const useStore = () => useContext(C);

export type AuthState = { configured: boolean; authenticated: boolean; csrf: string | null; locked_s: number } | null;

export function useAuth() {
  const [state, setState] = useState<AuthState>(null);
  const refresh = useCallback(async () => {
    const s = await api("/api/auth/state");
    if (s.csrf) setCsrf(s.csrf);
    setState(s);
  }, []);
  useEffect(() => { refresh().catch(() => setState({ configured: true, authenticated: false, csrf: null, locked_s: 0 })); }, [refresh]);
  return { state, refresh };
}

export function Provider({ children, onLogout }: { children: ReactNode; onLogout: () => void }) {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [connected, setConnected] = useState(false);
  const [lastMsg, setLastMsg] = useState(0);
  const [error, setError] = useState("");
  const [now, setNow] = useState(Date.now());
  const [book, setBookState] = useState<Book>(() => (localStorage.getItem("nd.book") as Book) || "PAPER");
  const [theme, setTheme] = useState<"dark" | "light">(() => (localStorage.getItem("nd.theme") as "dark" | "light") || "dark");
  const [reauthOpen, setReauthOpen] = useState(false);
  const resolver = useRef<((ok: boolean) => void) | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const [symbol, setSymbolState] = useState(() => localStorage.getItem("nd.symbol") || "BTCUSDT");
  const symbolRef = useRef(symbol);

  useEffect(() => { document.documentElement.dataset.theme = theme; localStorage.setItem("nd.theme", theme); }, [theme]);
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);

  useEffect(() => {
    let ws: WebSocket | null = null; let timer: ReturnType<typeof setTimeout>; let stop = false;
    const open = () => {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      ws = new WebSocket(`${proto}://${location.host}/ws`);
      wsRef.current = ws;
      ws.onopen = () => { setConnected(true); setError(""); ws?.send(JSON.stringify({ symbol: symbolRef.current })); };
      ws.onmessage = (e) => {
        const data = JSON.parse(e.data);
        if (data.error) { setError(data.error); return; }
        setSnap(data); setLastMsg(Date.now()); setError("");
      };
      ws.onclose = (e) => {
        setConnected(false);
        if (e.code === 4401) { onLogout(); return; }
        if (!stop) timer = setTimeout(open, 2000);
      };
      ws.onerror = () => ws?.close();
    };
    // first paint without waiting for the socket
    api<Snapshot>("/api/snapshot").then((s) => { setSnap(s); setLastMsg(Date.now()); }).catch((e) => {
      if (e instanceof ApiError && e.status === 401) onLogout(); else setError(String(e.message ?? e));
    });
    open();
    return () => { stop = true; clearTimeout(timer); ws?.close(); };
  }, [onLogout]);

  /** Runs an action; if the server wants a fresh password, asks for it once and retries. */
  const guarded = useCallback(async <T,>(fn: () => Promise<T>) => {
    try { return await fn(); } catch (e) {
      if (e instanceof ApiError && e.status === 428) {
        const ok = await new Promise<boolean>((res) => { resolver.current = res; setReauthOpen(true); });
        if (ok) return await fn();
        return undefined;
      }
      throw e;
    }
  }, []);
  const closeReauth = useCallback((ok: boolean) => { setReauthOpen(false); resolver.current?.(ok); resolver.current = null; }, []);
  const setSymbol = useCallback((sym: string) => {
    symbolRef.current = sym; setSymbolState(sym); localStorage.setItem("nd.symbol", sym);
    if (wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send(JSON.stringify({ symbol: sym }));
  }, []);
  const setBook = useCallback((b: Book) => { setBookState(b); localStorage.setItem("nd.book", b); }, []);
  const logout = useCallback(() => { api("/api/auth/logout", { method: "POST" }).finally(onLogout); }, [onLogout]);

  const value = useMemo<Ctx>(() => ({
    snap, connected, lastMsg, error, now, book, setBook, symbol, setSymbol, tz: snap?.status.tz ?? "Asia/Dhaka", theme,
    toggleTheme: () => setTheme((t) => (t === "dark" ? "light" : "dark")), guarded, reauthOpen, closeReauth, logout,
  }), [snap, connected, lastMsg, error, now, book, setBook, symbol, setSymbol, theme, guarded, reauthOpen, closeReauth, logout]);
  return <C.Provider value={value}>{children}</C.Provider>;
}

/** Seconds since the last push, or since the data it carries was made. */
export function useFeedAge(): number | null {
  const { snap, lastMsg, now, connected } = useStore();
  if (!snap) return null;
  const push = (now - lastMsg) / 1000;
  const data = snap.status.feed_age_s;
  if (data == null) return Math.max(push, 999); // no market data at all is stale, not fresh
  if (!connected && push > 5) return push;
  return Math.max(push > 5 ? push : 0, data);
}
