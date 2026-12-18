import { useState } from "react";
import { api, ApiError } from "../api";
import { fixed, NA, signed } from "../format";
import { useStore } from "../store";
import { Loading, Modal, useFetch } from "./ui";

export function Login({ configured, lockedS, onDone }: { configured: boolean; lockedS: number; onDone: () => void }) {
  const [user, setUser] = useState("admin");
  const [password, setPassword] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault(); setBusy(true); setErr("");
    try { await api("/api/auth/login", { body: { user, password } }); onDone(); }
    catch (x) { setErr((x as ApiError).message); } finally { setBusy(false); }
  };
  return (
    <div style={{ minHeight: "100%", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}>
      <form onSubmit={submit} className="panel" style={{ width: 340, padding: 20, gap: 12 }} aria-label="Log in">
        <div style={{ fontFamily: "JetBrains Mono", fontWeight: 600, letterSpacing: ".18em", fontSize: 18, color: "var(--accent)" }}>NEELDESK</div>
        {!configured && <div className="warn" role="alert">No dashboard password is set. Run <span className="num">neeldesk set-password</span> on the server, then restart.</div>}
        {lockedS > 0 && <div className="down" role="alert">Too many attempts. Try again in {Math.ceil(lockedS / 60)} min.</div>}
        <label className="lbl">User<input style={{ width: "100%", display: "block", marginTop: 4 }} value={user} onChange={(e) => setUser(e.target.value)} autoComplete="username" /></label>
        <label className="lbl">Password<input style={{ width: "100%", display: "block", marginTop: 4 }} type="password" value={password}
          onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" autoFocus /></label>
        {err && <div className="down" role="alert">{err}</div>}
        <button className="btn primary" disabled={busy || !password}>Log in</button>
      </form>
    </div>
  );
}

export function PasswordPrompt({ title, text, onSubmit, onCancel }: { title: string; text: string; onSubmit: (pw: string) => Promise<void>; onCancel: () => void }) {
  const [pw, setPw] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <Modal title={title} onClose={onCancel}>
      <form onSubmit={async (e) => { e.preventDefault(); setBusy(true); setErr(""); try { await onSubmit(pw); } catch (x) { setErr((x as Error).message); setBusy(false); } }}>
        <p style={{ margin: "0 0 8px" }}>{text}</p>
        <input type="password" autoFocus value={pw} onChange={(e) => setPw(e.target.value)} style={{ width: "100%" }} autoComplete="current-password" aria-label="Password" />
        {err && <div className="down" role="alert" style={{ marginTop: 6 }}>{err}</div>}
        <div style={{ display: "flex", gap: 8, marginTop: 12, justifyContent: "flex-end" }}>
          <button type="button" className="btn" onClick={onCancel}>Cancel</button>
          <button className="btn primary" disabled={busy || !pw}>Confirm</button>
        </div>
      </form>
    </Modal>
  );
}

export function ReauthModal() {
  const { reauthOpen, closeReauth } = useStore();
  if (!reauthOpen) return null;
  return <PasswordPrompt title="Confirm it is you" text="This change needs your password again."
    onCancel={() => closeReauth(false)}
    onSubmit={async (pw) => { await api("/api/auth/reauth", { body: { password: pw } }); closeReauth(true); }} />;
}

export function LiveDialog({ onClose }: { onClose: () => void }) {
  const { snap } = useStore();
  const ev = useFetch(() => api("/api/live-evidence"), []);
  const [ack, setAck] = useState(false);
  const [pw, setPw] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const data = ev.data;
  const blocker = snap?.status.live_blocker || data?.blocker || "";
  const go = async (e: React.FormEvent) => {
    e.preventDefault(); setBusy(true); setErr("");
    try {
      await api("/api/auth/reauth", { body: { password: pw } });
      await api("/api/switch", { body: { book: "LIVE", on: true, ack: data.ack } });
      onClose();
    } catch (x) { setErr((x as Error).message); setBusy(false); }
  };
  return (
    <Modal title="Turn LIVE trading on" onClose={onClose}>
      <div role="alert" style={{ border: "1px solid var(--live)", padding: 10, marginBottom: 10 }}>
        <b className="down">This uses real money.</b> There is no loss limit: the agent can lose your <b>whole LIVE balance</b>.
        Stops reduce risk but do not cap it (gaps, slippage and outages happen).
      </div>
      <div className="lbl" style={{ marginBottom: 4 }}>PAPER evidence so far</div>
      {ev.loading ? <Loading /> : ev.error ? <div className="down">{ev.error}</div> : (
        <table className="t" style={{ marginBottom: 8 }}><tbody>
          <tr><td className="l">Closed PAPER trades</td><td className="num">{data.closed_trades}</td></tr>
          <tr><td className="l">Sample size</td><td className={data.sample_size_ok ? "up" : "warn"}>{data.sample_size_ok ? "at least 30" : "below 30: statistics are not meaningful yet"}</td></tr>
          <tr><td className="l">Expectancy (R per trade)</td><td className="num">{data.expectancy_r == null ? `${NA} (n=${data.closed_trades})` : signed(data.expectancy_r, 2)}</td></tr>
          <tr><td className="l">Net PnL, after fees and funding</td><td className="num">{signed(data.net, 2)} USDT</td></tr>
        </tbody></table>)}
      {blocker && <div className="warn" role="alert" style={{ marginBottom: 8 }}>Cannot be turned on yet: {blocker}</div>}
      <form onSubmit={go}>
        <label style={{ display: "flex", gap: 8, alignItems: "flex-start", marginBottom: 8 }}>
          <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} style={{ minHeight: 0, marginTop: 2 }} />
          <span>I understand there is no loss limit and my whole balance is at risk.</span>
        </label>
        <input type="password" placeholder="Password" value={pw} onChange={(e) => setPw(e.target.value)} style={{ width: "100%" }} aria-label="Password" autoComplete="current-password" />
        {err && <div className="down" role="alert" style={{ marginTop: 6 }}>{err}</div>}
        <div style={{ display: "flex", gap: 8, marginTop: 12, justifyContent: "flex-end" }}>
          <button type="button" className="btn" onClick={onClose}>Cancel</button>
          <button className="btn danger" disabled={!ack || !pw || busy || !!blocker || !data}>Turn LIVE on</button>
        </div>
      </form>
    </Modal>
  );
}

export function KillDialog({ onClose }: { onClose: () => void }) {
  const { snap } = useStore();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState("");
  const active = snap?.status.kill.active;
  const fire = async () => {
    setBusy(true);
    try { const r = await api("/api/kill", { method: "POST" }); setResult(r.status); } catch (x) { setResult((x as Error).message); }
    setBusy(false);
  };
  return (
    <Modal title="Kill switch" onClose={onClose}>
      <p style={{ margin: "0 0 8px" }}>Blocks every new entry, cancels armed plans, turns LIVE off and closes every PAPER and LIVE position until each book is verified flat. It does not wait for the AI.</p>
      {active && <p className="warn">Already active: {snap?.status.kill.status}</p>}
      {result && <p role="status" className={result === "FLAT_VERIFIED" ? "up" : "down"}>Result: {result}</p>}
      <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
        <button className="btn" onClick={onClose}>Close</button>
        <button className="btn danger" onClick={fire} disabled={busy} data-testid="kill-confirm">{busy ? "Closing…" : "Activate kill switch"}</button>
      </div>
    </Modal>
  );
}

export const money = (v: string | undefined) => (v === undefined ? "—" : fixed(v, 2));
