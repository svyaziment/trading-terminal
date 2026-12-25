"""Issue #228 Step 6a: engine-compatible level queries at minute resolution.

Why: nearest_level_at costs 1005 us/call and overlapping_resistance_zone_at 766 us/call
(measured in Step 3b). A per-minute scan over 28 tickers x 2 TF x 3 methods would need
~266M calls = 74.3 hours. This module reproduces the engine answers with a
monotone-availability sweep. levels_engine.py is NOT modified.

Order-independence (defect #39 fix): query timestamps may arrive in ANY order.
Every scan stably sorts them, sweeps once, then scatters the answers back, so the
output aligns with the input regardless of order. Ascending input (the production
case) skips the sort via a cheap monotonicity check.

Contract reproduced EXACTLY:
  support    : among rows with available_from_ts <= ts, type=='support',
               level_price < price -> max(level_price); ties -> FIRST row index.
  resistance : among rows with available_from_ts <= ts, type=='resistance',
               level_price > price -> min(level_price); ties -> FIRST row index.
  veto       : among active resistances with zone_lower <= price <= zone_upper
               (NATIVE zone only, inclusive; the 0.5*ATR entry-side extension is
               NOT mirrored) -> min |level_price - price|; ties -> FIRST row index.
               Includes resistance BELOW the market (the ALRS #711 collision).

Tie-breaking depends on ROW ORDER, so the LEVELS frame must be sorted by
available_from_ts (levels_store.load_levels guarantees it). The engine resolves
equal prices by first row index, which only coincides with first-activated when
row order == availability order. An unsorted frame raises instead of answering.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort

import numpy as np
import pandas as pd

REQUIRED = ("available_from_ts", "level_price", "type", "zone_lower", "zone_upper", "method")


def _ts_int(values):
    return np.asarray(values).astype("datetime64[ns]").astype(np.int64)


def _plan(ts_int, close):
    """Return (ts_list, px_list, order, n); order is None when input is ascending."""
    n = len(ts_int)
    px = np.asarray(close, dtype=float)
    if n > 1 and not bool(np.all(ts_int[1:] >= ts_int[:-1])):
        order = np.argsort(ts_int, kind="stable")
        return ts_int[order].tolist(), px[order].tolist(), order, n
    return ts_int.tolist(), px.tolist(), None, n


def _scatter(out, order, n):
    arr = np.asarray(out, dtype=np.int64)
    if order is None:
        return arr
    res = np.empty(n, dtype=np.int64)
    res[order] = arr
    return res


class LevelIndex:
    """Monotone-availability index over one (ticker, timeframe, method) frame."""

    def __init__(self, levels_df):
        if levels_df is None:
            levels_df = pd.DataFrame(columns=list(REQUIRED))
        df = levels_df.reset_index(drop=True)
        missing = [c for c in REQUIRED if c not in df.columns]
        if missing:
            raise ValueError("levels frame missing columns: %s" % missing)
        self.df = df
        self.n = int(len(df))
        self.avail = _ts_int(pd.to_datetime(df["available_from_ts"])) if self.n else np.empty(0, np.int64)
        if self.n > 1 and not bool(np.all(self.avail[1:] >= self.avail[:-1])):
            raise ValueError("levels frame must be sorted by available_from_ts (tie-break contract)")
        self.price = df["level_price"].to_numpy(float)
        self.zl = df["zone_lower"].to_numpy(float)
        self.zu = df["zone_upper"].to_numpy(float)
        types = df["type"].to_numpy()
        self.is_sup = types == "support"
        self.is_res = types == "resistance"
        self.method = df["method"].to_numpy()

    def as_engine_dict(self, i):
        if i is None or int(i) < 0:
            return None
        i = int(i)
        return {"level_price": float(self.price[i]),
                "zone_lower": float(self.zl[i]),
                "zone_upper": float(self.zu[i]),
                "method": str(self.method[i])}

    def _nearest_scan(self, minute_ts, minute_close, want_support):
        ts_list, px_list, order, n = _plan(_ts_int(minute_ts), minute_close)
        out = [-1] * n
        av = self.avail.tolist()
        pr = self.price.tolist()
        flags = (self.is_sup if want_support else self.is_res).tolist()
        prices, first = [], {}
        bl = bisect_left if want_support else bisect_right
        back = 1 if want_support else 0
        k, m = 0, self.n
        for i, t in enumerate(ts_list):
            while k < m and av[k] <= t:
                if flags[k]:
                    q = pr[k]
                    if q not in first:
                        first[q] = k
                        insort(prices, q)
                k += 1
            j = bl(prices, px_list[i]) - back
            if 0 <= j < len(prices):
                out[i] = first[prices[j]]
        return _scatter(out, order, n)

    def nearest_support_scan(self, minute_ts, minute_close):
        """Row index of the nearest active support STRICTLY below price, else -1."""
        return self._nearest_scan(minute_ts, minute_close, True)

    def nearest_resistance_scan(self, minute_ts, minute_close):
        """Row index of the nearest active resistance STRICTLY above price, else -1."""
        return self._nearest_scan(minute_ts, minute_close, False)

    def veto_scan(self, minute_ts, minute_close):
        """Row index of the opposing resistance zone containing price, else -1."""
        ts_list, px_list, order, n = _plan(_ts_int(minute_ts), minute_close)
        out = [-1] * n
        av = self.avail.tolist()
        pr = self.price.tolist()
        zl = self.zl.tolist()
        zu = self.zu.tolist()
        isr = self.is_res.tolist()
        ids, rp, rl, ru = [], [], [], []
        ap = al = au = None
        dirty = True
        k, m = 0, self.n
        for i, t in enumerate(ts_list):
            while k < m and av[k] <= t:
                if isr[k]:
                    ids.append(k); rp.append(pr[k]); rl.append(zl[k]); ru.append(zu[k])
                    dirty = True
                k += 1
            if not ids:
                continue
            if dirty:
                ap = np.asarray(rp); al = np.asarray(rl); au = np.asarray(ru)
                dirty = False
            p = px_list[i]
            hit = np.flatnonzero((al <= p) & (au >= p))
            if hit.size:
                j = int(np.argmin(np.abs(ap[hit] - p)))   # first minimum -> row order
                out[i] = ids[int(hit[j])]
        return _scatter(out, order, n)
