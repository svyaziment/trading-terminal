"""Live executor using the unified strategy evaluator.

The executor is contour-agnostic: :func:`app.broker.client_factory.create_execution_client`
builds either :class:`TinkoffSandboxClient` (default) or, since Issue #178 and
only when the deployment sets ``ALLOW_REAL_TRADING=true``,
:class:`TinkoffLiveClient` for the real T-Bank account. Both expose the same
duck-typed contract, so nothing below the factory branches on the contour. A
take-profit
is submitted as a broker TAKE_PROFIT stop order (Issue #222, decision D1: market order on activation, no limit price). Since Issue #175 the stop-loss is a real
broker ``STOP_LOSS`` stop order: it is armed as soon as the entry fills, amended
by duplication on every trailing step (post the higher stop -> verify through
``GetStopOrders`` -> cancel the older, lower one) and reconciled against real
broker fills from ``GetOperations``. The pre-#175 synthetic stop (cancel take +
marketable sell limit at the trigger) survives only as a last-resort fallback for
a position whose broker stop could not be armed, so protection is never absent
while the executor is running.
"""

from __future__ import annotations

import json
import logging
import math
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

import pandas as pd
import uuid

from app.analytics.live_engine import (
    build_1m_context,
    build_4h_context,
    get_paper_strategy,
)
from app.analytics.live_schema import (
    LIVE_KILL_SWITCH_KEY,
    LiveSchemaError,
    RISK_BREACH_RESET_KEY,
    assert_live_schema,
    ensure_live_equity_schema,
    ensure_live_positions_schema,
    ensure_live_signal_log_schema,
    LIVE_SIGNAL_LOG_TABLE,
    REQUIRED_LIVE_SIGNAL_LOG_COLUMNS,
)
from app.analytics.moex_session import (
    is_entry_window,
    next_session_open,
    now_msk_naive,
    session_end_for_run,
)
from app.analytics.orderbook_imbalance import (
    calculate_volume_imbalance,
    get_imbalance_threshold,
    passes_imbalance_filter,
)
from app.analytics.position_sizer import calculate_position_size
from app.analytics.strategy_engine import StrategyEvaluator
from app.analytics.trailing_stop import resolve_trailing_stop
from app.analytics.trading_config import (
    CANARY,
    LIVE_RISK_BOUNDS,
    LIVE_TRADING,
    get_canary_config,
    get_live_alerting_config,
    get_live_risk_config,
    get_live_trading_config,
    get_live_trading_universe,
    get_moex_session_config,
    get_orderbook_imbalance_config,
    normalize_canary_ticker,
    validate_canary_values,
    validate_live_alerting_values,
)
from app.broker.client_factory import (
    REAL_CONTOUR,
    create_execution_client,
    describe_execution_client,
)
from app.broker.tinkoff_sandbox import SandboxAPIError
from app.core.config_manager import load_settings
from app.db.db_manager import DBManager
from app.notifications.telegram_notifier import TelegramNotifier, escape_markdown


logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("pending", "open")

# Issue #174: Maximum consecutive errors in main loop before executor stops.
# After reaching this threshold, the executor logs a critical error and
# performs a safe shutdown to avoid infinite retry loops on persistent
# failures (e.g. DB down, broker API outage).
# Issue #177 (decision D3): the runtime threshold now comes from
# ``LIVE_ALERTING.max_consecutive_errors`` (env ``LIVE_MAX_CONSECUTIVE_ERRORS``).
# The constant survives as the import-time default and as the fallback for a
# caller-supplied partial ``alerting`` dict, so existing imports keep working.
MAX_CONSECUTIVE_ERRORS = 5

# Issue #176: skip reasons added by the live equity risk gates. They join the
# existing process_signal vocabulary so the frontend and the logs can tell a
# risk rejection apart from a signal-quality rejection.
RISK_SKIP_REASON_BREACH = "risk_breach"
RISK_SKIP_REASON_POSITION_SIZE = "position_size_limit"

# Issue #178: skip reason of the GLOBAL kill switch. It joins the same
# process_signal vocabulary so the panel and the logs can tell an operator
# emergency stop apart from a risk-gate or a signal-quality rejection.
KILL_SWITCH_SKIP_REASON = "kill_switch"

_BOOL_TRUTH_WORDS = ("1", "true", "yes", "on")

#: Insert order for trading.live_equity (Issue #176). ``created_at`` is omitted
#: because the statement writes ``now()`` server-side; the tuple keeps the
#: snapshot dict and the SQL parameter list from drifting apart.
LIVE_EQUITY_INSERT_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "session_key",
    "equity_rub",
    "cash_rub",
    "market_value_rub",
    "realized_pnl_rub",
    "unrealized_pnl_rub",
    "peak_equity_rub",
    "peak_equity_all_time_rub",
    "drawdown_pct",
    "open_positions",
    "risk_breach",
    "account_id",
    "strategy_name",
)

#: Issue #177 (decision D1): the monitoring snapshot lives in a single JSONB row
#: of ``trading.app_settings`` - no new table and no migration. ``schema_version``
#: lets the step 6 API tell an old row apart after a format change, and the key is
#: configurable through ``LIVE_ALERTING.metrics_key``.
LIVE_METRICS_KEY = "live_executor_metrics"
LIVE_METRICS_SCHEMA_VERSION = 1

#: Issue #199: stop-order statuses that mean "still working at the broker". The
#: sandbox client normalises the SDK enum to its name, so both the long and the
#: short spelling are recognised; any other status is left alone by the orphan
#: sweep because it is not an active order.
ACTIVE_STOP_ORDER_STATUSES = frozenset({"STOP_ORDER_STATUS_ACTIVE", "ACTIVE"})

#: Issue #199: a stop is only ever swept when the broker reports it as a SELL
#: stop. The client normalises the SDK enum to its name, which is spelled
#: ``INVESTMENT_DIRECTION_SELL`` on the REST contour and ``DIRECTION_SELL`` in
#: the gRPC one, so the suffix is what is matched. An unknown or missing
#: direction is *not* a sell stop and is therefore never cancelled.
SELL_STOP_DIRECTION_SUFFIX = "SELL"


def _orphan_default(key: str, fallback: float) -> float:
    """Return the documented ``LIVE_TRADING`` default of an orphan-sweep knob.

    ``self.config`` is merged from ``get_live_trading_config()``, so the key is
    normally present; reading ``LIVE_TRADING`` here keeps a single source of
    truth for the numbers while a hand-built config (the tests) still gets the
    shipped policy instead of an accidental zero.
    """
    return _finite_float(LIVE_TRADING.get(key), fallback)


