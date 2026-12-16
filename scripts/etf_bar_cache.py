#!/usr/bin/env python3
"""Local daily-bar store; upserts replace same-source revisions."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

if __package__:
    from .formal_etf_pool import ALL_NEW_MEMBERS, iso_day, positive_price, qfq_sources, require_split_basis
else:
    from formal_etf_pool import ALL_NEW_MEMBERS, iso_day, positive_price, qfq_sources, require_split_basis

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "local" / "etf-compass.db"

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS instruments (
  market TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT NOT NULL,
  asset_type TEXT, active INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
  PRIMARY KEY (market, symbol)
);
CREATE TABLE IF NOT EXISTS daily_bars (
  market TEXT NOT NULL, symbol TEXT NOT NULL, trade_date TEXT NOT NULL,
  open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL, amount REAL,
  adjustment TEXT NOT NULL, source TEXT NOT NULL, is_final INTEGER NOT NULL DEFAULT 1,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (market, symbol, trade_date, adjustment, source)
);
CREATE INDEX IF NOT EXISTS idx_daily_bars_lookup
  ON daily_bars(market, symbol, adjustment, trade_date DESC);
CREATE TABLE IF NOT EXISTS source_audit (
  run_id TEXT NOT NULL, source TEXT NOT NULL, started_at TEXT NOT NULL,
  finished_at TEXT, requested INTEGER NOT NULL DEFAULT 0,
  succeeded INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
  adjustment TEXT, latency_ms INTEGER, status TEXT NOT NULL, detail TEXT,
  PRIMARY KEY (run_id, source)
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect(path: Path = DEFAULT_DB):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    try:
        yield db
        db.commit()
    finally:
        db.close()


def upsert_instruments(db: sqlite3.Connection, items: Iterable[dict[str, Any]]) -> None:
    now = utc_now()
    db.executemany(
        """INSERT INTO instruments(market,symbol,name,asset_type,updated_at)
           VALUES(?,?,?,?,?) ON CONFLICT(market,symbol) DO UPDATE SET
           name=excluded.name,asset_type=excluded.asset_type,active=1,updated_at=excluded.updated_at""",
        [(x["market"], x["code"], x["name"], x.get("type"), now) for x in items],
    )


def upsert_bars(db: sqlite3.Connection, bars: Iterable[dict[str, Any]]) -> int:
    rows = list(bars)
    now = utc_now()
    db.executemany(
        """INSERT INTO daily_bars
           (market,symbol,trade_date,open,high,low,close,volume,amount,adjustment,source,is_final,fetched_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(market,symbol,trade_date,adjustment,source) DO UPDATE SET
           open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,
           volume=excluded.volume,amount=excluded.amount,is_final=excluded.is_final,
           fetched_at=excluded.fetched_at""",
        [(
            x["market"], x["symbol"], x["trade_date"], x.get("open"), x.get("high"),
            x.get("low"), x["close"], x.get("volume"), x.get("amount"),
            x["adjustment"], x["source"], int(x.get("is_final", True)), x.get("fetched_at", now),
        ) for x in rows],
    )
    return len(rows)


@contextmanager
def read_only(path: Path, *, immutable: bool = False):
    query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    with closing(sqlite3.connect(path.resolve().as_uri() + query, uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def verified_window(rows: Iterable[dict[str, Any]], market: str, symbol: str, *,
                    cutoff: str | None = None, exact_end: bool = False, minimum: int = 1,
                    limit: int = 90) -> list[dict[str, Any]]:
    if symbol not in ALL_NEW_MEMBERS or market != ALL_NEW_MEMBERS[symbol][0]:
        return []
    groups: dict[str, dict[str, dict[str, Any]]] = {source: {} for source in qfq_sources(symbol)}
    conflicts = set()
    prices = ("open", "high", "low", "close")
    for row in rows:
        source, day = row.get("source"), iso_day(row.get("trade_date"))
        if (not isinstance(source, str) or source not in groups or not day or (cutoff and day > cutoff)
                or (row.get("market"), row.get("symbol"), row.get("adjustment")) != (market, symbol, "qfq")
                or row.get("is_final") not in (True, 1)
                or not all(positive_price(row.get(field)) for field in prices)
                or not row["low"] <= min(row["open"], row["close"]) <= max(row["open"], row["close"]) <= row["high"]):
            continue
        by_day = groups[source]
        if day in by_day and any(by_day[day][k] != row[k] for k in prices):
            conflicts.add((source, day))
        by_day[day] = row
    candidates = []
    split_error = None
    for source, by_day in groups.items():
        selected = [by_day[day] for day in sorted(by_day) if (source, day) not in conflicts][-limit:]
        if len(selected) < minimum or (exact_end and selected[-1]["trade_date"] != cutoff):
            continue
        try:
            require_split_basis(symbol, selected)
        except ValueError as exc:
            split_error = exc
            continue
        candidates.append(selected)
    if candidates:
        return max(candidates, key=lambda rows: rows[-1]["trade_date"])
    if split_error:
        raise split_error
    return []


def get_bars(db: sqlite3.Connection, market: str, symbol: str, adjustment: str = "qfq", limit: int = 90,
             *, as_of: str | None = None, exact_end: bool = False, minimum: int = 1) -> list[dict[str, Any]]:
    # Trade-date cutoff; this schema cannot reconstruct past revisions.
    priority = """CASE source WHEN 'tencent' THEN 1 WHEN 'tencent-qfqday' THEN 1 WHEN 'tencent-day-no-exrights' THEN 2
                  WHEN 'cf-baostock' THEN 2 WHEN 'cf-baostock-flag2' THEN 2
                  WHEN 'local-baostock' THEN 3 WHEN 'local-baostock-flag2' THEN 3 WHEN 'baostock' THEN 3
                  WHEN 'iwencai' THEN 4 WHEN 'stock-api' THEN 5 WHEN 'eastmoney-qfq' THEN 5 ELSE 9 END"""
    conditions = []
    args: list[Any] = [market, symbol, adjustment]
    if as_of is not None:
        conditions.append("trade_date<=?")
        args.append(as_of)
    if adjustment == "qfq" and symbol in ALL_NEW_MEMBERS:
        conditions.append(f"source IN ({','.join('?' for _ in qfq_sources(symbol))})")
        args.extend(qfq_sources(symbol))
    extra = " AND " + " AND ".join(conditions) if conditions else ""
    if adjustment == "qfq" and symbol in ALL_NEW_MEMBERS:
        rows = db.execute(f"SELECT * FROM daily_bars WHERE market=? AND symbol=? AND adjustment=? AND is_final=1{extra}", args)
        return verified_window(map(dict, rows), market, symbol, cutoff=as_of, exact_end=exact_end,
                               minimum=minimum, limit=limit)
    rows = db.execute(
        f"""SELECT * FROM (
          SELECT *, ROW_NUMBER() OVER(PARTITION BY trade_date ORDER BY {priority}, fetched_at DESC) AS rn
          FROM daily_bars WHERE market=? AND symbol=? AND adjustment=? AND is_final=1{extra}
            AND open>0 AND high>0 AND low>0 AND close>0
            AND high>=max(open,close) AND low<=min(open,close)
        ) WHERE rn=1 ORDER BY trade_date DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    return [dict(x) for x in reversed(rows)]


def audit(db: sqlite3.Connection, *, run_id: str, source: str, started_at: str,
          requested: int, succeeded: int, failed: int, adjustment: str,
          latency_ms: int, status: str, detail: dict[str, Any] | str | None = None) -> None:
    text = detail if isinstance(detail, str) else json.dumps(detail or {}, ensure_ascii=False)
    db.execute(
        """INSERT OR REPLACE INTO source_audit
           (run_id,source,started_at,finished_at,requested,succeeded,failed,adjustment,latency_ms,status,detail)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (run_id, source, started_at, utc_now(), requested, succeeded, failed,
         adjustment, latency_ms, status, text),
    )
