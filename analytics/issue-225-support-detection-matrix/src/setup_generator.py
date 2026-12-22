"""Issue #225 Step 16: setup generation with explicit entry-fill models.

fill_rule (a TF bar i fires when low[i] <= level + tol*ATR and available_idx <= i):
  any   -> first minute with low  <= touch_price (literal spec B; anchor/reject counting only)
  clean -> first minute with high >= level   (model A: fillable touch)
  held  -> first minute with close >= level  (model C: support held into the minute close)
A firing bar with no qualifying minute is a REJECT: counted with depth (level-min_low)/ATR and
it does NOT occupy the one-open-position slot ("do not enter on a downside break", PO decision).

COST FIX: the detector's pivot mask is hoisted out of the per-bar loop (it depends only on the
series and w), and SupportLevel is injected explicitly - no bare imports, no sys.modules ordering.
cost_R = 0.002*price/(buffer*ATR) is buffer-aware (the old 0.01*price/ATR was hard-coded to 0.2).
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _entry_minute(m_high, m_low, m_close, lo_m, hi_m, level, touch_price, fill_rule):
    """Pick the entry minute inside the firing TF bucket.

    Executability (defect #34): a limit buy at `level` fills ONLY if the minute traded
    at or below it, i.e. low <= level. Requiring just high >= level (clean) or
    close >= level (held) admits minutes lying ENTIRELY ABOVE the level, where the
    booked entry at `level` is BELOW the market and the take (level + 3*risk) is
    already behind -> an artificial guaranteed win. The straddle requirement closes
    BOTH impossible-fill directions:
      * minute wholly ABOVE level (low > level)  -> no fill possible  -> rejected
      * minute wholly BELOW level (high < level) -> downside break    -> rejected (PO)
    If the minute OPENS below the level, booking the fill at `level` is pessimistic
    (a real limit order would fill at the better open). That is conservative and is
    deliberately kept, not "fixed".
    `any` is the literal task-spec control and is left UNCHANGED.
    """
    if fill_rule == "any":
        seg = m_low[lo_m:hi_m]
        hit = np.flatnonzero(seg <= touch_price)
    elif fill_rule == "clean":
        lo_seg = m_low[lo_m:hi_m]
        hi_seg = m_high[lo_m:hi_m]
        hit = np.flatnonzero((lo_seg <= level) & (hi_seg >= level))
    elif fill_rule == "held":
        lo_seg = m_low[lo_m:hi_m]
        cl_seg = m_close[lo_m:hi_m]
        hit = np.flatnonzero((lo_seg <= level) & (cl_seg >= level))
    else:
        raise ValueError("unknown fill_rule %s" % fill_rule)
    return int(lo_m + hit[0]) if hit.size else None


def generate_setups(tf_df, minute_df, calendar_dates, lookback, min_touches,
                    support_mod, labeling_mod, fill_rule="clean",
                    w=2, tol=0.3, gap=3, buffer=0.2, rr=3.0, horizon_days=2,
                    support_level_cls=None):
    tf = tf_df.reset_index(drop=True)
    n = len(tf)
    detect_df = pd.DataFrame({"ts": tf["timestamp"], "low": tf["low"].astype(float),
                              "atr": tf["atr"].astype(float)})
    low_arr = tf["low"].to_numpy(float)
    atr_arr = tf["atr"].to_numpy(float)
    bar_ts_np = tf["timestamp"].to_numpy()

    m = minute_df.reset_index(drop=True)
    m_ts = m["timestamp"].to_numpy()
    m_open = m["open"].to_numpy(float)
    m_high = m["high"].to_numpy(float)
    m_low = m["low"].to_numpy(float)
    m_close = m["close"].to_numpy(float)

    # --- hoisted per-series work (was recomputed on every bar -> O(n^2)) ---
    _SLC = support_level_cls if support_level_cls is not None else getattr(support_mod, "SupportLevel", None)
    _extra = {}
    if _SLC is not None:
        _extra["support_level_cls"] = _SLC
    _mask_fn = getattr(support_mod, "strict_local_min_mask", None)
    if _mask_fn is not None:
        _extra["pivot_mask"] = _mask_fn(low_arr, w)

    setups, rejects = [], []
    i = 0
    cooldown_until = -1
    while i < n:
        if i < cooldown_until:
            i += 1
            continue
        atr_i = atr_arr[i]
        if not np.isfinite(atr_i) or atr_i <= 0:
            i += 1
            continue
        levels = support_mod.detect_as_of(detect_df, as_of_idx=i, lookback_bars=lookback,
                                          min_touches=min_touches, w=w, touch_tol_atr=tol,
                                          separate_gap=gap, buffer_atr_mult=buffer, **_extra)
        acted = False
        for lv in levels:
            if lv.available_idx > i:
                continue
            touch_price = lv.level_price + tol * atr_i
            if low_arr[i] > touch_price:
                continue
            entry_price = lv.level_price
            stop = lv.stop_price
            risk = entry_price - stop
            if risk <= 0:
                continue
            take = entry_price + rr * risk
            bucket_start = bar_ts_np[i]
            bucket_end = bar_ts_np[i + 1] if i + 1 < n else bucket_start + np.timedelta64(1, "D")
            lo_m = int(np.searchsorted(m_ts, bucket_start, side="left"))
            hi_m = int(np.searchsorted(m_ts, bucket_end, side="left"))
            if hi_m <= lo_m:
                continue
            ek = _entry_minute(m_high, m_low, m_close, lo_m, hi_m,
                               entry_price, touch_price, fill_rule)
            if ek is None:
                min_low_bar = float(m_low[lo_m:hi_m].min())
                rejects.append({"tf_idx": int(i), "ts": str(pd.Timestamp(bucket_start)),
                                "level_price": float(entry_price), "atr_tf": float(atr_i),
                                "min_low_bar": min_low_bar,
                                "depth_atr": float((entry_price - min_low_bar) / atr_i)})
                continue
            timeout_idx = labeling_mod.resolve_timeout_idx(m_ts, ek, calendar_dates, horizon_days)
            res = labeling_mod.label_long_setup(m_ts, m_open, m_high, m_low, m_close,
                                                ek, entry_price, stop, take, timeout_idx)
            setups.append({
                "entry_tf_idx": int(i), "entry_ts": str(pd.Timestamp(m_ts[ek])),
                "fill_rule": fill_rule, "buffer": float(buffer),
                "level_price": float(entry_price), "stop": float(stop), "take": float(take),
                "risk": float(risk), "n_touches": int(lv.n_touches),
                "atr_tf_at_entry": float(atr_i), "label": int(res.label),
                "exit_reason": res.exit_reason,
                "exit_ts": str(pd.Timestamp(m_ts[res.exit_idx])),
                "exit_price": float(res.exit_price),
                "r_ret": float((res.exit_price - entry_price) / risk),
                "bars_held_min": int(res.bars_held),
                "mae_R": float(res.mae_R), "mfe_R": float(res.mfe_R),
                "entry_min_high": float(m_high[ek]), "entry_min_close": float(m_close[ek]),
                "entry_min_low": float(m_low[ek]),
            })
            cooldown_until = i + gap
            i = int(np.searchsorted(bar_ts_np, m_ts[res.exit_idx], side="right")) + gap
            acted = True
            break
        if not acted:
            i += 1
    return setups, rejects


def cost_r(level, atr, buffer):
    if not atr or atr <= 0 or not buffer or buffer <= 0:
        return float("nan")
    return 0.002 * level / (buffer * atr)


def summarize(ss, rejects, tag, buffer):
    n = len(ss)
    if n == 0:
        print("  %-22s n=0 rejects=%d" % (tag, len(rejects)))
        return {"tag": tag, "buffer": buffer, "n": 0, "rejects": len(rejects)}
    wins = sum(s["label"] for s in ss)
    wr = wins / n
    gross = float(np.mean([s["r_ret"] for s in ss]))
    cr = [cost_r(s["level_price"], s["atr_tf_at_entry"], buffer) for s in ss]
    cr = [x for x in cr if x == x]
    meancr = float(np.mean(cr)) if cr else float("nan")
    to = [s for s in ss if s["exit_reason"] == "timeout"]
    tshare = len(to) / n
    tmean = float(np.mean([s["r_ret"] for s in to])) if to else float("nan")
    reasons = {}
    for s in ss:
        reasons[s["exit_reason"]] = reasons.get(s["exit_reason"], 0) + 1
    print("  %-22s buf=%.2f n=%-5d wr=%5.1f%% gross=%+.3fR cost_R=%.3f net=%+.3fR "
          "t/o=%5.1f%% t/R=%+.2f rejects=%d %s"
          % (tag, buffer, n, wr * 100, gross, meancr, gross - meancr, tshare * 100, tmean,
             len(rejects), " ".join("%s=%d" % (k, v) for k, v in sorted(reasons.items()))))
    return {"tag": tag, "buffer": buffer, "n": n, "wins": wins, "winrate": wr,
            "gross_R": gross, "cost_R": meancr, "net_R": gross - meancr,
            "timeout_share": tshare, "timeout_mean_R": tmean,
            "rejects": len(rejects), "reasons": reasons}
