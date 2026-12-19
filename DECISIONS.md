# Decisions

Choices made where the spec was silent, ambiguous or contradicted the exchange documentation. Where two
readings were possible the safer one (fail closed, do not enter, keep positions protected) was taken.
Section 10 of the spec (full autonomy, no size, leverage or loss limits) is settled: **no decision below adds a limit of that kind.**

## Binance API: what was checked, and what was not

Checked against the public documentation (the build environment could not reach any Binance host, so nothing below
was exercised against a real or demo exchange):

- Conditional orders use the Algo Order API: `POST /fapi/v1/algoOrder` with `algoType=CONDITIONAL`, `triggerPrice`, `workingType`,
  `reduceOnly`, `clientAlgoId`; `GET`/`DELETE /fapi/v1/algoOrder`; `GET /fapi/v1/openAlgoOrders`.
- WebSocket routed endpoints `/public`, `/market`, `/private`, on separate connections; no mixed categories.
- Demo hosts are `demo-fapi.binance.com` and `demo-fstream.binance.com`. The spec hinted at `fstream.binancefuture.com` for streams;
  the documentation was followed and both are on the allow-list.

**Not verified and therefore the first thing to watch on the demo environment:** the full `algoStatus` value set, the exact
`ALGO_UPDATE` payload, whether demo supports routed WebSockets and algo orders, the `data.binance.vision` futures paths used by the backtest
downloader, and the shape of any news API. The code treats unknown algo statuses and payloads as "unknown: query the exchange" and never assumes success.

## Defaults and fail-closed choices

| Decision | Reason |
|---|---|
| `NEELDESK_ENV` defaults to `demo`. | Fail closed. Mainnet order mutations are refused by the host guard unless `prod`. |
| `ALLOW_LIVE=false` by default; LIVE needs `ALLOW_LIVE`, a preflight within 24 h whose config hash matches, fresh re-authentication and a typed acknowledgement. | Spec 16. Only the owner turns LIVE on. |
| No resting entry orders: entries are IOC marketable orders at the zone edge. | A resting entry can fill while the app is down with no stop attached. An IOC remainder never rests. |
| Stops, take profits and trails trigger on `MARK_PRICE` (`STOP_WORKING_TYPE`, configurable). | Mark price is not moved by a single thin print; it is also what liquidation uses. Recorded as the spec requires. |
| `margin_pct` is a percentage of the book's equity. | The agent sizes by margin; code computes quantity from it and rounds down to the step size. |
| The Position Manager cannot widen a stop; adds that average down are rejected (`PM_REJECT_AVERAGING_DOWN`, configurable). | A stop is protection; widening it is the same as removing it. This is a rule about the manager's authority, not a loss limit. The Head Trader still sets the stop. |
| If a plan has a single exit, it is the first target for 100 %. Trailing starts after all targets are done. | Smallest unambiguous reading of "targets" and "trail". |
| S1 stop = the farther of the swing and 1.5 ATR. S0 is nine legs of 1/9 of a 0.2 % risk budget each. | The spec gives the shape, not the exact constants. These live in `strategy/` with fixed-vector tests. |
| Regime priority: SHOCK > TREND > SQUEEZE > RANGE. | A shock overrides everything else so setups stand down. |
| With no API keys, PAPER assumes bracket max leverage 20, maintenance margin 2.5 % and the `DEFAULT_*_FEE` rates. | Needed to run PAPER from a fresh clone. Shown as assumed on the dashboard. With keys, real brackets and the account's commission rate are used. |
| Money is `Decimal`, stored as strings in the JSONB document store. | No float rounding in PnL or the ledger. |
| `TradePlan.stop_loss` must be `> 0`. | The preflight self-test found a zero stop being accepted. |
| Any state, data or rule that is unclear blocks a new entry; it never blocks an exit or a stop. | Spec 16. |

## Where the spec could be read two ways

1. **"No budget limits" on AI vs. the cost alert.** `AI_COST_ALERT_USD` alerts and never stops trading or meetings. Default 0 (off).
2. **"Meeting deadline" vs. "never guess".** A meeting that has not finished by `MEETING_DEADLINE_S` produces no plan; there is no
   fallback plan from partial output.
3. **News optional vs. "meetings that need news".** With no provider configured the news analyst reports "no data" explicitly. With a provider configured
   and failing, the meeting fails and alerts. It never invents headlines.
4. **Challenger evaluation.** A playbook change must run as a challenger against the current version in PAPER. The challenger is a counterfactual Head Trader plan scored by the
   shared simulation (`strategy/sim.py`), not a second live book, so it cannot double exposure. Promotion needs at least 30 supporting closed trades.
5. **"Daily PnL includes unrealized PnL."** Day = UTC day. Day PnL = net of the day's closed trades (after fees and funding) plus current unrealized. Display time zone does not change the boundary.
6. **Backtest slippage.** The spec allows depth-based slippage where history exists. L2 depth history was not available through the documented public archives, so every backtest uses the documented conservative proxy and is labelled `PROXY_SLIPPAGE`.
7. **"Show loss at stop, exposure, drawdown; never block."** Implemented as display and alerts only. Nothing in the order path reads those numbers.
8. **Margin reservation vs. exchange available balance.** Available margin = exchange available balance minus reservations the exchange has not yet deducted minus `MARGIN_BUFFER_PCT` of equity. If short, the order is rejected and the agent is told; it is never resized.
9. **Multiple books on one symbol.** A symbol with a position or open order not created by this instance is FOREIGN and is skipped for new entries, in both books.
10. **Preflight vs. demo.** Key restrictions cannot be read on demo/testnet; preflight warns there. On `prod`, withdrawals enabled is a FAIL and a missing IP whitelist is a WARN (the API does not always report it).

