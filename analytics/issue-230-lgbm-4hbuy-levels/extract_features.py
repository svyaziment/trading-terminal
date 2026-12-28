"""Issue #230 Step 5: EPISODE-level dataset for arms A and C (frozen prereg v3).

Primary sample = one row per episode (the minute production would enter from flat).
Labels: TP-before-SL, unbounded horizon; right-censored dropped and counted.
Secondary: 2-trading-day timeout label for #228 comparability.
net_R at slippage 0.0 / 0.05 / 0.10 percent per side (sequencing is slip-independent).
Guards: WINDOW RULE, >=5 NON-VACUOUS causality samples, leak-vector truncation test.
No expectancy is computed or printed here: thresholds are frozen, outcomes are for Step 7.
"""
import argparse
import importlib.util
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = ROOT / "cache" / "issue-230" / "episodes"
_spec = importlib.util.spec_from_file_location("i230_mirror", HERE / "mirror.py")
M = importlib.util.module_from_spec(_spec)
sys.modules["i230_mirror"] = M
_spec.loader.exec_module(M)

SLIPS = (0.0, 0.05, 0.10)
PATS = M.PATTERN_CLASSES
H1 = np.timedelta64(1, "h")


def _smap(conn, tk):
    df = M._sql(conn, "SELECT timestamp, total_signals, buy_signals, sell_signals, confidence, "
                      "rsi, macd, bb_position, volume_ratio, atr_pct, pattern_name "
                      "FROM trading.signals WHERE ticker=%s AND timeframe='4h' AND signal='BUY' "
                      "ORDER BY timestamp", (tk,))
    out = {}
    for r in df.itertuples(index=False):
        out[pd.Timestamp(r.timestamp)] = {
            "total": r.total_signals, "buy": r.buy_signals, "sell": r.sell_signals,
            "conf": r.confidence, "rsi": r.rsi, "macd": r.macd, "bb": r.bb_position,
            "vr": r.volume_ratio, "atrp": r.atr_pct,
            "names": tuple(sorted(x.strip() for x in (r.pattern_name or "").split(",") if x.strip()))}
    return out


def _rmap(sig):
    out = {}
    for r in sig.itertuples(index=False):
        out[pd.Timestamp(r.timestamp)] = {
            "total": r.total_signals, "buy": r.buy_signals, "sell": r.sell_signals,
            "conf": r.confidence, "rsi": r.rsi, "macd": r.macd, "bb": r.bb_position,
            "vr": r.volume_ratio, "atrp": r.atr_pct, "names": tuple(r.names)}
    return out


def _day_arrays(ts):
    day = ts.astype("datetime64[D]")
    dates = np.unique(day)
    pos = np.searchsorted(dates, day)
    last = np.zeros(len(dates), dtype=np.int64)
    np.maximum.at(last, pos, np.arange(len(day)))
    first = np.full(len(dates), len(day), dtype=np.int64)
    np.minimum.at(first, pos, np.arange(len(day)))
    return day, dates, last, first


def _episodes(ctx, ev, dates, last):
    m = ctx["minutes"]
    ts = pd.to_datetime(m["timestamp"]).to_numpy()
    px = m["close"].to_numpy(float)
    lo = m["low"].to_numpy(float)
    hi = m["high"].to_numpy(float)
    day = ts.astype("datetime64[D]")
    rt = float(ctx["cfg"].get("commission_pct", 0.06)) / 100.0
    out, cursor, cens = [], 0, 0
    for i in np.flatnonzero(ev["accept"]):
        i = int(i)
        if i < cursor:
            continue
        stop, take, entry = float(ev["stop"][i]), float(ev["take"][i]), px[i]
        hs = np.flatnonzero(lo[i + 1:] <= stop)
        ht = np.flatnonzero(hi[i + 1:] >= take)
        fs = int(hs[0]) if hs.size else None
        ft = int(ht[0]) if ht.size else None
        if fs is None and ft is None:
            cens += 1
            out.append({"i": i, "censored": 1})
            cursor = len(m)
            break
        if fs is not None and (ft is None or fs <= ft):
            j, reason, xp = i + 1 + fs, "stop", stop
        else:
            j, reason, xp = i + 1 + ft, "take", take
        p0 = int(np.searchsorted(dates, day[i]))
        lim = int(last[min(p0 + 2, len(dates) - 1)])
        rec = {"i": i, "j": j, "reason": reason, "censored": 0,
               "label": 1 if reason == "take" else 0, "bars_held": j - i,
               "timeout": int(j > lim),
               "sec_label": (1 if reason == "take" else 0) if j <= lim else 0,
               "entry": entry, "stop": stop, "take": take, "risk": entry - stop,
               "entry_ts": str(pd.Timestamp(ts[i])), "exit_ts": str(pd.Timestamp(ts[j]))}
        for s in SLIPS:
            sl = s / 100.0
            ex = entry * (1.0 + sl)
            rec["R_%d" % int(round(s * 100))] = ((xp * (1.0 - sl) / ex - 1.0) - rt) * ex / (entry - stop)
        out.append(rec)
        cursor = j + 1
    return out, cens


