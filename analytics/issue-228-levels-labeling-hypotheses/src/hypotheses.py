"""Issue #228 Step 6c: labeling hypotheses (pure functions over minute arrays).

Turns per-minute level geometry into labeled long setups. DB-free and engine-free:
callers feed aligned numpy arrays (see UnitContext). Real-data wiring (levels from
trading.i228_levels via level_query, minutes via levels_build) lives in the runner,
so every rule is unit-testable on synthetic data.

Exit-scan convention - PROVEN against the real #225 labeling.label_long_setup by
discovery probes (Step 6c-2, defect #40 fix):
  * entry bar: checked for low<=stop (-> stop) and high>=take (-> take), stop first;
    NO gap checks on the entry bar (for a market fill the open IS the entry price).
  * bars after entry: open<=stop -> gap_stop, open>=take -> gap_take, then
    low<=stop -> stop, high>=take -> take.
  * STOP before TAKE everywhere ("both in one bar -> stop").
  * MAE/MFE accumulate low/high from the entry bar through the exit bar inclusive.
  * timeout: exit at close[last allowed bar], label 0, realized R kept (not forced -1).
This single convention serves BOTH the #225 anchor and our market-fill-at-open entry;
the earlier include/skip scope split was wrong and is removed.

Other pre-registered conventions (issue-context.md):
  * signal on close[t], market fill at open[t+1]; entry bar scanned per the rule above
  * stop = support level_price; risk = entry - stop > 0 else reject
  * take = entry + rr*risk, rr in {2,3}; ambiguity = stop
  * timeout = 2 trading days on the frozen calendar
  * realized_R = (exit_price - entry)/risk; cost applied at aggregation
  * geometry mirrors production _check_support_zone_entry
  * rejects: risk<=0, fill outside band, calendar-end, no-horizon
  * one open position per cell; next search starts after the exit bar
"""
from __future__ import annotations

import numpy as np
import pandas as pd

REASON_TAKE = "take"
REASON_STOP = "stop"
REASON_GAP_TAKE = "gap_take"
REASON_GAP_STOP = "gap_stop"
REASON_TIMEOUT = "timeout"

REJ_NO_FILL_BAR = "reject_no_fill_bar"
REJ_FILL_BAND = "reject_fill_band"
REJ_RISK_LE0 = "reject_risk_le0"
REJ_CALENDAR_END = "reject_calendar_end"
REJ_NO_HORIZON = "reject_no_horizon"
REJ_DEGENERATE = "reject_degenerate"


class UnitContext:
    """Aligned per-minute arrays for one (ticker, timeframe, level_method).

    m_ts       datetime64[ns] minute timestamps (ascending)
    m_open/high/low/close  float arrays
    m_hour     int array, wall-clock hour of the stored (naive) timestamp
    m_date     datetime64[D] date of each minute
    sup_idx    int array, nearest active support row index or -1
    veto       bool array, True where an opposing resistance zone contains close
    zl/zu/lvl  zone lower/upper and support level price (valid where sup_idx>=0)
    atr_closed float array, ATR of the last CLOSED HTF bar (L2); NaN before first
    confirm_close float array, close of the last CLOSED 10-min candle; NaN before first
    flag       bool array, True on minutes touching a documented outlier date
    """

    __slots__ = ("m_ts", "m_open", "m_high", "m_low", "m_close", "m_hour", "m_date",
                 "sup_idx", "veto", "zl", "zu", "lvl", "atr_closed", "confirm_close", "flag")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    def __len__(self):
        return len(self.m_close)


