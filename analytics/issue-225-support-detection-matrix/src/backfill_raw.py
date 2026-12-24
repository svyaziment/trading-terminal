#!/usr/bin/env python3
"""Issue #225: resumable backfill of trading.candles_1min_raw from MOEX ISS.

Reuses backend/app/api/moex_1min_loader.py functions WITHOUT modifying them.
Shard = (ticker, YYYY-MM). Resume requires FULL date coverage of the shard, not mere file existence.
Pilot runs write to a separate cache namespace so a truncated pilot can never mark a month as done.
Only dates with no data are planned; existing rows are replaced idempotently by the project loader.
Universe and reference ticker are DERIVED from the DB, never hardcoded.
"""
import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, timedelta


def find_root(start):
    p = os.path.dirname(os.path.abspath(start))
    for _ in range(10):
        if os.path.isdir(os.path.join(p, ".git")) and os.path.isdir(os.path.join(p, "backend")):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    raise RuntimeError("repo root not found from %s" % start)


ROOT = find_root(__file__)
CACHE = os.path.join(ROOT, "cache", "issue-225")
RAW_CACHE = os.path.join(CACHE, "raw")
PILOT_CACHE = os.path.join(CACHE, "raw_pilot")
LOADER_PATH = os.path.join(ROOT, "backend", "app", "api", "moex_1min_loader.py")
ENV_PATH = os.path.join(ROOT, ".env")


def load_env(path):
    env = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env


ENV = load_env(ENV_PATH)


def gv(k, d=None):
    return os.environ.get(k) or ENV.get(k) or d


SECRET = gv("PSTGRS_PWD") or gv("POSTGRES_PASSWORD") or ""
PARTS = [p for p in re.split(r"[@:/\s\"']+", SECRET) if len(p) >= 5]


def scrub(s):
    s = str(s)
    if SECRET:
        s = s.replace(SECRET, "***")
    for p in PARTS:
        s = s.replace(p, "***")
    return re.sub(r"://[^@\s/]*@", "://***@", s)[:300]


