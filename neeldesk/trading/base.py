"""Executor interface shared by PAPER and LIVE, plus client order IDs."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..util import short_hash

PREFIX = "ND-"
BUY, SELL = "BUY", "SELL"
STOP_MARKET, TAKE_PROFIT_MARKET = "STOP_MARKET", "TAKE_PROFIT_MARKET"
OPEN_STATUSES = ("NEW", "PARTIALLY_FILLED")


class OrderRejected(Exception):
    """The order was definitely not accepted."""

    def __init__(self, message: str, would_trigger: bool = False):
        super().__init__(message)
        self.would_trigger = would_trigger


def client_id(instance_id: str, trade_id: str, kind: str, seq: int) -> str:
    return f"{PREFIX}{instance_id}-{short_hash(trade_id)}-{kind}{seq}"


def owner_of(cid: str | None) -> str | None:
    """Instance id of a NEELDESK client id, or None for anything else."""
    if not cid or not cid.startswith(PREFIX):
        return None
    parts = cid[len(PREFIX):].split("-")
    return parts[0] if len(parts) >= 3 else None


@dataclass
class OrderResult:
    client_id: str
    status: str
    filled_qty: Decimal = Decimal(0)
    avg_price: Decimal = Decimal(0)


@dataclass
class OpenOrder:
    symbol: str
    client_id: str
    algo: bool
    type: str
    side: str
    qty: Decimal
    price: Decimal
    status: str = "NEW"


@dataclass
class Fill:
    fill_id: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    fee: Decimal
    ts: int
    client_id: str | None = None
    # PAPER only: the same fill under optimistic and pessimistic assumptions.
    price_opt: Decimal | None = None
    price_pess: Decimal | None = None


@dataclass
class Position:
    symbol: str
    qty: Decimal  # signed
    entry_price: Decimal
    mark_price: Decimal
    unrealized: Decimal
    liq_price: Decimal
    margin: Decimal


@dataclass
class Account:
    wallet: Decimal
    equity: Decimal
    available: Decimal
    unrealized: Decimal = Decimal(0)


@dataclass
class Bracket:
    cap: Decimal
    max_leverage: int
    mmr: Decimal
    cum: Decimal = Decimal(0)


@dataclass
class SymbolRules:
    brackets: list[Bracket] = field(default_factory=list)
    taker: Decimal = Decimal("0.0005")
    maker: Decimal = Decimal("0.0002")
    assumed: bool = False  # true when the account's real values were unavailable

    def bracket(self, notional: Decimal) -> Bracket | None:
        for b in self.brackets:
            if notional <= b.cap:
                return b
        return None


class Executor:
    """A venue: the real exchange or a simulation of it."""

    book: str

    async def account(self) -> Account: raise NotImplementedError
    async def positions(self) -> dict[str, Position]: raise NotImplementedError
    async def open_orders(self) -> list[OpenOrder]: raise NotImplementedError
    async def rules(self, symbol: str) -> SymbolRules: raise NotImplementedError
    async def prepare(self, symbol: str, leverage: int) -> None: raise NotImplementedError

    async def order(self, symbol: str, side: str, qty: Decimal, cid: str, *,
                    limit: Decimal | None = None, reduce_only: bool = False) -> OrderResult:
        """Immediate order: MARKET, or a LIMIT IOC when `limit` is given. Never rests."""
        raise NotImplementedError

    async def place_trigger(self, symbol: str, side: str, qty: Decimal, trigger: Decimal, cid: str,
                            kind: str) -> OrderResult:
        """Reduce-only STOP_MARKET or TAKE_PROFIT_MARKET held by the venue."""
        raise NotImplementedError

    async def get_order(self, symbol: str, cid: str, algo: bool = False) -> OrderResult | None:
        raise NotImplementedError

    async def cancel(self, symbol: str, cid: str, algo: bool = False) -> None: raise NotImplementedError
    async def fills(self, symbol: str, since_ms: int) -> list[Fill]: raise NotImplementedError
    async def funding_paid(self, symbol: str, since_ms: int) -> Decimal: raise NotImplementedError