def _features(ctx, ev, eps, sigmap, htf_ts, close_axis, atr_vals, volr, day, dates, first):
    m = ctx["minutes"]
    ts = pd.to_datetime(m["timestamp"]).to_numpy()
    px = m["close"].to_numpy(float)
    LI = ctx["LI"]
    defined = pd.to_datetime(LI.df["defined_ts"]).to_numpy()
    delta = ctx["delta"]
    ctimes, ccloses = ctx["confirm"][0]
    rows = []
    for e in eps:
        if e.get("censored"):
            continue
        i = e["i"]
        t, p = ts[i], px[i]
        a4 = ev["a4"][i]
        atr = float(ev["atr"][i])
        si = int(ev["sup"][i])
        zl, zu = float(ev["zl"][i]), float(ev["zu"][i])
        stop, take = e["stop"], e["take"]
        if ctx["arm"] == "A":
            j = int(np.searchsorted(ctx["buy_all"], t, "right")) - 1
            sig_ts = ctx["buy_all"][j] if j >= 0 else None
        else:
            sig_ts = a4 - delta
        s = sigmap.get(pd.Timestamp(sig_ts)) if sig_ts is not None else None
        k = int(np.searchsorted(ctimes, t, "right")) - 1
        hc = float(ccloses[k]) if k >= 0 else np.nan
        k2 = int(np.searchsorted(close_axis, t, "right")) - 1
        pctl = np.nan
        if k2 >= 0 and np.isfinite(atr_vals[k2]):
            w = atr_vals[max(0, k2 - 19):k2 + 1]
            w = w[np.isfinite(w)]
            if w.size:
                pctl = float((w < atr_vals[k2]).mean())
        age = int(np.searchsorted(htf_ts, a4) - np.searchsorted(htf_ts, defined[si]))
        meth = str(LI.method[si])
        dpos = int(np.searchsorted(dates, day[i]))
        r = {"i": i, "label": e["label"], "sec_label": e["sec_label"], "timeout": e["timeout"],
             "entry_ts": e["entry_ts"], "exit_ts": e["exit_ts"], "reason": e["reason"],
             "bars_held": e["bars_held"], "R_0": e["R_0"], "R_5": e["R_5"], "R_10": e["R_10"],
             "f_total": (s or {}).get("total", np.nan), "f_buy": (s or {}).get("buy", np.nan),
             "f_sell": (s or {}).get("sell", np.nan),
             "f_netdir": ((s["buy"] - s["sell"]) if s else np.nan),
             "f_mixed": (int(s["sell"] > 0) if s else np.nan),
             "f_conf": (s or {}).get("conf", np.nan), "f_rsi": (s or {}).get("rsi", np.nan),
             "f_macd": (s or {}).get("macd", np.nan), "f_bb": (s or {}).get("bb", np.nan),
             "f_vr": (s or {}).get("vr", np.nan), "f_atrp": (s or {}).get("atrp", np.nan),
             "f_sigage_h": (float((t - sig_ts) / np.timedelta64(1, "h")) if sig_ts is not None else np.nan),
             "f_fracbar": float((t - a4) / delta),
             "f_lasthour": int(t >= a4 + delta - H1),
             "g_dist_zl_atr": (p - zl) / atr, "g_zwidth_atr": (zu - zl) / atr,
             "g_vs_zu_atr": (p - zu) / atr, "g_risk_atr": (p - stop) / atr,
             "g_reward_atr": (take - p) / atr, "g_rr": (take - p) / (p - stop),
             "g_conf_margin_atr": (hc - zu) / atr,
             "g_meth_swing": int(meth == "swing"), "g_meth_impulse": int(meth == "impulse"),
             "g_age_bars": age,
             "v_atrpct": atr / p * 100.0, "v_atr_pctl20": pctl, "v_volratio": float(volr[i]),
             "c_hour": int(pd.Timestamp(t).hour), "c_dow": int(pd.Timestamp(t).weekday()),
             "c_min_from_open": float((t - ts[int(first[dpos])]) / np.timedelta64(1, "m"))}
        nm = (s or {}).get("names", ()) or ()
        for pn in PATS:
            r["pat_" + pn] = int(pn in nm)
        rows.append(r)
    return rows


