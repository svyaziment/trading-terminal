"""Issue #228 Step 6c-2: synthetic tests for hypotheses.py. No DB access.

Centerpiece: scan_exit must match #225 labeling.label_long_setup bar-for-bar
(entry-bar checks low/high without gap; subsequent bars check gap first, then
low/high; stop before take everywhere). This is the guard against defect #34.
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

sys.dont_write_bytecode = True
import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
import levels_build as lb
import hypotheses as hyp

ROOT = lb.find_root()
labeling = lb.load_module(
    "labeling228final",
    ROOT / "analytics" / "issue-225-support-detection-matrix" / "src" / "labeling.py")

REG = []


def reg(fn):
    REG.append(fn)
    return fn


def make_ctx(close, open_=None, high=None, low=None, level=100.0, zl=99.0, zu=101.0,
             atr=2.0, veto=False, confirm=None, start="2024-01-01 10:00"):
    close = np.asarray(close, float)
    n = len(close)
    open_ = close.copy() if open_ is None else np.asarray(open_, float)
    high = close.copy() if high is None else np.asarray(high, float)
    low = close.copy() if low is None else np.asarray(low, float)
    ts = pd.date_range(start, periods=n, freq="1min").to_numpy()
    veto_arr = np.full(n, bool(veto))
    confirm_arr = np.full(n, np.nan) if confirm is None else np.asarray(confirm, float)
    return hyp.UnitContext(
        m_ts=ts, m_open=open_, m_high=high, m_low=low, m_close=close,
        m_hour=pd.DatetimeIndex(ts).hour.to_numpy(), m_date=ts.astype("datetime64[D]"),
        sup_idx=np.zeros(n, dtype=np.int64), veto=veto_arr,
        zl=np.full(n, zl), zu=np.full(n, zu), lvl=np.full(n, level),
        atr_closed=np.full(n, atr), confirm_close=confirm_arr, flag=np.zeros(n, bool))


def make_days_ctx(days=4, per_day=40, close_val=100.0, open_val=100.5, high_val=100.6,
                  low_val=100.4, level=100.0, zl=99.0, zu=101.0, atr=2.0):
    parts = []
    for d in range(days):
        base = pd.Timestamp("2024-01-01") + pd.Timedelta(days=d)
        parts.append(pd.date_range(base + pd.Timedelta(hours=10), periods=per_day, freq="1min"))
    idx = parts[0]
    for p in parts[1:]:
        idx = idx.append(p)
    ts = idx.to_numpy()
    n = len(ts)
    ctx = hyp.UnitContext(
        m_ts=ts, m_open=np.full(n, open_val), m_high=np.full(n, high_val),
        m_low=np.full(n, low_val), m_close=np.full(n, close_val),
        m_hour=pd.DatetimeIndex(ts).hour.to_numpy(), m_date=ts.astype("datetime64[D]"),
        sup_idx=np.zeros(n, dtype=np.int64), veto=np.zeros(n, bool),
        zl=np.full(n, zl), zu=np.full(n, zu), lvl=np.full(n, level),
        atr_closed=np.full(n, atr), confirm_close=np.full(n, np.nan), flag=np.zeros(n, bool))
    return ctx, np.array([np.datetime64("2024-01-01") + np.timedelta64(d, "D")
                          for d in range(days)], dtype="datetime64[D]")


@reg
def test_scan_exit_parity_vs_225_labeling():
    rng = np.random.default_rng(228)
    mism = 0
    for _ in range(300):
        n = int(rng.integers(20, 200))
        close = 100.0 + np.cumsum(rng.normal(0, 0.4, n))
        open_ = np.empty(n)
        open_[0] = close[0]
        open_[1:] = close[:-1] + rng.normal(0, 0.1, n - 1)
        high = np.maximum(open_, close) + np.abs(rng.normal(0, 0.3, n))
        low = np.minimum(open_, close) - np.abs(rng.normal(0, 0.3, n))
        ts = pd.date_range("2024-01-01 10:00", periods=n, freq="1min").to_numpy()
        entry_idx = int(rng.integers(1, max(2, n - 5)))
        entry = float(close[entry_idx])
        risk = float(rng.uniform(0.2, 3.0))
        stop = entry - risk
        take = entry + float(rng.choice([2.0, 3.0])) * risk
        timeout_idx = int(rng.integers(entry_idx, n))
        r225 = labeling.label_long_setup(ts, open_, high, low, close, entry_idx,
                                         entry, stop, take, timeout_idx)
        mine = hyp.scan_exit(open_, high, low, close, entry_idx, entry, stop, take, timeout_idx)
        exp_realized = (r225.exit_price - entry) / risk
        same = (r225.label == mine["label"]
                and r225.exit_reason == mine["exit_reason"]
                and r225.exit_idx == mine["exit_idx"]
                and abs(r225.exit_price - mine["exit_price"]) < 1e-9
                and r225.bars_held == mine["bars_to_event"]
                and abs(r225.mae_R - mine["mae_R"]) < 1e-9
                and abs(r225.mfe_R - mine["mfe_R"]) < 1e-9
                and abs(r225.risk_R - mine["risk_R"]) < 1e-9
                and abs(exp_realized - mine["realized_R"]) < 1e-9)
        if not same:
            mism += 1
    assert mism == 0, "parity mismatches=%d" % mism


@reg
def test_timeout_index_parity_vs_225():
    parts = [pd.date_range(pd.Timestamp("2024-01-01 10:00") + pd.Timedelta(days=d),
                           periods=50, freq="1min") for d in range(5)]
    idx = parts[0]
    for p in parts[1:]:
        idx = idx.append(p)
    ts = idx.to_numpy()
    m_date = ts.astype("datetime64[D]")
    cal_list = [pd.Timestamp("2024-01-01").date() + pd.Timedelta(days=d) for d in range(5)]
    cal_np = np.array(cal_list, dtype="datetime64[D]")
    rng = np.random.default_rng(5)
    checked = 0
    for _ in range(300):
        e = int(rng.integers(0, len(ts)))
        horizon = 2
        entry_pos = int(np.searchsorted(cal_np, m_date[e], "left"))
        if entry_pos + horizon >= len(cal_np):
            continue
        timeout_date = cal_np[entry_pos + horizon]
        mine = int(np.searchsorted(m_date, timeout_date, "right")) - 1
        theirs = labeling.resolve_timeout_idx(ts, e, cal_list, horizon)
        assert mine == theirs, (e, mine, theirs)
        checked += 1
    assert checked > 100, checked


@reg
def test_scan_exit_entry_bar_stop():
    o = h = c = np.array([100.0, 100.0, 100.0])
    l = np.array([98.0, 100.0, 100.0])
    r = hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 103.0, 2)
    assert r["exit_reason"] == "stop" and r["exit_idx"] == 0


@reg
def test_scan_exit_entry_bar_take():
    o = h = c = np.array([100.0, 100.0, 100.0])
    h = np.array([103.5, 100.0, 100.0])
    l = np.array([99.5, 100.0, 100.0])
    r = hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 103.0, 2)
    assert r["exit_reason"] == "take" and r["exit_idx"] == 0


@reg
def test_scan_exit_entry_bar_no_gap():
    o = np.array([100.0, 100.0, 100.0])
    h = np.array([101.0, 100.0, 100.0])
    l = np.array([99.5, 100.0, 100.0])
    c = np.array([100.0, 100.0, 100.0])
    r = hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 103.0, 2)
    assert r["exit_reason"] == "timeout"


@reg
def test_scan_exit_gap_stop_and_gap_take():
    o = np.array([100.0, 98.0, 100.0])
    h = np.array([100.5, 99.0, 100.5])
    l = np.array([99.5, 97.5, 99.5])
    c = np.array([100.0, 98.5, 100.0])
    r = hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 103.0, 2)
    assert r["exit_reason"] == "gap_stop" and r["exit_price"] == 98.0
    o2 = np.array([100.0, 104.0, 100.0])
    h2 = np.array([100.5, 104.5, 100.5])
    l2 = np.array([99.5, 103.5, 99.5])
    c2 = np.array([100.0, 104.0, 100.0])
    r2 = hyp.scan_exit(o2, h2, l2, c2, 0, 100.0, 99.0, 103.0, 2)
    assert r2["exit_reason"] == "gap_take" and r2["exit_price"] == 104.0


@reg
def test_scan_exit_stop_first_on_same_bar():
    o = np.array([100.0, 100.0, 100.0])
    h = np.array([100.5, 103.5, 100.5])
    l = np.array([99.5, 98.5, 99.5])
    c = np.array([100.0, 100.0, 100.0])
    r = hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 103.0, 2)
    assert r["exit_reason"] == "stop" and r["label"] == 0


@reg
def test_scan_exit_timeout_realized_not_minus_one():
    o = np.array([100.0, 100.2, 100.4])
    h = np.array([100.5, 100.6, 100.8])
    l = np.array([99.8, 100.0, 100.2])
    c = np.array([100.2, 100.4, 100.6])
    r = hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 103.0, 2)
    assert r["exit_reason"] == "timeout" and r["label"] == 0
    assert abs(r["realized_R"] - (100.6 - 100.0) / 1.0) < 1e-9


@reg
def test_scan_exit_degenerate_returns_none():
    o = h = l = c = np.array([100.0, 100.0])
    assert hyp.scan_exit(o, h, l, c, 0, 100.0, 100.0, 103.0, 1) is None
    assert hyp.scan_exit(o, h, l, c, 0, 100.0, 99.0, 99.5, 1) is None


@reg
def test_geometry_mask_band_extension_veto():
    close = np.array([100.0, 101.0, 101.9, 102.1, 98.9])
    zl = np.full(5, 99.0); zu = np.full(5, 101.0)
    atr = np.full(5, 2.0)
    veto = np.zeros(5, bool); sup = np.ones(5, bool)
    g = hyp.geometry_mask(close, zl, zu, atr, veto, sup, use_confirm=False)
    assert list(g) == [True, True, True, False, False]
    g_veto = hyp.geometry_mask(close, zl, zu, atr, np.ones(5, bool), sup, use_confirm=False)
    assert not g_veto.any()
    g_nosup = hyp.geometry_mask(close, zl, zu, atr, veto, np.zeros(5, bool), use_confirm=False)
    assert not g_nosup.any()


@reg
def test_geometry_mask_confirm_gate():
    close = np.full(5, 100.0)
    zl = np.full(5, 99.0); zu = np.full(5, 101.0); atr = np.full(5, 2.0)
    confirm = np.array([np.nan, 100.5, 101.5, 102.0, 100.0])
    g_touch = hyp.geometry_mask(close, zl, zu, atr, np.zeros(5, bool), np.ones(5, bool),
                                confirm, use_confirm=False)
    g_conf = hyp.geometry_mask(close, zl, zu, atr, np.zeros(5, bool), np.ones(5, bool),
                               confirm, use_confirm=True)
    assert g_touch.all()
    assert list(g_conf) == [False, False, True, True, False]


@reg
def test_confirm_series_and_last_closed():
    ts = pd.date_range("2024-01-01 10:00", periods=30, freq="1min").to_numpy()
    close = np.arange(30, dtype=float) + 100.0
    ct, cc = hyp.build_confirm_series(ts, close, confirm_minutes=10)
    assert len(ct) == 3
    assert list(cc) == [109.0, 119.0, 129.0]
    q = pd.date_range("2024-01-01 10:00", periods=30, freq="1min").to_numpy()
    lc = hyp.last_closed_confirm(q, ct, cc)
    assert np.isnan(lc[9])
    assert lc[10] == 109.0 and lc[19] == 109.0 and lc[20] == 119.0


@reg
def test_label_setup_reject_risk_le0():
    ctx = make_ctx([100.0] * 6, open_=[100.0] * 6)
    cal = np.array([np.datetime64("2024-01-01") + np.timedelta64(d, "D") for d in range(3)],
                   dtype="datetime64[D]")
    setup, rej = hyp.label_setup(ctx, 0, rr=2.0, horizon_days=2, cal_dates=cal)
    assert setup is None and rej == hyp.REJ_RISK_LE0


@reg
def test_label_setup_reject_fill_band():
    ctx = make_ctx([100.0] * 6, open_=[103.0] * 6)
    cal = np.array([np.datetime64("2024-01-01") + np.timedelta64(d, "D") for d in range(3)],
                   dtype="datetime64[D]")
    setup, rej = hyp.label_setup(ctx, 0, rr=2.0, horizon_days=2, cal_dates=cal)
    assert setup is None and rej == hyp.REJ_FILL_BAND


@reg
def test_label_setup_reject_no_fill_bar():
    ctx = make_ctx([100.0] * 3, open_=[100.5] * 3)
    cal = np.array([np.datetime64("2024-01-01")], dtype="datetime64[D]")
    setup, rej = hyp.label_setup(ctx, len(ctx) - 1, rr=2.0, horizon_days=0, cal_dates=cal)
    assert setup is None and rej == hyp.REJ_NO_FILL_BAR


@reg
def test_label_setup_reject_calendar_end():
    ctx, cal = make_days_ctx(days=4, per_day=40)
    t_last_day = 3 * 40
    setup, rej = hyp.label_setup(ctx, t_last_day, rr=2.0, horizon_days=2, cal_dates=cal)
    assert setup is None and rej == hyp.REJ_CALENDAR_END


@reg
def test_label_setup_reject_no_horizon():
    ctx2, _ = make_days_ctx(days=2, per_day=40)
    short_cal = np.array([np.datetime64("2024-01-01") + np.timedelta64(d, "D")
                          for d in range(4)], dtype="datetime64[D]")
    setup, rej = hyp.label_setup(ctx2, 0, rr=2.0, horizon_days=2, cal_dates=short_cal)
    assert setup is None and rej == hyp.REJ_NO_HORIZON


@reg
def test_run_cell_take_then_timeout_then_calendar_end():
    ctx, cal = make_days_ctx(days=4, per_day=40)
    ctx.m_high[10] = 102.0
    setups, rejects = hyp.run_cell(ctx, cal, rr=2.0, horizon_days=2)
    assert len(setups) == 2
    s1, s2 = setups
    assert s1["exit_reason"] == "take" and s1["label"] == 1 and s1["exit_idx"] == 10
    assert abs(s1["realized_R"] - 2.0) < 1e-9
    assert s2["exit_reason"] == "timeout" and s2["label"] == 0
    assert s2["entry_idx"] > s1["exit_idx"]
    assert rejects.get(hyp.REJ_CALENDAR_END, 0) > 0


@reg
def test_run_cell_non_overlap_starts_after_exit():
    ctx, cal = make_days_ctx(days=4, per_day=40)
    ctx.m_high[10] = 102.0
    setups, _ = hyp.run_cell(ctx, cal, rr=2.0, horizon_days=2)
    for prev, nxt in zip(setups, setups[1:]):
        assert nxt["entry_idx"] > prev["exit_idx"]


@reg
def test_run_cell_confirm_blocks_then_passes():
    ctx, cal = make_days_ctx(days=4, per_day=40)
    ctx.confirm_close = np.full(len(ctx), 100.5)
    setups, _ = hyp.run_cell(ctx, cal, rr=2.0, horizon_days=2, use_confirm=True)
    assert len(setups) == 0
    ctx.confirm_close = np.full(len(ctx), 102.0)
    ctx.m_high[10] = 102.0
    setups2, _ = hyp.run_cell(ctx, cal, rr=2.0, horizon_days=2, use_confirm=True)
    assert len(setups2) >= 1


@reg
def test_run_cell_determinism():
    ctx, cal = make_days_ctx(days=4, per_day=40)
    ctx.m_high[10] = 102.0
    a, ra = hyp.run_cell(ctx, cal, rr=2.0, horizon_days=2)
    b, rb = hyp.run_cell(ctx, cal, rr=2.0, horizon_days=2)
    assert len(a) == len(b) and ra == rb
    for x, y in zip(a, b):
        assert x["entry_idx"] == y["entry_idx"] and x["exit_idx"] == y["exit_idx"]
        assert abs(x["realized_R"] - y["realized_R"]) < 1e-12


@reg
def test_summarize_setups_metrics_and_splits():
    mk = lambda lab, reason, rr_, ins, flag: {
        "label": lab, "exit_reason": reason, "realized_R": rr_,
        "entry_price": 100.5, "risk": 0.5, "mae_R": 0.1, "mfe_R": 1.0,
        "in_session": ins, "touches_flag": flag}
    setups = [mk(1, "take", 2.0, True, False),
              mk(0, "stop", -1.0, True, False),
              mk(0, "timeout", 0.2, False, True)]
    s = hyp.summarize_setups(setups, {"reject_risk_le0": 2}, cost_pct=0.05)
    assert s["n_setups"] == 3 and s["rejects"] == {"reject_risk_le0": 2}
    assert abs(s["all"]["winrate"] - 1 / 3) < 1e-9
    assert abs(s["all"]["timeout_share"] - 1 / 3) < 1e-9
    cost1 = 2 * 0.05 / 100 * 100.5 / 0.5
    exp_all = ((2.0 - cost1) + (-1.0 - cost1) + (0.2 - cost1)) / 3
    assert abs(s["all"]["expectancy_R"] - exp_all) < 1e-9
    assert s["in_session"]["n"] == 2 and s["out_session"]["n"] == 1
    assert s["excl_flag"]["n"] == 2
    assert hyp.summarize_setups([], {})["n_setups"] == 0


def main():
    passed, failed = 0, []
    for fn in REG:
        try:
            fn()
            passed += 1
            print("PASS %s" % fn.__name__, flush=True)
        except Exception as e:
            failed.append(fn.__name__)
            print("FAIL %s: %s: %s" % (fn.__name__, type(e).__name__, e), flush=True)
            traceback.print_exc(file=sys.stdout)
    print("TESTS: passed=%d total=%d failed=%s"
          % (passed, len(REG), ",".join(failed) or "none"), flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