def _coerce_bool(value: Any) -> bool:
    """Normalise a JSONB / str / bool setting value to a strict boolean.

    ``trading.app_settings.value`` is JSONB, so psycopg2 may hand back a real
    bool or its text form depending on the driver path; both must mean the same
    thing for the kill-switch and breach-reset flags.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in _BOOL_TRUTH_WORDS
    return bool(value)


def _finite_float(value: Any, default: float = 0.0) -> float:
    """Coerce a DB/broker numeric to a finite float, falling back to default."""
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _alert_text(
    icon: str,
    title: str,
    lines: Sequence[Tuple[str, Any]],
    *,
    critical: bool = False,
) -> str:
    """Render one Telegram alert body for the live contour (Issue #177).

    Every dynamic value passes through ``escape_markdown`` because
    ``TelegramNotifier.send_message`` always requests ``parse_mode=Markdown``:
    an underscore in a ticker or in a broker error string would otherwise turn
    the message into a 400 and the operator would see nothing at all. ``None``
    values are dropped so a caller can pass optional fields unconditionally.
    """
    parts = [f"{icon} *{escape_markdown(title)}*"]
    if critical:
        parts.append("*Уровень:* `critical`")
    for label, value in lines:
        if value is None:
            continue
        parts.append(f"*{escape_markdown(label)}:* `{escape_markdown(value)}`")
    return "\n".join(parts)




def _filter_live_tickers(strategy_tickers: list[str], live_universe: list[str]) -> list[str]:
    """Keep strategy tickers that belong to the configured LIVE_UNIVERSE."""
    if not live_universe:
        return list(strategy_tickers)
    allowed = set(live_universe)
    filtered = [ticker for ticker in strategy_tickers if ticker in allowed]
    if filtered:
        if filtered != list(strategy_tickers):
            logger.info("Live universe filter: %s -> %s", strategy_tickers, filtered)
        return filtered
    logger.warning(
        "Paper strategy tickers %s do not intersect live universe %s; using live universe",
        strategy_tickers,
        live_universe,
    )
    return list(live_universe)


# --- Issue #194 (Epic #190 block G3): the canary contour of a real trade ------
#
# The canary is the first real-money run: ONE ticker, ONE lot, ONE open position
# and TWO blocking operator confirmations around the only order it places. The
# policy itself (ticker, caps) lives in ``trading_config.CANARY`` - a project red
# line forbids a hardcoded ticker anywhere else - while the reason codes and the
# confirmation vocabulary live here, next to the code that emits them.

#: ``_skip_signal`` reason: the canary contour may not trade this name at all.
CANARY_SKIP_REASON_UNIVERSE = "canary_universe"

#: ``_skip_signal`` reason: the operator did not confirm the canary order.
CANARY_SKIP_REASON_CONFIRM = "canary_not_confirmed"

#: Returned instead of ``open`` when the operator aborted after the fill.
CANARY_ABORT_REASON = "canary_aborted"

#: Sizing reason published instead of ``risk`` / ``concentration`` / ``min_lot``
#: when the canary cap - not the risk limits - decided the size.
CANARY_SIZING_REASON = "canary_cap"

#: Confirmation vocabulary. Anything outside it - an empty answer (EOF), a typo,
#: a closed stdin - means "no": the canary stops instead of trading on a guess.
CANARY_CONFIRM_YES = "y"
CANARY_CONFIRM_NO = "n"
CANARY_CONFIRM_RETRY = "retry"
_CANARY_YES_WORDS = frozenset({"y", "yes", "д", "да"})
_CANARY_RETRY_WORDS = frozenset({"retry", "r", "повтор", "повтори"})

#: How many ``retry`` answers the second pause accepts before it gives up: an
#: operator who cannot get the protection armed three times in a row needs
#: runbook C (``handover.md`` §46.11), not another prompt.
CANARY_CONFIRM_MAX_RETRIES = 3


def _stdin_confirm(prompt: str) -> str:
    """Blocking operator confirmation read from stdin (Issue #194).

    The default ``confirm_fn`` of :class:`LiveExecutor`. Returns an empty string
    on EOF - a detached start, a pipe, or ``docker compose exec`` without ``-T``
    - because an unread confirmation is a refusal, never an approval. The canary
    runbook therefore requires a foreground terminal with a live stdin.
    """
    try:
        return input(prompt)
    except EOFError:
        return ""


def _canary_price_text(value: Any) -> str:
    """Render one price for a canary confirmation prompt (Issue #194).

    ``None`` and a non-finite number render as ``?`` instead of raising: the
    prompt is the last thing an operator reads before real money moves, so it
    must never be the place where the canary dies - and it must still show that
    the level is unknown rather than printing ``0.0000``.
    """
    number = _finite_float(value, float("nan"))
    if not math.isfinite(number):
        return "?"
    return f"{number:.4f}"


def tick_align(
    price: float, increment: float, direction: str = "down"
) -> float:
    """Round price to the nearest valid tick according to min_price_increment.

    Args:
        price: The price to align.
        increment: The minimum price step (min_price_increment from trading.instruments).
        direction: 'down' rounds toward zero (for stop prices), 'up' rounds away from zero
                   (for take prices). Defaults to 'down'.

    Returns:
        The aligned price, or the original price if increment is invalid (<=0 or NaN).

    Examples:
        >>> tick_align(100.37, 0.05, 'down')
        100.35
        >>> tick_align(100.37, 0.05, 'up')
        100.40
        >>> tick_align(95.123, 0.01, 'down')
        95.12
    """
    if increment <= 0 or not math.isfinite(increment):
        return price
    # Use Decimal for precise arithmetic to avoid floating-point drift
    from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN
    
    price_d = Decimal(str(price))
    incr_d = Decimal(str(increment))
    
    if direction == "up":
        # Round up: divide, ceil, multiply back
        ticks = (price_d / incr_d).to_integral_value(rounding=ROUND_HALF_UP)
        # Check if we need to round up further
        if ticks * incr_d < price_d:
            ticks += 1
    else:
        # Round down: divide, floor, multiply back
        ticks = (price_d / incr_d).to_integral_value(rounding=ROUND_DOWN)
    
    return float(ticks * incr_d)


def _now_msk_naive() -> datetime:
    return now_msk_naive()


class TokenBucket:
    """Thread-safe token bucket for outbound broker requests."""

    def __init__(
        self,
        rate_per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if rate_per_second <= 0 or rate_per_second > 10:
            raise ValueError("api_rate_limit must be in the interval (0, 10]")
        self.rate = float(rate_per_second)
        self.capacity = float(rate_per_second)
        self.tokens = self.capacity
        self.clock = clock
        self.sleep_fn = sleep_fn
        self.updated_at = clock()
        self._lock = threading.Lock()

    def acquire(self, *, reserve: float = 0.0) -> None:
        """Wait until one request token is available above ``reserve``.

        Issue #175: ``reserve`` implements broker-call prioritisation. Entry
        calls request a reserve, so they may only spend tokens above the
        protection floor; protection and trailing calls (``reserve=0``) always
        proceed. The reserve is clamped to the bucket capacity, otherwise a
        1 req/s bucket could never serve an entry call.
        """
        needed = self._needed_tokens(reserve)
        while True:
            with self._lock:
                self._refill()
                if self.tokens >= needed:
                    self.tokens -= 1
                    return
                wait_seconds = (needed - self.tokens) / self.rate
            self.sleep_fn(wait_seconds)

    def try_acquire(self, *, reserve: float = 0.0) -> bool:
        """Non-blocking attempt to acquire one token above ``reserve``.

        Returns:
            True if token was acquired, False otherwise.

        Used by trailing exit logic to defer broker calls when bucket is exhausted.
        """
        needed = self._needed_tokens(reserve)
        with self._lock:
            self._refill()
            if self.tokens >= needed:
                self.tokens -= 1
                return True
            return False

    def _needed_tokens(self, reserve: float) -> float:
        """Tokens required for one call of the given priority reserve (#175)."""
        return min(1.0 + max(0.0, float(reserve)), self.capacity)

    def _refill(self) -> None:
        """Add tokens accrued since the last call. Caller must hold the lock."""
        now = self.clock()
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(
            self.capacity,
            self.tokens + elapsed * self.rate,
        )
        self.updated_at = now


def ensure_live_positions_table(db: Any) -> None:
    """Apply the idempotent runtime form of the live-positions migrations.

    Issue #173: the DDL now lives in :mod:`app.analytics.live_schema` so the
    runtime shape matches Alembic (``20260915_002_live_trailing`` +
    ``20260916_001_live_trailing_runtime``): 30 columns, a seven-value status
    CHECK and ``trading.app_settings``. Previously this function created only
    the historical 20 columns with five statuses, so a fresh database built by
    the executor (without migrations) broke on the trailing fields and could
    not store ``closed_trailing`` / ``closed_broker``.

    Kept as a wrapper for backwards compatibility with existing callers/tests.
    """
    ensure_live_positions_schema(db)



class PostgresLogHandler(logging.Handler):
    """Custom logging handler that writes log records to trading.live_executor_events."""
    
    def __init__(self, db_manager):
        super().__init__()
        self.db = db_manager
        
    def emit(self, record):
        try:
            import json
            
            msg = self.format(record)
            
            sql = """
                INSERT INTO trading.live_executor_events (level, source, message, details)
                VALUES (%s, %s, %s, %s)
            """
            
            source = f"{record.module}.{record.funcName}"
            
            details_payload = {
                "lineno": record.lineno,
                "pathname": record.pathname,
                "thread_name": record.threadName
            }
            payload_json = json.dumps(details_payload)
            
            # Execute insert directly using DBManager's execute method
            self.db.execute(sql, (record.levelname, source, msg, payload_json))
            
        except Exception:
            # Avoid recursion or crashing the app due to logging errors
            pass


class LiveExecutor:
    """Evaluate live bars and execute resulting trades in T-Bank Sandbox."""

    def __init__(
        self,
        *,
        db: Optional[Any] = None,
        broker: Optional[Any] = None,
        config: Optional[Dict[str, Any]] = None,
        notifier: Optional[TelegramNotifier] = None,
        alerting: Optional[Dict[str, Any]] = None,
        canary: Optional[Dict[str, Any]] = None,
        confirm_fn: Optional[Callable[[str], str]] = None,
        evaluator_factory: Callable[[dict], StrategyEvaluator] = StrategyEvaluator,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = _now_msk_naive,
    ) -> None:
        self.db = db or DBManager()
        # Issue #176: the live risk-gate policy is merged first so an explicit
        # caller config (and therefore the tests) can still override any limit.
        self.config = {
            **get_live_risk_config(),
            **get_live_trading_config(),
            **(config or {}),
        }
        # Issue #194 (Epic #190 block G3): the canary policy of this process.
        # Precedence mirrors the ``config`` merge above - CANARY defaults, then
        # the deployment's CANARY_* env, then a caller dict (the tests and the
        # sandbox drill) - and it is resolved *before* _validate_config() because
        # a canary narrows max_open_positions.
        canary_source = get_canary_config()
        if canary is not None:
            canary_source.update(
                {key: value for key, value in canary.items() if value is not None}
            )
        validate_canary_values(canary_source)
        self.canary: Dict[str, Any] = {
            "enabled": bool(canary_source.get("enabled")),
            "ticker": normalize_canary_ticker(
                canary_source.get("ticker") or CANARY["ticker"]
            ),
            "max_lots": max(1, int(canary_source["max_lots"])),
            "max_open_positions": max(1, int(canary_source["max_open_positions"])),
            # Issue #194, PO decision of 2026-10-03 (scope variant D): may this
            # canary enter outside the #137 calendar window, i.e. inside the MOEX
            # weekend / off-exchange session? Read by ``_entry_window_open`` only.
            "allow_outside_entry_window": bool(
                canary_source.get("allow_outside_entry_window")
            ),
        }
        # Decision D4: the two blocking confirmations are injected, so the tests
        # and the drill answer them without ever touching stdin. The default
        # reads the operator's terminal and treats EOF as "no".
        self.confirm_fn: Callable[[str], str] = confirm_fn or _stdin_confirm
        # Canary counters, published through get_metrics() as ``canary_*``.
        self.canary_capped_total = 0
        self.canary_rejections_total = 0
        self.canary_confirmations_total = 0
        self.canary_confirm_retries_total = 0
        self.canary_aborts_total = 0
        # Issue #194: how many signals were let through *because* the #137
        # calendar gate was bypassed for this canary. Published as
        # ``canary_window_bypass_total`` so a weekend run is provable afterwards.
        self.canary_window_bypass_total = 0
        #: One loud warning per process, not one per loop iteration.
        self._canary_window_bypass_logged = False
        # Issue #194: set by a refused second pause. ``shutdown()`` reads it, so a
        # canary abort leaves the filled position and its broker protection
        # untouched even on a deployment running ``close_positions_on_shutdown``.
        self._canary_abort_no_flatten = False
        if self.canary_enabled:
            # A canary holds ONE position at a time. ``min`` and never the canary
            # value alone: an env MAX_OPEN_POSITIONS=5 must not widen the canary,
            # and a canary must not widen the ordinary contour either.
            self.config["max_open_positions"] = min(
                int(self.config["max_open_positions"]),
                self.canary["max_open_positions"],
            )
            logger.warning(
                "CANARY MODE ON: ticker=%s max_lots=%s max_open_positions=%s "
                "confirmations=2 - one name, one lot, one position, and the "
                "executor stops on every order the operator did not confirm",
                self.canary["ticker"],
                self.canary["max_lots"],
                self.config["max_open_positions"],
            )
            if self.canary["allow_outside_entry_window"]:
                # Loud and once: an operator reading the log must never have to
                # guess whether this run honours the #137 session calendar.
                logger.warning(
                    "CANARY: entries are allowed OUTSIDE the MOEX entry window "
                    "(CANARY_ALLOW_OUTSIDE_ENTRY_WINDOW=true) - PO decision of "
                    "2026-10-03, canary contour only; the calendar gate is off "
                    "for this run while every other gate still applies"
                )
        self._validate_config()
        # Issue #177: operator alerting. The notifier is injected by the process
        # entry points (``run_live_executor`` / start_processes.sh); ``None``
        # keeps every event in the logs, which is what the unit tests rely on so
        # a container with real TGM_TOKEN credentials can never spam the chat.
        self.notifier = notifier
        self.alerting: Dict[str, Any] = dict(
            alerting if alerting is not None else get_live_alerting_config()
        )
        self._validate_alerting()
        # Decision D3: the loop threshold is policy, not a module constant.
        # _validate_alerting() above has already range-checked it.
        self._max_consecutive_errors = int(
            self.alerting.get("max_consecutive_errors", MAX_CONSECUTIVE_ERRORS)
        )
        # Alert bookkeeping surfaced through get_metrics(): attempted (every
        # _notify call), sent (Telegram accepted), failed (raised or rejected),
        # suppressed (debounced, decision D2) and skipped (disabled/notifier
        # absent, i.e. log-only by design).
        self._alert_last_sent: Dict[str, float] = {}
        self.alerts_attempted_total = 0
        self.alerts_sent_total = 0
        self.alerts_failed_total = 0
        self.alerts_suppressed_total = 0
        self.alerts_skipped_total = 0
        # Heartbeat and metrics-flush throttles (decision D5).
        self.heartbeats_sent_total = 0
        self._last_heartbeat_at: float = float("-inf")
        self._last_metrics_flush_at: float = float("-inf")
        self.metrics_flushes_total = 0
        self.metrics_flush_errors_total = 0
        # Issue #177: provenance of the last kill-switch read, rendered in the
        # transition alert so the operator sees whether the flag came from
        # trading.app_settings or from the fail-safe default after a DB error.
        self._kill_switch_source = "startup"
        # Issue #178: the same provenance for the GLOBAL entry kill switch, plus
        # a counter of the signals it rejected. Both are published through
        # get_metrics() so the monitoring API can show *why* nothing is entering.
        self._live_kill_switch_source = "startup"
        self.kill_switch_rejections_total = 0
        self.rate_limiter = TokenBucket(
            float(self.config["api_rate_limit"]),
            clock=clock,
            sleep_fn=sleep_fn,
        )
        self._broker_limits_attempts = broker is None
        # Issue #175: the embedded client throttles through the same bucket, but
        # the reserve depends on the priority of the call currently in flight, so
        # the hook reads ``self._current_priority`` instead of a bare acquire().
        self.broker = broker or create_execution_client(
            before_request=self._rate_limit_request
        )
        # Issue #178: which contour the process trades on is a fact an operator
        # must be able to read back - published in the metrics snapshot and in
        # the live_start / live_stop alerts.
        self.broker_contour = describe_execution_client(self.broker)
        self.evaluator_factory = evaluator_factory
        self.clock = clock
        self.sleep_fn = sleep_fn
        self.now_fn = now_fn
        self.shutdown_requested = threading.Event()
        self.evaluators: Dict[str, StrategyEvaluator] = {}
        self.last_processed: Dict[str, Any] = {}
        self.instruments: Dict[str, Dict[str, Any]] = {}
        self.strategy_config: Dict[str, Any] = {}
        self.strategy_name = ""
        self.tickers = []
        # Issue #174: dedicated connection for advisory lock (must be held
        # across the entire executor lifetime; pool connections are recycled).
        self._lock_conn = None
        self._advisory_lock_acquired = False
        # Issue #174: counter for consecutive errors in main loop.
        # If MAX_CONSECUTIVE_ERRORS is reached, the executor stops to
        # avoid infinite retry loops on persistent failures.
        self._consecutive_errors = 0
        # Issue #200: why the run loop ended. ``None`` while the contour is still
        # up; set exactly once, at the exit an operator has to tell apart - a
        # streak of errors, the end of the session, the requested duration, an
        # external shutdown request or an exception. Published through
        # get_metrics() so /api/live-trading/metrics answers "why did it stop"
        # without log diving.
        self.stopped_reason: Optional[str] = None
        # Issue #174: heartbeat and metrics for external monitoring.
        self.heartbeat_ts = None
        self.iterations_total = 0
        self.errors_total = 0
        self.last_error_at = None
        # Issue #175: broker-side protection bookkeeping. The live_positions
        # schema is frozen (#173), so protection state that does not belong to a
        # position row lives here: failed arms awaiting a retry, pending OCO
        # checks and the counters surfaced through get_metrics().
        self._current_priority = "protection"
        self._protection_failed: set[int] = set()
        self._protection_attempts: Dict[int, int] = {}
        self._protection_retry_at: Dict[int, float] = {}
        self._stop_attempt_seq = 0
        self._oco_checks: list[Dict[str, Any]] = []
        self._stop_ids_cache: Optional[set[str]] = None
        self._last_stop_verify_at = float("-inf")
        self._pending_stop_cancels: Dict[int, tuple] = {}
        self._broker_stop_unsupported_warned = False
        # Issue #199: account-wide sweep of orphaned broker stop orders.
        #   _last_orphan_sweep_at - monotonic time of the previous sweep;
        #   _orphan_candidates    - stop id -> consecutive sweeps that saw it as
        #                           an orphan (a candidate must be confirmed);
        #   _recent_stop_ids      - stop id -> monotonic time this process armed
        #                           it, so a fresh stop is never swept before the
        #                           DB write that references it can land;
        #   _last_orphan_alert_at - monotonic time of the last "fail closed"
        #                           alert, throttled by its own knob.
        self._last_orphan_sweep_at = float("-inf")
        self._orphan_candidates: Dict[str, int] = {}
        self._recent_stop_ids: Dict[str, float] = {}
        self._last_orphan_alert_at = float("-inf")
        self.orphan_sweep_runs_total = 0
        self.orphan_sweep_fail_closed_total = 0
        self.orphan_stops_cancelled_total = 0
        self.stops_armed_total = 0
        self.stop_amend_total = 0
        self.stop_amend_failed_total = 0
        self.protection_failed_total = 0
        self.invariant_violations_total = 0
        self.oco_orphans_cancelled_total = 0
        self.fills_reconciled_total = 0
        # Issue #176: live equity snapshots and the daily drawdown gate.
        # ``last_equity`` is the newest trading.live_equity row this process
        # wrote; the entry gate reads it from memory so process_signal never
        # adds a broker or database call of its own.
        self.last_equity: Optional[Dict[str, Any]] = None
        self.equity_snapshots_total = 0
        self.equity_snapshot_errors_total = 0
        self.equity_snapshot_skipped_total = 0
        self._equity_session_key: Optional[Any] = None
        self._risk_breach_active = False
        self._risk_breach_session_key: Optional[Any] = None
        self.risk_breach_total = 0
        self.risk_breach_resets_total = 0
        self.risk_gate_rejections_total = 0
        self.position_size_rejections_total = 0
        # Issue #191: how the equity snapshots were measured. A holding the
        # broker cannot price at all is excluded from market_value, which
        # understates equity and can latch a drawdown breach that never happened
        # in the account; a holding marked at its average cost keeps equity whole
        # but is blind to intraday moves. Both states were completely invisible
        # during the 28.09 incident, so they are counted, published and alerted.
        self.holdings_unpriced_total = 0
        self.holdings_stale_priced_total = 0
        self.unpriced_holding_tickers: list[str] = []
        self.stale_priced_holding_tickers: list[str] = []
        # Tickers an ``unpriced_holding`` alert was already sent for, so the
        # resolution message fires exactly once when the broker starts quoting.
        self._unpriced_alerted: set[str] = set()
        # Cash / market_value split of the last snapshot: the first thing an
        # operator compares when a breach looks wrong.
        self.last_cash_rub: Optional[float] = None
        self.last_market_value_rub: Optional[float] = None
        self._risk_gate_warned = False
        self._account_id_value: Optional[str] = None

    def _validate_config(self) -> None:
        if int(self.config["max_open_positions"]) <= 0:
            raise ValueError("max_open_positions must be positive")
        rate = float(self.config["api_rate_limit"])
        if rate <= 0 or rate > 10:
            raise ValueError("api_rate_limit must be in the interval (0, 10]")
        for key in ("risk_per_trade_pct", "max_position_pct"):
            if float(self.config[key]) < 0:
                raise ValueError(f"{key} cannot be negative")
        # Issue #151: validate trailing runtime switches.
        # Issue #178: live_kill_switch joins them - it is the same kind of
        # boolean runtime switch, read from trading.app_settings every loop.
        for key in (
            "trailing_kill_switch",
            "live_trailing_enabled",
            "live_kill_switch",
        ):
            val = self.config.get(key, False)
            if not isinstance(val, bool):
                raise ValueError(f"{key} must be a boolean")
        ticks = self.config.get("trailing_protective_ticks", 5)
        if not isinstance(ticks, int) or ticks < 0:
            raise ValueError("trailing_protective_ticks must be a non-negative integer")
        allowlist = self.config.get("trailing_ticker_allowlist", [])
        if not isinstance(allowlist, list):
            raise ValueError("trailing_ticker_allowlist must be a list of strings")
        for item in allowlist:
            if not isinstance(item, str):
                raise ValueError("trailing_ticker_allowlist must contain only strings")
        # Issue #175: validate broker-protection runtime switches.
        broker_stop = self.config.get("broker_stop_enabled", True)
        if not isinstance(broker_stop, bool):
            raise ValueError("broker_stop_enabled must be a boolean")
        for key in (
            "protection_retry_seconds",
            "broker_stop_verify_interval_seconds",
            "oco_check_delay_seconds",
            "operations_lookback_hours",
            "entry_token_reserve",
        ):
            value = self.config.get(key)
            if value is None:
                continue
            if float(value) < 0:
                raise ValueError(f"{key} cannot be negative")
        attempts = self.config.get("oco_check_attempts")
        if attempts is not None and int(attempts) < 1:
            raise ValueError("oco_check_attempts must be at least 1")
        # Issue #199: the orphan stop sweep cancels broker orders, so a malformed
        # knob must fail at startup instead of silently disabling (or widening)
        # the safety net at the moment an orphan appears.
        sweep_enabled = self.config.get("orphan_stop_sweep_enabled", True)
        if not isinstance(sweep_enabled, bool):
            raise ValueError("orphan_stop_sweep_enabled must be a boolean")
        for key in (
            "orphan_stop_sweep_interval_seconds",
            "orphan_stop_grace_seconds",
            "orphan_stop_alert_interval_seconds",
        ):
            value = self.config.get(key)
            if value is None:
                continue
            number = _finite_float(value, math.nan)
            if math.isnan(number) or number < 0:
                raise ValueError(f"{key} cannot be negative")
        confirmations = self.config.get("orphan_stop_confirmations")
        if confirmations is not None and int(confirmations) < 1:
            raise ValueError("orphan_stop_confirmations must be at least 1")
        max_cancels = self.config.get("orphan_stop_max_cancels")
        if max_cancels is not None and int(max_cancels) < 0:
            raise ValueError("orphan_stop_max_cancels cannot be negative")
        # Issue #176: the live equity risk limits must stay inside the ranges
        # trading_config validates for env overrides, so an in-memory config
        # override cannot smuggle in a value .env would have rejected.
        for key, (low, high) in LIVE_RISK_BOUNDS.items():
            if key == "max_open_positions":
                continue  # covered by the positivity check above
            value = self.config.get(key)
            if value is None:
                continue
            number = _finite_float(value, math.nan)
            if math.isnan(number) or not low < number <= high:
                raise ValueError(f"{key} must be within ({low:g}, {high:g}]")
        snapshot_enabled = self.config.get("equity_snapshot_enabled", True)
        if not isinstance(snapshot_enabled, bool):
            raise ValueError("equity_snapshot_enabled must be a boolean")

    def _validate_alerting(self) -> None:
        """Reject an out-of-range alerting override (Issue #177).

        Delegates to :func:`validate_live_alerting_values` so an in-memory
        ``alerting=`` dict obeys exactly the ranges ``.env`` enforces through
        ``LIVE_ALERTING_BOUNDS``: a caller cannot smuggle in a value that the
        config loader would have refused, and a typo can never silently mute an
        operator alert or set a nonsense debounce window.
        """
        validate_live_alerting_values(self.alerting)

    @property
    def contour_label(self) -> str:
        """Contour name for operator alerts (Issue #178).

        Only the real T-Bank contour is announced as such. Everything else - the
        shipped sandbox default and any broker injected by the tests - is
        reported as the sandbox, so a test double can never be mistaken for a
        process trading real money in a Telegram message.
        """
        return "реальный счёт" if self.broker_contour == REAL_CONTOUR else "песочница"

    def _notify(
        self,
        event: str,
        title: str,
        lines: Optional[Sequence[Tuple[str, Any]]] = None,
        *,
        critical: bool = False,
        dedupe: bool = False,
        icon: Optional[str] = None,
    ) -> bool:
        """Send one best-effort Telegram alert (Issue #177).

        The trading loop depends on three guarantees:

        * it never raises - a Telegram outage must not stop stop/take
          protection or the equity gate;
        * it is a no-op without a notifier (or with ``telegram_alerts_enabled``
          off), so the tests and a local run without credentials keep every
          event in the logs only;
        * with ``dedupe=True`` a repeating critical is throttled to one message
          per ``LIVE_ALERTING.alert_debounce_seconds`` (decision D2). Rare
          one-shot events (start/stop, entry, exit, stop move, kill switch)
          keep ``dedupe=False`` and are always delivered.

        Args:
            event: machine key used for debouncing and diagnostics.
            title: human-readable headline rendered in the message.
            lines: ``(label, value)`` fields; ``None`` values are skipped.
            critical: marks the alert as an operator-actionable incident.
            dedupe: apply the debounce window for this ``event`` key.
            icon: overrides the default ℹ️ / 🚨 marker.

        Returns:
            True only when Telegram accepted the message.
        """
        self.alerts_attempted_total += 1
        if not bool(self.alerting.get("telegram_alerts_enabled", True)):
            self.alerts_skipped_total += 1
            return False
        notifier = self.notifier
        if notifier is None or not bool(getattr(notifier, "enabled", True)):
            # Log-only contour: the caller has already logged the event itself.
            self.alerts_skipped_total += 1
            return False
        debounce = _finite_float(self.alerting.get("alert_debounce_seconds"), 0.0)
        if dedupe and debounce > 0:
            now = self.clock()
            last = self._alert_last_sent.get(event)
            if last is not None and now - last < debounce:
                self.alerts_suppressed_total += 1
                return False
        text = _alert_text(
            icon or ("🚨" if critical else "ℹ️"),
            title,
            list(lines or ()),
            critical=critical,
        )
        try:
            sent = bool(notifier.send_message(text))
        except Exception as exc:
            # Defensive: send_message already swallows delivery errors, but a
            # custom notifier must never be able to break the executor loop.
            self.alerts_failed_total += 1
            logger.warning(
                "Telegram alert '%s' raised %s; continuing without notification",
                event,
                type(exc).__name__,
            )
            return False
        self._alert_last_sent[event] = self.clock()
        if sent:
            self.alerts_sent_total += 1
        else:
            self.alerts_failed_total += 1
            logger.warning("Telegram alert '%s' was not delivered", event)
        return sent

    def _maybe_send_heartbeat(self) -> bool:
        """Send the periodic "the loop is alive" message (Issue #177).

        ``LIVE_ALERTING.heartbeat_interval_seconds`` paces it; a value ``<= 0``
        disables the Telegram heartbeat while the in-memory ``heartbeat_ts`` from
        #174 keeps updating every cycle for the monitoring API. The open-position
        count is best effort: a failing DB read must never break the loop, so the
        heartbeat is rendered without that field instead.

        Returns:
            True only when Telegram accepted the heartbeat message.
        """
        interval = _finite_float(
            self.alerting.get("heartbeat_interval_seconds"), 0.0
        )
        if interval <= 0:
            return False
        now = self.clock()
        if now - self._last_heartbeat_at < interval:
            return False
        self._last_heartbeat_at = now
        open_positions: Optional[int] = None
        try:
            open_positions = int(len(self._active_positions()))
        except Exception:  # noqa: BLE001 - heartbeat must never break the loop
            logger.debug("heartbeat: open position count unavailable")
        sent = self._notify(
            "heartbeat",
            "Live-контур жив",
            [
                ("Итераций", self.iterations_total),
                ("Ошибок всего", self.errors_total),
                ("Ошибок подряд", self._consecutive_errors),
                ("Открытых позиций", open_positions),
                ("Блокировка просадки", "да" if self._risk_breach_active else "нет"),
                (
                    "Kill switch",
                    "ON" if self.config.get("trailing_kill_switch") else "OFF",
                ),
                ("Алертов отправлено", self.alerts_sent_total),
            ],
            icon="💓",
        )
        if sent:
            self.heartbeats_sent_total += 1
            # Decision D5: a delivered heartbeat is the natural persistence point
            # for the monitoring snapshot, so the API never shows counters older
            # than the last "the loop is alive" message.
            self._flush_metrics(force=True)
        return sent

    def _metrics_payload(self) -> Dict[str, Any]:
        """Build the JSONB snapshot persisted for the monitoring API (#177).

        ``get_metrics()`` (#174-#176) stays the in-process contract. This adds
        the alerting half of Issue #177 plus the provenance fields an operator
        needs to tell "the process is idle" apart from "the process is dead":
        schema version, wall-clock write time, kill-switch source and whether
        Telegram was configured at all.
        """
        payload: Dict[str, Any] = dict(self.get_metrics())
        payload.update(
            {
                "schema_version": LIVE_METRICS_SCHEMA_VERSION,
                "persisted_at": self.now_fn().isoformat(timespec="seconds"),
                "strategy": self.strategy_name or None,
                "tickers": sorted(self.evaluators),
                "ticker_count": len(self.evaluators),
                "notifier_configured": self.notifier is not None,
                "telegram_alerts_enabled": bool(
                    self.alerting.get("telegram_alerts_enabled", True)
                ),
                "max_consecutive_errors": self._max_consecutive_errors,
                "heartbeat_interval_seconds": _finite_float(
                    self.alerting.get("heartbeat_interval_seconds"), 0.0
                ),
                "heartbeat_stale_seconds": _finite_float(
                    self.alerting.get("heartbeat_stale_seconds"), 0.0
                ),
                "alerts_attempted_total": self.alerts_attempted_total,
                "alerts_sent_total": self.alerts_sent_total,
                "alerts_failed_total": self.alerts_failed_total,
                "alerts_suppressed_total": self.alerts_suppressed_total,
                "alerts_skipped_total": self.alerts_skipped_total,
                "heartbeats_sent_total": self.heartbeats_sent_total,
                "metrics_flushes_total": self.metrics_flushes_total,
                "metrics_flush_errors_total": self.metrics_flush_errors_total,
                "kill_switch": bool(self.config.get("trailing_kill_switch", False)),
                "kill_switch_source": self._kill_switch_source,
                # Issue #178: the global switch is published next to the trailing
                # one, with its own provenance, so the panel can tell "operator
                # stopped entries" from "trailing ratchet paused" from "the
                # settings row could not be read".
                "live_kill_switch": bool(self.config.get("live_kill_switch", True)),
                "live_kill_switch_source": self._live_kill_switch_source,
                "kill_switch_rejections_total": self.kill_switch_rejections_total,
            }
        )
        return payload

    def _flush_metrics(self, *, force: bool = False) -> bool:
        """Persist the monitoring snapshot to ``trading.app_settings`` (#177).

        Decision D1: one JSONB row keyed by ``LIVE_ALERTING.metrics_key``, so no
        new table and no migration. Decision D5: the periodic write is throttled
        by ``LIVE_ALERTING.metrics_flush_seconds`` and forced on the events an
        operator must not lose - a delivered heartbeat, a kill-switch transition
        and graceful shutdown.

        Best effort like every other monitoring path: a failing write increments
        ``metrics_flush_errors_total`` and never propagates into the loop.

        Returns:
            True only when the row was written.
        """
        interval = _finite_float(self.alerting.get("metrics_flush_seconds"), 0.0)
        now = self.clock()
        if not force:
            if interval <= 0:
                # A non-positive interval disables the periodic write; an
                # explicit force=True (shutdown, kill switch) still persists.
                return False
            if now - self._last_metrics_flush_at < interval:
                return False
        key = str(self.alerting.get("metrics_key") or LIVE_METRICS_KEY)
        try:
            self.db.execute(
                """
                INSERT INTO trading.app_settings (key, value, updated_at)
                VALUES (%s, %s::jsonb, now())
                ON CONFLICT (key)
                DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                """,
                (
                    key,
                    json.dumps(
                        self._metrics_payload(), ensure_ascii=False, default=str
                    ),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - metrics must never break the loop
            self.metrics_flush_errors_total += 1
            logger.warning(
                "Failed to persist live executor metrics to trading.app_settings.%s: %s: %s",
                key,
                type(exc).__name__,
                exc,
            )
            return False
        self._last_metrics_flush_at = now
        self.metrics_flushes_total += 1
        logger.debug(
            "Persisted live executor metrics to trading.app_settings.%s", key
        )
        return True

    def _broker_call(
        self,
        method: str,
        *args: Any,
        blocking: bool = True,
        priority: str = "protection",
        **kwargs: Any,
    ) -> Any:
        """Execute a broker method with prioritised rate limiting.

        Args:
            method: Name of the broker method to call.
            *args: Positional arguments for the method.
            blocking: If True (default), wait for rate limit token.
                      If False, return None immediately if no token available.
            priority: Issue #175 call class — ``protection`` (stop arming,
                      amend, cancel, fill reconciliation), ``trailing``
                      (monitoring) or ``entry`` (new positions). Entry calls
                      must leave ``entry_token_reserve`` tokens untouched, so a
                      busy bucket defers entries but never protection.
            **kwargs: Keyword arguments for the method.

        Returns:
            Result of the broker method call, or None if blocking=False and
            no rate limit token was available.
        """
        self._current_priority = priority
        reserve = self._priority_reserve(priority)
        if not self._broker_limits_attempts:
            if blocking:
                self.rate_limiter.acquire(reserve=reserve)
            else:
                if not self.rate_limiter.try_acquire(reserve=reserve):
                    return None
        return getattr(self.broker, method)(*args, **kwargs)

    def _priority_reserve(self, priority: str) -> float:
        """Token reserve keeping protection ahead of entries (Issue #175).

        Issue #176 adds the ``equity`` class: a risk snapshot is observability,
        so it keeps the same reserve as an entry and can never take the token a
        stop arming or an amend needs.
        """
        if str(priority) in ("entry", "equity"):
            return float(self.config.get("entry_token_reserve", 1.0))
        return 0.0

    def _rate_limit_request(self) -> None:
        """``before_request`` hook of the embedded sandbox client (Issue #175).

        The client throttles every attempt (including its internal retries); the
        reserve follows the priority of the executor call currently in flight.
        """
        self.rate_limiter.acquire(
            reserve=self._priority_reserve(self._current_priority)
        )

    def initialize(self) -> None:
        """Prepare persistence, strategy evaluators, and instrument metadata."""
        if not self.config["enabled"]:
            raise RuntimeError("Live trading is disabled in trading_config.py")
        ensure_live_positions_table(self.db)
        # Issue #173: fail fast on schema drift instead of dying mid-trade with
        # UndefinedColumn or a CHECK violation on closed_trailing/closed_broker.
        assert_live_schema(self.db)
        # Issue #176: trading.live_equity is created by 20260927_001; the
        # runtime DDL keeps a standalone executor start working on a database
        # that has not been migrated yet. Failures are not fatal here - the
        # snapshot writer degrades to a warning instead of stopping trading.
        try:
            ensure_live_equity_schema(self.db)
        except Exception as exc:  # noqa: BLE001 - trading must not depend on it
            logger.warning(
                "Could not ensure trading.live_equity schema (%s: %s); "
                "equity snapshots will be skipped until it exists",
                type(exc).__name__,
                exc,
            )
        strategy_config, tickers, strategy_name = get_paper_strategy(self.db)
        if strategy_config is None or not strategy_name:
            raise RuntimeError("No active locked strategy is available")
        self.strategy_config = dict(strategy_config)
        self.strategy_name = strategy_name
        live_universe = get_live_trading_universe(self.db)
        self.tickers = _filter_live_tickers(tickers, live_universe)
        # Issue #194: a canary narrows the universe to its single ticker. Done
        # here, where the universe is built, so the evaluators, the entry loop
        # and the #199 orphan sweep (which reads the same list) all see one name.
        self.tickers = self._apply_canary_universe(self.tickers, live_universe)
        self._load_instruments()

        for ticker in self.tickers:
            if ticker not in self.instruments:
                logger.warning("No instrument metadata for %s; skipping", ticker)
                continue
            context = build_4h_context(self.db, ticker, self.strategy_config)
            if context is None:
                logger.warning("No 4h context for %s; skipping", ticker)
                continue
            evaluator = self.evaluator_factory(self.strategy_config)
            evaluator.load_context(
                context["levels"],
                context["ts_4h"],
                context["atr_by_ts"],
                context["buy_ts"],
                [],
                context.get("signal_filter_series") or [],
                context.get("htf_bars"),
            )
            self.evaluators[ticker] = evaluator
            self.last_processed[ticker] = None

        if not self.evaluators:
            raise RuntimeError("No live strategy evaluators could be initialized")

        # Issue #174: Acquire advisory lock on a DEDICATED connection.
        # Advisory locks are bound to the session (connection) that acquired
        # them. Using db.select() would return the connection to the pool
        # immediately, and a later unlock on a different pooled connection
        # would fail or leak the lock forever.
        self._lock_conn = None
        try:
            self._lock_conn = self.db.get_dedicated_connection()
            with self._lock_conn.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(151001)")
                row = cursor.fetchone()
                acquired = bool(row[0]) if row else False
            if not acquired:
                logger.critical(
                    "Failed to acquire advisory lock (151001): "
                    "another LiveExecutor instance is already running"
                )
                self.db.release_dedicated_connection(self._lock_conn)
                self._lock_conn = None
                raise RuntimeError(
                    "Another LiveExecutor instance is already running "
                    "(advisory lock 151001 is held)"
                )
            self._advisory_lock_acquired = True
            logger.info("Advisory lock 151001 acquired on dedicated connection")
        except Exception:
            if self._lock_conn is not None:
                try:
                    self.db.release_dedicated_connection(self._lock_conn)
                except Exception:
                    pass
                self._lock_conn = None
            raise

        # Issue #151: Log restored trailing positions for observability
        active = self._active_positions()
        if not active.empty and "trailing_enabled" in active.columns:
            trailing_positions = active[active["trailing_enabled"] == True]
            if not trailing_positions.empty:
                logger.info(
                    "Restored %d trailing position(s) from DB:",
                    len(trailing_positions),
                )
                for _, row in trailing_positions.iterrows():
                    logger.info(
                        "  position_id=%s ticker=%s step_reached=%s current_stop=%.6f",
                        int(row["id"]),
                        row["ticker"],
                        row.get("step_reached"),
                        float(row.get("current_stop_price") or row["stop_price"]),
                    )

        # Issue #176: a restart must not clear an active drawdown breach, or the
        # operator could resume trading for the rest of an MSK day that already
        # hit max_daily_loss_pct simply by bouncing the process.
        self._restore_risk_breach_state()

        # Issue #178: adopt the stored global kill switch BEFORE the first loop
        # iteration. Silent on purpose - this is the process reading the state an
        # operator already set, not a transition, so it must not fire an alert.
        # The in-memory default is fail-safe ON, so a database without migration
        # 20260928_001 keeps entries blocked until the row exists.
        self._read_live_kill_switch()
        logger.info(
            "Global live kill switch at startup: %s (source=%s)",
            "ON" if self.config.get("live_kill_switch") else "OFF",
            self._live_kill_switch_source,
        )

    def _load_instruments(self) -> None:
        frame = self.db.select(
            """
            SELECT ticker, figi, lot_size, min_price_increment
            FROM trading.instruments
            WHERE ticker = ANY(%s)
              AND figi IS NOT NULL
              AND lot_size IS NOT NULL
            """,
            (self.tickers,),
        ).to_dataframe()
        self.instruments = {
            str(row["ticker"]): {
                "instrument_id": str(row["figi"]),
                "lot_size": int(row["lot_size"]),
                # Issue #151: load min_price_increment for tick-aligned stop prices.
                # Falls back to 0.01 if NULL (safe default for most MOEX equities).
                "min_price_increment": float(row["min_price_increment"])
                if pd.notna(row.get("min_price_increment")) and float(row["min_price_increment"]) > 0
                else 0.01,
            }
            for _, row in frame.iterrows()
            if int(row["lot_size"]) > 0 and str(row["figi"]).strip()
        }

    def _filter_config(self) -> Dict[str, Any]:
        return {
            **self.strategy_config,
            "imbalance_threshold": self.config["imbalance_threshold"],
        }

    def _refresh_kill_switch(self) -> None:
        """Read both kill switches and alert on every transition.

        Issue #151 introduced the trailing switch, #177 made its transitions
        operator-visible, #178 adds the GLOBAL entry switch. Both are read here,
        once per loop iteration, and both keep the same alerting rules:

        * a transition is a one-shot event (decision D2 - no debounce);
        * ``critical`` only for the ON direction;
        * the persisted metrics snapshot is flushed immediately after a
          transition (decision D5), because the switch state is exactly what the
          monitoring API is asked about;
        * the two switches alert independently - an operator who stops entries
          must not receive a message about trailing, and vice versa.

        The flags themselves are owned by :meth:`_read_kill_switch` and
        :meth:`_read_live_kill_switch`.
        """
        previous_trailing = bool(self.config.get("trailing_kill_switch", False))
        previous_global = bool(self.config.get("live_kill_switch", True))
        self._read_kill_switch()
        self._read_live_kill_switch()
        current_trailing = bool(self.config.get("trailing_kill_switch", False))
        current_global = bool(self.config.get("live_kill_switch", True))

        # Order is deliberate: the trailing switch existed first (#151/#177) and
        # keeps its position in the alert stream, so a consumer that reads the
        # first message of a refresh still sees what it saw before #178.
        if current_trailing != previous_trailing:
            self._notify(
                "kill_switch_on" if current_trailing else "kill_switch_off",
                "Kill switch ВКЛЮЧЁН" if current_trailing else "Kill switch ВЫКЛЮЧЕН",
                [
                    (
                        "Эффект",
                        "трейлинг-переносы остановлены, выставленные стопы сохранены"
                        if current_trailing
                        else "трейлинг-переносы снова разрешены",
                    ),
                    ("Источник", self._kill_switch_source),
                ],
                critical=current_trailing,
            )
        if current_global != previous_global:
            self._notify(
                "kill_switch_on" if current_global else "kill_switch_off",
                (
                    "Глобальный kill switch ВКЛЮЧЁН"
                    if current_global
                    else "Глобальный kill switch ВЫКЛЮЧЕН"
                ),
                [
                    (
                        "Эффект",
                        "новые входы отклоняются, открытые позиции и их стопы сохранены"
                        if current_global
                        else "новые входы снова разрешены",
                    ),
                    ("Источник", self._live_kill_switch_source),
                ],
                critical=current_global,
            )
        if current_global != previous_global or current_trailing != previous_trailing:
            # Decision D5: the kill switches are exactly the state the monitoring
            # API is asked about, so the snapshot must not lag behind the alert.
            self._flush_metrics(force=True)

    def _read_kill_switch(self) -> None:
        """Read trailing_kill_switch from trading.app_settings (Issue #151).

        Updates self.config['trailing_kill_switch'] from DB.
        On error: sets kill switch ON (fail-safe) and logs warning.
        """
        try:
            result = self.db.select(
                """
                SELECT value FROM trading.app_settings
                WHERE key = 'trailing_kill_switch'
                """
            ).to_dataframe()
            if result.empty:
                logger.warning(
                    "trailing_kill_switch not found in trading.app_settings; "
                    "defaulting to False"
                )
                self.config["trailing_kill_switch"] = False
                self._kill_switch_source = "app_settings:missing_key"
            else:
                value = result.iloc[0]["value"]
                # value is JSONB, may be bool or string
                if isinstance(value, bool):
                    self.config["trailing_kill_switch"] = value
                elif isinstance(value, str):
                    self.config["trailing_kill_switch"] = value.lower() == "true"
                else:
                    self.config["trailing_kill_switch"] = bool(value)
                self._kill_switch_source = "app_settings"
        except Exception as exc:
            logger.warning(
                "Failed to read trailing_kill_switch from DB: %s; "
                "defaulting to True (fail-safe)",
                exc,
            )
            self.config["trailing_kill_switch"] = True
            self._kill_switch_source = f"db_error:{type(exc).__name__}"

    def _read_live_kill_switch(self) -> None:
        """Read the GLOBAL ``live_kill_switch`` from trading.app_settings (#178).

        Decision D2 - fail-safe by construction. A missing row, a NULL value or
        any database error leaves the switch ON, so an executor that lost access
        to its emergency stop blocks new entries instead of continuing to trade.
        Existing positions are never touched in either state: protection stays
        with the broker stops armed by #175 and there is no flatten.

        The trailing switch keeps its own reader (:meth:`_read_kill_switch`) with
        its historical fail-*open* default for a missing key; the two flags are
        independent, and so are their provenance strings.
        """
        try:
            result = self.db.select(
                """
                SELECT value FROM trading.app_settings
                WHERE key = %s
                """,
                (LIVE_KILL_SWITCH_KEY,),
            ).to_dataframe()
            if result.empty:
                logger.warning(
                    "%s not found in trading.app_settings; the global kill switch "
                    "stays ON (fail-safe). Run `alembic upgrade head` "
                    "(migration 20260928_001_live_trading_kill_switch).",
                    LIVE_KILL_SWITCH_KEY,
                )
                self.config["live_kill_switch"] = True
                self._live_kill_switch_source = "app_settings:missing_key"
                return
            raw = result.iloc[0]["value"]
            if raw is None or (isinstance(raw, float) and math.isnan(raw)):
                # NULL is not "false": an unreadable switch stays ON.
                logger.warning(
                    "%s is NULL in trading.app_settings; the global kill switch "
                    "stays ON (fail-safe)",
                    LIVE_KILL_SWITCH_KEY,
                )
                self.config["live_kill_switch"] = True
                self._live_kill_switch_source = "app_settings:null_value"
                return
            self.config["live_kill_switch"] = _coerce_bool(raw)
            self._live_kill_switch_source = "app_settings"
        except Exception as exc:
            logger.warning(
                "Failed to read %s from DB: %s; the global kill switch stays ON "
                "(fail-safe)",
                LIVE_KILL_SWITCH_KEY,
                exc,
            )
            self.config["live_kill_switch"] = True
            self._live_kill_switch_source = f"db_error:{type(exc).__name__}"

    # --- Issue #176: live equity snapshots and daily drawdown gate -----------

    def _scalar(self, frame: Any, column: str, default: Any = None) -> Any:
        """Read one scalar out of a possibly empty or mismatched DataFrame.

        Defensive on purpose: an equity snapshot must never raise because a
        result set lacks the aggregate column (a stale view, a fake in tests, a
        partially migrated database). Callers get ``default`` instead.
        """
        try:
            if frame is None or frame.empty or column not in frame.columns:
                return default
            value = frame.iloc[0][column]
        except (AttributeError, IndexError, KeyError, TypeError):
            return default
        if value is None:
            return default
        try:
            if pd.isna(value):
                return default
        except (TypeError, ValueError):
            pass
        return value

    def _realized_pnl_rub(self) -> float:
        """Sum of ``pnl_rub`` over every closed live position.

        Observability only. It is deliberately NOT part of the equity formula:
        ``check_balance()`` already contains the proceeds of those closes, so
        adding it again would double count realized PnL and understate the
        drawdown the entry gate is measured against.
        """
        frame = self.db.select(
            """
            SELECT COALESCE(SUM(pnl_rub), 0) AS realized_pnl_rub
            FROM trading.live_positions
            WHERE status LIKE 'closed%'
            """
        ).to_dataframe()
        return _finite_float(self._scalar(frame, "realized_pnl_rub", 0.0), 0.0)

    def _daily_peak_equity(self, session_key: Any, equity: float) -> float:
        """Peak equity inside the MSK trading day, including this snapshot.

        Scoping the peak to ``session_key`` is what makes ``max_daily_loss_pct``
        a daily limit. A lifetime peak would turn it into an all-time drawdown
        limit that can block entries forever.
        """
        frame = self.db.select(
            """
            SELECT MAX(peak_equity_rub) AS peak_equity_rub
            FROM trading.live_equity
            WHERE session_key = %s
            """,
            (session_key,),
        ).to_dataframe()
        stored = self._scalar(frame, "peak_equity_rub", None)
        if stored is None:
            return equity
        return max(equity, _finite_float(stored, equity))

    def _all_time_peak_equity(self, equity: float) -> float:
        """Lifetime peak equity, kept separately for monitoring only."""
        frame = self.db.select(
            """
            SELECT MAX(peak_equity_all_time_rub) AS peak_equity_all_time_rub
            FROM trading.live_equity
            """
        ).to_dataframe()
        stored = self._scalar(frame, "peak_equity_all_time_rub", None)
        if stored is None:
            return equity
        return max(equity, _finite_float(stored, equity))

    def _compute_live_equity(self) -> Optional[Dict[str, float]]:
        """Read cash and holdings from the broker, or None when rate-limited.

        ``equity = cash + market_value`` where cash is the free RUB balance and
        market_value marks every portfolio position at its current price.
        ``None`` means the token bucket had no spare token this cycle; the
        caller skips the snapshot rather than delaying stop protection.
        """
        cash = self._broker_call(
            "check_balance", blocking=False, priority="equity"
        )
        if cash is None:
            return None
        positions = self._broker_call(
            "get_positions", blocking=False, priority="equity"
        )
        if positions is None:
            return None
        cash_rub = _finite_float(cash, 0.0)
        market_value = 0.0
        cost_basis = 0.0
        unpriced: Dict[str, float] = {}
        stale_priced: Dict[str, Dict[str, float]] = {}

        # Issue #220: live universe for risk gate scoping.
        # Positions outside the configured universe do not reduce
        # risk_equity: the terminal is not responsible for holdings
        # it did not open, and an unpriced external holding must not
        # manufacture a phantom drawdown breach on the account.
        # Issue #220: scope the drawdown gate to the instruments the terminal
        # is configured to trade. Primary source is self.instruments (built in
        # initialize()); fall back to the DB universe only when the executor has
        # not populated instruments, which keeps legacy unit fixtures working.
        live_universe = set(self.instruments.keys())
        if not live_universe:
            live_universe = set(get_live_trading_universe(self.db))

        risk_market_value = 0.0
        unpriced_in_universe: Dict[str, float] = {}

        for position in positions or ():
            quantity = _finite_float(getattr(position, "quantity", None), 0.0)
            if quantity == 0:
                continue
            ticker = str(getattr(position, "ticker", None) or "?")
            current = self._mark_price(getattr(position, "current_price", None))
            average = self._mark_price(getattr(position, "average_price", None))
            price = current if current is not None else average
            if price is None:
                # Issue #191: the broker cannot price this holding at all. It
                # stays out of market_value rather than being guessed at, but it
                # is counted, published and alerted: cash already fell when the
                # position was bought, so dropping its notional understates
                # equity and can latch a drawdown breach that never happened.
                unpriced[ticker] = unpriced.get(ticker, 0.0) + quantity
                if ticker in live_universe:
                    # Issue #220: unpriced holding inside the universe is a
                    # data-quality problem for the terminal's own book.
                    unpriced_in_universe[ticker] = (
                        unpriced_in_universe.get(ticker, 0.0) + quantity
                    )
                    logger.warning(
                        "live equity: no usable price for holding %s (qty=%.0f) "
                        "in LIVE_UNIVERSE; excluded from risk_equity - "
                        "risk gate may be understated",
                        ticker,
                        quantity,
                    )
                else:
                    # Issue #220: unpriced holding outside the universe is an
                    # external position; it must not reduce risk_equity.
                    logger.info(
                        "live equity: no usable price for holding %s (qty=%.0f) "
                        "outside LIVE_UNIVERSE; excluded from risk_equity "
                        "(reporting only)",
                        ticker,
                        quantity,
                    )
                logger.warning(
                    "live equity: no usable price for holding %s (qty=%.0f); "
                    "excluded from market_value - equity is understated",
                    ticker,
                    quantity,
                )
                continue
            market_value += price * quantity
            # Issue #220: only priced holdings inside the configured live
            # universe count toward the risk gate equity.
            if ticker in live_universe:
                risk_market_value += price * quantity
            if current is None:
                # Issue #191: current_price was unusable, so this holding is
                # marked at its average cost. Equity stays whole (no phantom
                # drawdown) but intraday moves are invisible until the broker
                # quotes it again - tracked and reported on its own.
                stale_priced[ticker] = {"price": price, "quantity": quantity}
            if average is not None:
                cost_basis += average * quantity
        self._report_holding_marks(unpriced, stale_priced)
        return {
            "cash_rub": cash_rub,
            "market_value_rub": market_value,
            "equity_rub": cash_rub + market_value,
            # Issue #220: risk gate equity - terminal universe holdings only.
            # An external holding without a price must not manufacture a
            # phantom drawdown breach on the account.
            "risk_market_value_rub": risk_market_value,
            "risk_equity_rub": cash_rub + risk_market_value,
            "unpriced_in_universe_tickers": sorted(unpriced_in_universe.keys()),
            "unrealized_pnl_rub": market_value - cost_basis,
        }

    @staticmethod
    @staticmethod
    def _mark_price(value: Any) -> Optional[float]:
        """A usable holding price, or ``None`` (Issue #191).

        The broker sends ``current_price`` / ``average_price`` as a MoneyValue
        that is occasionally a zero-filled placeholder while a fresh position is
        still being costed. Zero is not a price: marking a holding at 0 rubles
        deletes its whole notional from ``market_value`` while ``cash`` has
        already dropped by the same amount, so equity loses the position and the
        daily drawdown gate latches a phantom breach. Only a positive finite
        number is accepted; everything else is reported as "not measurable".
        """
        number = _finite_float(value, math.nan)
        if math.isnan(number) or number <= 0:
            return None
        return number

    def _report_holding_marks(
        self,
        unpriced: Dict[str, float],
        stale_priced: Dict[str, Dict[str, float]],
    ) -> None:
        """Publish and alert on the marking quality of one snapshot (#191).

        Both degradations used to be invisible: the operator only received the
        resulting ``risk_breach`` alert with no way to tell a real loss from a
        position the broker could not price. The counters feed ``get_metrics()``,
        the ticker lists feed the monitoring API, and Telegram gets one debounced
        critical message per ticker plus a single resolution message when the
        broker starts quoting it again.
        """
        self.holdings_unpriced_total += len(unpriced)
        self.holdings_stale_priced_total += len(stale_priced)
        self.unpriced_holding_tickers = sorted(unpriced)
        self.stale_priced_holding_tickers = sorted(stale_priced)

        for ticker in sorted(unpriced):
            self._unpriced_alerted.add(ticker)
            if not bool(self.alerting.get('no_price_alert_enabled', False)):
                continue
            self._notify(
                f"unpriced_holding:{ticker}",
                "Позиция без цены: equity занижен",
                [
                    ("Тикер", ticker),
                    ("Штук", int(unpriced[ticker])),
                    ("Причина", "current_price и average_price отсутствуют или <= 0"),
                    (
                        "Эффект",
                        "позиция исключена из market_value - просадка может быть фантомной",
                    ),
                    ("Событий всего", self.holdings_unpriced_total),
                ],
                critical=True,
                dedupe=True,
            )
        for ticker in sorted(self._unpriced_alerted - set(unpriced)):
            self._unpriced_alerted.discard(ticker)
            if not bool(self.alerting.get('no_price_alert_enabled', False)):
                continue
            self._notify(
                f"unpriced_holding_resolved:{ticker}",
                "Цена позиции появилась: equity снова полный",
                [
                    ("Тикер", ticker),
                    ("Эффект", "позиция снова входит в market_value"),
                ],
            )
        for ticker in sorted(stale_priced):
            detail = stale_priced[ticker]
            mark_price = detail["price"]
            self._notify(
                f"holding_marked_at_average:{ticker}",
                "Позиция отмечена по средней цене",
                [
                    ("Тикер", ticker),
                    ("Цена", f"{mark_price:.6f}"),
                    ("Штук", int(detail["quantity"])),
                    ("Причина", "current_price отсутствует или <= 0"),
                    (
                        "Эффект",
                        "equity полный, но внутридневное движение не видно",
                    ),
                ],
                critical=True,
                dedupe=True,
            )

    def _account_id(self) -> Optional[str]:
        """Account id stamped on every live_equity row (Issue #176).

        The broker client is authoritative: ``TINVEST_SANDBOX_ACC`` may be empty,
        in which case the client discovers the account lazily on its first call
        and caches it on ``account_id``. Resolution is therefore retried until a
        value appears instead of being cached on the first, possibly empty read.
        Called after ``_compute_live_equity()``, so discovery has already run.
        The id is persisted but never logged.
        """
        if self._account_id_value:
            return self._account_id_value
        value = getattr(self.broker, "account_id", None)
        if not value:
            try:
                value = load_settings().api.sandbox_account_id
            except Exception:  # noqa: BLE001 - a snapshot must not depend on config
                value = ""
        value = str(value or "").strip()
        self._account_id_value = value or None
        return self._account_id_value

    def _activate_risk_breach(
        self,
        *,
        session_key: Any,
        equity: float,
        peak: float,
        drawdown_pct: float,
        max_daily_loss_pct: float,
    ) -> None:
        """Latch the daily drawdown breach and log it once (Issue #176).

        Only *new* entries are blocked. Existing positions keep their broker
        stops and the monitor loop keeps re-arming any that are missing - there
        is no forced flatten (Product Owner decision of 2026-09-18, Epic #172).
        """
        self._risk_breach_active = True
        self._risk_breach_session_key = session_key
        self.risk_breach_total += 1
        logger.critical(
            "RISK BREACH: live drawdown %.4f%% >= max_daily_loss_pct %.4f%% "
            "(equity=%.2f peak=%.2f session_key=%s) - new entries blocked, "
            "existing stops preserved; auto-resets on the next MSK trading day "
            "or when trading.app_settings.%s is set to true",
            drawdown_pct,
            max_daily_loss_pct,
            equity,
            peak,
            session_key,
            self.config.get("risk_breach_reset_key") or RISK_BREACH_RESET_KEY,
        )
        # Issue #177: the latch already fires once per session, so the alert is
        # a one-shot event and needs no debounce (decision D2).
        # Issue #191: the alert now carries the measurement behind the number.
        # During the 28.09 incident the only thing the operator received was a
        # drawdown percentage with no way to see that it came from a portfolio the
        # broker could not price - so the cash / market_value split and the list
        # of unmeasurable holdings are published right next to it.
        cash_rub = self.last_cash_rub
        market_value_rub = self.last_market_value_rub
        cash_text = "нет данных" if cash_rub is None else f"{cash_rub:.2f} RUB"
        market_value_text = (
            "нет данных"
            if market_value_rub is None
            else f"{market_value_rub:.2f} RUB"
        )
        unpriced_text = ", ".join(self.unpriced_holding_tickers) or "нет"
        stale_text = ", ".join(self.stale_priced_holding_tickers) or "нет"
        self._notify(
            "risk_breach",
            "Превышен дневной лимит убытка",
            [
                ("Просадка", f"{drawdown_pct:.4f}%"),
                ("Лимит", f"{max_daily_loss_pct:.4f}%"),
                ("Equity", f"{equity:.2f} RUB"),
                ("Пик дня", f"{peak:.2f} RUB"),
                ("Кэш", cash_text),
                ("Стоимость позиций", market_value_text),
                ("Без цены", unpriced_text),
                ("По средней цене", stale_text),
                ("Сессия", session_key),
                ("Эффект", "новые входы заблокированы, стопы сохранены"),
            ],
            critical=True,
        )
        # Issue #191: push the monitoring snapshot out immediately instead of
        # waiting for the paced flush (``metrics_flush_seconds``, 300 by default).
        # Without this the panel could keep serving the pre-breach row for minutes
        # after the gate had already stopped every new entry. ``_flush_metrics``
        # never raises, so a dead database cannot break the trading loop.
        self._flush_metrics(force=True)

    def _clear_risk_breach(self, *, reason: str) -> None:
        """Release a latched breach; idempotent and logged on transition only."""
        if not self._risk_breach_active:
            return
        previous_session_key = self._risk_breach_session_key
        self._risk_breach_active = False
        self._risk_breach_session_key = None
        self.risk_breach_resets_total += 1
        logger.info(
            "risk breach cleared: reason=%s previous_session_key=%s",
            reason,
            previous_session_key,
        )
        # Issue #177: recovery is as important as the breach - without it the
        # operator keeps guessing whether entries are still blocked.
        self._notify(
            "risk_breach_cleared",
            "Блокировка по дневной просадке снята",
            [
                ("Причина", reason),
                ("Предыдущая сессия", previous_session_key),
                ("Эффект", "новые входы снова разрешены"),
            ],
        )

    def _restore_risk_breach_state(self) -> None:
        """Re-latch a breach that is already true for today's MSK session.

        Called from ``initialize()``. Without it, restarting the executor would
        silently disarm the gate for the rest of a day that already breached.
        """
        session_key = self.now_fn().date()
        self._equity_session_key = session_key
        try:
            frame = self.db.select(
                """
                SELECT risk_breach, drawdown_pct, equity_rub, peak_equity_rub
                FROM trading.live_equity
                WHERE session_key = %s
                ORDER BY timestamp DESC
                LIMIT 1
                """,
                (session_key,),
            ).to_dataframe()
        except Exception as exc:  # noqa: BLE001 - startup must not depend on it
            logger.warning(
                "Cannot restore live risk-breach state for session_key=%s: %s: %s",
                session_key,
                type(exc).__name__,
                exc,
            )
            return
        if not _coerce_bool(self._scalar(frame, "risk_breach", False)):
            return
        self._risk_breach_active = True
        self._risk_breach_session_key = session_key
        drawdown_pct = self._scalar(frame, "drawdown_pct", None)
        equity_rub = self._scalar(frame, "equity_rub", None)
        peak_equity_rub = self._scalar(frame, "peak_equity_rub", None)
        logger.critical(
            "Restored active risk breach for session_key=%s "
            "(drawdown_pct=%s equity_rub=%s peak_equity_rub=%s) - "
            "new entries stay blocked until the next MSK day or a manual reset",
            session_key,
            drawdown_pct,
            equity_rub,
            peak_equity_rub,
        )
        # Issue #177: a restart must not hide an already-latched breach.
        self._notify(
            "risk_breach_restored",
            "После перезапуска восстановлена блокировка по просадке",
            [
                ("Сессия", session_key),
                ("Просадка", drawdown_pct),
                ("Equity", equity_rub),
                ("Пик дня", peak_equity_rub),
                ("Эффект", "новые входы заблокированы до следующего дня MSK"),
            ],
            critical=True,
        )

    def _refresh_risk_breach_reset(self) -> None:
        """Consume the manual breach-reset switch from ``trading.app_settings``.

        The flag is self-consuming: once honoured it is written back as ``false``
        so a stale ``true`` cannot disarm a later breach. Read or write failures
        are warnings only and leave the gate exactly as it was.
        """
        key = str(self.config.get("risk_breach_reset_key") or RISK_BREACH_RESET_KEY)
        try:
            frame = self.db.select(
                """
                SELECT value FROM trading.app_settings
                WHERE key = %s
                """,
                (key,),
            ).to_dataframe()
            if not _coerce_bool(self._scalar(frame, "value", False)):
                return
            self._clear_risk_breach(reason=f"manual_reset:{key}")
            self.db.execute(
                """
                INSERT INTO trading.app_settings (key, value, updated_at)
                VALUES (%s, 'false'::jsonb, now())
                ON CONFLICT (key)
                DO UPDATE SET value = 'false'::jsonb, updated_at = now()
                """,
                (key,),
            )
        except Exception as exc:  # noqa: BLE001 - a reset failure is not fatal
            logger.warning(
                "Failed to consume %s from trading.app_settings: %s: %s",
                key,
                type(exc).__name__,
                exc,
            )

    def _risk_gate(self) -> Optional[Dict[str, Any]]:
        """Return a skip payload when the daily drawdown gate blocks entries.

        Fail-open by design: before the first snapshot there is nothing to
        measure, and blocking every entry on a rate-limit hiccup would be worse
        than trading one cycle without a fresh drawdown reading. The condition
        is logged loudly once so it cannot pass unnoticed.
        """
        if self._risk_breach_active:
            last = self.last_equity or {}
            return {
                "reason": RISK_SKIP_REASON_BREACH,
                "details": {
                    "drawdown_pct": last.get("drawdown_pct"),
                    "max_daily_loss_pct": _finite_float(
                        self.config.get("max_daily_loss_pct"), 0.0
                    ),
                    "equity_rub": last.get("equity_rub"),
                    "peak_equity_rub": last.get("peak_equity_rub"),
                    "session_key": str(
                        last.get("session_key") or self._risk_breach_session_key or ""
                    ),
                    # Issue #191: a rejection has to say whether the drawdown it
                    # acted on was measured on a portfolio the broker could price.
                    "unpriced_holdings": ",".join(self.unpriced_holding_tickers)
                    or None,
                },
            }
        if (
            self.last_equity is None
            and bool(self.config.get("equity_snapshot_enabled", True))
            and not self._risk_gate_warned
        ):
            self._risk_gate_warned = True
            logger.warning(
                "Live equity risk gate has no snapshot yet; entries are NOT "
                "blocked (fail-open) until the first trading.live_equity row "
                "is written"
            )
        return None

    def _write_live_equity(self) -> Optional[Dict[str, Any]]:
        """Snapshot the account equity into ``trading.live_equity`` and re-evaluate
        the daily drawdown gate. Runs once per executor cycle (Issue #176).

        Every failure path is contained: a risk snapshot must never break the
        trading loop (Epic #172 task D), and a missing rate-limit token defers
        the snapshot instead of delaying stop protection.

        Returns:
            The snapshot dict that was persisted, or None when it was disabled,
            deferred by the rate limiter, or failed.
        """
        if not bool(self.config.get("equity_snapshot_enabled", True)):
            return None
        try:
            computed = self._compute_live_equity()
            if computed is None:
                self.equity_snapshot_skipped_total += 1
                logger.debug(
                    "live equity snapshot deferred: rate-limit reserve is busy"
                )
                return None

            now = self.now_fn()
            session_key = now.date()
            # A new MSK trading day resets the daily peak, which is also the
            # automatic breach reset: max_daily_loss_pct is a per-day limit.
            if (
                self._equity_session_key is not None
                and self._equity_session_key != session_key
            ):
                self._clear_risk_breach(reason="new_msk_session_day")
            self._equity_session_key = session_key

            # Issue #220: separate the risk-gate equity from the reported
            # account equity. The drawdown gate must see only the terminal
            # universe (risk_equity_rub). The persisted/reporting equity_rub
            # remains cash + all priced broker holdings.
            equity = _finite_float(computed["risk_equity_rub"], 0.0)
            reporting_equity = _finite_float(computed["equity_rub"], 0.0)
            peak = self._daily_peak_equity(session_key, equity)
            peak_all_time = self._all_time_peak_equity(equity)
            drawdown_pct = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
            max_daily_loss_pct = _finite_float(
                self.config.get("max_daily_loss_pct"), 0.0
            )
            breached = (
                max_daily_loss_pct > 0 and drawdown_pct >= max_daily_loss_pct
            )

            snapshot: Dict[str, Any] = {
                "timestamp": now,
                "session_key": session_key,
                "equity_rub": round(reporting_equity, 4),
                "cash_rub": round(_finite_float(computed["cash_rub"]), 4),
                "market_value_rub": round(
                    _finite_float(computed["market_value_rub"]), 4
                ),
                "realized_pnl_rub": round(self._realized_pnl_rub(), 4),
                "unrealized_pnl_rub": round(
                    _finite_float(computed["unrealized_pnl_rub"]), 4
                ),
                "peak_equity_rub": round(peak, 4),
                "peak_equity_all_time_rub": round(peak_all_time, 4),
                "drawdown_pct": round(drawdown_pct, 4),
                "open_positions": int(len(self._active_positions())),
                # A latched breach stays true for the rest of the session_key
                # even if equity recovers, so the persisted flag and the gate
                # cannot disagree within one day.
                # Issue #220: risk-gate equity (terminal-universe holdings only)
            # plus the unpriced-in-universe bookkeeping, exposed for tests and
            # metrics. Deliberately NOT in LIVE_EQUITY_INSERT_COLUMNS, so the
            # live_equity row keeps its 16-column contract untouched.
            "risk_equity_rub": round(equity, 4),
            "risk_market_value_rub": round(
                _finite_float(computed["risk_market_value_rub"]), 4
            ),
            "unpriced_in_universe_tickers": computed[
                "unpriced_in_universe_tickers"
            ],
            "risk_breach": bool(breached or self._risk_breach_active),
                "account_id": self._account_id(),
                "strategy_name": self.strategy_name or None,
            }

            self.db.execute(
                """
                INSERT INTO trading.live_equity (
                    timestamp, session_key, equity_rub, cash_rub, market_value_rub,
                    realized_pnl_rub, unrealized_pnl_rub, peak_equity_rub,
                    peak_equity_all_time_rub, drawdown_pct, open_positions,
                    risk_breach, account_id, strategy_name, created_at
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                """,
                tuple(snapshot[column] for column in LIVE_EQUITY_INSERT_COLUMNS),
            )

            self.equity_snapshots_total += 1
            self.last_equity = snapshot
            # Issue #191: keep the cash / market_value split of the very snapshot
            # the drawdown was measured from. A phantom breach is recognisable by
            # cash falling while market_value never picked the notional up, so
            # that comparison must be available in the alert and in the metrics.
            self.last_cash_rub = float(snapshot["cash_rub"])
            self.last_market_value_rub = float(snapshot["market_value_rub"])
            if breached and not self._risk_breach_active:
                self._activate_risk_breach(
                    session_key=session_key,
                    equity=equity,
                    peak=peak,
                    drawdown_pct=drawdown_pct,
                    max_daily_loss_pct=max_daily_loss_pct,
                )
            logger.info(
                "live_equity_snapshot session_key=%s equity=%.2f cash=%.2f "
                "market_value=%.2f peak=%.2f drawdown_pct=%.4f open_positions=%d "
                "risk_breach=%s",
                session_key,
                equity,
                snapshot["cash_rub"],
                snapshot["market_value_rub"],
                peak,
                drawdown_pct,
                snapshot["open_positions"],
                snapshot["risk_breach"],
            )
            return snapshot
        except Exception as exc:  # noqa: BLE001 - never break the trading loop
            self.equity_snapshot_errors_total += 1
            logger.warning(
                "live equity snapshot failed: %s: %s", type(exc).__name__, exc
            )
            # Issue #177: a dead equity snapshot blinds the daily drawdown gate,
            # so it is an operator event. It repeats every cycle while the fault
            # lasts - exactly the case the debounce window was added for (#176).
            self._notify(
                "equity_snapshot_error",
                "Снимок equity не записан: гейт просадки ослеплён",
                [
                    ("Ошибка", type(exc).__name__),
                    ("Сбоев всего", self.equity_snapshot_errors_total),
                    ("Эффект", "дневной лимит убытка не пересчитывается"),
                ],
                critical=True,
                dedupe=True,
            )
            return None

    def _active_positions(self) -> pd.DataFrame:
        return self.db.select(
            """
            SELECT *
            FROM trading.live_positions
            WHERE status IN ('pending', 'open')
            ORDER BY id
            """
        ).to_dataframe()

    def _skip_signal(
        self,
        ticker: str,
        reason: str,
        *,
        warning: bool = False,
        **values: Any,
    ) -> Dict[str, Any]:
        details = " ".join(f"{key}={value}" for key, value in values.items())
        message = "Live signal skipped: ticker=%s reason=%s"
        args: list[Any] = [ticker, reason]
        if details:
            message += " %s"
            args.append(details)
        log = logger.warning if warning else logger.info
        log(message, *args)
        
        # Issue #216: Log rejection to DB
        self._record_signal_log(
            ticker=ticker,
            outcome="rejected",
            reason=reason,
            details={"values": values},
        )
        
        return {"executed": False, "reason": reason}

    def _latest_orderbook(self, ticker: str) -> tuple[Optional[float], Optional[float]]:
        """Return latest fresh imbalance and its age in seconds."""
        frame = self.db.select(
            """
            SELECT timestamp, bid_depth, ask_depth
            FROM trading.online_orderbook_aggregates
            WHERE ticker=%s
            ORDER BY timestamp DESC
            LIMIT 1
            """,
            (ticker,),
        ).to_dataframe()
        if frame.empty:
            return None, None

        row = frame.iloc[0]
        observed_at = pd.Timestamp(row["timestamp"]).to_pydatetime()
        if observed_at.tzinfo is not None:
            observed_at = observed_at.astimezone(
                timezone(timedelta(hours=3))
            ).replace(tzinfo=None)
        age_seconds = max(0.0, (_now_msk_naive() - observed_at).total_seconds())
        max_age_seconds = (
            float(get_orderbook_imbalance_config()["max_age_minutes"]) * 60
        )
        if age_seconds > max_age_seconds:
            return None, age_seconds
        return (
            calculate_volume_imbalance(row.get("bid_depth"), row.get("ask_depth")),
            age_seconds,
        )


    def _record_signal_log(
        self,
        ticker: str,
        outcome: str,  # "executed" or "rejected"
        reason: str,
        *,
        signal_ts=None,
        entry_price=None,
        stop_price=None,
        take_price=None,
        imbalance=None,
        size_lots=None,
        position_id=None,
        strategy_name=None,
        details=None,
    ) -> None:
        """Write one row to trading.live_signal_log (Issue #216).

        Fail-open: logging errors must never break the trading loop.
        """
        try:
            ts = signal_ts or self.now_fn()
            contour = self.contour_label
            
            sql = f"""
                INSERT INTO {{LIVE_SIGNAL_LOG_TABLE}} (
                    signal_ts, ticker, contour, outcome, reason,
                    entry_price, stop_price, take_price, imbalance, size_lots,
                    position_id, strategy_name, details
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """.replace("{LIVE_SIGNAL_LOG_TABLE}", LIVE_SIGNAL_LOG_TABLE)
            
            params = (
                ts,
                ticker,
                contour,
                outcome,
                reason[:64],
                entry_price,
                stop_price,
                take_price,
                imbalance,
                size_lots,
                position_id,
                strategy_name or getattr(self, "strategy_name", None),
                json.dumps(details or {}),
            )
            
            self.db.execute(sql, params)
        except Exception as exc:
            logger.warning(
                "Failed to record signal log: ticker=%s outcome=%s error_type=%s msg=%s",
                ticker, outcome, type(exc).__name__, str(exc)[:200],
            )

    def process_signal(
        self,
        ticker: str,
        decision: Dict[str, Any],
        *,
        signal_ts: Optional[datetime] = None,
        imbalance: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Validate and execute one BUY decision from ``StrategyEvaluator``."""
        if decision.get("action") not in (None, "enter"):
            return self._skip_signal(ticker, "not_buy_signal")
        # Issue #178: the GLOBAL emergency stop, evaluated before the session
        # window, the order book, sizing and any broker call - a stopped contour
        # must cost nothing and must not be reachable through any entry path.
        # Open positions are deliberately untouched: their broker stops stay
        # armed and nothing is flattened (Epic #172 red line).
        if bool(self.config.get("live_kill_switch", True)):
            self.kill_switch_rejections_total += 1
            return self._skip_signal(
                ticker,
                KILL_SWITCH_SKIP_REASON,
                warning=True,
                source=self._live_kill_switch_source,
            )
        # Issue #194: belt and braces behind the narrowed universe built by
        # initialize() - a direct process_signal() call (the drill, a manual
        # replay) can never make the canary contour enter another name.
        if self.canary_enabled and ticker != self.canary_ticker:
            self.canary_rejections_total += 1
            return self._skip_signal(
                ticker,
                CANARY_SKIP_REASON_UNIVERSE,
                warning=True,
                canary_ticker=self.canary_ticker,
            )
        now = self.now_fn()
        # Issue #194: the #137 calendar gate, with the canary-only opt-in bypass
        # of the PO decision of 2026-10-03. An ordinary run reads exactly the
        # same ``is_entry_window()`` it always did.
        if not self._entry_window_open(now, source="signal"):
            session = get_moex_session_config()
            return self._skip_signal(
                ticker,
                "outside_entry_window",
                hour=now.strftime("%H:%M"),
                entry_start=session["entry_start_hour"],
                entry_end=session["entry_end_hour"],
            )
        if ticker not in self.instruments:
            return self._skip_signal(ticker, "unknown_instrument")

        # Issue #176: daily drawdown gate. Evaluated from the in-memory snapshot
        # so it costs no broker call and no query, and placed before every other
        # check so a breached account never reaches the order book or sizing.
        gate = self._risk_gate()
        if gate is not None:
            self.risk_gate_rejections_total += 1
            return self._skip_signal(
                ticker, gate["reason"], warning=True, **gate["details"]
            )

        entry_price = float(decision["entry_price"])
        stop_price = float(decision["stop"])
        take_price = float(decision["take"])
        if not (0 < stop_price < entry_price < take_price):
            return self._skip_signal(
                ticker,
                "invalid_price_levels",
                entry_price=entry_price,
                stop_price=stop_price,
                take_price=take_price,
            )

        active = self._active_positions()
        if len(active) >= int(self.config["max_open_positions"]):
            return self._skip_signal(
                ticker,
                "max_open_positions",
                open_positions=len(active),
                max_open_positions=int(self.config["max_open_positions"]),
            )
        if not active.empty and ticker in set(active["ticker"].astype(str)):
            return self._skip_signal(
                ticker,
                "duplicate_ticker",
                open_positions=len(active),
            )

        orderbook_age_seconds: Optional[float] = None
        if imbalance is None:
            imbalance_value, orderbook_age_seconds = self._latest_orderbook(ticker)
        else:
            imbalance_value = imbalance
        max_age_seconds = (
            float(get_orderbook_imbalance_config()["max_age_minutes"]) * 60
        )
        if imbalance_value is None:
            return self._skip_signal(
                ticker,
                "stale_or_missing_orderbook",
                orderbook_age_seconds=(
                    "missing"
                    if orderbook_age_seconds is None
                    else round(orderbook_age_seconds, 3)
                ),
                max_age_seconds=max_age_seconds,
            )
        threshold = get_imbalance_threshold(self._filter_config())
        if not passes_imbalance_filter(imbalance_value, self._filter_config()):
            return self._skip_signal(
                ticker,
                "imbalance_below_threshold",
                imbalance=imbalance_value,
                imbalance_threshold=threshold,
                orderbook_age_seconds=(
                    "provided"
                    if orderbook_age_seconds is None
                    else round(orderbook_age_seconds, 3)
                ),
            )

        try:
            free_balance = self._broker_call("check_balance", priority="entry")
        except SandboxAPIError as exc:
            return self._skip_signal(
                ticker,
                "broker_error",
                warning=True,
                operation="check_balance",
                error_type=type(exc).__name__,
            )
        if float(free_balance) <= 0:
            return self._skip_signal(
                ticker,
                "insufficient_cash",
                free_rub=free_balance,
            )
        instrument = self.instruments[ticker]
        stop_distance_pct = (entry_price - stop_price) / entry_price * 100
        sizing = calculate_position_size(
            capital_rub=float(free_balance),
            stop_distance_pct=stop_distance_pct,
            price=entry_price,
            lot_size=instrument["lot_size"],
            risk_per_trade_pct=float(self.config["risk_per_trade_pct"]),
            max_position_pct=float(self.config["max_position_pct"]),
        )
        if sizing["size_lots"] <= 0:
            return self._skip_signal(
                ticker,
                sizing["reason"],
                free_rub=free_balance,
                size_lots=sizing["size_lots"],
                size_rub=round(sizing["size_rub"], 2),
                lot_size=instrument["lot_size"],
                lot_cost=entry_price * instrument["lot_size"],
                stop_distance_pct=round(stop_distance_pct, 6),
            )

        # Issue #194 (decision D3): the canary cap is applied to the sizer
        # result, never to the risk limits - the same LIVE_RISK gates ran above,
        # the canary only takes the smaller of the two sizes and says so through
        # its own reason code, so the canary report can tell "the risk budget
        # allowed 12 lots and the canary cut it to 1" from "risk allowed 1".
        entry_lots = int(sizing["size_lots"])
        sizing_reason = str(sizing["reason"])
        if self.canary_enabled and entry_lots > self.canary_max_lots:
            self.canary_capped_total += 1
            logger.info(
                "Live canary cap: ticker=%s size_lots=%s -> %s reason=%s "
                "sizer_reason=%s",
                ticker,
                entry_lots,
                self.canary_max_lots,
                CANARY_SIZING_REASON,
                sizing_reason,
            )
            entry_lots = self.canary_max_lots
            sizing_reason = CANARY_SIZING_REASON

        # Issue #176: absolute notional cap, on top of the relative
        # max_position_pct budget the sizer already applied. Measured on the
        # executable order (lots * lot_size * price) rather than on the sizer's
        # pre-rounding budget, so the min_lot branch that forces size_lots to 1
        # cannot slip a too-large position through.
        notional_rub = (
            float(entry_lots) * int(instrument["lot_size"]) * entry_price
        )
        max_position_size = _finite_float(self.config.get("max_position_size"), 0.0)
        if max_position_size > 0 and notional_rub > max_position_size:
            self.position_size_rejections_total += 1
            return self._skip_signal(
                ticker,
                RISK_SKIP_REASON_POSITION_SIZE,
                notional_rub=round(notional_rub, 2),
                max_position_size=round(max_position_size, 2),
                size_lots=entry_lots,
                lot_size=instrument["lot_size"],
                entry_price=entry_price,
            )

        # Issue #194 (decision D4): the FIRST of the two blocking canary pauses.
        # Nothing reaches the broker until the operator confirms THIS order, and
        # the prompt names the size, the ticker, the indicative levels and the
        # contour about to be traded - on the real contour the same sentence
        # means real money. Anything but an explicit yes stops the signal: the
        # canary never trades on a guess, a typo or a closed stdin.
        if self.canary_enabled and not self._canary_confirm_entry(
            ticker=ticker,
            lots=entry_lots,
            entry_price=entry_price,
            stop_price=stop_price,
            take_price=take_price,
        ):
            return self._skip_signal(
                ticker,
                CANARY_SKIP_REASON_CONFIRM,
                warning=True,
                phase="entry",
                size_lots=entry_lots,
                entry_price=entry_price,
            )

        try:
            entry_order = self._broker_call(
                "execute_order",
                instrument_id=instrument["instrument_id"],
                quantity=entry_lots,
                direction="buy",
                order_type="market",
                priority="entry",
            )
        except SandboxAPIError as exc:
            return self._skip_signal(
                ticker,
                "broker_error",
                warning=True,
                operation="execute_entry_order",
                error_type=type(exc).__name__,
                size_lots=entry_lots,
            )
        executed_lots = int(getattr(entry_order, "lots_executed", 0))
        stored_lots = executed_lots or entry_lots
        executed_price = getattr(entry_order, "executed_order_price", None)
        stored_entry_price = (
            float(executed_price) if executed_price is not None else entry_price
        )
        status = "open" if executed_lots > 0 else "pending"

        # Issue #151: Prepare trailing snapshot (0 broker calls).
        trailing_enabled = False
        trailing_steps_json = None
        risk_r = None
        current_stop = stop_price
        step_reached = 0

        if (
            self.config.get("live_trailing_enabled", True)
            and not self.config.get("trailing_kill_switch", False)
            and self.strategy_config.get("trailing_stop", {}).get("enabled", False)
        ):
            resolved = resolve_trailing_stop(self.strategy_config)
            if resolved["reasons"]:
                logger.warning(
                    "Live trailing SKIP: ticker=%s reasons=%s",
                    ticker,
                    ", ".join(resolved["reasons"]),
                )
            else:
                trailing_enabled = True
                trailing_steps_json = json.dumps(resolved["steps"])
                risk_r = round(float(stored_entry_price) - float(stop_price), 6)
                current_stop = stop_price
                logger.info(
                    "Live trailing ARMED: ticker=%s steps=%d risk_r=%.6f",
                    ticker,
                    len(resolved["steps"]),
                    risk_r,
                )

        position_id = self._insert_position(
            ticker=ticker,
            instrument_id=instrument["instrument_id"],
            signal_ts=signal_ts or decision.get("ts") or _now_msk_naive(),
            entry_price=stored_entry_price,
            lot_size=instrument["lot_size"],
            size_lots=stored_lots,
            stop_price=stop_price,
            take_price=take_price,
            broker_order_id=str(entry_order.order_id),
            status=status,
            trailing_enabled=trailing_enabled,
            trailing_steps=trailing_steps_json,
            risk_r=risk_r,
            current_stop_price=current_stop,
            step_reached=step_reached,
        )

        stop_armed = False
        take_placed = False
        if status == "open":
            # Issue #175: protection first — the broker STOP_LOSS is armed before
            # the take-profit limit, so the position is never left naked.
            stop_armed = bool(
                self._arm_broker_stop(
                    position_id=position_id,
                    ticker=ticker,
                    instrument_id=instrument["instrument_id"],
                    quantity=stored_lots,
                    stop_price=float(current_stop),
                )
            )
            try:
                self._place_take_order(
                    position_id,
                    instrument["instrument_id"],
                    stored_lots,
                    take_price,
                )
                take_placed = True
            except Exception as exc:
                logger.warning(
                    "Live protection pending: ticker=%s reason=broker_error "
                    "operation=place_take_order position_id=%s error_type=%s",
                    ticker,
                    position_id,
                    type(exc).__name__,
                )
                # Issue #177: the stop is already armed, so this is not an
                # unprotected position - but a missing take changes the exit plan
                # and the operator must see it with the entry.
                self._notify(
                    f"protection_pending:{ticker}",
                    "Вход исполнен, тейк-профит не выставлен",
                    [
                        ("Тикер", ticker),
                        ("Позиция", position_id),
                        ("Ошибка", type(exc).__name__),
                        ("Стоп", "выставлен" if stop_armed else "НЕ выставлен"),
                        ("Тейк", f"{float(take_price):.4f}"),
                    ],
                    critical=True,
                )
                # Issue #194: a canary run still reaches the second pause, so the
                # operator confirms - or retries - a position whose take never
                # made it to the exchange, instead of the process returning
                # behind their back. The ordinary path keeps its early return.
                if not self.canary_enabled:
                    return {
                        "executed": True,
                        "reason": "protection_pending",
                        "position_id": position_id,
                    }

        logger.info(
            "Live BUY submitted: ticker=%s status=%s size_lots=%s position_id=%s",
            ticker,
            status,
            stored_lots,
            position_id,
        )
        # Issue #177: an entry is a rare one-shot event - no debounce (decision D2).
        # Issue #194: a canary entry carries its own flag lines, so an operator
        # reading the chat can never mistake a one-lot canary for an ordinary
        # position; an ordinary run keeps the exact body #177 shipped.
        self._notify(
            "live_entry",
            f"Открыта live-позиция ({self.contour_label})",
            [
                ("Тикер", ticker),
                ("Статус", status),
                ("Цена входа", f"{float(stored_entry_price):.4f}"),
                ("Размер", f"{stored_lots} лот."),
                ("Стоп", f"{float(stop_price):.4f}"),
                ("Тейк", f"{float(take_price):.4f}"),
                ("Трейлинг", "включён" if trailing_enabled else "выключен"),
                ("Позиция", position_id),
                *self._canary_lines(sizing_reason=sizing_reason),
            ],
            icon="📈",
        )
        # Issue #194 (decision D4): the SECOND blocking canary pause - after the
        # fill and after the protection was armed. ``retry`` re-arms whatever is
        # missing, anything else but ``y`` stops the stream WITHOUT flatten, and
        # the operator keeps the position plus the manual runbook.
        protection = {"stop_armed": stop_armed, "take_placed": take_placed}
        abort = self._canary_post_entry_gate(
            ticker=ticker,
            position_id=position_id,
            instrument_id=instrument["instrument_id"],
            lots=stored_lots,
            status=status,
            entry_price=float(stored_entry_price),
            stop_price=stop_price,
            take_price=take_price,
            protection=protection,
        )
        if abort is not None:
            return abort
        reason = status
        if status == "open" and not protection["take_placed"]:
            # The operator accepted a position whose take never reached the
            # exchange - report the protection gap instead of a clean "open".
            reason = "protection_pending"
        self._record_signal_log(
            ticker=ticker,
            outcome="executed",
            reason=reason,
            signal_ts=signal_ts,
            entry_price=entry_price,
            stop_price=stop_price,
            take_price=take_price,
            imbalance=imbalance_value,
            size_lots=stored_lots,
            position_id=position_id,
            details={"status": status, "broker_order_id": str(entry_order.order_id)},
        )
        return {
            "executed": True,
            "reason": reason,
            "position_id": position_id,
            "size_lots": stored_lots,
        }

    def _insert_position(self, **position: Any) -> int:
        self.db.execute(
            """
            INSERT INTO trading.live_positions (
                ticker, instrument_id, signal_ts, entry_price, lot_size,
                size_lots, stop_price, take_price, broker_order_id,
                status, strategy_name,
                trailing_enabled, trailing_steps, risk_r,
                current_stop_price, step_reached,
                created_at, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s, %s,
                now(), now()
            )
            """,
            (
                position["ticker"],
                position["instrument_id"],
                position["signal_ts"],
                position["entry_price"],
                position["lot_size"],
                position["size_lots"],
                position["stop_price"],
                position["take_price"],
                position["broker_order_id"],
                position["status"],
                self.strategy_name,
                position.get("trailing_enabled", False),
                position.get("trailing_steps"),
                position.get("risk_r"),
                position.get("current_stop_price", position["stop_price"]),
                position.get("step_reached", 0),
            ),
        )
        frame = self.db.select(
            """
            SELECT id
            FROM trading.live_positions
            WHERE broker_order_id=%s
            """,
            (position["broker_order_id"],),
        ).to_dataframe()
        if frame.empty:
            raise RuntimeError("Inserted live position could not be reloaded")
        return int(frame.iloc[0]["id"])

    def _place_take_order(
        self,
        position_id: int,
        instrument_id: str,
        size_lots: int,
        take_price: float,
    ) -> str:
        """Post a broker TAKE_PROFIT stop order (Issue #222).
        Decision D1: no limit price — the broker activates a MARKET order
        when the trigger fires, so assets are never blocked under a resting
        sell limit that would prevent the stop-loss from executing.
        """
        self._stop_attempt_seq += 1
        order_key = str(uuid.uuid4())
        stop = self._broker_call(
            "post_stop_order",
            instrument_id=instrument_id,
            quantity=size_lots,
            stop_price=take_price,
            direction="sell",
            stop_order_type="take_profit",
            order_id=order_key,
        )
        stop_id = self._text_or_none(getattr(stop, "stop_order_id", None))
        if stop_id is None:
            raise RuntimeError("post_stop_order returned empty stop_order_id")
        self.db.execute(
            """
            UPDATE trading.live_positions
            SET broker_take_id=%s, updated_at=now()
            WHERE id=%s
            """,
            (stop_id, position_id),
        )
        return stop_id

    # ------------------------------------------------------------------
    # Issue #194: the canary contour — one ticker, one lot, two confirmations
    # ------------------------------------------------------------------

    @property
    def canary_enabled(self) -> bool:
        """Whether this process runs inside the canary contour (Issue #194)."""
        return bool(self.canary["enabled"])

    @property
    def canary_ticker(self) -> str:
        """The only ticker the canary contour may trade (Issue #194)."""
        return str(self.canary["ticker"])

    @property
    def canary_max_lots(self) -> int:
        """Hard cap on the entry size, in lots (Issue #194)."""
        return int(self.canary["max_lots"])

    @property
    def canary_allow_outside_entry_window(self) -> bool:
        """Whether this canary may enter outside the #137 session calendar."""
        return bool(self.canary.get("allow_outside_entry_window"))

    def _entry_window_open(self, now: datetime, *, source: str = "signal") -> bool:
        """Whether an entry may happen at ``now`` (Issue #194 bypass aware).

        :func:`~app.analytics.moex_session.is_entry_window` (#137) is the shipped
        calendar gate: a weekday inside ``[entry_start_hour, entry_end_hour)``
        MSK. The canary may be run inside the MOEX weekend / off-exchange
        session, where that gate is False by design, so the PO decision of
        2026-10-03 adds an *opt-in* bypass. It is deliberately narrow:

        * it exists only while the canary contour is on (``CANARY_ENABLED``), so
          an ordinary sandbox or real run keeps the #137 calendar untouched;
        * it removes the calendar gate and nothing else - the kill switch, the
          canary universe gate, the risk gate, the stale-orderbook and imbalance
          filters, sizing, the one-lot cap and both operator pauses still run;
        * every signal let through is counted (``canary_window_bypass_total``)
          and the first use logs one WARNING naming the knob.

        ``source`` is ``"signal"`` for a decision about to be executed and
        ``"loop"`` for the main-loop question "process bars now?" - only the
        former moves the counter, so a two-hour run cannot report one bypass per
        iteration.
        """
        if is_entry_window(now):
            return True
        if not (self.canary_enabled and self.canary_allow_outside_entry_window):
            return False
        if not self._canary_window_bypass_logged:
            self._canary_window_bypass_logged = True
            session = get_moex_session_config()
            logger.warning(
                "CANARY: entry window bypassed at %s MSK "
                "(CANARY_ALLOW_OUTSIDE_ENTRY_WINDOW=true) - the #137 calendar "
                "gate [%s:00, %s:00) MSK on weekdays does not apply to this "
                "one-ticker canary; book freshness, risk gates and both operator "
                "pauses still do",
                now.strftime("%Y-%m-%d %H:%M"),
                session["entry_start_hour"],
                session["entry_end_hour"],
            )
        if source == "signal":
            self.canary_window_bypass_total += 1
        return True

    def _apply_canary_universe(
        self, tickers: Sequence[str], live_universe: Optional[Sequence[str]]
    ) -> list[str]:
        """Narrow the live universe down to the single canary ticker (#194).

        Fail-closed: the canary may trade ONLY a name ``trading_universe``
        already marked ``live_trading_enabled``. A typo in ``CANARY_TICKER``
        therefore leaves the executor with an empty universe - no orders at all -
        instead of silently trading a name nobody vetted.
        """
        if not self.canary_enabled:
            return list(tickers)
        allowed = (
            {str(item) for item in live_universe} if live_universe is not None else None
        )
        narrowed = [
            ticker
            for ticker in tickers
            if ticker == self.canary_ticker
            and (allowed is None or ticker in allowed)
        ]
        if narrowed:
            logger.warning(
                "Canary universe narrowed: %s -> %s (max_lots=%s)",
                ",".join(tickers) or "-",
                narrowed[0],
                self.canary_max_lots,
            )
        else:
            logger.error(
                "Canary universe is EMPTY: ticker=%s is not live-enabled "
                "(requested: %s) - the executor will place no orders",
                self.canary_ticker,
                ",".join(tickers) or "-",
            )
        return narrowed

    def _canary_lines(
        self,
        *,
        sizing_reason: Optional[str] = None,
        stop_armed: Optional[bool] = None,
        take_placed: Optional[bool] = None,
    ) -> list[Tuple[str, Any]]:
        """Canary flag lines appended to the ``live_start`` / ``live_entry`` alerts.

        Empty when the canary is off, so an ordinary run keeps the exact alert
        body Issue #177 shipped; ``None`` values are dropped by ``_notify``.
        """
        if not self.canary_enabled:
            return []
        return [
            ("Canary", "включён"),
            ("Canary-тикер", self.canary_ticker),
            ("Canary-лимит", f"{self.canary_max_lots} лот."),
            ("Подтверждения", "2 паузы: перед ордером и после защиты"),
            # Issue #194 (PO decision 2026-10-03): the start/entry alert must say
            # when this canary is allowed to trade outside the #137 session
            # calendar. ``None`` (dropped by _notify) keeps the shipped alert body
            # byte-identical while the bypass is off.
            (
                "Вход вне окна сессии",
                "разрешён (CANARY_ALLOW_OUTSIDE_ENTRY_WINDOW=true)"
                if self.canary_allow_outside_entry_window
                else None,
            ),
            ("Сайзер", sizing_reason),
            (
                "Стоп у брокера",
                None
                if stop_armed is None
                else ("выставлен" if stop_armed else "НЕ выставлен"),
            ),
            (
                "Тейк у брокера",
                None
                if take_placed is None
                else ("выставлен" if take_placed else "НЕ выставлен"),
            ),
        ]

    def _canary_ask(self, prompt: str) -> str:
        """Ask the operator and normalise the answer (Issue #194).

        ``y`` / ``yes`` / ``д`` / ``да`` -> :data:`CANARY_CONFIRM_YES`, the
        ``retry`` family -> :data:`CANARY_CONFIRM_RETRY`, and anything else -
        including EOF, an empty answer and a typo - ->
        :data:`CANARY_CONFIRM_NO`. Every pause is counted, so the run can prove
        afterwards that the operator was really asked.
        """
        self.canary_confirmations_total += 1
        try:
            answer = str(self.confirm_fn(prompt) or "")
        except Exception as exc:  # noqa: BLE001 - a broken prompt is a refusal
            logger.error(
                "Canary confirmation raised (%s: %s) - treated as 'no'",
                type(exc).__name__,
                exc,
            )
            return CANARY_CONFIRM_NO
        token = answer.strip().lower()
        if token in _CANARY_YES_WORDS:
            logger.warning("Canary confirmation: operator answered %r -> y", token)
            return CANARY_CONFIRM_YES
        if token in _CANARY_RETRY_WORDS:
            self.canary_confirm_retries_total += 1
            logger.warning("Canary confirmation: operator answered %r -> retry", token)
            return CANARY_CONFIRM_RETRY
        logger.warning(
            "Canary confirmation: operator answered %r -> n (canary stops)",
            token or "<empty / EOF>",
        )
        return CANARY_CONFIRM_NO

    def _canary_confirm_entry(
        self,
        *,
        ticker: str,
        lots: int,
        entry_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        take_price: Optional[float] = None,
    ) -> bool:
        """Confirmation 1 of 2: the operator green-lights THIS order (#194).

        The pause sits before anything reaches the broker, so a refusal costs
        nothing but the signal - no order, no position, only
        ``canary_rejections_total``. ``retry`` re-reads the order-book aggregate
        and asks again; after :data:`CANARY_CONFIRM_MAX_RETRIES` retries the entry
        is dropped. Fail-safe, never fail-open.

        Returns:
            True only on an explicit ``y``.
        """
        if not self.canary_enabled:
            return True
        retries = 0
        imbalance_text = "-"
        while True:
            answer = self._canary_ask(
                f"[CANARY {self.contour_label}] Готов к покупке {lots} лот(ов) "
                f"{ticker} по ~{_canary_price_text(entry_price)} руб., "
                f"стоп={_canary_price_text(stop_price)}, "
                f"тейк={_canary_price_text(take_price)}, "
                f"дисбаланс стакана={imbalance_text}. "
                f"Подтвердите (y/n, retry - перечитать стакан): "
            )
            if answer == CANARY_CONFIRM_YES:
                return True
            if answer != CANARY_CONFIRM_RETRY:
                break
            retries += 1
            if retries > CANARY_CONFIRM_MAX_RETRIES:
                logger.error(
                    "Canary entry %s dropped: %s retries without an explicit 'y'",
                    ticker,
                    CANARY_CONFIRM_MAX_RETRIES,
                )
                break
            fresh, _age = self._latest_orderbook(ticker)
            imbalance_text = "-" if fresh is None else f"{float(fresh):+.3f}"
        self.canary_rejections_total += 1
        self._notify(
            f"canary_rejected:{ticker}",
            "Canary-вход отклонён оператором",
            [
                ("Тикер", ticker),
                ("Лотов запрошено", lots),
                ("Причина", "нет явного y (n / EOF / лимит retry)"),
                ("Контур", self.contour_label),
            ],
            critical=True,
            icon="🛑",
        )
        return False

    def _canary_post_entry_gate(
        self,
        *,
        ticker: str,
        position_id: int,
        instrument_id: str,
        lots: int,
        status: Optional[str],
        entry_price: Optional[float],
        stop_price: Optional[float],
        take_price: Optional[float],
        protection: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Confirmation 2 of 2: the fill plus the protection behind it (#194).

        ``protection`` is the dict the entry path keeps for this position; a
        ``retry`` that manages to arm the missing leg updates it IN PLACE, so the
        caller still reports the true ``stop_armed`` / ``take_placed`` state.

        Returns:
            ``None`` to keep monitoring the position. Otherwise the abort result
            built by :meth:`_canary_abort` - an emergency exit of the stream that
            never flattens the position behind the operator's back.
        """
        if not self.canary_enabled:
            return None
        retries = 0
        while True:
            stop_armed = bool(protection.get("stop_armed"))
            take_placed = bool(protection.get("take_placed"))
            answer = self._canary_ask(
                f"[CANARY {self.contour_label}] Сделка {status or '?'}: "
                f"{lots} лот(ов) {ticker} по ~{_canary_price_text(entry_price)} руб., "
                f"стоп={_canary_price_text(stop_price)} "
                f"({'у брокера' if stop_armed else 'НЕ у брокера'}), "
                f"тейк={_canary_price_text(take_price)} "
                f"({'у брокера' if take_placed else 'НЕ у брокера'}). "
                f"Продолжить мониторинг? (y/n, retry - повторить защиту): "
            )
            if answer == CANARY_CONFIRM_YES:
                return None
            if answer != CANARY_CONFIRM_RETRY:
                break
            retries += 1
            if retries > CANARY_CONFIRM_MAX_RETRIES:
                logger.error(
                    "Canary position_id=%s ticker=%s: %s retries left the "
                    "protection incomplete - stopping the stream without flatten",
                    position_id,
                    ticker,
                    CANARY_CONFIRM_MAX_RETRIES,
                )
                break
            self._canary_rearm_protection(
                ticker=ticker,
                position_id=position_id,
                instrument_id=instrument_id,
                lots=lots,
                stop_price=stop_price,
                take_price=take_price,
                protection=protection,
            )
        return self._canary_abort(
            ticker=ticker,
            position_id=position_id,
            lots=lots,
            status=status,
            entry_price=entry_price,
            stop_price=stop_price,
            take_price=take_price,
            protection=protection,
        )

    def _canary_rearm_protection(
        self,
        *,
        ticker: str,
        position_id: int,
        instrument_id: str,
        lots: int,
        stop_price: Optional[float],
        take_price: Optional[float],
        protection: Dict[str, Any],
    ) -> None:
        """One ``retry`` of the second pause: re-post the MISSING leg (#194).

        Only what is absent is re-posted. An already armed broker stop is never
        duplicated here - a second active SELL stop on one position would
        over-sell it on the next dip, which is exactly what Issue #199 spends its
        shutdown sweep cleaning up. ``protection`` is updated in place.
        """
        if not bool(protection.get("stop_armed")) and stop_price:
            stop_id = self._arm_broker_stop(
                position_id=position_id,
                ticker=ticker,
                instrument_id=instrument_id,
                quantity=lots,
                stop_price=float(stop_price),
            )
            protection["stop_armed"] = bool(stop_id)
            logger.warning(
                "Canary retry: stop re-arm position_id=%s ticker=%s -> %s",
                position_id,
                ticker,
                "armed" if stop_id else "STILL MISSING",
            )
        if not bool(protection.get("take_placed")) and take_price:
            try:
                self._place_take_order(
                    position_id, instrument_id, lots, float(take_price)
                )
                protection["take_placed"] = True
                logger.warning(
                    "Canary retry: take re-posted position_id=%s ticker=%s",
                    position_id,
                    ticker,
                )
            except Exception as exc:  # noqa: BLE001 - the next prompt reports it
                logger.warning(
                    "Canary retry: take re-post failed position_id=%s ticker=%s "
                    "error_type=%s",
                    position_id,
                    ticker,
                    type(exc).__name__,
                )

    def _canary_abort(
        self,
        *,
        ticker: str,
        position_id: int,
        lots: int,
        status: Optional[str],
        entry_price: Optional[float],
        stop_price: Optional[float],
        take_price: Optional[float],
        protection: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Stop the canary stream after a refused second pause (Issue #194).

        Deliberately NOT a flatten: the money is already in the market, so the
        broker stop/take stay exactly where they are, ``shutdown()`` is told to
        leave them alone through ``_canary_abort_no_flatten``, and the operator
        gets the manual runbook by alert. The result keeps ``executed=True`` -
        the order really did happen - with ``reason=CANARY_ABORT_REASON`` so the
        run report reads "aborted by the operator" instead of "opened".
        """
        self.canary_aborts_total += 1
        self._canary_abort_no_flatten = True
        stop_armed = bool(protection.get("stop_armed"))
        take_placed = bool(protection.get("take_placed"))
        logger.critical(
            "CANARY ABORT: position_id=%s ticker=%s lots=%s status=%s "
            "stop_armed=%s take_placed=%s - the stream stops WITHOUT flatten; the "
            "position keeps its protection and needs the manual runbook",
            position_id,
            ticker,
            lots,
            status,
            stop_armed,
            take_placed,
        )
        self._notify(
            f"canary_abort:{ticker}",
            "Canary остановлен оператором — позиция НЕ закрыта",
            [
                ("Тикер", ticker),
                ("Позиция", position_id),
                ("Размер", f"{lots} лот."),
                ("Статус сделки", status),
                ("Цена входа", _canary_price_text(entry_price)),
                ("Стоп", _canary_price_text(stop_price)),
                ("Тейк", _canary_price_text(take_price)),
                (
                    "Стоп у брокера",
                    "выставлен" if stop_armed else "НЕ выставлен",
                ),
                (
                    "Тейк у брокера",
                    "выставлен" if take_placed else "НЕ выставлен",
                ),
                ("Действие", "поток остановлен, flatten НЕ выполнялся"),
                ("Runbook", "handover.md §46.11 — ручное закрытие"),
            ],
            critical=True,
            icon="🛑",
        )
        self.request_shutdown()
        return {
            "executed": True,
            "reason": CANARY_ABORT_REASON,
            "position_id": position_id,
            "size_lots": lots,
        }

    def process_latest_bars(self) -> int:
        """Feed each new closed 1-minute bar to the shared evaluator."""
        executed = 0
        for ticker, evaluator in self.evaluators.items():
            # Issue #174: isolate errors per ticker so one failure does not
            # break processing of the rest.
            try:
                frame, confirm_series = build_1m_context(
                    self.db,
                    ticker,
                    self.strategy_config,
                )
                if frame is None or not confirm_series:
                    continue
                evaluator.update_context(confirm_series=confirm_series)
                bar = frame.iloc[-1]
                bar_ts = bar["timestamp"]
                previous = self.last_processed[ticker]
                if previous is not None and bar_ts <= previous:
                    continue
                self.last_processed[ticker] = bar_ts
                decision = evaluator.check_entry(bar)
                if decision is None:
                    continue
                result = self.process_signal(
                    ticker,
                    decision,
                    signal_ts=bar_ts,
                )
                if result["executed"]:
                    executed += 1
            except Exception as exc:
                logger.error(
                    "Isolated error in process_latest_bars: ticker=%s error=%s",
                    ticker,
                    exc,
                    exc_info=True,
                )
        return executed

    def refresh_contexts(self) -> None:
        for ticker, evaluator in self.evaluators.items():
            # Issue #174: isolate errors per ticker so one failure does not
            # break context refresh of the rest.
            try:
                context = build_4h_context(
                    self.db,
                    ticker,
                    self.strategy_config,
                )
                if context is not None:
                    evaluator.update_context(
                        levels=context["levels"],
                        ts_4h=context["ts_4h"],
                        atr_by_ts=context["atr_by_ts"],
                        buy_ts=context["buy_ts"],
                        signal_filter_series=context.get("signal_filter_series") or [],
                        htf_bars=context.get("htf_bars"),
                    )
            except Exception as exc:
                logger.error(
                    "Isolated error in refresh_contexts: ticker=%s error=%s",
                    ticker,
                    exc,
                    exc_info=True,
                )

    @staticmethod
    def _position_keys(position: Any) -> set[str]:
        return {
            str(value)
            for value in (
                getattr(position, "ticker", ""),
                getattr(position, "figi", ""),
                getattr(position, "instrument_uid", ""),
            )
            if value
        }

    def monitor_positions(self) -> int:
        """Reconcile DB positions, real broker fills and broker-side protection.

        Issue #175: one cycle now performs, in order —
        1. reconciliation of every DB position against the broker portfolio; a
           vanished position is closed with the real fill from ``GetOperations``;
        2. trailing ratchet, which amends the broker stop by duplication;
        3. the synthetic stop, only while a position has no broker stop at all;
        4. protection reconciliation (invariant check + re-arming);
        5. OCO monitoring of the orders orphaned by an earlier close.
        """
        # Per-cycle cache: one GetStopOrders snapshot serves the invariant check,
        # amend confirmation and OCO monitoring.
        self._stop_ids_cache = None
        active = self._active_positions()
        if active.empty:
            # Issue #199 (RC3): an empty book is exactly when a leftover stop is
            # most dangerous - nothing is left to protect - so the pending amend
            # cancels and the orphan sweep must still run. Returning the OCO pass
            # alone (pre-#199) skipped both of them.
            return self._finish_monitor_cycle([], None)
        broker_positions = self._broker_call("get_positions")
        changes = 0
        # Snapshots of the rows that are still open after reconciliation; they
        # feed the protection pass without a second DB read.
        protected_rows: list[Dict[str, Any]] = []

        for _, row in active.iterrows():
            # Issue #174: isolate errors per position so one failure does not
            # break monitoring of the rest.
            try:
                position = next(
                    (
                        item
                        for item in broker_positions
                        if str(row["ticker"]) in self._position_keys(item)
                        or str(row["instrument_id"]) in self._position_keys(item)
                    ),
                    None,
                )
                position_id = int(row["id"])
                status = str(row["status"])

                if status == "pending":
                    if position is None:
                        continue
                    self.db.execute(
                        """
                        UPDATE trading.live_positions
                        SET status='open', updated_at=now()
                        WHERE id=%s
                        """,
                        (position_id,),
                    )
                    armed_stop_id = self._arm_broker_stop_for_row(row)
                    snapshot = row.to_dict()
                    snapshot["status"] = "open"
                    if armed_stop_id:
                        snapshot["broker_stop_id"] = armed_stop_id
                    protected_rows.append(snapshot)
                    self._place_take_order(
                        position_id,
                        str(row["instrument_id"]),
                        int(row["size_lots"]),
                        float(row["take_price"]),
                    )
                    changes += 1
                    continue

                if position is None:
                    # Issue #175: the position is gone at the broker. Reconcile the
                    # exit with the real fill and classify the reason from the
                    # authoritative stop-order status instead of guessing by id.
                    fill = self._resolve_broker_fill(row)
                    reason = self._classify_exit_reason(row, fill)
                    stop_exit = reason in ("stop", "trailing")
                    sibling = (
                        row.get("broker_take_id")
                        if stop_exit
                        else row.get("broker_stop_id")
                    )
                    # Issue #222: both legs are broker stop orders now (D1),
                    # so whichever sibling survives is cancelled through the
                    # stop API regardless of which exit fired.
                    self._safe_cancel_stop(sibling)
                    if stop_exit:
                        model_stop = row.get("current_stop_price")
                        if model_stop is None or pd.isna(model_stop):
                            model_stop = row["stop_price"]
                        exit_price = float(model_stop)
                    else:
                        exit_price = float(row["take_price"])
                    self._close_db_position(
                        row,
                        reason,
                        exit_price,
                        exit_price_actual=fill.get("exit_price_actual"),
                        lots_executed=fill.get("lots_executed"),
                    )
                    changes += 1
                    continue

                if pd.isna(row.get("broker_take_id")):
                    self._place_take_order(
                        position_id,
                        str(row["instrument_id"]),
                        int(row["size_lots"]),
                        float(row["take_price"]),
                    )
                    changes += 1

                current_price = getattr(position, "current_price", None)
                if current_price is not None:
                    # Issue #151: Apply trailing ratchet before stop trigger check
                    ratcheted_stop = self._apply_trailing(row, float(current_price))
                    effective_stop = (
                        ratcheted_stop
                        if ratcheted_stop is not None
                        else (
                            float(row["current_stop_price"])
                            if pd.notna(row.get("current_stop_price"))
                            else float(row["stop_price"])
                        )
                    )
                else:
                    effective_stop = float(row["stop_price"])

                if (
                    current_price is not None
                    and float(current_price) <= effective_stop
                    and pd.isna(row.get("broker_stop_id"))
                ):
                    self._safe_cancel_stop(row.get("broker_take_id"))
                    # Issue #151: Use non-blocking broker call for trailing exits.
                    # If rate limit exhausted, defer to next iteration (state already in DB).
                    stop_order = self._broker_call(
                        "execute_order",
                        instrument_id=str(row["instrument_id"]),
                        quantity=int(row["size_lots"]),
                        direction="sell",
                        order_type="limit",
                        price=float(current_price),
                        blocking=False,
                    )
                    if stop_order is None:
                        # Deferred: no rate limit token available
                        logger.warning(
                            "Trailing exit deferred (rate limit): position=%s ticker=%s "
                            "effective_stop=%.6f current_price=%.6f",
                            position_id,
                            row["ticker"],
                            effective_stop,
                            float(current_price),
                        )
                        continue
                    self.db.execute(
                        """
                        UPDATE trading.live_positions
                        SET broker_stop_id=%s, broker_take_id=NULL, updated_at=now()
                        WHERE id=%s
                        """,
                        (str(stop_order.order_id), position_id),
                    )
                    row["broker_stop_id"] = str(stop_order.order_id)
                    changes += 1

                # Issue #175: the position survived this cycle — hand a snapshot
                # to the protection pass instead of re-reading the DB.
                protected_rows.append(row.to_dict())
            except Exception as exc:
                logger.error(
                    "Isolated error in monitor_positions: position=%s ticker=%s error=%s",
                    row.get("id"),
                    row.get("ticker"),
                    exc,
                    exc_info=True,
                )
        # Issue #175: protection reconciliation and OCO monitoring run after the
        # per-position pass, so they only see positions that are still open.
        # Issue #199: the very same tail serves the empty-book early return above.
        return self._finish_monitor_cycle(protected_rows, broker_positions, changes)

    def _finish_monitor_cycle(
        self,
        rows: list[Dict[str, Any]],
        broker_positions: Any,
        changes: int = 0,
    ) -> int:
        """Run the cleanup passes that must survive an empty position book (#199).

        Args:
            rows: pending/open snapshots kept by the per-position pass; empty on
                the early-return path.
            broker_positions: portfolio read at the start of the cycle, or None
                when the cycle never needed one - the orphan sweep then reads it
                itself, because "the broker holds nothing" is evidence it must
                not do without.
            changes: counter accumulated by the per-position pass.
        """
        changes += self._cancel_pending_stops()
        changes += self._reconcile_protection(rows, broker_positions)
        changes += self._process_oco_checks()
        changes += self._sweep_orphan_stops(rows, broker_positions)
        return changes

    def _universe_keys(self) -> set:
        """Identity keys (ticker + FIGI) of every instrument in scope (#199).

        The orphan sweep only touches a broker stop whose instrument belongs to
        this set, so an instrument that is no longer part of the configured
        universe can never be swept: a stale or foreign stop is a human problem.
        """
        universe: set = set()
        for ticker in self.tickers or []:
            if ticker:
                universe.add(str(ticker).strip().upper())
        for ticker, meta in (self.instruments or {}).items():
            if ticker:
                universe.add(str(ticker).strip().upper())
            figi = (meta or {}).get("instrument_id")
            if figi:
                universe.add(str(figi).strip().upper())
        return universe

    @staticmethod
    def _owned_instrument_keys(rows: list[Dict[str, Any]] | None) -> set:
        """Identity keys referenced by this cycle's ``live_positions`` rows (#199).

        Ticker level on purpose: a ``pending`` row or an ``open`` row that lost
        its ``broker_stop_id`` means the executor is about to arm a stop for that
        instrument, so *any* broker stop on it must be left alone.
        """
        keys: set = set()
        for row in rows or []:
            for field in ("ticker", "instrument_id", "figi"):
                value = row.get(field)
                if value:
                    keys.add(str(value).strip().upper())
        return keys

    @staticmethod
    def _instrument_keys(item: Any) -> set:
        """Identity keys (ticker / FIGI / uid) of a broker-side object (#199).

        Tolerates both the dataclass shapes of the sandbox client and a plain
        mapping, because a broker injected by the tests may return either; an
        object without any of the three fields simply yields an empty set, which
        the sweep reads as "unknown instrument" and leaves alone.
        """
        keys: set = set()
        for field in ("ticker", "figi", "instrument_uid"):
            value = getattr(item, field, None)
            if value is None and isinstance(item, dict):
                value = item.get(field)
            if value:
                keys.add(str(value).strip().upper())
        return keys

    # -- Issue #199: account-wide orphaned broker stop sweep -------------------
    def _orphan_sweep_settings(self) -> Dict[str, Any]:
        """Resolve the orphan-stop sweep knobs for one pass (#199).

        Every number goes through ``_finite_float`` with the shipped default, so a
        ``None`` / text / NaN override degrades to the documented policy instead of
        an accidental ``0`` - which would mean "sweep every cycle and cancel on
        first sight". A negative or non-boolean override is rejected earlier, by
        ``_validate_config``, so it can never reach this point.
        """
        confirmations = int(
            _finite_float(
                self.config.get("orphan_stop_confirmations"),
                _orphan_default("orphan_stop_confirmations", 2),
            )
        )
        max_cancels = int(
            _finite_float(
                self.config.get("orphan_stop_max_cancels"),
                _orphan_default("orphan_stop_max_cancels", 3),
            )
        )
        return {
            "enabled": bool(self.config.get("orphan_stop_sweep_enabled", True)),
            "interval": max(
                0.0,
                _finite_float(
                    self.config.get("orphan_stop_sweep_interval_seconds"),
                    _orphan_default("orphan_stop_sweep_interval_seconds", 300.0),
                ),
            ),
            "confirmations": max(1, confirmations),
            "grace": max(
                0.0,
                _finite_float(
                    self.config.get("orphan_stop_grace_seconds"),
                    _orphan_default("orphan_stop_grace_seconds", 900.0),
                ),
            ),
            "max_cancels": max(0, max_cancels),
            "alert_interval": max(
                0.0,
                _finite_float(
                    self.config.get("orphan_stop_alert_interval_seconds"),
                    _orphan_default("orphan_stop_alert_interval_seconds", 3600.0),
                ),
            ),
        }

    def _fetch_active_stop_orders(self) -> Optional[list]:
        """Return the broker's ACTIVE stop orders, or None when unreadable (#199).

        ``None`` always means "no evidence", never "no stop orders": the pass is
        skipped and the candidates of the previous sweep are kept, exactly like
        :meth:`_active_stop_ids` treats an API failure.
        """
        if not callable(getattr(self.broker, "get_stop_orders", None)):
            return None
        try:
            stops = self._broker_call(
                "get_stop_orders", status="active", priority="protection"
            )
        except (SandboxAPIError, AttributeError) as exc:
            logger.warning(
                "orphan_stop_sweep_skipped reason=get_stop_orders error_type=%s",
                type(exc).__name__,
            )
            return None
        return list(stops or [])

    @staticmethod
    def _stop_field(stop: Any, name: str) -> Any:
        """Read one field of a broker stop order, dataclass or mapping (#199)."""
        value = getattr(stop, name, None)
        if value is None and isinstance(stop, dict):
            value = stop.get(name)
        return value

    def _owned_stop_ids(self, rows: list[Dict[str, Any]] | None) -> set:
        """``broker_stop_id`` of every pending/open row of this cycle (#199)."""
        ids: set = set()
        for row in rows or []:
            stop_id = self._text_or_none(row.get("broker_stop_id"))
            if stop_id:
                ids.add(stop_id)
        return ids

    def _claimed_stop_ids(self) -> set:
        """Stop ids another pass of this process still owns (#199).

        ``_oco_checks`` holds the legs of the closes this process performed - the
        #175 OCO pass cancels them itself - and ``_pending_stop_cancels`` holds
        both sides of an amend-trailing duplication. Cancelling either from the
        sweep would race that pass, so both are untouchable here.
        """
        claimed: set = set()
        for check in self._oco_checks:
            order_id = self._text_or_none(check.get("order_id"))
            if order_id:
                claimed.add(order_id)
        for entry in self._pending_stop_cancels.values():
            for value in tuple(entry)[:2]:
                order_id = self._text_or_none(value)
                if order_id:
                    claimed.add(order_id)
        return claimed

    def _prune_recent_stop_ids(self, now: float, grace: float) -> None:
        """Forget armed-stop timestamps whose grace window has expired (#199).

        Without this the dict grows by one entry per arming for the lifetime of
        the process; the timestamps only ever matter while they are younger than
        ``orphan_stop_grace_seconds``.
        """
        if not self._recent_stop_ids:
            return
        for stop_id in [
            key
            for key, armed_at in self._recent_stop_ids.items()
            if now - armed_at >= grace
        ]:
            self._recent_stop_ids.pop(stop_id, None)

    def _orphan_stop_skip_reason(
        self, stop: Any, stop_id: str, scope: Dict[str, Any]
    ) -> Optional[str]:
        """Return why a broker stop must NOT be swept, or None when it may be (#199).

        The chain is deliberately fail-closed: every field the broker did not
        report, every instrument this process cannot recognise and every stop
        another pass still owns produces a skip reason. Only an ACTIVE SELL stop
        inside the configured universe, referenced by no ``live_positions`` row,
        claimed by neither the OCO pass nor an amend, older than the grace window
        and with *no* holding left at the broker survives the chain.
        """
        status = str(self._stop_field(stop, "status") or "").strip().upper()
        if status not in ACTIVE_STOP_ORDER_STATUSES:
            return "not_active"
        direction = str(self._stop_field(stop, "direction") or "").strip().upper()
        if not direction.endswith(SELL_STOP_DIRECTION_SUFFIX):
            return "not_a_sell_stop"
        keys = self._instrument_keys(stop)
        if not keys or not keys & scope["universe"]:
            return "outside_universe"
        if stop_id in scope["claimed_ids"]:
            return "owned_by_oco_or_amend"
        if keys & scope["owned_keys"]:
            return "position_row_exists"
        if keys & scope["held_keys"]:
            # The broker still holds the instrument: cancelling its stop would
            # leave a real position unprotected. That is a human decision.
            return "broker_holding_exists"
        armed_at = self._recent_stop_ids.get(stop_id)
        if armed_at is not None and scope["now"] - armed_at < scope["grace"]:
            return "inside_grace_window"
        return None

    def _sweep_orphan_stops(
        self, rows: list[Dict[str, Any]], broker_positions: Any
    ) -> int:
        """Cancel broker stop orders that protect nothing any more (#199).

        The #175 OCO pass only knows the legs of the closes *this* process
        performed. A stop orphaned by a crash between ``PostStopOrder`` and the DB
        write, by a failed close or by a manual intervention stays at the broker
        as a naked SELL order: it will fire on the next dip and sell shares the
        account does not hold. This pass is the account-wide net for exactly that.

        It runs at most once per ``orphan_stop_sweep_interval_seconds``, needs
        ``orphan_stop_confirmations`` consecutive sweeps agreeing on the same
        orphan, refuses to touch anything younger than
        ``orphan_stop_grace_seconds``, and stops dead (fail closed, critical
        alert) when more orphans than ``orphan_stop_max_cancels`` are confirmed -
        a stop book full of orphans means the model of the account is wrong, and
        emptying it automatically would be the most expensive possible guess.

        Args:
            rows: pending/open ``live_positions`` snapshots of this cycle.
            broker_positions: portfolio read at the start of the cycle, or None
                when the cycle never needed one - then it is read here, because
                "the broker holds nothing" is evidence the sweep cannot do
                without.

        Returns:
            Number of stop orders cancelled by this pass.
        """
        settings = self._orphan_sweep_settings()
        if not settings["enabled"]:
            return 0
        now = self.clock()
        if now - self._last_orphan_sweep_at < float(settings["interval"]):
            return 0
        self._last_orphan_sweep_at = now
        self.orphan_sweep_runs_total += 1
        self._prune_recent_stop_ids(now, float(settings["grace"]))
        try:
            return self._sweep_orphan_stops_once(rows, broker_positions, settings, now)
        except Exception as exc:
            # Defensive: the safety net must never become the thing that breaks a
            # monitoring cycle. Nothing was cancelled, the candidates are kept.
            self.orphan_sweep_fail_closed_total += 1
            logger.error(
                "orphan_stop_sweep_failed error_type=%s; nothing was cancelled",
                type(exc).__name__,
                exc_info=True,
            )
            return 0

    def _sweep_orphan_stops_once(
        self,
        rows: list[Dict[str, Any]],
        broker_positions: Any,
        settings: Dict[str, Any],
        now: float,
    ) -> int:
        """One confirmed orphan sweep: detect -> confirm -> cap -> cancel (#199)."""
        stops = self._fetch_active_stop_orders()
        if stops is None:
            return 0
        if broker_positions is None:
            try:
                broker_positions = self._broker_call("get_positions")
            except (SandboxAPIError, AttributeError) as exc:
                logger.warning(
                    "orphan_stop_sweep_skipped reason=get_positions error_type=%s",
                    type(exc).__name__,
                )
                return 0
        universe = self._universe_keys()
        if not universe:
            # Without a configured universe no stop can be recognised as ours.
            logger.warning("orphan_stop_sweep_skipped reason=empty_universe")
            return 0
        scope: Dict[str, Any] = {
            "universe": universe,
            "owned_keys": self._owned_instrument_keys(rows),
            "held_keys": set(),
            "claimed_ids": self._owned_stop_ids(rows) | self._claimed_stop_ids(),
            "grace": float(settings["grace"]),
            "now": now,
        }
        for item in broker_positions or []:
            scope["held_keys"] |= self._instrument_keys(item)

        candidates: list[Tuple[str, Any]] = []
        for stop in stops:
            stop_id = self._text_or_none(self._stop_field(stop, "stop_order_id"))
            if not stop_id:
                continue
            reason = self._orphan_stop_skip_reason(stop, stop_id, scope)
            if reason is not None:
                logger.debug(
                    "orphan_stop_kept stop_order_id=%s reason=%s", stop_id, reason
                )
                continue
            candidates.append((stop_id, stop))

        confirmations = int(settings["confirmations"])
        max_cancels = int(settings["max_cancels"])
        recounted: Dict[str, int] = {}
        confirmed: list[Tuple[str, Any]] = []
        for stop_id, stop in candidates:
            count = int(self._orphan_candidates.get(stop_id, 0)) + 1
            recounted[stop_id] = count
            if count < confirmations:
                logger.info(
                    "orphan_stop_candidate stop_order_id=%s ticker=%s "
                    "confirmations=%d/%d",
                    stop_id,
                    self._stop_field(stop, "ticker"),
                    count,
                    confirmations,
                )
                continue
            confirmed.append((stop_id, stop))
        # Replacing the whole dict drops every stop that is no longer an orphan
        # (or is gone), so a flapping stop can never accumulate confirmations.
        self._orphan_candidates = recounted
        if not confirmed:
            return 0
        if len(confirmed) > max_cancels:
            self.orphan_sweep_fail_closed_total += 1
            logger.critical(
                "orphan_stop_sweep_fail_closed orphans=%d max_cancels=%d; "
                "nothing was cancelled",
                len(confirmed),
                max_cancels,
            )
            self._alert_orphan_fail_closed(confirmed, max_cancels, now, settings)
            return 0

        cancelled: list[str] = []
        for stop_id, stop in confirmed:
            ticker = str(self._stop_field(stop, "ticker") or "")
            if self._safe_cancel_stop(stop_id):
                self.orphan_stops_cancelled_total += 1
                self._orphan_candidates.pop(stop_id, None)
                cancelled.append(stop_id)
                logger.warning(
                    "orphan_stop_cancelled stop_order_id=%s ticker=%s lots=%s "
                    "stop_price=%s",
                    stop_id,
                    ticker,
                    self._stop_field(stop, "lots_requested"),
                    self._stop_field(stop, "stop_price"),
                )
            else:
                logger.warning(
                    "orphan_stop_cancel_failed stop_order_id=%s ticker=%s; the "
                    "candidate is kept and retried by the next sweep",
                    stop_id,
                    ticker,
                )
        if cancelled:
            self._alert_orphan_cancelled(cancelled)
        return len(cancelled)

    def _alert_orphan_cancelled(self, cancelled: Sequence[str]) -> None:
        """Tell the operator the sweep removed broker stops on its own (#199).

        One message per event, undebounced: at most ``orphan_stop_max_cancels``
        stops can be cancelled per sweep and two sweeps are at least
        ``orphan_stop_sweep_interval_seconds`` apart, so this cannot flood - while
        silently removing orders would be worse.
        """
        self._notify(
            "orphan_stop_swept",
            "Сняты бесхозные стоп-ордера",
            [
                ("Контур", self.contour_label),
                ("Снято стопов", len(cancelled)),
                ("stop_order_id", ", ".join(cancelled)),
                ("Действие", "проверить позиции: защиты у них больше нет"),
            ],
            critical=True,
            icon="🧹",
        )

    def _alert_orphan_fail_closed(
        self,
        confirmed: Sequence[Tuple[str, Any]],
        max_cancels: int,
        now: float,
        settings: Dict[str, Any],
    ) -> None:
        """Warn, throttled, that the sweep refused to act (#199).

        The condition repeats on every sweep while it lasts, so the message is
        throttled by ``orphan_stop_alert_interval_seconds`` on top of the global
        alert debounce: the operator needs one reminder an hour, not one per pass.
        """
        if now - self._last_orphan_alert_at < float(settings["alert_interval"]):
            return
        self._last_orphan_alert_at = now
        ids = [stop_id for stop_id, _ in confirmed]
        self._notify(
            "orphan_stop_sweep_fail_closed",
            "Свип бесхозных стопов остановлен: сирот больше лимита",
            [
                ("Контур", self.contour_label),
                ("Найдено сирот", len(ids)),
                ("Лимит за свип", max_cancels),
                ("stop_order_id", ", ".join(ids[:10])),
                ("Действие", "разобрать вручную; автоматика ничего не снимала"),
            ],
            critical=True,
            dedupe=True,
        )

    def _apply_trailing(
        self, row: Any, current_price: float
    ) -> Optional[float]:
        """Ratchet trailing stop for one position based on current price.

        Args:
            row: Position row from _active_positions() with trailing_* columns.
            current_price: Current market price from broker.

        Returns:
            Updated current_stop_price if ratcheted, None otherwise.

        Idempotent: uses conditional UPDATE (WHERE step_reached < new_step)
        to ensure monotonicity and restart safety.
        """
        if not bool(row.get("trailing_enabled", False)):
            return None

        # Kill switch check
        if self.config.get("trailing_kill_switch", False):
            logger.debug(
                "Trailing kill switch ON, skipping ratchet for position %s",
                row["id"],
            )
            return None

        # Extract trailing state from DB
        steps_json = row.get("trailing_steps")
        if steps_json is None:
            logger.warning(
                "Position %s has trailing_enabled=true but no trailing_steps",
                row["id"],
            )
            return None

        import json
        steps = json.loads(steps_json) if isinstance(steps_json, str) else steps_json
        entry_price = float(row["entry_price"])
        initial_stop = float(row["stop_price"])
        take_price = float(row["take_price"]) if pd.notna(row.get("take_price")) else None
        risk_r = float(row["risk_r"]) if pd.notna(row.get("risk_r")) else (entry_price - initial_stop)
        current_stop = float(row["current_stop_price"]) if pd.notna(row.get("current_stop_price")) else initial_stop
        step_reached = int(row.get("step_reached", 0))

        # Rebuild TrailingState
        from app.analytics.trailing_stop import TrailingState
        state = TrailingState.build(
            steps,
            entry_exec=entry_price,
            initial_stop=initial_stop,
            take=take_price,
        )
        if state is None:
            logger.warning(
                "Position %s: failed to rebuild TrailingState, skipping ratchet",
                row["id"],
            )
            return None

        # Evaluate current price as a single bar (high=current_price, low=current_price)
        # This is a simplified model: in live we don't have intraday bars, only current price.
        # We use current_price as both high and low to check if it triggers a new step.
        decision = state.evaluate(
            high=current_price,
            low=current_price,
            bar_key=f"live_{int(row['id'])}",
        )

        if decision.exits:
            return None

        # Ratchet: conditional UPDATE only if new step > current step_reached
        new_step = int(decision.step_reached)
        if new_step <= step_reached:
            return None

        new_stop = float(decision.stop)
        position_id = int(row["id"])

        self.db.execute(
            """
            UPDATE trading.live_positions
            SET current_stop_price=%s, step_reached=%s, updated_at=now()
            WHERE id=%s AND step_reached < %s
            """,
            (new_stop, new_step, position_id, new_step),
        )

        logger.info(
            "Trailing ratchet: position=%s ticker=%s step_reached=%d new_stop=%.6f",
            position_id,
            row["ticker"],
            new_step,
            new_stop,
        )
        # Issue #177 / decision D2: stop moves are rare and every one of them
        # changes the exit plan, so they are delivered without debounce.
        self._notify(
            "trailing_step",
            "Трейлинг: стоп перенесён",
            [
                ("Тикер", row["ticker"]),
                ("Позиция", position_id),
                ("Ступень", new_step),
                ("Новый стоп", f"{new_stop:.6f}"),
                ("Kill switch", "ON" if self.config.get("trailing_kill_switch") else "OFF"),
            ],
            icon="🪜",
        )

        # Issue #175: move the broker stop together with the model stop. The DB
        # ratchet is kept even when the amend fails — a stop never moves down —
        # and the next cycle retries, so ladder and broker converge.
        if bool(self.config.get("broker_stop_enabled", True)):
            amended_stop_id = self._amend_broker_stop(row, new_stop, new_step)
            if amended_stop_id:
                # Keep the in-memory row — and the snapshot handed to the
                # protection pass of this cycle — in sync with the broker.
                try:
                    row["broker_stop_id"] = amended_stop_id
                except (TypeError, ValueError):  # pragma: no cover - read-only row
                    logger.debug(
                        "Cannot sync broker_stop_id for position %s", position_id
                    )

        return new_stop

    def _close_db_position(
        self,
        row: Any,
        reason: str,
        exit_price: float,
        *,
        status: Optional[str] = None,
        exit_price_actual: Optional[float] = None,
        lots_executed: Optional[int] = None,
    ) -> None:
        """Close a position and record execution facts (Issue #151).

        Args:
            row: Position row from _active_positions().
            reason: Exit reason ('stop', 'take', 'trailing', 'sell_signal', 'shutdown').
            exit_price: Model price (the price the executor expected at exit time).
            status: Override status (default: 'closed_{reason}').
            exit_price_actual: Actual fill price from broker (may be None if not yet known).
            lots_executed: Actual lots filled (may be None if not yet known).

        Records:
            - exit_price_model = exit_price (model price)
            - exit_price_actual = exit_price_actual (actual fill, or NULL)
            - exit_price = exit_price_actual if available, else exit_price (Variant A)
            - slippage_bp = (actual/model - 1) * 1e4 (positive = adverse for long)
            - slippage_r = (model - actual) / risk_r
            - lots_executed = lots_executed (or NULL)
        """
        # Determine effective exit price (Variant A: actual if available, else model)
        effective_exit = (
            exit_price_actual if exit_price_actual is not None else exit_price
        )
        pnl_rub = (
            effective_exit - float(row["entry_price"])
        ) * int(row["size_lots"]) * int(row["lot_size"])

        # Compute slippage metrics
        slippage_bp = None
        slippage_r = None
        if exit_price_actual is not None and exit_price > 0:
            slippage_bp = round((exit_price_actual / exit_price - 1.0) * 1e4, 4)
            risk_r = float(row.get("risk_r") or 0.0)
            if risk_r > 0:
                slippage_r = round((exit_price - exit_price_actual) / risk_r, 6)

        # Determine status
        final_status = status or f"closed_{reason}"
        if reason == "trailing":
            final_status = status or "closed_trailing"

        self.db.execute(
            """
            UPDATE trading.live_positions
            SET status=%s, exit_ts=%s, exit_price=%s, exit_reason=%s,
                pnl_rub=%s,
                exit_price_model=%s, exit_price_actual=%s,
                slippage_bp=%s, slippage_r=%s, lots_executed=%s,
                updated_at=now()
            WHERE id=%s
            """,
            (
                final_status,
                _now_msk_naive(),
                effective_exit,
                reason,
                round(pnl_rub, 2),
                exit_price,
                exit_price_actual,
                slippage_bp,
                slippage_r,
                lots_executed,
                int(row["id"]),
            ),
        )

        # Structured log for trailing exits (Issue #151 requirement 9)
        if reason == "trailing":
            logger.info(
                "trailing_exit ticker=%s entry=%.6f initial_stop=%.6f final_stop=%.6f "
                "step_reached=%s risk_r=%s model_price=%.6f actual_price=%s "
                "slippage_bp=%s slippage_r=%s lots_requested=%d lots_executed=%s "
                "position_id=%s",
                row["ticker"],
                float(row["entry_price"]),
                float(row["stop_price"]),
                float(row.get("current_stop_price") or row["stop_price"]),
                row.get("step_reached"),
                row.get("risk_r"),
                exit_price,
                exit_price_actual,
                slippage_bp,
                slippage_r,
                int(row["size_lots"]),
                lots_executed,
                int(row["id"]),
            )

        # Issue #177: every close is a one-shot operator event (decision D2). The
        # slippage threshold from LIVE_ALERTING escalates a bad fill to critical.
        slippage_alert_bp = _finite_float(self.alerting.get("slippage_alert_bp"), 0.0)
        exit_icon = {
            "stop": "🛑",
            "take": "✅",
            "trailing": "🪜",
        }.get(str(reason), "📉")
        self._notify(
            "live_exit",
            f"Закрыта live-позиция ({self.contour_label})",
            [
                ("Тикер", row["ticker"]),
                ("Причина", reason),
                ("Статус", final_status),
                ("Цена модели", f"{float(exit_price):.4f}"),
                (
                    "Цена факта",
                    None if exit_price_actual is None else f"{float(exit_price_actual):.4f}",
                ),
                ("PnL", f"{round(pnl_rub, 2):+.2f} RUB"),
                (
                    "Slippage",
                    None if slippage_bp is None else f"{float(slippage_bp):+.2f} bp",
                ),
                ("Slippage R", slippage_r),
                ("Лотов исполнено", lots_executed),
                ("Позиция", int(row["id"])),
            ],
            icon=exit_icon,
        )
        if (
            slippage_bp is not None
            and slippage_alert_bp > 0
            and abs(float(slippage_bp)) >= slippage_alert_bp
        ):
            self._notify(
                f"slippage_high:{row['ticker']}",
                "Проскальзывание выхода выше порога",
                [
                    ("Тикер", row["ticker"]),
                    ("Порог", f"{slippage_alert_bp:.2f} bp"),
                    ("Факт", f"{float(slippage_bp):+.2f} bp"),
                    ("Причина выхода", reason),
                    ("Позиция", int(row["id"])),
                ],
                critical=True,
            )

        # Issue #175: OCO — the leg that survived the close (stop or take) is
        # monitored and cancelled manually once the grace period expires.
        self._schedule_oco_checks(row)

    @staticmethod
    def _text_or_none(value: Any) -> Optional[str]:
        """Normalise a nullable DB/API text value to a stripped string (#175)."""
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        text = str(value).strip()
        return text or None

    def _stop_prices(self, ticker: str, stop_price: float) -> tuple[float, float]:
        """Return the tick-aligned ``(trigger, protective limit)`` stop prices.

        Issue #175: ``trailing_protective_ticks`` is the offset between the
        broker stop trigger and the limit price of the order it activates, so a
        triggered STOP_LOSS still executes in a fast or gapping market.
        """
        instrument = self.instruments.get(ticker) or {}
        increment = float(instrument.get("min_price_increment") or 0.0)
        trigger = tick_align(float(stop_price), increment, "down")
        ticks = max(0, int(self.config.get("trailing_protective_ticks", 5) or 0))
        protective = trigger
        if increment > 0 and ticks:
            protective = tick_align(trigger - ticks * increment, increment, "down")
        if protective <= 0:
            # A non-positive limit price would be rejected by the broker; the
            # trigger itself keeps the position protected instead.
            protective = trigger
        return round(trigger, 8), round(protective, 8)

    def _arm_broker_stop(
        self,
        *,
        position_id: int,
        ticker: str,
        instrument_id: str,
        quantity: int,
        stop_price: float,
        step_reached: int = 0,
        priority: str = "protection",
    ) -> Optional[str]:
        """Post a broker STOP_LOSS for one position and persist its id (#175).

        Returns:
            The broker ``stop_order_id``, or None when protection could not be
            armed. Every failure is registered for a backoff retry and raises a
            critical ``protection_failed`` alert.
        """
        if not bool(self.config.get("broker_stop_enabled", True)):
            return None
        trigger, protective = self._stop_prices(ticker, stop_price)
        if not callable(getattr(self.broker, "post_stop_order", None)):
            self._register_protection_failure(
                position_id, ticker, "broker_stop_unsupported", trigger
            )
            return None
        self._stop_attempt_seq += 1
        order_key = str(uuid.uuid4())
        try:
            stop = self._broker_call(
                "post_stop_order",
                instrument_id=instrument_id,
                quantity=int(quantity),
                stop_price=trigger,
                direction="sell",
                stop_order_type="stop_loss",
                price=protective,
                order_id=order_key,
                priority=priority,
            )
        except (SandboxAPIError, AttributeError) as exc:
            self._register_protection_failure(
                position_id, ticker, type(exc).__name__, trigger
            )
            return None
        stop_id = self._text_or_none(getattr(stop, "stop_order_id", None))
        if stop_id is None:
            self._register_protection_failure(
                position_id, ticker, "empty_stop_order_id", trigger
            )
            return None
        self.db.execute(
            """
            UPDATE trading.live_positions
            SET broker_stop_id=%s, updated_at=now()
            WHERE id=%s
            """,
            (stop_id, position_id),
        )
        # Issue #199 (RC5): the stop this process just posted is younger than any
        # DB row that could reference it, so the orphan sweep must keep its hands
        # off it during the grace window. The per-cycle GetStopOrders snapshot is
        # told about the new id for the same reason: a pass reading the cache
        # after this point must not conclude the position is unprotected.
        self._recent_stop_ids[stop_id] = self.clock()
        if self._stop_ids_cache is not None:
            self._stop_ids_cache.add(stop_id)
        self._protection_failed.discard(position_id)
        self._protection_attempts.pop(position_id, None)
        self._protection_retry_at.pop(position_id, None)
        self.stops_armed_total += 1
        logger.info(
            "broker_stop_armed ticker=%s position_id=%s stop_order_id=%s "
            "stop_price=%.6f protective_price=%.6f quantity=%d step_reached=%d",
            ticker,
            position_id,
            stop_id,
            trigger,
            protective,
            int(quantity),
            int(step_reached),
        )
        return stop_id


    def _arm_broker_stop_for_row(
        self, row: Any, *, priority: str = "protection"
    ) -> Optional[str]:
        """Arm the broker stop described by a live_positions row (#175)."""
        position_id = int(row["id"])
        instrument_id = self._text_or_none(row.get("instrument_id"))
        size_lots = row.get("size_lots")
        stop_price = row.get("current_stop_price")
        if stop_price is None or pd.isna(stop_price):
            stop_price = row.get("stop_price")
        incomplete = (
            instrument_id is None
            or size_lots is None
            or pd.isna(size_lots)
            or stop_price is None
            or pd.isna(stop_price)
        )
        if incomplete:
            logger.warning(
                "broker_stop_skipped position_id=%s reason=incomplete_row",
                position_id,
            )
            return None
        step = row.get("step_reached")
        step_reached = 0 if step is None or pd.isna(step) else int(step)
        return self._arm_broker_stop(
            position_id=position_id,
            ticker=str(row["ticker"]),
            instrument_id=instrument_id,
            quantity=int(size_lots),
            stop_price=float(stop_price),
            step_reached=step_reached,
            priority=priority,
        )

    def _register_protection_failure(
        self, position_id: int, ticker: str, error_type: str, stop_price: float
    ) -> None:
        """Flag a position as unprotected and schedule a backoff retry (#175)."""
        attempts = self._protection_attempts.get(position_id, 0) + 1
        self._protection_attempts[position_id] = attempts
        self._protection_failed.add(position_id)
        self.protection_failed_total += 1
        base = float(self.config.get("protection_retry_seconds", 30) or 0)
        delay = base * (2 ** min(attempts - 1, 4))
        self._protection_retry_at[position_id] = self.clock() + delay
        logger.critical(
            "protection_failed ticker=%s position_id=%s operation=post_stop_order "
            "error_type=%s stop_price=%.6f attempt=%d retry_in=%.0fs",
            ticker,
            position_id,
            error_type,
            stop_price,
            attempts,
            delay,
        )
        # Issue #177: an unprotected position is the top-priority incident of the
        # live contour. The retries can fire every backoff cycle, so the alert is
        # debounced per ticker (decision D2) while the log line stays unfiltered.
        self._notify(
            f"protection_failed:{ticker}",
            "Стоп не выставлен: позиция без защиты",
            [
                ("Тикер", ticker),
                ("Позиция", position_id),
                ("Операция", "post_stop_order"),
                ("Ошибка", error_type),
                ("Цена стопа", f"{stop_price:.6f}"),
                ("Попытка", attempts),
                ("Повтор через", f"{delay:.0f} с"),
            ],
            critical=True,
            dedupe=True,
        )

    def _protection_retry_due(self, position_id: int) -> bool:
        """True when the backoff of a failed stop arming has elapsed (#175)."""
        due_at = self._protection_retry_at.get(position_id)
        return due_at is None or self.clock() >= due_at

    def _clear_broker_stop_id(self, position_id: int) -> None:
        """Drop a stale broker stop id so the position gets re-armed (#175)."""
        self.db.execute(
            """
            UPDATE trading.live_positions
            SET broker_stop_id=NULL, updated_at=now()
            WHERE id=%s
            """,
            (position_id,),
        )


    def _active_stop_ids(self, *, force: bool = False) -> Optional[set[str]]:
        """Return the ids of ACTIVE broker stop orders, cached per cycle (#175).

        Returns:
            The id set, or None when the list is unavailable. Callers must never
            read None as "the stop is gone" — an API failure is not evidence.
        """
        if self._stop_ids_cache is not None and not force:
            return self._stop_ids_cache
        if not callable(getattr(self.broker, "get_stop_orders", None)):
            return None
        try:
            stops = self._broker_call(
                "get_stop_orders", status="active", priority="protection"
            )
        except (SandboxAPIError, AttributeError) as exc:
            logger.warning(
                "get_stop_orders unavailable: error_type=%s", type(exc).__name__
            )
            return None
        self._stop_ids_cache = {
            str(getattr(stop, "stop_order_id", "")) for stop in (stops or [])
        }
        self._last_stop_verify_at = self.clock()
        return self._stop_ids_cache

    def _position_present(self, row: Any, broker_positions: Any) -> bool:
        """True while the broker portfolio still holds this position (#175)."""
        keys = {str(row["ticker"]), str(row["instrument_id"])}
        for item in broker_positions or []:
            if keys & self._position_keys(item):
                return True
        return False


    def _reconcile_protection(
        self, rows: list[Dict[str, Any]], broker_positions: Any
    ) -> int:
        """Verify and restore broker protection of open positions (#175).

        Runs after the per-position reconciliation of a monitor cycle, so it only
        sees positions that are still open. Two invariants are enforced:

        1. every open position has a ``broker_stop_id``;
        2. every stored ``broker_stop_id`` is an ACTIVE stop order at the broker.

        A violation raises a critical alert and is repaired by re-arming — but
        only while the broker portfolio still shows the position. A vanished
        position belongs to the fill-reconciliation path; re-arming there would
        leave a naked sell stop behind.
        """
        open_rows = [row for row in rows if str(row.get("status")) == "open"]
        if not open_rows:
            return 0
        stop_enabled = bool(self.config.get("broker_stop_enabled", True))
        if not callable(getattr(self.broker, "post_stop_order", None)):
            if not self._broker_stop_unsupported_warned:
                self._broker_stop_unsupported_warned = True
                logger.warning(
                    "broker_stop_unavailable reason=no_post_stop_order_on_broker; "
                    "positions keep the synthetic stop fallback"
                )
            return 0
        interval = float(
            self.config.get("broker_stop_verify_interval_seconds", 60) or 0
        )
        verify_due = stop_enabled and (
            self.clock() - self._last_stop_verify_at >= interval
        )
        # Issue #199 (RC4): ``_active_stop_ids()`` re-reads the broker only when
        # the cache is empty, so a verify deadline that passed *because* the cache
        # is old used to be answered with that same old snapshot - and a stop armed
        # in the meantime looked "missing", which cancelled it and re-armed a
        # duplicate. When the deadline is due the read is forced.
        active_ids = (
            self._active_stop_ids(force=True) if verify_due else self._stop_ids_cache
        )
        changes = 0
        for row in open_rows:
            position_id = int(row["id"])
            ticker = str(row["ticker"])
            stop_id = self._text_or_none(row.get("broker_stop_id"))
            present = self._position_present(row, broker_positions)
            if position_id in self._pending_stop_cancels:
                # An amend is in flight; that path owns both stop ids.
                continue
            if stop_id and active_ids is not None and stop_id not in active_ids:
                self.invariant_violations_total += 1
                logger.critical(
                    "Invariant violation: position_id=%s ticker=%s has "
                    "broker_stop_id=%s but no active stop order",
                    position_id,
                    ticker,
                    stop_id,
                )
                # Issue #177: debounced per ticker - the reconcile pass runs
                # every cycle and would otherwise spam one message per pass.
                self._notify(
                    f"invariant_violation:{ticker}",
                    "Инвариант нарушен: стоп id есть, но у брокера стопа нет",
                    [
                        ("Тикер", ticker),
                        ("Позиция", position_id),
                        ("broker_stop_id", stop_id),
                        ("Позиция у брокера", "открыта" if present else "отсутствует"),
                        ("Действие", "id снимается, стоп будет перевыставлен"),
                    ],
                    critical=True,
                    dedupe=True,
                )
                if not present:
                    # Keep the id as exit evidence for fill reconciliation.
                    continue
                # Cancel first: the id may be a pre-#175 synthetic sell limit
                # that is still resting at the broker.
                self._safe_cancel_stop(stop_id)
                self._clear_broker_stop_id(position_id)
                row["broker_stop_id"] = None
                stop_id = None
            if stop_id:
                self._protection_failed.discard(position_id)
                continue
            if not present or not stop_enabled:
                continue
            if not self._protection_retry_due(position_id):
                continue
            self.invariant_violations_total += 1
            logger.critical(
                "Invariant violation: position_id=%s ticker=%s is open without "
                "broker_stop_id",
                position_id,
                ticker,
            )
            # Issue #177: same debounce key as the sibling invariant above - the
            # operator needs "this ticker is naked", not one message per cycle.
            self._notify(
                f"invariant_violation:{ticker}",
                "Инвариант нарушен: открытая позиция без стопа",
                [
                    ("Тикер", ticker),
                    ("Позиция", position_id),
                    ("Действие", "повторная постановка стоп-ордера"),
                ],
                critical=True,
                dedupe=True,
            )
            if self._arm_broker_stop_for_row(row):
                changes += 1
        return changes

    def _amend_broker_stop(
        self, row: Any, new_stop: float, new_step: int
    ) -> Optional[str]:
        """Amend the broker stop by duplication: post -> verify -> cancel (#175).

        Product Owner decision of 2026-09-22: the new (higher) stop is posted
        first, its presence is verified through ``GetStopOrders`` and only then is
        the older, lower stop cancelled, so the position is never unprotected.

        Returns:
            The new ``stop_order_id`` when the stop is armed at the broker, else
            None. On failure the old stop stays in place; the DB ratchet is kept
            because a stop never moves down, and the next cycle retries.
        """
        position_id = int(row["id"])
        ticker = str(row["ticker"])
        old_stop_id = self._text_or_none(row.get("broker_stop_id"))
        instrument_id = self._text_or_none(row.get("instrument_id"))
        size_lots = row.get("size_lots")
        if instrument_id is None or size_lots is None or pd.isna(size_lots):
            logger.warning(
                "trailing_amend_skipped position_id=%s ticker=%s "
                "reason=missing_instrument_or_size",
                position_id,
                ticker,
            )
            return None
        new_stop_id = self._arm_broker_stop(
            position_id=position_id,
            ticker=ticker,
            instrument_id=instrument_id,
            quantity=int(size_lots),
            stop_price=new_stop,
            step_reached=new_step,
            priority="trailing",
        )
        if new_stop_id is None:
            self.stop_amend_failed_total += 1
            logger.critical(
                "trailing_amend_failed position_id=%s ticker=%s step=%d "
                "new_stop=%.6f reason=post_stop_order_failed old_stop_id=%s",
                position_id,
                ticker,
                new_step,
                new_stop,
                old_stop_id,
            )
            # Issue #177: the DB ratchet moved but the broker stop did not, so the
            # position is protected at the older, lower level until the retry.
            self._notify(
                f"trailing_amend_failed:{ticker}",
                "Трейлинг: брокерский стоп не перенесён",
                [
                    ("Тикер", ticker),
                    ("Позиция", position_id),
                    ("Ступень", new_step),
                    ("Новый стоп", f"{new_stop:.6f}"),
                    ("Старый стоп id", old_stop_id),
                    ("Эффект", "действует предыдущий, более низкий стоп"),
                ],
                critical=True,
                dedupe=True,
            )
            return None
        self.stop_amend_total += 1
        if not old_stop_id:
            return new_stop_id
        active_ids = self._active_stop_ids(force=True)
        if active_ids is not None and new_stop_id in active_ids:
            self._cancel_superseded_stop(position_id, old_stop_id, new_stop_id)
            return new_stop_id
        # Risk 2 of #175: GetStopOrders can lag. The old stop is NOT cancelled
        # here (that would risk a naked position); it is queued for a verified
        # cancel, with a hard deadline so two active stops can never coexist long
        # enough to over-sell the position.
        self._pending_stop_cancels[position_id] = (
            old_stop_id,
            new_stop_id,
            self.clock(),
        )
        logger.warning(
            "trailing_amend_unverified position_id=%s ticker=%s new_stop_id=%s "
            "old_stop_id=%s reason=get_stop_orders_inconclusive",
            position_id,
            ticker,
            new_stop_id,
            old_stop_id,
        )
        return new_stop_id

    def _cancel_superseded_stop(
        self, position_id: int, old_stop_id: str, new_stop_id: str
    ) -> None:
        """Cancel the stop superseded by an amend once duplication is confirmed."""
        self._pending_stop_cancels.pop(position_id, None)
        if self._safe_cancel_stop(old_stop_id):
            logger.info(
                "trailing_amend_cancelled position_id=%s old_stop_id=%s "
                "new_stop_id=%s",
                position_id,
                old_stop_id,
                new_stop_id,
            )
        else:
            logger.warning(
                "trailing_amend_cancel_failed position_id=%s old_stop_id=%s; "
                "position keeps double protection",
                position_id,
                old_stop_id,
            )

    def _cancel_pending_stops(self, *, force: bool = False) -> int:
        """Cancel superseded stops whose removal could not be verified (#175).

        The older stop is cancelled as soon as ``GetStopOrders`` confirms the new
        one — or, after ``oco_check_delay_seconds``, unconditionally, because two
        active stops on a single position would over-sell it.

        Issue #199 (RC2): ``force=True`` skips both conditions and is what
        ``shutdown()`` passes. An entry exists only after ``PostStopOrder``
        returned the new id, so the replacement stop is already at the broker and
        dropping the superseded one on the way out cannot leave the position
        unprotected — while *not* dropping it leaves a naked sell stop that no
        living process owns any more.
        """
        if not self._pending_stop_cancels:
            return 0
        active_ids = self._active_stop_ids()
        deadline = float(self.config.get("oco_check_delay_seconds", 60) or 0)
        now = self.clock()
        changes = 0
        for position_id in list(self._pending_stop_cancels):
            old_stop_id, new_stop_id, since = self._pending_stop_cancels[position_id]
            confirmed = bool(active_ids) and new_stop_id in active_ids
            expired = force or now - since >= deadline
            if not confirmed and not expired:
                continue
            logger.info(
                "trailing_amend_cancel_retry position_id=%s old_stop_id=%s "
                "new_stop_id=%s confirmed=%s age=%.0fs",
                position_id,
                old_stop_id,
                new_stop_id,
                confirmed,
                now - since,
            )
            self._cancel_superseded_stop(position_id, old_stop_id, new_stop_id)
            changes += 1
        return changes

    def _resolve_broker_fill(self, row: Any) -> Dict[str, Any]:
        """Return the real broker fill behind a closed position (#175).

        Reads ``GetOperations`` over a bounded lookback window and keeps the last
        executed SELL operation of the instrument. ``exit_price_actual`` is the
        price per share (trade-weighted when the operation carries trades) and
        ``lots_executed`` the number of lots — the API reports shares, so the
        value is converted with the lot size of the position.
        """
        fill: Dict[str, Any] = {
            "exit_price_actual": None,
            "lots_executed": None,
            "operation_id": None,
        }
        if not callable(getattr(self.broker, "get_operations", None)):
            return fill
        position_id = int(row["id"])
        ticker = str(row["ticker"])
        lookback = float(self.config.get("operations_lookback_hours", 24) or 0)
        to_date = datetime.now(timezone.utc)
        from_date = to_date - timedelta(hours=max(1.0, lookback))
        try:
            operations = self._broker_call(
                "get_operations",
                from_date=from_date,
                to_date=to_date,
                state="executed",
                figi=str(row["instrument_id"]),
                priority="protection",
            )
        except (SandboxAPIError, AttributeError) as exc:
            logger.warning(
                "fill_reconciliation_unavailable ticker=%s position_id=%s "
                "error_type=%s",
                ticker,
                position_id,
                type(exc).__name__,
            )
            return fill
        sells = [
            operation
            for operation in (operations or [])
            if str(getattr(operation, "operation_type", "")).upper().endswith("SELL")
            and int(getattr(operation, "quantity", 0) or 0) > 0
        ]
        if not sells:
            logger.warning(
                "fill_reconciliation_empty ticker=%s position_id=%s window_hours=%.0f",
                ticker,
                position_id,
                lookback,
            )
            return fill
        latest = sells[-1]
        price = getattr(latest, "price", None)
        quantity = int(getattr(latest, "quantity", 0) or 0) - int(
            getattr(latest, "quantity_rest", 0) or 0
        )
        trades = list(getattr(latest, "trades", None) or [])
        if trades:
            weighted = Decimal("0")
            total = 0
            for trade in trades:
                trade_quantity = int(getattr(trade, "quantity", 0) or 0)
                trade_price = getattr(trade, "price", None)
                if trade_quantity <= 0 or trade_price is None:
                    continue
                weighted += Decimal(str(trade_price)) * trade_quantity
                total += trade_quantity
            if total > 0:
                price = weighted / Decimal(total)
                quantity = total
        lot_size = max(1, int(row.get("lot_size") or 1))
        fill["exit_price_actual"] = float(price) if price is not None else None
        filled_lots = max(0, quantity) // lot_size
        fill["lots_executed"] = filled_lots or None
        fill["operation_id"] = self._text_or_none(getattr(latest, "id", None))
        self.fills_reconciled_total += 1
        logger.info(
            "fill_reconciled ticker=%s position_id=%s operation_id=%s "
            "exit_price_actual=%s lots_executed=%s",
            ticker,
            position_id,
            fill["operation_id"],
            fill["exit_price_actual"],
            fill["lots_executed"],
        )
        return fill


        if order_id is None or pd.isna(order_id) or not str(order_id).strip():
            return
    @staticmethod
    def _is_ratcheted(row: Any) -> bool:
        """True when the trailing ladder moved the stop above its initial level."""
        step = row.get("step_reached")
        if step is not None and not pd.isna(step) and int(step) > 0:
            return True
        initial = row.get("stop_price")
        current = row.get("current_stop_price")
        if initial is None or pd.isna(initial):
            return False
        if current is None or pd.isna(current):
            return False
        return float(current) > float(initial) + 1e-9

    def _broker_stop_status(self, stop_id: str) -> Optional[str]:
        """Return the broker status of one stop order, or None if unknown (#175)."""
        if not callable(getattr(self.broker, "get_stop_orders", None)):
            return None
        try:
            stops = self._broker_call(
                "get_stop_orders", status="all", priority="protection"
            )
        except (SandboxAPIError, AttributeError) as exc:
            logger.warning(
                "stop_status_unavailable stop_order_id=%s error_type=%s",
                stop_id,
                type(exc).__name__,
            )
            return None
        for stop in stops or []:
            if str(getattr(stop, "stop_order_id", "")) == stop_id:
                return str(getattr(stop, "status", "") or "")
        return None

    def _classify_exit_reason(self, row: Any, fill: Dict[str, Any]) -> str:
        """Map a vanished broker position to a live_positions exit reason (#175).

        Priority: the authoritative broker stop-order status, then the actual fill
        price against the model levels, then the pre-#175 id heuristic. Returned
        values map onto the #173 statuses ``closed_stop`` / ``closed_take`` /
        ``closed_trailing`` / ``closed_broker``.
        """
        position_id = int(row["id"])
        stop_id = self._text_or_none(row.get("broker_stop_id"))
        take_id = self._text_or_none(row.get("broker_take_id"))
        ratcheted = self._is_ratcheted(row)
        status = self._broker_stop_status(stop_id) if stop_id else None
        if status == "STOP_ORDER_STATUS_EXECUTED":
            return "trailing" if ratcheted else "stop"
        if status == "STOP_ORDER_STATUS_ACTIVE":
            # Issue #222 (D2): the stop never fired. Since the take is now
            # also a broker stop order, its own status decides the reason:
            # an executed or vanished take means the take-profit fired; a
            # still-active take means the position was closed externally
            # (manual close at the broker).
            if take_id:
                take_status = self._broker_stop_status(take_id)
                if take_status != "STOP_ORDER_STATUS_ACTIVE":
                    return "take"
                return "broker"
            return "broker"
        actual = fill.get("exit_price_actual")
        if actual is not None:
            take_price = row.get("take_price")
            stop_price = row.get("current_stop_price")
            if stop_price is None or pd.isna(stop_price):
                stop_price = row.get("stop_price")
            if take_price is not None and not pd.isna(take_price):
                if float(actual) >= float(take_price):
                    return "take"
            if stop_price is not None and not pd.isna(stop_price):
                if float(actual) <= float(stop_price):
                    return "trailing" if ratcheted else "stop"
        if stop_id and not take_id:
            return "stop"
        if take_id and not stop_id:
            return "take"
        logger.warning(
            "exit_reason_ambiguous position_id=%s stop_id=%s take_id=%s; "
            "recording closed_broker",
            position_id,
            stop_id,
            take_id,
        )
        return "broker"
    def _schedule_oco_checks(self, row: Any) -> None:
        """Queue the OCO check of a closed position's broker orders (#175).

        Product Owner decision of 2026-09-22: the SDK has no linked OCO order, so
        the surviving leg is detected by monitoring ``GetStopOrders`` /
        ``GetOrders`` ``oco_check_delay_seconds`` after the close and cancelled
        manually with a critical alert.
        """
        if self.shutdown_requested.is_set():
            return
        delay = float(self.config.get("oco_check_delay_seconds", 60) or 0)
        due_at = self.clock() + delay
        for kind, column in (("stop", "broker_stop_id"), ("take", "broker_take_id")):
            order_id = self._text_or_none(row.get(column))
            if order_id is None:
                continue
            self._oco_checks.append(
                {
                    "position_id": int(row["id"]),
                    "ticker": str(row["ticker"]),
                    "kind": kind,
                    "order_id": order_id,
                    "due_at": due_at,
                    "attempts": 0,
                }
            )

    def _process_oco_checks(self) -> int:
        """Cancel orphaned stop/take orders left behind by a close (#175)."""
        if not self._oco_checks:
            return 0
        now = self.clock()
        due = [check for check in self._oco_checks if check["due_at"] <= now]
        if not due:
            return 0
        for check in due:
            self._oco_checks.remove(check)
        attempts_limit = max(1, int(self.config.get("oco_check_attempts", 3) or 1))
        delay = float(self.config.get("oco_check_delay_seconds", 60) or 0)
        stop_ids: Optional[set] = None
        order_ids: Optional[set] = None
        changes = 0
        for check in due:
            check["attempts"] += 1
            kind = str(check["kind"])
            order_id = str(check["order_id"])
            position_id = check["position_id"]
            orphaned: Optional[bool]
            try:
                if kind == "stop":
                    if stop_ids is None:
                        stops = self._broker_call(
                            "get_stop_orders", status="active", priority="protection"
                        )
                        stop_ids = {
                            str(getattr(stop, "stop_order_id", ""))
                            for stop in (stops or [])
                        }
                    orphaned = order_id in stop_ids
                else:
                    # Issue #222: the take-profit is a broker TAKE_PROFIT stop
                    # order, not a resting limit. Verify it through
                    # GetStopOrders (same surface as the stop leg).
                    if order_ids is None:
                        stops = self._broker_call(
                            "get_stop_orders", status="active", priority="protection"
                        )
                        order_ids = {
                            str(getattr(stop, "stop_order_id", ""))
                            for stop in (stops or [])
                        }
                    orphaned = order_id in order_ids
            except (SandboxAPIError, AttributeError) as exc:
                orphaned = None
                logger.warning(
                    "OCO monitoring unavailable: position_id=%s kind=%s error_type=%s",
                    position_id,
                    kind,
                    type(exc).__name__,
                )
            if orphaned:
                # Issue #222: both legs are broker stop orders now (D1),
                # so the surviving take is cancelled through the stop API.
                cancelled = self._safe_cancel_stop(order_id)
                if cancelled:
                    self.oco_orphans_cancelled_total += 1
                logger.critical(
                    "OCO monitoring: position_id=%s orphaned_%s_id=%s cancelled=%s",
                    position_id,
                    kind,
                    order_id,
                    cancelled,
                )
                # Issue #177: an orphaned leg can fill against a closed position,
                # so the operator gets one debounced message per monitoring sweep.
                self._notify(
                    "oco_orphan",
                    "OCO: обнаружен осиротевший ордер",
                    [
                        ("Позиция", position_id),
                        ("Тип ордера", kind),
                        ("Ордер", order_id),
                        ("Снят", "да" if cancelled else "нет"),
                    ],
                    critical=True,
                    dedupe=True,
                )
                changes += 1
                continue
            if orphaned is False:
                logger.info(
                    "OCO monitoring: position_id=%s no orphaned %s order (%s)",
                    position_id,
                    kind,
                    order_id,
                )
                continue
            if check["attempts"] < attempts_limit:
                check["due_at"] = now + delay
                self._oco_checks.append(check)
                continue
            logger.critical(
                "OCO monitoring: position_id=%s orphaned_%s_id=%s cancelled=False "
                "reason=verification_unavailable attempts=%d",
                position_id,
                kind,
                order_id,
                check["attempts"],
            )
            # Issue #177: retries are exhausted - this needs a human decision.
            self._notify(
                "oco_orphan_unverified",
                "OCO: ордер не проверен, попытки исчерпаны",
                [
                    ("Позиция", position_id),
                    ("Тип ордера", kind),
                    ("Ордер", order_id),
                    ("Попытки", check["attempts"]),
                    ("Действие", "проверить ордер у брокера вручную"),
                ],
                critical=True,
                dedupe=True,
            )
        return changes

    def _safe_cancel(self, order_id: Any) -> bool:
        """Cancel a resting (non-stop) order, tolerating an already-gone one."""
        text_id = self._text_or_none(order_id)
        if text_id is None:
            return False
        try:
            self._broker_call("cancel_order", text_id, priority="protection")
            return True
        except SandboxAPIError:
            logger.info("Order %s is no longer cancellable", text_id)
        except AttributeError:
            logger.info("Broker client cannot cancel order %s", text_id)
        return False

    def _safe_cancel_stop(self, stop_order_id: Any) -> bool:
        """Cancel a broker stop order, tolerating an already-gone stop (#175).

        Returns True when the broker accepted the cancellation. Before #175
        ``broker_stop_id`` held a resting sell-limit id, so a stop cancellation
        the broker rejects (or a client without stop support) falls back to
        ``cancel_order`` for such legacy rows.
        """
        text_id = self._text_or_none(stop_order_id)
        if text_id is None:
            return False
        if callable(getattr(self.broker, "cancel_stop_order", None)):
            try:
                self._broker_call("cancel_stop_order", text_id, priority="protection")
                return True
            except SandboxAPIError:
                logger.info(
                    "Stop order %s is not cancellable as a stop; retrying as order",
                    text_id,
                )
        return self._safe_cancel(text_id)

    def handle_sell_signal(self, ticker: str) -> int:
        """Close active ticker positions when an external SELL signal arrives."""
        active = self.db.select(
            """
            SELECT *
            FROM trading.live_positions
            WHERE ticker=%s AND status IN ('pending', 'open')
            ORDER BY id
            """,
            (ticker,),
        ).to_dataframe()
        closed = 0
        for _, row in active.iterrows():
            self._safe_cancel_stop(row.get("broker_stop_id"))
            self._safe_cancel_stop(row.get("broker_take_id"))
            if str(row["status"]) == "pending":
                self._safe_cancel(row.get("broker_order_id"))
                self._mark_cancelled(int(row["id"]), "sell_signal")
                closed += 1
                continue
            order = self._broker_call(
                "execute_order",
                instrument_id=str(row["instrument_id"]),
                quantity=int(row["size_lots"]),
                direction="sell",
                order_type="market",
            )
            exit_price = getattr(order, "executed_order_price", None)
            self._close_db_position(
                row,
                "sell_signal",
                float(exit_price or row["entry_price"]),
                status="cancelled",
            )
            closed += 1
        return closed

    def _mark_cancelled(self, position_id: int, reason: str) -> None:
        self.db.execute(
            """
            UPDATE trading.live_positions
            SET status='cancelled', exit_ts=%s, exit_reason=%s, updated_at=now()
            WHERE id=%s
            """,
            (_now_msk_naive(), reason, position_id),
        )

    def request_shutdown(self, *_args: Any) -> None:
        """Signal-safe request; broker and DB cleanup happens in ``shutdown``."""
        self.shutdown_requested.set()

    def install_signal_handlers(self) -> None:
        try:
            signal.signal(signal.SIGTERM, self.request_shutdown)
            signal.signal(signal.SIGINT, self.request_shutdown)
        except ValueError:
            logger.warning("Signal handlers can only be installed in the main thread")

    def get_metrics(self) -> Dict[str, Any]:
        """Return current executor metrics for external monitoring (Issue #174).

        Returns:
            Dictionary with heartbeat timestamp, iteration count, error count,
            and last error timestamp. Used by monitoring systems (e.g. task #177)
            to detect stale or failing executors.
        """
        return {
            "heartbeat_ts": self.heartbeat_ts,
            "iterations_total": self.iterations_total,
            "errors_total": self.errors_total,
            "errors_consecutive": self._consecutive_errors,
            "last_error_at": self.last_error_at,
            # Issue #200: why the loop stopped - see stopped_reason in __init__.
            "stopped_reason": self.stopped_reason,
            # Issue #178: which broker contour this process trades on
            # ("sandbox" / "real" / the injected class name in the tests).
            "broker_contour": self.broker_contour,
            # Issue #175: broker-side protection health.
            "stops_armed_total": self.stops_armed_total,
            "stop_amend_total": self.stop_amend_total,
            "stop_amend_failed_total": self.stop_amend_failed_total,
            "protection_failed_total": self.protection_failed_total,
            "protection_failed_positions": sorted(self._protection_failed),
            "invariant_violations_total": self.invariant_violations_total,
            "oco_orphans_cancelled_total": self.oco_orphans_cancelled_total,
            "oco_checks_pending": len(self._oco_checks),
            "fills_reconciled_total": self.fills_reconciled_total,
            # Issue #199: the account-wide orphan stop sweep. ``candidates`` > 0
            # with no cancels yet is the "one more pass would cancel" state;
            # ``fail_closed_total`` > 0 means the sweep refused to act because
            # more orphans than the cap were confirmed, so the stop book has to
            # be inspected by hand.
            "orphan_stop_sweep_enabled": bool(
                self.config.get("orphan_stop_sweep_enabled", True)
            ),
            "orphan_stop_sweep_runs_total": self.orphan_sweep_runs_total,
            "orphan_stop_candidates": len(self._orphan_candidates),
            "orphan_stops_cancelled_total": self.orphan_stops_cancelled_total,
            "orphan_sweep_fail_closed_total": self.orphan_sweep_fail_closed_total,
            # Issue #176: live equity snapshots and the daily drawdown gate.
            "equity_snapshots_total": self.equity_snapshots_total,
            "equity_snapshot_errors_total": self.equity_snapshot_errors_total,
            "equity_snapshot_skipped_total": self.equity_snapshot_skipped_total,
            # Issue #191: how the last snapshot was measured. ``*_total`` are
            # cumulative for the life of the process (like every other counter
            # here); the ticker lists describe the most recent snapshot only.
            "holdings_unpriced_total": self.holdings_unpriced_total,
            "holdings_stale_priced_total": self.holdings_stale_priced_total,
            "unpriced_holding_tickers": list(self.unpriced_holding_tickers),
            "stale_priced_holding_tickers": list(self.stale_priced_holding_tickers),
            "equity_last_cash_rub": self.last_cash_rub,
            "equity_last_market_value_rub": self.last_market_value_rub,
            "equity_snapshot_enabled": bool(
                self.config.get("equity_snapshot_enabled", True)
            ),
            "last_equity_rub": (self.last_equity or {}).get("equity_rub"),
            "last_drawdown_pct": (self.last_equity or {}).get("drawdown_pct"),
            "last_peak_equity_rub": (self.last_equity or {}).get("peak_equity_rub"),
            "last_equity_session_key": str(
                (self.last_equity or {}).get("session_key") or ""
            )
            or None,
            "risk_breach_active": self._risk_breach_active,
            "risk_breach_session_key": str(self._risk_breach_session_key or "") or None,
            "risk_breach_total": self.risk_breach_total,
            "risk_breach_resets_total": self.risk_breach_resets_total,
            "risk_gate_rejections_total": self.risk_gate_rejections_total,
            "position_size_rejections_total": self.position_size_rejections_total,
            "max_daily_loss_pct": _finite_float(
                self.config.get("max_daily_loss_pct"), 0.0
            ),
            "max_position_size": _finite_float(
                self.config.get("max_position_size"), 0.0
            ),
            "max_open_positions": int(self.config.get("max_open_positions", 0)),
            # Issue #178: the global entry kill switch and what it rejected.
            "live_kill_switch": bool(self.config.get("live_kill_switch", True)),
            "live_kill_switch_source": self._live_kill_switch_source,
            "kill_switch_rejections_total": self.kill_switch_rejections_total,
            # Issue #194: the canary contour is a fact an operator reads back -
            # which single ticker may trade, how many lots it is capped at and
            # how often that cap actually cut the sizer's answer. ``None`` (not
            # a bare False) keeps "not a canary" distinct in the JSONB snapshot.
            "canary_enabled": self.canary_enabled,
            "canary_ticker": self.canary_ticker if self.canary_enabled else None,
            "canary_max_lots": self.canary_max_lots if self.canary_enabled else None,
            "canary_capped_total": self.canary_capped_total,
            "canary_rejections_total": self.canary_rejections_total,
            "canary_confirmations_total": self.canary_confirmations_total,
            "canary_confirm_retries_total": self.canary_confirm_retries_total,
            "canary_aborts_total": self.canary_aborts_total,
            # Issue #194 (PO decision 2026-10-03): whether this run was allowed
            # to enter outside the #137 calendar, and how many signals used that
            # bypass. ``None`` while the canary is off, so "not a canary" stays
            # distinct from "a canary that honoured the session window".
            "canary_allow_outside_entry_window": (
                self.canary_allow_outside_entry_window
                if self.canary_enabled
                else None
            ),
            "canary_window_bypass_total": self.canary_window_bypass_total,
        }

    def shutdown(self) -> None:
        """Release the shutdown lock: cancel pending orders, drop superseded stops.

        Issue #199: ``_cancel_pending_stops(force=True)`` runs on every shutdown,
        including the ``close_positions_on_shutdown=False`` path that deliberately
        leaves the positions protected. A stop superseded by an amend-trailing
        duplication is not protection - it is a second active SELL order on a
        position that only needs one, and after this process exits nobody is left
        to confirm-and-drop it. The currently protecting stop is not touched: it
        is referenced by ``broker_stop_id`` and is never put into
        ``_pending_stop_cancels``.
        """
        self.shutdown_requested.set()
        active = self._active_positions()
        close_positions = bool(self.config["close_positions_on_shutdown"])
        if getattr(self, "_canary_abort_no_flatten", False):
            # Issue #194: a canary abort is an emergency exit of the STREAM, not a
            # liquidation. The position is real money already in the account with
            # broker protection armed; flattening it because a prompt was refused
            # would be the one irreversible action the operator did not ask for.
            close_positions = False
            logger.warning(
                "Canary abort: close_positions_on_shutdown forced OFF - the open "
                "position keeps its broker protection and waits for the runbook"
            )
        for _, row in active.iterrows():
            if str(row["status"]) == "pending":
                # Always cancel pending entry/take/stop orders on shutdown:
                # there is no broker-side protection to preserve.
                self._safe_cancel(row.get("broker_order_id"))
                self._safe_cancel_stop(row.get("broker_take_id"))
                self._safe_cancel_stop(row.get("broker_stop_id"))
                self._mark_cancelled(int(row["id"]), "shutdown")
                continue
            # From here: status == "open" (active position with protection)
            if close_positions:
                # Flatten: cancel protections and market-sell the position
                self._safe_cancel_stop(row.get("broker_stop_id"))
                self._safe_cancel_stop(row.get("broker_take_id"))
                order = self._broker_call(
                    "execute_order",
                    instrument_id=str(row["instrument_id"]),
                    quantity=int(row["size_lots"]),
                    direction="sell",
                    order_type="market",
                )
                exit_price = getattr(order, "executed_order_price", None)
                self._close_db_position(
                    row,
                    "shutdown",
                    float(exit_price or row["entry_price"]),
                    status="cancelled",
                )
            else:
                # Issue #174: leave position protected — do NOT cancel stop/take
                # and do NOT clear broker IDs in DB. The broker continues to
                # hold stop and take orders after executor shutdown; on
                # restart the executor will see them in the DB and reconcile
                # correctly. This is the safe default: positions survive
                # SIGTERM/SIGINT with their protection intact.
                logger.info(
                    "Position %s left protected with broker_stop_id=%s broker_take_id=%s",
                    int(row["id"]),
                    row.get("broker_stop_id"),
                    row.get("broker_take_id"),
                )

        # Issue #199: drop the stops an amend-trailing superseded but could not
        # confirm, and the legs of the closes this process just performed. Forced:
        # this is the last chance this process has, and leaving a duplicate SELL
        # stop on a protected position would over-sell it on the next dip.
        self._cancel_pending_stops(force=True)

        # Issue #174: Release advisory lock on the SAME dedicated connection
        if getattr(self, "_advisory_lock_acquired", False) and self._lock_conn is not None:
            try:
                with self._lock_conn.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(151001)")
                logger.info("Advisory lock 151001 released")
            except Exception as exc:
                logger.warning("Failed to release advisory lock: %s", exc)
            finally:
                try:
                    self.db.release_dedicated_connection(self._lock_conn)
                except Exception:
                    pass
                self._lock_conn = None
                self._advisory_lock_acquired = False

        # Issue #177 (decision D5): graceful shutdown is the last chance to leave
        # a truthful snapshot behind - after it the counters are final and the
        # monitoring API would otherwise keep serving the previous cycle.
        self._flush_metrics(force=True)

    def wait_for_session_open(self) -> None:
        """Sleep until the MOEX entry window, logging progress, honoring SIGTERM."""
        # Issue #194 (PO decision 2026-10-03): a canary allowed outside the #137
        # calendar must not sleep until the next weekday open - that would turn a
        # weekend canary into a no-op and hide the reason behind a "waiting" log.
        if self.canary_enabled and self.canary_allow_outside_entry_window:
            logger.warning(
                "CANARY: not waiting for the MOEX session open "
                "(CANARY_ALLOW_OUTSIDE_ENTRY_WINDOW=true) - entries are allowed "
                "outside the #137 calendar window in this run"
            )
            return
        session = get_moex_session_config()
        poll = float(session["wait_poll_seconds"])
        log_every = float(session["wait_log_seconds"])
        last_log = float("-inf")
        while not self.shutdown_requested.is_set():
            now = self.now_fn()
            if is_entry_window(now):
                logger.info(
                    "MOEX session is open: %s MSK",
                    now.strftime("%Y-%m-%d %H:%M"),
                )
                return
            open_at = next_session_open(now)
            remaining = max(0.0, (open_at - now).total_seconds())
            mono = self.clock()
            if mono - last_log >= log_every:
                logger.info(
                    "Waiting for MOEX session open at %s MSK (%.0f min remaining)",
                    open_at.strftime("%Y-%m-%d %H:%M"),
                    remaining / 60.0,
                )
                last_log = mono
            self.sleep_fn(min(poll, remaining if remaining > 0 else poll))

    def run(
        self,
        duration_minutes: Optional[int] = None,
        until_session_end: bool = False,
    ) -> None:
        """Run evaluation and reconciliation until timeout, flat after session, or signal.

        ``until_session_end`` only closes **entries** at 19:00 MSK. Stop/take
        stay under monitor until every sandbox position is gone.
        """
        self.install_signal_handlers()
        try:
            check_interval = float(self.config["check_interval_seconds"])
            self._notify(
                "live_start",
                f"Live-контур запущен ({self.contour_label})",
                [
                    ("Контур брокера", self.broker_contour),
                    ("Стратегия", self.strategy_name or None),
                    ("Тикеров", len(self.config.get('tickers', []))),
                    ("Тикеры", ",".join(sorted(self.config.get('tickers', []))) or None),
                    ("До конца сессии", until_session_end),
                    ("Интервал проверки", f"{check_interval:.0f} с"),
                    ("Порог ошибок подряд", self._max_consecutive_errors),
                    (
                        "Алерты",
                        "Telegram" if self.notifier is not None else "только лог",
                    ),
                    # Issue #194: a canary start says so in the same alert - the
                    # operator must see the one-ticker / one-lot contour before
                    # the first signal. Config-only lines, so the alert still
                    # cannot raise ahead of initialize().
                    *self._canary_lines(),
                ],
                icon="🚀",
            )
            self._last_heartbeat_at = self.clock()

            if until_session_end:
                self.wait_for_session_open()
                if self.shutdown_requested.is_set():
                    return
            self.initialize()
            started_at = self.clock()
            last_check = float("-inf")
            last_context_refresh = self.clock()
            context_interval = float(self.config["context_refresh_seconds"])
            session_end = (
                session_end_for_run(self.now_fn()) if until_session_end else None
            )
            logger.info(
                "LiveExecutor started: contour=%s strategy=%s tickers=%s "
                "ticker_count=%s rate=%.1f/s until_session_end=%s session_end=%s",
                self.broker_contour,
                self.strategy_name,
                ",".join(self.evaluators),
                len(self.evaluators),
                self.rate_limiter.rate,
                until_session_end,
                session_end.strftime("%Y-%m-%d %H:%M") if session_end else "none",
            )
                        # Issue #177 (fix): `check_interval` was previously defined after
            # `self.initialize()`; computing it here so the early start alert
            # can reference it before `wait_for_session_open` returns.
            # Issue #177: the operator must see the process come up - and whether
            # it came up with Telegram credentials or in the log-only contour.
            entry_closed_logged = False
            while not self.shutdown_requested.is_set():
                now_msk = self.now_fn()
                now = self.clock()
                session_closed = (
                    until_session_end
                    and session_end is not None
                    and now_msk >= session_end
                )
                if (
                    duration_minutes is not None
                    and now - started_at >= duration_minutes * 60
                ):
                    # Issue #200: name the exit, so "ran out of the requested
                    # window" is not confused with a halt or a signal.
                    self.stopped_reason = "duration"
                    break
                if now - last_context_refresh >= context_interval:
                    self.refresh_contexts()
                    last_context_refresh = now
                if now - last_check >= check_interval:
                    # Issue #151: Refresh kill switch from DB before monitoring
                    self._refresh_kill_switch()
                    # Issue #176: consume the manual breach reset, then snapshot
                    # equity BEFORE monitoring and entries so every gate this
                    # cycle reads a fresh drawdown. Both are self-contained and
                    # never raise into the loop (an equity failure must not stop
                    # protection or trading).
                    self._refresh_risk_breach_reset()
                    self._write_live_equity()
                    # Issue #200: ONE error streak per cycle, not per phase.
                    #
                    # Before this fix each phase reset the shared counter on its
                    # own success. Inside the entry window that masked a
                    # persistently failing monitor_positions() - the stop/take
                    # protection of the open positions - for as long as
                    # process_latest_bars() kept succeeding: the streak was wiped
                    # every cycle, the threshold was never reached, and the
                    # contour went on trading with unprotected positions.
                    # Symmetrically, two failing phases added 2 per cycle, so
                    # "N in a row" fired early. The counter now means what #174
                    # documented - consecutive FAILED CYCLES - while errors_total
                    # still counts every individual phase failure.
                    cycle_failures = 0
                    cycle_error_phase: Optional[str] = None
                    try:
                        self.monitor_positions()
                    except Exception as exc:
                        cycle_failures += 1
                        cycle_error_phase = "monitor_positions"
                        logger.warning(
                            "monitor_positions() failed (cycle %d/%d): %s",
                            self._consecutive_errors + 1,
                            self._max_consecutive_errors,
                            exc,
                        )
                        if self._consecutive_errors >= self._max_consecutive_errors:
                            logger.critical(
                                "Too many consecutive errors (%d); stopping LiveExecutor",
                                self._consecutive_errors,
                            )
                            self._notify(
                                "consecutive_errors",
                                "Live-контур остановлен: серия ошибок",
                                [
                                    ("Фаза", "monitor_positions"),
                                    ("Ошибок подряд", self._consecutive_errors),
                                    ("Порог", self._max_consecutive_errors),
                                    ("Ошибок всего", self.errors_total),
                                    ("Последняя ошибка", self.last_error_at),
                                ],
                                critical=True,
                            )
                            break
                    if self._entry_window_open(now_msk, source="loop"):
                        try:
                            self.process_latest_bars()
                        except Exception as exc:
                            cycle_failures += 1
                            # Losing the protection of an open position is worse
                            # than losing an entry, so a monitor failure keeps the
                            # phase that is reported to the operator.
                            if cycle_error_phase is None:
                                cycle_error_phase = "process_latest_bars"
                            logger.warning(
                                "process_latest_bars() failed (cycle %d/%d): %s",
                                self._consecutive_errors + 1,
                                self._max_consecutive_errors,
                                exc,
                            )
                    elif session_closed:
                        if not entry_closed_logged:
                            logger.info(
                                "MOEX entry window closed at %s MSK; "
                                "monitoring stop/take until positions close",
                                now_msk.strftime("%Y-%m-%d %H:%M"),
                            )
                            entry_closed_logged = True
                        if self._active_positions().empty:
                            logger.info(
                                "No open sandbox positions after session close; "
                                "stopping LiveExecutor"
                            )
                            # Issue #200: a flat contour after the session close is
                            # a planned exit, not a failure.
                            self.stopped_reason = "session_end"
                            break
                    # Issue #200: the streak and the halt are decided once per
                    # cycle, after both phases have had their say.
                    if cycle_failures == 0:
                        self._consecutive_errors = 0
                    else:
                        self.errors_total += cycle_failures
                        self.last_error_at = self.now_fn()
                        self._consecutive_errors += 1
                        if self._consecutive_errors >= self._max_consecutive_errors:
                            logger.critical(
                                "Too many consecutive errors (%d); stopping LiveExecutor",
                                self._consecutive_errors,
                            )
                            self._notify(
                                "consecutive_errors",
                                "Live-контур остановлен: серия ошибок",
                                [
                                    ("Фаза", cycle_error_phase),
                                    ("Ошибок подряд", self._consecutive_errors),
                                    ("Порог", self._max_consecutive_errors),
                                    ("Ошибок всего", self.errors_total),
                                    ("Последняя ошибка", self.last_error_at),
                                ],
                                critical=True,
                            )
                            # Issue #200: the halt is an outcome of its own, not
                            # just a counter value - publish why the loop ended.
                            self.stopped_reason = "max_consecutive_errors"
                            break
                    last_check = now
                    # Issue #174: update heartbeat and iteration counter
                    self.heartbeat_ts = self.now_fn()
                    self.iterations_total += 1
                    # Issue #177: paced "still alive" message for the operator.
                    self._maybe_send_heartbeat()
                    # Issue #177 (decision D5): throttled persistence of the
                    # monitoring snapshot consumed by /api/live-trading/metrics.
                    self._flush_metrics()
                self.sleep_fn(min(1.0, check_interval))
        finally:
            # Issue #200: resolve the exit reason BEFORE shutdown() - shutdown()
            # sets shutdown_requested itself and flushes the final metrics
            # snapshot, so the reason has to be in place by then. An explicit
            # break above has already named the exit; what is left is either the
            # while-condition (an external shutdown request: SIGTERM/SIGINT or
            # request_shutdown()) or an exception unwinding out of the loop.
            if self.stopped_reason is None:
                self.stopped_reason = (
                    "signal" if self.shutdown_requested.is_set() else "exception"
                )
            try:
                self.shutdown()
            finally:
                close_pool = getattr(self.db, "close_pool", None)
                if callable(close_pool):
                    close_pool()
                logger.info(
                    "LiveExecutor stopped cleanly: contour=%s", self.broker_contour
                )
                # Issue #177: the stop alert is the counterpart of live_start; it
                # is sent after shutdown() so the counters are already final.
                self._notify(
                    "live_stop",
                    "Live-контур остановлен",
                    [
                        ("Итераций", self.iterations_total),
                        ("Ошибок всего", self.errors_total),
                        ("Heartbeat отправлено", self.heartbeats_sent_total),
                        ("Алертов отправлено", self.alerts_sent_total),
                        ("Алертов подавлено", self.alerts_suppressed_total),
                        (
                            "Блокировка просадки",
                            "да" if self._risk_breach_active else "нет",
                        ),
                    ],
                )



def build_default_notifier() -> Optional[TelegramNotifier]:
    """Create the live Telegram notifier from settings (Issue #177).

    Returns ``None`` when the credentials are missing or unreadable so the
    executor still starts and keeps alerting through the logs: a monitoring gap
    must never block the trading contour. Decision D4 - no new env variables;
    the token and chat id come from ``config_manager.load_settings().telegram``
    (``TGM_TOKEN`` / ``TGM_CHAT_ID`` or ``backend/config/settings.yaml``), the
    same source ``run_paper_trader`` and ``/api/notifications/status`` use.
    """
    try:
        notifier = TelegramNotifier(load_settings().telegram)
    except Exception as exc:
        logger.warning(
            "Telegram notifier unavailable (%s); live alerts stay in the logs",
            type(exc).__name__,
        )
        return None
    if not notifier.enabled:
        logger.info("Telegram credentials absent; live alerts stay in the logs only")
        return None
    return notifier


def run_live_executor(
    duration_minutes: Optional[int] = None,
    until_session_end: bool = False,
) -> LiveExecutor:
    """Process entry point used by start_processes.sh and ``python -m``.

    Wires the Telegram notifier (Issue #177) and returns the executor so a
    caller - or a canary script - can read ``get_metrics()`` after the run.
    """
    executor = LiveExecutor(notifier=build_default_notifier())
    
    # Issue #216: Attach PostgresLogHandler to ensure logs go to DB
    try:
        pg_logger = logging.getLogger(__name__)
        pg_handler = PostgresLogHandler(executor.db)
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        pg_handler.setFormatter(formatter)
        
        # Remove existing handlers to avoid duplicates
        for h in list(pg_logger.handlers):
            if isinstance(h, PostgresLogHandler):
                pg_logger.removeHandler(h)
                
        pg_logger.addHandler(pg_handler)
        print(f"[INFO] PostgresLogHandler attached to '{__name__}' in run_live_executor")
    except Exception as err:
        print(f"[WARN] Failed to attach PostgresLogHandler: {err}", file=sys.stderr)

    executor.run(
        duration_minutes=duration_minutes,
        until_session_end=until_session_end,
    )
    return executor


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    duration = int(sys.argv[1]) if len(sys.argv) > 1 else None
    run_live_executor(
        duration_minutes=duration,
        until_session_end=duration is None,
    )
