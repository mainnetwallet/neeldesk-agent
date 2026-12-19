# Progress

Status: all eight milestones are implemented and committed. PAPER runs by default; LIVE is off and was never turned on.
Spec: `docs/reference/SPEC.md`. Choices: `DECISIONS.md`.

## Done

1. Skeleton, PostgreSQL store (and an in-memory twin), cross-platform CLI, `neeldesk.ps1` / `neeldesk.sh`, idempotent `setup`.
2. Market data (REST and routed WebSockets), indicators, regime, scanner, news (optional), chart renderer.
3. Setups S1–S4, S0 daily trend, plan state machine, order validation, protection state machine, margin reservation.
4. PAPER and LIVE executors behind one interface; reconciliation; kill switch with persisted states and resume; FOREIGN detection.
5. Code-only shadow books and walk-forward backtest (`PROXY_SLIPPAGE`-labelled, point-in-time universe, bootstrap intervals).
6. Agents and trade meeting, Position Manager, Reviewer, challenger/playbook with rollback, model detection and breaker.
7. API, WebSocket push, dashboard (Desk plus seven pages), Telegram alerts and commands, auth with re-authentication.
8. Measurement (AI vs code books, pessimistic/optimistic PAPER sensitivity), failure and safety tests, `preflight` with self-test, encrypted backups with tested restore, service files, CI workflow, README, RUNBOOK, DECISIONS.

## Tests (last run)

| Suite | Result |
|---|---|
| Python, in-memory store | 183 passed |
| Python, whole suite against PostgreSQL 16 | 183 passed |
| Browser (Playwright, Chromium): Desk 1920×1080 with 10 panels, no scroll, no text under 11 px; loading, empty, error, stale; mobile 390 px; login rate limit; LIVE dialog and banner; kill switch; themes | 15 passed (includes 125 % and 150 % zoom; the stale-feed test was made deterministic) |
| Dashboard unit tests (Vitest) | 11 passed |
| Clean clone in a path with spaces: hashed-lock install, `setup` (twice), `start --background`, `status`, `/api/health`, second `start` refused, `stop` | worked on Linux |

## What was NOT verified (read this)

- **Nothing was run against Binance** (demo, testnet or mainnet): the build environment blocks those hosts. Order placement, algo orders, `ALGO_UPDATE`, the user-data stream, routed WebSockets, commission and bracket endpoints are tested only against `tests/fakes.py`, which follows the documentation as read. Expect the first real demo run to turn up differences. The unverified API details are listed in `DECISIONS.md`.
- **No real OpenAI model was used.** The agents run against a scripted fake. Model detection, structured-output schemas and prompt quality are untested on a real model.
- **Windows was never run.** `neeldesk.ps1` was checked by a static syntax scan only; `install-service` on Windows, Task Scheduler, the Windows PostgreSQL path lookup and the PowerShell 5.1 wrapper test in CI are unexecuted.
- **CI has not run.** `.github/workflows/ci.yml` is valid YAML, nothing more is known. The Windows PostgreSQL step assumes the hosted image layout.
- `setup --install` (automatic system package installation) was not run.
- **No independent reviewer finished.** A separate review agent was started and stopped before reporting, so the safety review below is by the builder, with all the bias that implies. Get a second pair of eyes on `net/guard.py`, `trading/engine.py`, `trading/live.py` and the kill switch before any real money.
- The dashboard screenshots and browser tests use clearly labelled synthetic data. No real performance figure exists, and the PAPER sensitivity (pessimistic/optimistic) report has no real results yet.
- At 125 % and 150 % browser zoom (1536×864 and 1280×720 CSS pixels) the Desk drops to a scrolling two-column page by design; it was checked for sideways scroll, text size and panel count, and one screenshot was reviewed, not every page.

## Safety review by the builder (findings and fixes)

- Found and fixed: a zero stop price was accepted (`stop_loss > 0` now enforced); PAPER IOC partial fills were treated as open; the login limiter and `/_control/*` trusted the socket address, which behind a local reverse proxy is the same for everyone. Now `/_control/*` refuses any request carrying proxy headers, and the limiter reads the proxy's `X-Forwarded-For` only from a loopback peer.
- Found and fixed by running `setup` on a clean clone: PostgreSQL client detection failed on Ubuntu (version parsing), did not look in standard install folders, and an existing `.venv` without pip broke installation.
- Checked and clean: no network code outside `net/` except the CLI's loopback calls and the backtest downloader (which goes through `guard.check_public_data`); no `allOpenOrders` cancel-all calls; secrets absent from the store, API responses and model prompts (test), and scrubbed from logs (test).
- Open, accepted: sessions are in memory (restart logs you out). A restart with a position in a state the code cannot classify keeps it protected and alerts instead of guessing.

## Next

1. Run on Binance **demo** for at least a week with real keys and a real model; fix what the fakes could not show. Review `logs/` for `CRITICAL`.
2. Run the CI workflow on GitHub; fix Windows differences. Run `neeldesk.ps1` under real Windows PowerShell 5.1.
3. Get an independent review of the order, protection and kill-switch code.
4. Run PAPER for weeks, then read Performance (AI vs S0–S4 after costs, pessimistic vs optimistic). A statistic needs at least 30 closed trades and still proves nothing alone.
5. Only then, and only the owner: `ALLOW_LIVE=true`, preflight, LIVE on a dedicated sub-account. With no loss limits the whole balance is at risk.

## Known gaps

- Trailing stop uses code-managed stop moves rather than `TRAILING_STOP_MARKET`; behaviour on demo is untested.
- The news provider interface is generic (RSS or a configurable API); no provider-specific parser is bundled, and the API shape is unverified.
- One-way mode only, by spec. `preflight` fails when hedge mode is on, which blocks LIVE; there is no separate check while running, so do not switch the account to hedge mode afterwards.
- Order-book depth history is not downloadable from the public archive, so backtest slippage is always the labelled proxy.
