import { useCallback, useEffect, useState } from "react";
import { Nav, Ticker, PAGES, type PageId } from "./components/Shell";
import { TopBar } from "./components/TopBar";
import { Login, ReauthModal } from "./components/dialogs";
import { Provider, useAuth, useStore } from "./store";
import { Desk } from "./pages/Desk";
import { Backtest, Journal, Meetings, Performance, Playbook, Scanner, Settings } from "./pages/Pages";
import { Loading } from "./components/ui";

const fromHash = (): PageId => { const h = location.hash.replace(/^#\//, ""); return (PAGES as readonly string[]).includes(h) ? (h as PageId) : "desk"; };

function Shell() {
  const [page, setPage] = useState<PageId>(fromHash());
  const { error, connected, snap } = useStore();
  useEffect(() => { const h = () => setPage(fromHash()); window.addEventListener("hashchange", h); return () => window.removeEventListener("hashchange", h); }, []);
  const go = (p: PageId) => { location.hash = `#/${p}`; setPage(p); };
  const view = { desk: <Desk />, scanner: <Scanner />, meetings: <Meetings />, journal: <Journal />, performance: <Performance />, playbook: <Playbook />, backtest: <Backtest />, settings: <Settings /> }[page];
  return (
    <div className="shell">
      <TopBar /><Ticker />
      {(error || (!connected && snap)) && <div role="alert" className="warn num" style={{ padding: "2px 10px", background: "var(--panel2)" }} data-testid="conn-error">
        {error ? `Data error: ${error}` : "Live connection lost: reconnecting. Panels show the last values and are greyed when stale."}</div>}
      <div className="shell-row"><Nav page={page} go={go} /><main className="page" data-page={page}>{view}</main></div>
      <ReauthModal />
    </div>
  );
}

export default function App() {
  const { state, refresh } = useAuth();
  const [out, setOut] = useState(false);
  const onLogout = useCallback(() => { setOut(true); refresh(); }, [refresh]);
  if (!state) return <Loading what="Starting" />;
  if (!state.authenticated || out && !state.authenticated) return <Login configured={state.configured} lockedS={state.locked_s} onDone={() => { setOut(false); refresh(); }} />;
  return <Provider onLogout={onLogout}><Shell /></Provider>;
}
