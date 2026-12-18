import { useMemo } from "react";
import { ChartPanel } from "../components/ChartPanel";
import { ArmedPlans, Depth, ExecFeed, MeetingPanel, Positions, SessionPnl, Strategies, Tape, Votes } from "../components/panels";
import { useStore } from "../store";
import { Loading } from "../components/ui";

export function Desk() {
  const { snap, book } = useStore();
  const symbols = useMemo(() => [...(snap?.books[book].positions ?? []).map((p) => p.symbol), ...(snap?.ticker ?? []).map((t) => t.symbol)], [snap, book]);
  if (!snap) return <Loading what="Connecting to NEELDESK" />;
  return (
    <div className="desk" data-testid="desk">
      <ChartPanel symbols={symbols} />
      <Depth /><Tape /><SessionPnl /><MeetingPanel /><Positions /><ExecFeed /><Strategies /><Votes /><ArmedPlans />
    </div>
  );
}
