# NEELDESK

An autonomous trading agent for Binance USDⓈ-M Futures with a web dashboard. It runs a team of AI
agents that scan the market, hold a trade meeting before each entry, place the trade with exchange-side
stops, manage it, and review it afterwards. It runs in two separate books:

- **PAPER** (default): a simulated exchange fed by real market data. No order ever leaves your machine.
- **LIVE**: real orders on your Binance account. Off until you turn it on yourself.

> ## Read this before turning LIVE on
>
> **The most you can lose is the whole balance the API key can trade.** By your own design decision there
> is no cap on position size, leverage, exposure, daily loss or drawdown, and no loss-streak pause.
> The agent chooses all of them. Stops sit on the exchange, but a fast market can fill worse than the stop.
> The dashboard shows loss at stop, exposure and drawdown, and alerts on them, but never blocks an order.
>
> - Use a **dedicated Binance sub-account** that holds only money you can afford to lose.
> - Create the API key with **Futures trading only, withdrawals disabled, and an IP whitelist**.
> - Run PAPER for weeks first. A statistic is shown only after 30 closed trades, and even then it is not proof of an edge.
>
> This software was built and tested without access to Binance, a real AI model or Windows
> (see [PROGRESS.md](PROGRESS.md), "What was not verified"). Treat the first days on the demo
> environment as part of testing the software, not only the strategy.

## What you get

- Scanner, regime detection, five code strategies (S0–S4) that also run as a **code-only shadow book**,
  so you can see whether the AI agents add value after costs, including AI cost.
- An agent team (scanner, technical, order-flow, derivatives, news, history and exposure analysts; bull, bear and critic; the Head Trader) that holds a trade meeting before every entry, a Position Manager on every 15-minute close, and a Reviewer.
- A protection state machine: every position has an exchange stop right after the fill, or it is closed.
  A kill switch (UI, CLI, Telegram) that closes everything and verifies the account is flat.
- Walk-forward backtests (code only, no AI on history).
- Dashboard: the **Desk** (10 live panels on one 1920×1080 screen without scrolling), plus Scanner, Meetings, Journal,
  Performance, Playbook, Backtest and Settings pages. Dark and light, single column on a phone.
- Telegram alerts and `/status`, `/pause`, `/closeall` (asks to confirm) for whitelisted chat IDs only.

## Quick start: Windows (PowerShell 5.1 or 7)

You need Windows 10/11, [Python 3.12](https://www.python.org/downloads/), [PostgreSQL 16](https://www.postgresql.org/download/windows/)
and [Node.js LTS](https://nodejs.org/). `setup` tells you what is missing and the `winget` command to install it.

```powershell
git clone <your-repository-url> neeldesk
cd neeldesk
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 start
```

Open <http://127.0.0.1:8420>. If scripts are allowed on your machine you can type `.\neeldesk.ps1 start`.
Administrator rights are needed only for `.\neeldesk.ps1 install-service`.

## Quick start: Linux VPS (Ubuntu 22.04 / 24.04)

```bash
sudo apt update && sudo apt install -y git python3.12 python3.12-venv postgresql nodejs npm
git clone <your-repository-url> neeldesk
cd neeldesk
./neeldesk.sh setup
./neeldesk.sh start --background
./neeldesk.sh status
```

The dashboard listens on `127.0.0.1:8420`. From your own computer use an SSH tunnel:
`ssh -L 8420:127.0.0.1:8420 you@your-vps`, then open <http://127.0.0.1:8420>.
For permanent remote access put Caddy (HTTPS) in front, see [RUNBOOK.md](RUNBOOK.md).

If `python3.12` is not in your Ubuntu release, install it from the deadsnakes PPA, or use any Python 3.12+.
No Docker is used anywhere.

## What `setup` does

`setup` is safe to run again; the second run changes nothing. It checks Python, PostgreSQL and Node, creates
`.venv`, installs the locked dependencies, builds the dashboard, creates the database and role (it asks for
a one-time PostgreSQL admin URL if it cannot connect, and never stores it), writes `.env`
(chmod 600), asks for a dashboard password (stored only as an argon2 hash) and applies migrations.

Then edit `.env`:

| Variable | Meaning |
|---|---|
| `NEELDESK_ENV` | `demo` (default), `testnet` or `prod`. LIVE orders are possible only on `prod`. |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | The agents. Without a key, code strategies and the shadow book still run. |
| `BINANCE_API_KEY`, `BINANCE_API_SECRET` | Optional for PAPER (public data and default fees are used). Required for `preflight` and LIVE. |
| `ALLOW_LIVE` | `false` by default. Only you set it to `true`. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_IDS` | Optional alerts and commands. |
| `BACKUP_PASSPHRASE` | Encrypts backups. Keep a copy somewhere else. |

Every variable is documented in [.env.example](.env.example).

## Daily commands

```
neeldesk start [--background]   run with automatic restart after a crash (backs off, alerts on repeats)
neeldesk stop                   graceful stop; exchange stop orders stay in place
neeldesk status                 health of the running instance
neeldesk preflight              read-only checks; must pass (within 24 h) before LIVE
neeldesk kill                   kill switch: block entries, close everything, verify flat
neeldesk backup / restore FILE  encrypted database backup and a restore that checks consistency
neeldesk install-service        start at boot (systemd or Task Scheduler)
neeldesk test                   run the Python tests
```

Use `neeldesk.ps1` on Windows and `neeldesk.sh` on Linux in place of `neeldesk`.

## Turning LIVE on (owner only)

1. Run PAPER and read the Performance page. Compare the AGENT book with the S0–S4 shadow books.
2. In `.env` set `NEELDESK_ENV=prod`, your restricted API key, and `ALLOW_LIVE=true`. Restart.
3. `neeldesk preflight` must pass. It never places an order on mainnet. Any change to risk, strategy, URLs,
   the key or the model invalidates the result until you run it again.
4. In the dashboard open the LIVE switch. The dialog states that there is no loss limit and the whole balance
   is at risk, shows the PAPER evidence, and asks for your password again and a typed confirmation.

The builder of this software never turned LIVE on and no default was changed to make a test pass.

## Development

```bash
python -m pip install --require-hashes -r requirements-dev.lock
cd web && npm ci && npm run build && npm test && cd ..
python -m pytest -q                 # in-memory store
TEST_DATABASE_URL=postgresql://user:pass@localhost/neeldesk_test NEELDESK_TEST_STORE=pg python -m pytest -q
python -m pytest tests/e2e -q       # browser tests (needs: python -m playwright install chromium)
```

All exchange traffic goes through `neeldesk/net/guard.py`, which allows only Binance hosts and refuses
mainnet order mutations unless `NEELDESK_ENV=prod`. Tests use fakes for the exchange and the model.

## Documents

- [RUNBOOK.md](RUNBOOK.md): deployment on Windows and a Linux VPS, backups, restore, monitoring, incident steps
- [DECISIONS.md](DECISIONS.md): design choices, spec conflicts and how they were read, PAPER fill model
- [PROGRESS.md](PROGRESS.md): what is done, what is open, what was not verified
- [PLAN.md](PLAN.md), [AGENTS.md](AGENTS.md), [docs/reference/SPEC.md](docs/reference/SPEC.md)
