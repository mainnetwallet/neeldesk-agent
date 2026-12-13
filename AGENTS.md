# Working rules for agents and contributors

- Read `docs/reference/SPEC.md`, `DECISIONS.md` and `PROGRESS.md` before changing behaviour.
- Never place a real-money order while developing. Never turn LIVE on. Never change a default to make something work.
- Exchange hosts are only reachable through `neeldesk/net/guard.py`. Do not add an HTTP/WS call to Binance elsewhere.
- Money is `Decimal`. Time is UTC (epoch milliseconds in data, ISO 8601 in JSON plans).
- Code never clamps or resizes the agent's size, leverage, stop or targets. Validate and reject; see `trading/validate.py`.
- Exits, stops and protection never wait for an AI call.
- Strategy maths lives in `neeldesk/strategy/`; live shadow book and backtest share `strategy/sim.py`.
- Must run on Windows (PowerShell 5.1) and Ubuntu: `pathlib`, UTF-8, no `fcntl`/`fork`/signal handlers.
- Run `python -m neeldesk test` (and `npm test` in `web/`) before committing; update `PROGRESS.md`.
