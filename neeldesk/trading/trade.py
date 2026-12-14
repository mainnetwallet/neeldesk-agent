"""Persisted record of one plan in one book."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal

from ..domain import ACTIVE_STATES, ARMED, LONG, NONE, TradePlan
from ..util import D
from .base import BUY, SELL


@dataclass
class Trade:
    id: str
    plan_id: str
    decision_id: str
    book: str
    symbol: str
    direction: str
    setup: str
    plan: dict
    state: str = ARMED
    protection: str = NONE
    created_ms: int = 0
    opened_ms: int = 0
    closed_ms: int = 0
    reason: str = ""
    note: str = ""
    seq: int = 0
    entry_cids: list = field(default_factory=list)
    pending_entry: str = ""
    order_filled: dict = field(default_factory=dict)  # entry cid -> [qty, avg price]
    fills: list = field(default_factory=list)
    stop_price: str = "0"
    stop_cid: str = ""
    stop_qty: str = "0"
    pending_stop: str = ""
    pending_stop_key: str = ""
    planned_tps: list = field(default_factory=list)  # [price, qty]
    tps: list = field(default_factory=list)          # {price, qty, cid, status}
    best: str = "0"
    bars: int = 0
    last_bar_ms: int = 0
    initial_risk: str = "0"
    margin: str = "0"
    leverage: int = 1
    reservation_id: str = ""
    entry_qty: str = "0"
    entry_avg: str = "0"
    exit_qty: str = "0"
    exit_avg: str = "0"
    open_qty: str = "0"
    realized: str = "0"
    fees: str = "0"
    funding: str = "0"
    net: str = "0"
    net_pess: str = "0"
    net_opt: str = "0"
    r: float = 0.0
    missing: int = 0

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def sign(self) -> int:
        return 1 if self.direction == LONG else -1

    @property
    def entry_side(self) -> str:
        return BUY if self.direction == LONG else SELL

    @property
    def exit_side(self) -> str:
        return SELL if self.direction == LONG else BUY

    @property
    def qty(self) -> Decimal:
        return D(self.open_qty)

    @property
    def trade_plan(self) -> TradePlan:
        return TradePlan(**self.plan)

    def to_doc(self) -> dict:
        return {**asdict(self), "active": self.active}

    @classmethod
    def from_doc(cls, doc: dict) -> "Trade":
        return cls(**{k: v for k, v in doc.items() if k != "active"})

    def recompute(self) -> None:
        """Rebuild quantities and PnL from fills. Idempotent: safe after duplicate events and restarts."""
        rows = [dict(f) for f in self.fills]
        for cid, (qty, price) in self.order_filled.items():
            seen = sum((D(f["qty"]) for f in rows if f["cid"] == cid), Decimal(0))
            if D(qty) > seen:  # the order reports more than the trade list shows yet
                rows.append({"cid": cid, "side": self.entry_side, "qty": str(D(qty) - seen), "price": price,
                             "fee": "0", "ts": self.opened_ms or self.created_ms, "opt": price, "pess": price})
        rows.sort(key=lambda f: (f["ts"], f["side"] != self.entry_side))
        held = avg = realized = fees = in_qty = in_value = out_qty = out_value = Decimal(0)
        d_opt = d_pess = Decimal(0)
        for f in rows:
            qty, price = D(f["qty"]), D(f["price"])
            fees += D(f["fee"])
            flow = 1 if f["side"] == "BUY" else -1
            d_opt += (price - D(f.get("opt") or price)) * qty * flow
            d_pess += (price - D(f.get("pess") or price)) * qty * flow
            if f["side"] == self.entry_side:
                avg = (avg * held + price * qty) / (held + qty)
                held += qty
                in_qty += qty
                in_value += price * qty
            else:
                qty = min(qty, held)
                realized += (price - avg) * qty * self.sign
                held -= qty
                out_qty += qty
                out_value += price * qty
        funding = D(self.funding)
        net = realized - fees - funding
        self.open_qty, self.entry_qty, self.exit_qty = str(held), str(in_qty), str(out_qty)
        self.entry_avg = str(avg if held else (in_value / in_qty if in_qty else Decimal(0)))
        self.exit_avg = str(out_value / out_qty if out_qty else Decimal(0))
        self.realized, self.fees, self.net = str(realized), str(fees), str(net)
        self.net_opt, self.net_pess = str(net + d_opt), str(net + d_pess)
