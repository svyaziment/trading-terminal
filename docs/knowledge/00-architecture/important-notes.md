# Important Notes

> **Source:** project-context.md sections 9
> **Last refreshed:** 2026-10-04, task-346

## 9. Important Notes

- **Sandbox mode**: no real trading. T-Bank API sandbox tokens.
- **Secrets**: .env (`TINVEST_TOKEN` / `TINVEST_ACC` for market data, `TINVEST_SANDBOX` / optional `TINVEST_SANDBOX_ACC` for sandbox execution, `TGM_TOKEN` / `TGM_CHAT` for Telegram, `PSTGRS_PWD`). Never log secrets or reuse market-data credentials for trading.
- **Docker**: rebuild backend image after code changes (`docker compose up -d --build backend`). Backend mounts `./reports` (for last_run.json).
- **Single source of truth**: trading universe + strategy definitions live in `trading_config.py` / `trading.trading_universe`. Do not hardcode ticker lists or strategy params in modules.
- **Locked strategy**: the strategy under paper test has `locked=true`; the API rejects overwriting it (409). Unlock only after the test period.
- **Logging**: DBManager logs to stdout by default. Reroute to stderr in scripts that parse JSON from stdout. Background processes (start_processes.sh) use `python -u` + `logging.basicConfig(level=INFO, stream=sys.stdout)` for unbuffered logging to log files.

### Do NOT trust `signal_4h_buy` / `levels_reversal` backtests at face value (Issue #230 / #231)

Any Strategy Lab run that includes `signal_4h_buy` in its patterns, OR uses
`levels_reversal` without the L1–L4 causality fixes from Issue #228, produces an
**optimistic upper bound** on future performance — not a forward estimate.

Three production defects combine to inflate the win rate by ~6–7 percentage points:

1. The `signal_4h_buy` gate reads the close of the forming 4h bar but is evaluated from
   its open (up to 4h of look-ahead).
2. The same gate has no upper bound on the bar window and latches True for months when
   the 4h series stops advancing.
3. `trading.indicators` is a patchwork of vintages because path-dependent indicators
   are reseeded every refresh over a moving 180-day window.

Quantitative impact: the Issue #130 portfolio (`levels_sr_support` + `signal_4h_buy`)
published at +92.41% equity / PF 1.33 drops to **−42.67% / PF 0.83** when all three
defects are removed. Treat every backtest touching these components as a leaky
measurement until **Issue #231** is closed.