## Architecture choices

- Executors: PAPER and LIVE implement one interface; the state machine, protection, reconciliation and kill switch exist once and are tested against both (the same scenarios run on both).
- Store: a generic JSONB document store (`docs(coll, id, ts, data)`) with a partial unique index so a book can hold only one active trade per symbol. An in-memory implementation behaves identically and the whole suite also runs against PostgreSQL (`NEELDESK_TEST_STORE=pg`).
- The runtime writes `run/control.json` with a random token and listens on the loopback only for `/_control/stop` and `/_control/kill`. The CLI uses it so `stop` and `kill` work on Windows without signals. If the server is down, `kill` runs offline through the same code path.
- Sessions are server-side and in memory: a restart logs everyone out. Passwords are argon2. Five failures in five minutes lock the login for 15 minutes. Re-authentication is valid for 5 minutes.
- Runtime settings editing is a whitelist stored in the database; the host, key and paths can only be changed in `.env`. Protection fields need re-authentication and invalidate preflight.
- The package runs from the project root (`python -m neeldesk`); it is not pip-installed. `.venv` is re-entered automatically by the CLI and wrappers.
- `.env` stores the password hash single-quoted because argon2 hashes contain `$`.
- Charts for the agents are rendered by a small built-in PNG renderer (zlib) so no plotting library or browser is needed at run time.
- Dashboard: React, TypeScript and Vite; fonts are self-hosted; no external requests at run time. Everything money-related is net of fees and funding and tagged PAPER or LIVE; the two are never summed.
- No Docker anywhere, by spec.

## PAPER fill model

Goal: a result that is more likely to understate than overstate what the same orders would do on the exchange.

- **Marketable orders** wait `PAPER_LATENCY_MS` (150 ms), then walk the live order-book depth on the opposite side. The booked fill price is the volume-weighted average
  of the levels consumed. Size beyond the visible depth is priced `PAPER_PESSIMISTIC_SLIPPAGE_BPS` worse than the last level (the walk itself is bounded by an order's limit price), and anything still unfilled is an IOC remainder: status `EXPIRED`, never a resting order. If the book is missing or older than `DATA_MAX_AGE_S`, a market order still fills at the mark price moved against it by the same slippage, so a protective exit is never blocked by a stale book (new entries are blocked earlier, by the stale-data rule).
- **Limit orders** rest behind an estimated queue (`PAPER_QUEUE_MULT` times the size displayed at that price). A touch is not a fill: they fill only when trades print *through* the price, and can fill partially.
- **Stop orders** trigger on the same price type the exchange is told to use (mark by default) and fill as marketable orders with book slippage. A gap past the trigger fills at the gapped price (plus slippage), not at the stop.
  After downtime, any trigger touched by the 1-minute candles in the gap is assumed hit.
- **Fees**: the account's real taker rate (maker rate for limit fills) when keys exist, else the defaults; paid on every fill.
- **Funding** accrues at each symbol's real funding timestamps on position size × mark price, using the exchange's settlement times.
- **Liquidation** uses the exchange's isolated-margin formula with the bracket's maintenance margin rate and cumulative amount, and is checked before triggers.
- **Sensitivity.** Every fill stores three prices: the booked one, an *optimistic* one (the best price at the top of the book at fill time) and a *pessimistic* one
  (the booked price moved against the order by `PAPER_PESSIMISTIC_SLIPPAGE_BPS`, default 5 bps; not applied to resting limit fills or to liquidations, which fill at their own price). The Performance page reports the same trades' net PnL
  and statistics under all three, so you can see how sensitive a result is to fills. **A result that only looks good under the optimistic setting should not be trusted.**
  Real figures appear there only after real PAPER trading; the build environment had no market access, so no sensitivity results are quoted in this repository. The dashboard
  screenshots and e2e tests use clearly labelled synthetic data.
- Known limits: PAPER does not model its own market impact beyond the visible depth, hidden liquidity, rate limits or exchange outages, and the latency is a constant.

## Testing choices

- All exchange behaviour is tested against `tests/fakes.py::FakeBinance`, which implements the REST and algo endpoints as documented; all model behaviour against a scripted fake LLM.
  The fakes are only as accurate as the documentation reading above.
- The browser tests run the real application on those fakes with synthetic data (labelled as such). Statistics under 30 closed trades show `n/a`, and the harness seeds 36 trades only to cover the populated state.
- `preflight` runs a self-test against fakes and the real validation code: stop side, stop before liquidation, no entry without a stop plan, kill switch to `FLAT_VERIFIED`, host guard and read-only client.

## Known deviations from the spec

- Windows PowerShell 5.1 behaviour was checked only by a static syntax scan and by avoiding PowerShell 7-only syntax (no `&&`, `??`, ternary). It was never executed on Windows here.
- CI is written for `windows-latest` and `ubuntu-latest` but has not run (no GitHub runner was available from this environment). The Windows PostgreSQL step in particular depends on the hosted image layout.
- `setup` was exercised for its configuration stage and idempotency; the system-package install and a first-ever PostgreSQL admin-URL database creation were not run end to end.