def scan_exit(open_, high, low, close, entry_idx, entry_price, stop, take, timeout_idx):
    """Vectorized exit scan matching #225 labeling.label_long_setup EXACTLY.

    See the module docstring for the proven entry-bar convention. Returns a dict,
    or None when the geometry is degenerate.
    """
    n = len(close)
    risk = entry_price - stop
    if risk <= 0 or take <= entry_price:
        return None
    last = min(int(timeout_idx), n - 1)
    e = int(entry_idx)
    if not (0 <= e < n) or last < e:
        return None
    exit_idx = last
    exit_price = float(close[last])
    reason = REASON_TIMEOUT
    if float(low[e]) <= stop:                      # entry bar: intrabar, no gap
        reason, exit_price, exit_idx = REASON_STOP, float(stop), e
    elif float(high[e]) >= take:
        reason, exit_price, exit_idx = REASON_TAKE, float(take), e
    elif e + 1 <= last:
        seg_o = open_[e + 1:last + 1]
        seg_l = low[e + 1:last + 1]
        seg_h = high[e + 1:last + 1]
        gs = seg_o <= stop
        gt = seg_o >= take
        st = seg_l <= stop
        tk = seg_h >= take
        any_ev = gs | gt | st | tk
        if any_ev.any():
            j = int(np.argmax(any_ev))             # first bar with any event
            bi = e + 1 + j
            if gs[j]:
                reason, exit_price = REASON_GAP_STOP, float(seg_o[j])
            elif gt[j]:
                reason, exit_price = REASON_GAP_TAKE, float(seg_o[j])
            elif st[j]:
                reason, exit_price = REASON_STOP, float(stop)
            else:
                reason, exit_price = REASON_TAKE, float(take)
            exit_idx = bi
    min_low = float(np.min(low[e:exit_idx + 1]))
    max_high = float(np.max(high[e:exit_idx + 1]))
    label = 1 if reason in (REASON_TAKE, REASON_GAP_TAKE) else 0
    return {
        "label": label, "exit_reason": reason, "exit_idx": int(exit_idx),
        "exit_price": float(exit_price), "bars_to_event": int(exit_idx - e + 1),
        "realized_R": (float(exit_price) - entry_price) / risk,
        "mae_R": (entry_price - min_low) / risk,
        "mfe_R": (max_high - entry_price) / risk,
        "risk_R": float(risk),
    }


def geometry_mask(close, zl, zu, atr_closed, veto, sup_exists,
                  confirm_close=None, use_confirm=False):
    """Entry geometry identical for both arms; confirm adds the production gate."""
    price = close
    in_band = (zl <= price) & (price <= zu)
    in_ext = (zu < price) & (price <= zu + 0.5 * atr_closed)
    geom = sup_exists & (in_band | in_ext) & (~veto)
    if use_confirm:
        geom &= np.isfinite(confirm_close) & (confirm_close > zu)
    return geom


def label_setup(ctx, t, rr, horizon_days, cal_dates):
    """Evaluate the setup signaled at minute t (fill at t+1).

    Returns (setup_dict, None) on success or (None, reject_reason).
    """
    n = len(ctx.m_close)
    f = t + 1
    if f >= n:
        return None, REJ_NO_FILL_BAR
    entry_price = float(ctx.m_open[f])
    stop = float(ctx.lvl[t])
    zl = float(ctx.zl[t])
    zu = float(ctx.zu[t])
    atr = float(ctx.atr_closed[t])
    band_hi = zu + 0.5 * atr
    if not (zl <= entry_price <= band_hi):
        return None, REJ_FILL_BAND
    risk = entry_price - stop
    if risk <= 0:
        return None, REJ_RISK_LE0
    cal = np.asarray(cal_dates)
    ncal = len(cal)
    entry_date = ctx.m_date[f]
    entry_pos = int(np.searchsorted(cal, entry_date, "left"))
    if entry_pos >= ncal or entry_pos + horizon_days >= ncal:
        return None, REJ_CALENDAR_END
    timeout_date = cal[entry_pos + horizon_days]
    if timeout_date > ctx.m_date[-1]:
        return None, REJ_NO_HORIZON
    timeout_idx = int(np.searchsorted(ctx.m_date, timeout_date, "right")) - 1
    take = entry_price + rr * risk
    res = scan_exit(ctx.m_open, ctx.m_high, ctx.m_low, ctx.m_close, f,
                    entry_price, stop, take, timeout_idx)
    if res is None:
        return None, REJ_DEGENERATE
    hour = int(ctx.m_hour[f])
    setup = {
        "signal_idx": int(t), "entry_idx": int(f), "entry_ts": ctx.m_ts[f],
        "entry_price": entry_price, "stop": stop, "take": take, "risk": risk,
        "level_price": stop, "atr_closed": atr,
        "label": res["label"], "exit_reason": res["exit_reason"],
        "exit_idx": res["exit_idx"], "exit_ts": ctx.m_ts[res["exit_idx"]],
        "exit_price": res["exit_price"], "bars_to_event": res["bars_to_event"],
        "realized_R": res["realized_R"], "mae_R": res["mae_R"], "mfe_R": res["mfe_R"],
        "in_session": bool(7 <= hour < 19),
        "touches_flag": bool(ctx.flag[f]) if ctx.flag is not None else False,
    }
    return setup, None