def _unit(tk):
    cf = CACHE / (tk + ".json")
    if cf.exists():
        d = json.loads(cf.read_text(encoding="utf-8"))
        d["cached"] = True
        return d
    t0 = time.time()
    conn = M.connect()
    out = {"ticker": tk, "status": "ok", "cached": False}
    try:
        raw, cfg = M.canonical_config()
        pr = M.protocol()
        dates_cal, _ = M.lb.load_calendar(str(ROOT))
        minutes, mst = M.load_minutes(conn, tk, M.lb.frozen_bounds(dates_cal))
        htf = M.load_htf(conn, tk, "4h")
        htf["atr"] = M.compute_atr(htf, 14)
        cmap, cmrep = M.lb.bar_close_map(htf, minutes)
        caxis, av, _cv = M.lb.last_closed_axis(htf, cmap)
        htf_ts = htf["timestamp"].to_numpy()
        cur = conn.cursor()
        cur.execute("SELECT figi FROM trading.indicators WHERE ticker=%s AND timeframe='4h' LIMIT 1", (tk,))
        rr = cur.fetchone()
        cur.close()
        ind, sig = M.reconstruct(htf, tk, rr[0] if rr else "")
        ncaus, badcaus = M.causality_samples(ind, sig, 5)
        if badcaus:
            raise RuntimeError("causality mismatches=%d" % badcaus)
        rmap, smap = _rmap(sig), _smap(conn, tk)
        grid = set(pd.DatetimeIndex(htf_ts))
        son = {t for t in smap if t in grid}
        ron = set(rmap)
        both = ron & son
        out["agreement"] = {"db_buy": len(smap), "db_on_grid": len(son), "recon": len(ron),
                            "both": len(both),
                            "names_eq": sum(1 for t in both if rmap[t]["names"] == smap[t]["names"]),
                            "recon_only": len(ron - son), "phantom": len(son - ron),
                            "offgrid": len(smap) - len(son)}
        out["causality"] = {"non_vacuous": ncaus, "mismatches": badcaus}
        out["close_map"] = cmrep
        out["minutes_used"] = mst["rows_used"]
        out["minutes_clipped"] = mst["rows_clipped"]
        ret = pd.Series(minutes["close"].to_numpy(float)).pct_change()
        volr = (ret.rolling(30).std() / ret.rolling(240).std()).to_numpy(float)
        blocks = {}
        for arm in ("A", "C"):
            for wn in ("selection", "holdout"):
                ctx = M.build_context(conn, tk, arm, pr[wn], raw, cfg, minutes_full=minutes)
                ev = M.evaluate(ctx)
                ts = pd.to_datetime(ctx["minutes"]["timestamp"]).to_numpy()
                day, dts, last, first = _day_arrays(ts)
                eps, cens = _episodes(ctx, ev, dts, last)
                tr, c2 = M.sequential(ctx, ev)
                done = [e for e in eps if not e.get("censored")]
                if len(done) != len(tr) or cens != c2:
                    raise RuntimeError("episode/sequential divergence %s %s" % (arm, wn))
                for e, t in zip(done, tr):
                    if e["entry_ts"] != t["entry_ts"] or e["exit_ts"] != t["exit_ts"]:
                        raise RuntimeError("episode timestamps diverge %s %s" % (arm, wn))
                rows = _features(ctx, ev, eps, (smap if arm == "A" else rmap),
                                 htf_ts, caxis, av, volr, day, dts, first)
                blocks["%s_%s" % (arm, wn)] = {
                    "accepts": int(ev["accept"].sum()), "episodes": len(done), "censored": cens,
                    "positives": int(sum(r["label"] for r in rows)),
                    "timeouts": int(sum(r["timeout"] for r in rows)),
                    "report": ctx["report"], "rows": rows}
                if arm == "C" and wn == "selection":
                    keep = (ctx, ev, ts, done)
        ctxC, evC, tsC, doneC = keep
        picks = [doneC[int(len(doneC) * f)]["i"] for f in (0.35, 0.75)] if len(doneC) >= 3 else []
        leak_bad = 0
        for i in picks:
            trunc = minutes[minutes["timestamp"] <= pd.Timestamp(tsC[i])]
            ct = M.build_context(conn, tk, "C", pr["selection"], raw, cfg, minutes_full=trunc)
            et = M.evaluate(ct)
            same = (bool(et["accept"][i]) == bool(evC["accept"][i])
                    and abs(float(et["stop"][i]) - float(evC["stop"][i])) < 1e-9
                    and abs(float(et["take"][i]) - float(evC["take"][i])) < 1e-9
                    and abs(float(et["zu"][i]) - float(evC["zu"][i])) < 1e-9)
            if not same:
                leak_bad += 1
        out["leak_vector"] = {"checked": len(picks), "mismatches": leak_bad}
        if leak_bad:
            raise RuntimeError("leak-vector mismatches=%d" % leak_bad)
        out["blocks"] = blocks
    except Exception as e:
        out.update(status="error", error="%s %s" % (type(e).__name__, str(e)[:300]),
                   trace=traceback.format_exc()[-1200:])
    finally:
        try:
            conn.close()
        except Exception:
            pass
    out["elapsed"] = round(time.time() - t0, 1)
    CACHE.mkdir(parents=True, exist_ok=True)
    cf.write_text(json.dumps(out, ensure_ascii=False, default=float), encoding="utf-8")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    conn = M.connect()
    uni = M.universe(conn)
    conn.close()
    if a.limit:
        uni = uni[:a.limit]
    n = len(uni)
    print("START extract units=%d workers=%d cache=%s" % (n, a.workers, CACHE), flush=True)
    t0, done = time.time(), 0
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(_unit, t): t for t in uni}
        for f in as_completed(futs):
            r = f.result()
            done += 1
            if r.get("status") != "ok":
                print("[extract] [%d/%d] %s ERROR %s" % (done, n, r["ticker"], r.get("error")), flush=True)
                continue
            b = r["blocks"]
            el = time.time() - t0
            print("[extract] [%d/%d] %s C_sel ep=%d pos=%d | C_hold ep=%d pos=%d | "
                  "caus=%d leak=%d phantom=%d %.1fs%s ETA=%.1fmin"
                  % (done, n, r["ticker"], b["C_selection"]["episodes"], b["C_selection"]["positives"],
                     b["C_holdout"]["episodes"], b["C_holdout"]["positives"],
                     r["causality"]["non_vacuous"], r["leak_vector"]["checked"],
                     r["agreement"]["phantom"], r["elapsed"],
                     " CACHED" if r.get("cached") else "",
                     (n - done) * el / max(done, 1) / 60.0), flush=True)
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(CACHE.glob("*.json"))]
    ok = [r for r in rows if r.get("status") == "ok"]
    print("\n===== AGGREGATE (counts only; no expectancy at this step) =====", flush=True)
    for arm in ("A", "C"):
        for wn in ("selection", "holdout"):
            k = "%s_%s" % (arm, wn)
            bs = [r["blocks"][k] for r in ok if k in r.get("blocks", {})]
            if not bs:
                continue
            print("arm=%s %-9s tickers=%d episodes=%d positives=%d censored=%d timeouts=%d"
                  % (arm, wn, len(bs), sum(b["episodes"] for b in bs),
                     sum(b["positives"] for b in bs), sum(b["censored"] for b in bs),
                     sum(b["timeouts"] for b in bs)), flush=True)
    sel = [r["blocks"]["C_selection"] for r in ok if "C_selection" in r.get("blocks", {})]
    ho = [r["blocks"]["C_holdout"] for r in ok if "C_holdout" in r.get("blocks", {})]
    if sel:
        ep = sum(b["episodes"] for b in sel)
        po = sum(b["positives"] for b in sel)
        print("EPISODE_GATE arm=C selection episodes=%d (floor 300) positives=%d (floor 100) -> %s"
              % (ep, po, "PASS" if (ep >= 300 and po >= 100) else "FAIL"), flush=True)
    if ho:
        ep = sum(b["episodes"] for b in ho)
        print("HOLDOUT_FLOOR arm=C episodes=%d (floor 300) min_per_ticker=%d (floor 10)"
              % (ep, min(b["episodes"] for b in ho)), flush=True)
    bad = sum(1 for r in rows if r.get("status") != "ok")
    print("\nDONE units=%d bad=%d elapsed=%.1fmin" % (n, bad, (time.time() - t0) / 60.0), flush=True)
    print("EXTRACT_STATUS=" + ("OK" if bad == 0 else "DEGRADED"), flush=True)


if __name__ == "__main__":
    main()
