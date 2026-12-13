# NEELDESK plan

Source of truth: `docs/reference/SPEC.md`. Choices and conflicts: `DECISIONS.md`. Status: `PROGRESS.md`.

## Architecture

    Binance (public/market/private WS, REST)
           |
      net/guard  -- host allowlist, mainnet order guard
           |
    market/ (store, feed, indicators, regime, scanner, news, chart)
           |                                   |
    strategy/ (setups, benchmark sim) --> ai/ (context, meeting, position manager, reviewer)
           |                                   |
           +----------> trading/ engine (one per book: state machine + protection)
                              |
                 Executor interface: PaperExecutor | LiveExecutor
                              |
    store (PostgreSQL / in-memory) --> api/ (FastAPI + WebSocket) --> web/ (React)

Key idea: PAPER is a simulated exchange behind the same interface as LIVE, so the state
machine, protection, reconciliation and kill switch are written once and tested on both.

## Milestones
1. Skeleton, store, guard, CLI and setup scripts
2. Data, indicators, regime, scanner
3. Setups, state machine, validation, protection
4. PAPER and LIVE executors, reconciliation, kill switch
5. Code-only shadow book and backtest
6. Agents and meeting
7. API, dashboard, alerts
8. Measurement, failure tests, security, docs