def run_cell(ctx, cal_dates, rr, horizon_days=2, use_confirm=False):
    """Greedy non-overlap labeling for one cell. Returns (setups, rejects dict)."""
    geom = geometry_mask(ctx.m_close, ctx.zl, ctx.zu, ctx.atr_closed, ctx.veto,
                         ctx.sup_idx >= 0, ctx.confirm_close, use_confirm)
    sig = np.flatnonzero(geom)
    setups = []
    rejects = {}
    n = len(ctx.m_close)
    next_free = 0
    i = 0
    while i < len(sig):
        t = int(sig[i])
        f = t + 1
        if f >= n:
            break
        if f < next_free:
            i += 1
            continue
        setup, rej = label_setup(ctx, t, rr, horizon_days, cal_dates)
        if setup is None:
            rejects[rej] = rejects.get(rej, 0) + 1
            i += 1
            continue
        setups.append(setup)
        next_free = setup["exit_idx"] + 1
        i = int(np.searchsorted(sig, setup["exit_idx"], "left"))
    return setups, rejects


def build_confirm_series(minute_ts, minute_close, confirm_minutes=10):
    """Aggregate minutes into N-min candles; return (close_times, closes).

    close_time = bucket_start + N minutes (nominal close moment), matching the
    production build_confirm_series convention. Buckets with no minutes are dropped.
    """
    idx = pd.to_datetime(minute_ts)
    df = pd.DataFrame({"close": np.asarray(minute_close, float)}, index=idx)
    agg = (df.resample("%dmin" % confirm_minutes, label="left", closed="left")
             .agg({"close": "last"}).dropna())
    starts = agg.index.to_numpy()
    close_times = starts + np.timedelta64(confirm_minutes, "m")
    return close_times, agg["close"].to_numpy(float)


def last_closed_confirm(minute_ts, close_times, closes):
    """Close of the last confirm candle closed at or before each minute (NaN before first)."""
    minute_ts = np.asarray(minute_ts)
    idx = np.searchsorted(close_times, minute_ts, side="right") - 1
    out = np.full(len(minute_ts), np.nan)
    ok = idx >= 0
    out[ok] = closes[idx[ok]]
    return out


def summarize_setups(setups, rejects, cost_pct=0.05):
    """Setup-weighted aggregates for one cell; cost applied at aggregation time."""
    n = len(setups)
    out = {"n_setups": n, "rejects": dict(rejects), "cost_pct": cost_pct}
    if n == 0:
        return out

    def net_of(s):
        return s["realized_R"] - 2.0 * cost_pct / 100.0 * s["entry_price"] / s["risk"]

    lab = np.array([s["label"] for s in setups], float)
    net = np.array([net_of(s) for s in setups])
    gross = np.array([s["realized_R"] for s in setups])
    to = np.array([s["exit_reason"] == REASON_TIMEOUT for s in setups], float)
    mae = np.array([s["mae_R"] for s in setups])
    mfe = np.array([s["mfe_R"] for s in setups])
    ins = np.array([s["in_session"] for s in setups], bool)

    def block(mask):
        if not mask.any():
            return None
        return {"n": int(mask.sum()),
                "winrate": float(lab[mask].mean()),
                "expectancy_R": float(net[mask].mean()),
                "gross_R": float(gross[mask].mean()),
                "timeout_share": float(to[mask].mean()),
                "avg_mae_R": float(mae[mask].mean()),
                "avg_mfe_R": float(mfe[mask].mean())}

    out["all"] = block(np.ones(n, bool))
    out["in_session"] = block(ins)
    out["out_session"] = block(~ins)
    if any(s["touches_flag"] for s in setups):
        fl = np.array([s["touches_flag"] for s in setups], bool)
        out["excl_flag"] = block(~fl)
    return out