def import_loader():
    spec = importlib.util.spec_from_file_location("moex_1min_loader", LOADER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def self_check():
    print("ROOT=%s" % ROOT, flush=True)
    print("ENV_FILE=%s exists=%s keys=%d" % (ENV_PATH, os.path.isfile(ENV_PATH), len(ENV)), flush=True)
    print("LOADER exists=%s" % os.path.isfile(LOADER_PATH), flush=True)
    if not os.path.isfile(LOADER_PATH):
        raise RuntimeError("loader not found at %s" % LOADER_PATH)
    mod = import_loader()
    for fn in ("fetch_candles_from_moex", "insert_candles_into_db", "update_figi"):
        if not hasattr(mod, fn):
            raise RuntimeError("loader lacks %s" % fn)
    print("SELF_CHECK_OK", flush=True)


def connect():
    import psycopg2
    hosts = ["localhost", "127.0.0.1"]
    eh = gv("POSTGRES_HOST")
    if eh and eh not in hosts:
        hosts.append(eh)
    dbs = []
    for d in (gv("POSTGRES_DB"), "postgres"):
        if d and d not in dbs:
            dbs.append(d)
    last = None
    for h in hosts:
        for db in dbs:
            try:
                return psycopg2.connect(host=h, port=int(gv("POSTGRES_PORT", "5432")),
                                        user=gv("POSTGRES_USER", "postgres"), password=SECRET,
                                        dbname=db, connect_timeout=10)
            except Exception as e:
                last = scrub(e)
    raise RuntimeError("DB connect failed: %s" % last)


def month_keys(d0, d1):
    out = []
    y, m = d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        out.append("%04d-%02d" % (y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def fetch_trading_dates(ticker, start, end):
    """Calendar-only helper: daily candles (interval=24) over a RANGE, paginated."""
    dates, offset = [], 0
    for _ in range(60):
        url = ("https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/"
               "securities/%s/candles.json?from=%s&till=%s&interval=24&start=%d"
               "&iss.meta=off&iss.only=candles" % (ticker, start, end, offset))
        rows, cols = [], []
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    blk = json.loads(r.read().decode("utf-8")).get("candles", {})
                cols, rows = blk.get("columns", []), blk.get("data", [])
                break
            except Exception as e:
                if attempt == 3:
                    raise RuntimeError("calendar fetch failed: %s" % scrub(e))
                time.sleep(2 ** (attempt + 1))
        if not cols or not rows:
            break
        bi = cols.index("begin")
        dates.extend(str(r[bi])[:10] for r in rows)
        offset += len(rows)
        if len(rows) < 100:
            break
        time.sleep(0.3)
    return sorted(set(dates))


def build_plan(conn, gap_start, gap_end, topup):
    cur = conn.cursor()
    cur.execute("""SELECT ticker, count(*) AS n, max(timestamp)::date AS mx
                   FROM trading.candles_1min_raw GROUP BY ticker ORDER BY ticker""")
    rows = cur.fetchall()
    tickers = [r[0] for r in rows]
    ref = max(rows, key=lambda r: r[1])[0]
    gmax = max(r[2] for r in rows)
    print("UNIVERSE n=%d ref_ticker=%s global_max=%s" % (len(tickers), ref, gmax), flush=True)

    os.makedirs(CACHE, exist_ok=True)
    cal_path = os.path.join(CACHE, "calendar.json")
    cal = None
    if os.path.exists(cal_path):
        with open(cal_path, "r", encoding="utf-8") as f:
            blob = json.load(f)
        if blob.get("ref") == ref and blob.get("start") == gap_start and blob.get("end") == gap_end:
            cal = blob["dates"]
            print("CALENDAR cache hit: %d dates" % len(cal), flush=True)
    if cal is None:
        t0 = time.time()
        cal = fetch_trading_dates(ref, gap_start, gap_end)
        with open(cal_path, "w", encoding="utf-8") as f:
            json.dump({"ref": ref, "start": gap_start, "end": gap_end, "dates": cal}, f)
        print("CALENDAR fetched: %d dates in %.1fs" % (len(cal), time.time() - t0), flush=True)
    cur.close()

    shards = []
    for tk in tickers:
        for mk in month_keys(date.fromisoformat(gap_start), date.fromisoformat(gap_end)):
            ds = [d for d in cal if d[:7] == mk]
            if ds:
                shards.append({"ticker": tk, "month": mk, "dates": ds, "kind": "gap"})
    if topup:
        for tk, _n, mx in rows:
            if (gmax - mx).days <= 0:
                continue
            d0 = mx + timedelta(days=1)
            tcal = fetch_trading_dates(tk, d0.isoformat(), gmax.isoformat())
            for mk in month_keys(d0, gmax):
                ds = [d for d in tcal if d[:7] == mk]
                if ds:
                    shards.append({"ticker": tk, "month": mk, "dates": ds, "kind": "topup"})
    print("PLAN shards=%d ticker_days=%d" % (len(shards), sum(len(s["dates"]) for s in shards)), flush=True)
    return shards, tickers, gmax


def cache_path(sh):
    return os.path.join(sh.get("cache_dir", RAW_CACHE), "%s__%s.json" % (sh["ticker"], sh["month"]))


def shard_complete(sh):
    """Resume only if EVERY planned date is covered and there were no errors."""
    p = cache_path(sh)
    if not os.path.exists(p):
        return False
    try:
        with open(p, "r", encoding="utf-8") as f:
            blob = json.load(f)
    except Exception:
        return False
    if blob.get("errors"):
        return False
    covered = set(blob.get("dates_done", [])) | set(blob.get("empty_dates", []))
    return set(sh["dates"]).issubset(covered)


def run_shard(sh):
    """Worker: own connection + own loader import (Windows spawn does not inherit globals)."""
    t0 = time.time()
    loader = import_loader()
    conn = connect()
    done, empty, errors, by_date, rate429 = [], [], [], {}, 0
    nrows = 0
    for d in sh["dates"]:
        rows, err = None, None
        for attempt in range(4):
            try:
                rows = loader.fetch_candles_from_moex(sh["ticker"], d, interval=1)
                break
            except Exception as e:
                err = scrub(e)
                if "429" in err:
                    rate429 += 1
                    time.sleep(15 * (attempt + 1))
                else:
                    time.sleep(2 ** (attempt + 1))
        if rows is None:
            errors.append({"date": d, "error": err})
            continue
        if not rows:
            empty.append(d)
            continue
        try:
            ins = loader.insert_candles_into_db(conn, sh["ticker"], rows)
            nrows += ins
            by_date[d] = ins
            done.append(d)
        except Exception as e:
            conn.rollback()
            errors.append({"date": d, "error": scrub(e)})
        time.sleep(0.2)
    conn.close()
    covered = set(done) | set(empty)
    res = {"ticker": sh["ticker"], "month": sh["month"], "kind": sh["kind"],
           "status": "ok" if (not errors and done) else ("partial" if done else "failed"),
           "complete": set(sh["dates"]).issubset(covered) and not errors,
           "planned_dates": sh["dates"], "dates_done": done, "empty_dates": empty,
           "errors": errors, "rows": nrows, "rows_by_date": by_date,
           "rate429": rate429, "elapsed_s": round(time.time() - t0, 1)}
    os.makedirs(sh.get("cache_dir", RAW_CACHE), exist_ok=True)
    p = cache_path(sh)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False)
    os.replace(tmp, p)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["pilot", "full"], default="pilot")
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--gap-start", default="2023-01-01")
    ap.add_argument("--gap-end", default="2024-07-28")
    ap.add_argument("--no-topup", action="store_true")
    ap.add_argument("--limit-shards", type=int, default=0)
    ap.add_argument("--max-dates", type=int, default=0)
    ap.add_argument("--plan-only", action="store_true")
    a = ap.parse_args()

    self_check()
    pilot = a.mode == "pilot"
    cache_dir = PILOT_CACHE if pilot else RAW_CACHE
    workers = a.workers or (2 if pilot else 4)
    limit = a.limit_shards or (2 if pilot else 0)
    maxd = a.max_dates or (5 if pilot else 0)
    print("CACHE_DIR=%s" % cache_dir, flush=True)

    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM trading.candles_1min_raw")
    before = cur.fetchone()[0]
    print("RAW_TOTAL_BEFORE=%d" % before, flush=True)
    cur.close()

    shards, tickers, gmax = build_plan(conn, a.gap_start, a.gap_end, not a.no_topup)
    total_days = sum(len(s["dates"]) for s in shards)
    shards = [dict(s, cache_dir=cache_dir) for s in shards]
    todo = [s for s in shards if not shard_complete(s)]
    print("RESUME total=%d complete=%d todo=%d" % (len(shards), len(shards) - len(todo), len(todo)), flush=True)
    if limit:
        todo = todo[:limit]
    if maxd:
        todo = [dict(s, dates=s["dates"][:maxd]) for s in todo]
    if a.plan_only:
        for s in todo[:20]:
            print("  %s %s %s dates=%d" % (s["kind"], s["ticker"], s["month"], len(s["dates"])), flush=True)
        conn.close()
        print("PLAN_ONLY_OK", flush=True)
        return 0
    ndays = sum(len(s["dates"]) for s in todo)
    print("RUN mode=%s workers=%d shards=%d ticker_days=%d" % (a.mode, workers, len(todo), ndays), flush=True)
    if not todo:
        print("NOTHING_TO_DO", flush=True)
        conn.close()
        return 0

    ranges = []
    for kind in ("gap", "topup"):
        ks = [s for s in todo if s["kind"] == kind]
        if ks:
            kd = sorted({d for s in ks for d in s["dates"]})
            ranges.append((kind, sorted({s["ticker"] for s in ks}), kd[0], kd[-1]))
    cur = conn.cursor()
    pre = 0
    for kind, rt, lo, hi in ranges:
        cur.execute("""SELECT count(*) FROM trading.candles_1min_raw
                       WHERE ticker = ANY(%s) AND timestamp >= %s::date
                         AND timestamp < %s::date + 1""", (rt, lo, hi))
        n = cur.fetchone()[0]
        pre += n
        print("PRE_RANGE %s tickers=%d %s..%s rows=%d" % (kind, len(rt), lo, hi, n), flush=True)
    cur.close()
    print("PREEXISTING_ROWS_IN_PLAN=%d" % pre, flush=True)

    t0, results, failed = time.time(), [], 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(run_shard, s): s for s in todo}
        for i, fu in enumerate(as_completed(futs), 1):
            s = futs[fu]
            try:
                r = fu.result()
            except Exception as e:
                failed += 1
                print("[%d/%d] %s %s FAIL %s" % (i, len(todo), s["ticker"], s["month"], scrub(e)), flush=True)
                continue
            results.append(r)
            print("[%d/%d] %s %s %s rows=%d done=%d empty=%d err=%d 429=%d complete=%s %.1fs"
                  % (i, len(todo), r["ticker"], r["month"], r["status"], r["rows"],
                     len(r["dates_done"]), len(r["empty_dates"]), len(r["errors"]),
                     r["rate429"], r["complete"], r["elapsed_s"]), flush=True)
    wall = time.time() - t0
    ok = [r for r in results if r["rows"] > 0 and not r["errors"]]
    got = sum(len(r["dates_done"]) + len(r["empty_dates"]) for r in results)
    inserted = sum(r["rows"] for r in results)
    n429 = sum(r["rate429"] for r in results)
    processed = sum(len(r["dates_done"]) for r in ok)
    print("WALL=%.1fs shards_ok=%d shards_failed=%d ticker_days_ok=%d rows=%d errors=%d rate429=%d"
          % (wall, len(ok), failed + len(results) - len(ok), got, inserted,
             sum(len(r["errors"]) for r in results), n429), flush=True)

    cur = conn.cursor()
    for r in ok[:2]:
        cur.execute("""SELECT count(*), count(DISTINCT timestamp::date), min(timestamp), max(timestamp)
                       FROM trading.candles_1min_raw
                       WHERE ticker=%s AND timestamp::date = ANY(%s::date[])""",
                    (r["ticker"], r["dates_done"]))
        print("VERIFY %s %s -> rows/dates/min/max: %s" % (r["ticker"], r["month"], cur.fetchone()), flush=True)
    post = 0
    for kind, rt, lo, hi in ranges:
        cur.execute("""SELECT count(*) FROM trading.candles_1min_raw
                       WHERE ticker = ANY(%s) AND timestamp >= %s::date
                         AND timestamp < %s::date + 1""", (rt, lo, hi))
        post += cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM trading.candles_1min_raw")
    after = cur.fetchone()[0]
    cur.close()
    print("RAW_TOTAL_AFTER=%d (global, info only; was %d)" % (after, before), flush=True)
    print("PLAN_ROWS pre=%d post=%d inserted=%d processed_dates=%d/%d"
          % (pre, post, inserted, processed, ndays), flush=True)

    if not ok:
        print("NO_SUCCESSFUL_SHARD -> reporting FAILURE", flush=True)
        conn.close()
        print("BACKFILL_FAIL", flush=True)
        return 1
    if post < inserted:
        print("PLAN_ROWS_LOST post=%d inserted=%d -> FAILURE" % (post, inserted), flush=True)
        conn.close()
        print("BACKFILL_FAIL", flush=True)
        return 1
    if len(ok) == len(todo) and processed == ndays:
        if post == inserted:
            print("PLAN_ROWS_VERIFIED (idempotent DELETE+INSERT confirmed)", flush=True)
        else:
            print("PLAN_ROWS_NOTE post=%d inserted=%d delta=%d (rows on dates outside the ISS calendar)"
                  % (post, inserted, post - inserted), flush=True)
    else:
        print("PLAN_ROWS_CHECK_SKIPPED (partial: ok=%d/%d processed=%d/%d)"
              % (len(ok), len(todo), processed, ndays), flush=True)

    try:
        n = import_loader().update_figi(conn, tickers)
        print("FIGI_UPDATED_ROWS=%s" % n, flush=True)
    except Exception as e:
        conn.rollback()
        print("FIGI_UPDATE_FAIL %s" % scrub(e), flush=True)
    conn.close()

    if got > 0:
        per_serial = wall * workers / got
        print("THROUGHPUT wall_per_ticker_day=%.2fs serial_per_day=%.2fs (workers=%d)"
              % (wall / got, per_serial, workers), flush=True)
        for n_w in (4, 6, 8):
            print("ETA workers=%d remaining_days=%d -> %.1f h"
                  % (n_w, total_days, total_days * per_serial / n_w / 3600.0), flush=True)
    if n429:
        print("WARN rate-limit hits detected: prefer fewer workers on the full run", flush=True)
    incomplete = [r for r in results if not r.get("complete")]
    if not pilot and (len(ok) != len(todo) or incomplete or failed):
        print("BACKFILL_PARTIAL ok=%d/%d incomplete=%d failed=%d -> relaunch, cache keeps progress"
              % (len(ok), len(todo), len(incomplete), failed), flush=True)
        return 1
    print("BACKFILL_PILOT_OK" if pilot else "BACKFILL_FULL_OK", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
