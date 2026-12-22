#!/usr/bin/env python3
"""Issue #225 schema migration (PO decision: ALTER TABLE, all data in DB).

Extends trading.indicators with the research indicator columns that the task
requires but the shared schema lacks. Additive and idempotent
(ADD COLUMN IF NOT EXISTS), reversible (DROP COLUMN). Existing rows get NULL in
the new columns, which is expected; they are populated for the i225_* timeframes
in the indicator build step.

New columns:
    atr_50            DECIMAL(20,10)  -- ATR Wilder, period 50
    ema_20            DECIMAL(20,10)  -- EMA of close, span 20
    rsi_3             DECIMAL(10,2)   -- RSI Wilder, period 3
    dist_sma20_atr    DECIMAL(20,10)  -- (close - sma_20) / atr_14
    weekday           SMALLINT        -- 0..6 (Mon..Sun) of the bar date
    minute_from_open  INTEGER         -- minutes elapsed since that day's session open
"""
import json
import os
import sys
import uuid

import psycopg2


def load_env(path=".env"):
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


ENV = load_env()


def gv(k, d=None):
    return os.environ.get(k) or ENV.get(k) or d


SECRET = gv("PSTGRS_PWD") or gv("POSTGRES_PASSWORD") or ""


def connect():
    return psycopg2.connect(
        host="localhost",
        port=int(gv("POSTGRES_PORT", "5432")),
        user=gv("POSTGRES_USER", "postgres"),
        password=SECRET,
        dbname=gv("POSTGRES_DB") or "postgres",
        connect_timeout=10,
    )


NEW_COLUMNS = [
    ("atr_50", "DECIMAL(20,10)"),
    ("ema_20", "DECIMAL(20,10)"),
    ("rsi_3", "DECIMAL(10,2)"),
    ("dist_sma20_atr", "DECIMAL(20,10)"),
    ("weekday", "SMALLINT"),
    ("minute_from_open", "INTEGER"),
]


def main():
    conn = connect()
    conn.autocommit = False
    cur = conn.cursor()

    cur.execute(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema='trading' AND table_name='indicators'
           ORDER BY ordinal_position"""
    )
    before = [r[0] for r in cur.fetchall()]
    print("COLUMNS_BEFORE=%d" % len(before))

    added, skipped = [], []
    for name, typ in NEW_COLUMNS:
        if name in before:
            skipped.append(name)
            print("SKIP  %-18s already present" % name)
            continue
        cur.execute("ALTER TABLE trading.indicators ADD COLUMN %s %s" % (name, typ))
        added.append(name)
        print("ADDED %-18s %s" % (name, typ))
    conn.commit()

    cur.execute(
        """SELECT column_name, data_type, numeric_precision, numeric_scale
           FROM information_schema.columns
           WHERE table_schema='trading' AND table_name='indicators'
           ORDER BY ordinal_position"""
    )
    after = cur.fetchall()
    print("COLUMNS_AFTER=%d" % len(after))
    for r in after:
        print("  %-20s %-28s p=%s s=%s" % (r[0], r[1], r[2], r[3]))

    try:
        eid = str(uuid.uuid4())
        cur.execute(
            """INSERT INTO trading.live_executor_events
               (id, timestamp, level, source, message, details)
               VALUES (%s, now(), %s, %s, %s, %s)""",
            (eid, "INFO", "analytics.issue-225",
             "Issue #225: ALTER trading.indicators added research columns",
             json.dumps({"added": added, "skipped": skipped,
                         "columns_after": len(after)}, ensure_ascii=False)),
        )
        conn.commit()
        print("AUDIT_EVENT_INSERTED id=%s" % eid)
    except Exception as e:
        conn.rollback()
        print("AUDIT_EVENT_FAIL %s" % type(e).__name__)

    cur.close()
    conn.close()
    print("MIGRATION_OK added=%d skipped=%d" % (len(added), len(skipped)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
