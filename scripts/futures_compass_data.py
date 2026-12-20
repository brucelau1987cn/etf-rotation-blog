#!/usr/bin/env python3
"""Data layer for the futures compass: AkShare realtime, iWenCai reviews, SQLite audit."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from futures_compass_analytics import build_summary, enrich_item

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "local" / "futures" / "futures.db"
LIVE_SNAPSHOT = ROOT / "data" / "local" / "futures" / "live.json"
PUBLIC_SNAPSHOT = ROOT / "public" / "data" / "futures-compass.json"
WATCHLIST_CACHE = ROOT / "data" / "local" / "futures" / "watchlist.json"
IWENCAI_WRAPPER = Path.home() / ".hermes" / "scripts" / "iwencai-skill-run"
CN = ZoneInfo("Asia/Shanghai")
PUBLIC_WATCHLIST_URL = "https://etf.peekabo.cc/api/public/v1/futures-watchlist"

DEFAULT_WATCHLIST = [
    {"code": "LC", "continuous": "LC0", "name": "碳酸锂", "exchange": "广期所", "unit": "元/吨", "tick": 20, "edge_symbol": "nf_LC0"},
    {"code": "PS", "continuous": "PS0", "name": "多晶硅", "exchange": "广期所", "unit": "元/吨", "tick": 5, "edge_symbol": "nf_PS0"},
    {"code": "SI", "continuous": "SI0", "name": "工业硅", "exchange": "广期所", "unit": "元/吨", "tick": 5, "edge_symbol": "nf_SI0"},
    {"code": "AU", "continuous": "AU0", "name": "黄金", "exchange": "上期所", "unit": "元/克", "tick": 0.02, "edge_symbol": "nf_AU0"},
    {"code": "AG", "continuous": "AG0", "name": "白银", "exchange": "上期所", "unit": "元/千克", "tick": 1, "edge_symbol": "nf_AG0"},
    {"code": "CU", "continuous": "CU0", "name": "沪铜", "exchange": "上期所", "unit": "元/吨", "tick": 10, "edge_symbol": "nf_CU0"},
    {"code": "AL", "continuous": "AL0", "name": "沪铝", "exchange": "上期所", "unit": "元/吨", "tick": 5, "edge_symbol": "nf_AL0"},
    {"code": "SC", "continuous": "SC0", "name": "原油", "exchange": "能源中心", "unit": "元/桶", "tick": 0.1, "edge_symbol": "nf_SC0"},
    {"code": "LH", "continuous": "LH0", "name": "生猪", "exchange": "大商所", "unit": "元/吨", "tick": 1, "edge_symbol": "nf_LH0"},
    {"code": "JM", "continuous": "JM0", "name": "焦煤", "exchange": "大商所", "unit": "元/吨", "tick": 0.5, "edge_symbol": "nf_JM0"},
]


def _normalize_watchlist_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in rows:
        code = str(raw.get("code") or "").strip().upper()
        if not code or code in seen:
            continue
        continuous = str(raw.get("continuous") or f"{code}0").strip().upper()
        name = str(raw.get("name") or code).strip()
        exchange = str(raw.get("exchange") or "").strip() or "未知交易所"
        unit = str(raw.get("unit") or "").strip() or "元"
        try:
            tick = float(raw.get("tick"))
        except (TypeError, ValueError):
            tick = 1.0
        if tick <= 0:
            tick = 1.0
        edge_symbol = str(raw.get("edge_symbol") or f"nf_{continuous}").strip()
        out.append({
            "code": code,
            "continuous": continuous,
            "name": name,
            "exchange": exchange,
            "unit": unit,
            "tick": tick,
            "edge_symbol": edge_symbol,
        })
        seen.add(code)
    return out


def load_watchlist(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Load enabled futures watchlist: remote API → local cache → DEFAULT."""
    WATCHLIST_CACHE.parent.mkdir(parents=True, exist_ok=True)
    if not force_refresh and WATCHLIST_CACHE.exists():
        try:
            age = time.time() - WATCHLIST_CACHE.stat().st_mtime
            if age < 300:
                cached = json.loads(WATCHLIST_CACHE.read_text(encoding="utf-8"))
                rows = _normalize_watchlist_rows(cached if isinstance(cached, list) else cached.get("items") or [])
                if rows:
                    return rows
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    # Remote public API (D1-backed admin config)
    try:
        import urllib.request

        req = urllib.request.Request(
            PUBLIC_WATCHLIST_URL,
            headers={"User-Agent": "ETF-Compass-Futures/1.0", "Cache-Control": "no-cache"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = _normalize_watchlist_rows(payload.get("items") or [])
        if rows:
            WATCHLIST_CACHE.write_text(json.dumps({"items": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return rows
    except Exception:
        pass

    # Stale local cache
    if WATCHLIST_CACHE.exists():
        try:
            cached = json.loads(WATCHLIST_CACHE.read_text(encoding="utf-8"))
            rows = _normalize_watchlist_rows(cached if isinstance(cached, list) else cached.get("items") or [])
            if rows:
                return rows
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    return [dict(item) for item in DEFAULT_WATCHLIST]


# Back-compat name; managed configuration is resolved by refresh_watchlist at
# collection time. Importing validators must remain offline and read-only.
WATCHLIST = [dict(item) for item in DEFAULT_WATCHLIST]


def refresh_watchlist() -> list[dict[str, Any]]:
    global WATCHLIST
    WATCHLIST = load_watchlist(force_refresh=True)
    return WATCHLIST


def watchlist_codes(rows):
    """Validate literal product identifiers without coercion or normalization."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("watchlist codes require a non-empty array of objects")
    codes = []
    for row in rows:
        code = row.get("code") if isinstance(row, dict) else None
        if not isinstance(code, str) or not code or any(c < "A" or c > "Z" for c in code):
            raise ValueError("watchlist code must be a non-empty uppercase ASCII identifier [A-Z]+")
        codes.append(code)
    if len(codes) != len(set(codes)):
        raise ValueError("watchlist codes must be unique")
    return codes


def export_watchlist(payload, path, *, watchlist=None):
    """Persist the exact independently configured membership validated for release."""
    rows = load_watchlist() if watchlist is None else watchlist
    expected = watchlist_codes(rows)
    actual = watchlist_codes(payload.get("items"))
    if (not expected or len(set(expected)) != len(expected)
            or set(actual) != set(expected) or len(actual) != len(expected)
            or payload.get("count") != len(expected)
            or payload.get("expected_count") != len(expected)
            or set(payload.get("summary", {}).get("ranking", [])) != set(expected)):
        raise ValueError("futures snapshot watchlist mismatch during export")
    atomic_json(path, {"items": rows})


def validate_public_snapshot(
    payload: dict[str, Any], *, now: datetime | None = None, max_age_seconds: int = 72 * 3600,
    watchlist: list[dict[str, Any]] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["futures snapshot must be an object"]
    current = (now or datetime.now(CN)).astimezone(CN)
    try:
        generated = datetime.fromisoformat(str(payload.get("generated_at") or "").replace("Z", "+00:00"))
        if generated.tzinfo is None:
            generated = generated.replace(tzinfo=CN)
        age = (current - generated.astimezone(CN)).total_seconds()
        if age < -300:
            errors.append("futures snapshot generated_at is in the future")
        elif age > max_age_seconds:
            errors.append(f"futures snapshot is older than {max_age_seconds} seconds")
    except ValueError:
        errors.append("futures snapshot generated_at is invalid")

    active = watchlist if watchlist is not None else load_watchlist()
    try:
        expected = watchlist_codes(active)
    except ValueError as exc:
        return [str(exc)]
    if payload.get("ok") is not True:
        errors.append("futures snapshot ok must be true")
    if payload.get("stale") is not False:
        errors.append("futures snapshot stale must be false")
    if payload.get("expected_count") != len(expected):
        errors.append(f"futures snapshot expected_count must equal {len(expected)}")
    if not str(payload.get("source") or "").strip():
        errors.append("futures snapshot source is required")
    if payload.get("errors") != []:
        errors.append("futures snapshot errors must be empty")

    items = payload.get("items")
    if not isinstance(items, list):
        errors.append("futures snapshot items must be an array")
        items = []
    try:
        actual = watchlist_codes(items)
    except ValueError as exc:
        errors.append(str(exc))
        actual = []
    if len(actual) != len(items) or len(actual) != len(set(actual)) or set(actual) != set(expected) or payload.get("count") != len(expected):
        errors.append(f"futures snapshot watchlist mismatch: expected={expected}, actual={actual}")
    summary = payload.get("summary")
    ranking = summary.get("ranking") if isinstance(summary, dict) else None
    if not isinstance(ranking, list) or len(ranking) != len(expected) or set(ranking) != set(expected):
        errors.append(f"futures snapshot summary ranking must cover all {len(expected)} instruments")

    required_strings = (
        "continuous", "name", "exchange", "contract_code", "contract_name", "quote_time",
        "trade_date", "source", "capital_state", "trend_state", "structure", "signal_label",
    )
    required_numbers = (
        "price", "open", "high", "low", "prev_close", "volume", "open_interest",
        "ma5", "ma10", "ma20", "atr14", "support", "resistance", "invalidation",
    )
    for item in items:
        if not isinstance(item, dict):
            errors.append("futures snapshot item must be an object")
            continue
        code = str(item.get("code") or "<empty>")
        missing = [field for field in required_strings if not str(item.get(field) or "").strip()]
        invalid_numbers = []
        for field in required_numbers:
            value = number(item.get(field))
            if value is None or not math.isfinite(value):
                invalid_numbers.append(field)
        if missing or invalid_numbers:
            errors.append(f"futures snapshot {code} missing core fields: strings={missing}, numbers={invalid_numbers}")
            continue
        positive = ("price", "open", "high", "low", "prev_close", "ma5", "ma10", "ma20", "atr14", "support", "resistance", "invalidation")
        if any((number(item.get(field)) or 0.0) <= 0 for field in positive):
            errors.append(f"futures snapshot {code} core prices and indicators must be positive")
        if (number(item.get("high")) or 0.0) < (number(item.get("low")) or 0.0):
            errors.append(f"futures snapshot {code} high must be at least low")
        fvg = item.get("fvg")
        if not isinstance(fvg, dict) or not fvg.get("direction") or not fvg.get("status") or number(fvg.get("lower")) is None or number(fvg.get("upper")) is None:
            errors.append(f"futures snapshot {code} FVG structure is incomplete")
        warehouse = item.get("warehouse_receipt")
        if not isinstance(warehouse, dict) or warehouse.get("status") not in {"known", "unknown"}:
            errors.append(f"futures snapshot {code} warehouse receipt structure is incomplete")
        elif warehouse.get("status") == "known" and (
            not isinstance(warehouse.get("today"), dict) or not warehouse["today"].get("trade_date")
            or number(warehouse["today"].get("receipt")) is None or not warehouse["today"].get("source")
        ):
            errors.append(f"futures snapshot {code} known warehouse receipt lacks data")
    return errors


def iwencai_product_code(row: Any) -> str | None:
    """Read the futures product code from the real iWenCai row schema."""
    if not isinstance(row, dict):
        return None
    for field in ("品种代码", "code", "代码"):
        raw = str(row.get(field) or "").strip().upper()
        if raw:
            code = raw.split(".", 1)[0]
            if code.isalpha():
                return code
    return None


def now_iso() -> str:
    return datetime.now(CN).isoformat(timespec="seconds")


def number(value: Any) -> float | None:
    if value is None or str(value).strip() in {"", "--", "nan", "None"}:
        return None
    try:
        return float(str(value).replace(",", "").replace("%", ""))
    except (TypeError, ValueError):
        return None


def atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS instruments(
      code TEXT PRIMARY KEY, continuous TEXT NOT NULL, name TEXT NOT NULL, exchange TEXT NOT NULL,
      main_contract TEXT, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS quotes(
      id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, observed_at TEXT NOT NULL,
      contract_code TEXT, contract_name TEXT, price REAL, change_pct REAL, open REAL, high REAL, low REAL,
      prev_close REAL, volume REAL, open_interest REAL, source TEXT NOT NULL,
      UNIQUE(code, observed_at, source)
    );
    CREATE INDEX IF NOT EXISTS idx_quotes_code_time ON quotes(code, observed_at DESC);
    CREATE TABLE IF NOT EXISTS daily_bars(
      code TEXT NOT NULL, trade_date TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
      volume REAL, open_interest REAL, settle REAL, source TEXT NOT NULL, fetched_at TEXT NOT NULL,
      PRIMARY KEY(code, trade_date, source)
    );
    CREATE TABLE IF NOT EXISTS iwencai_reviews(
      id INTEGER PRIMARY KEY AUTOINCREMENT, reviewed_at TEXT NOT NULL, review_slot TEXT NOT NULL,
      query TEXT NOT NULL, code_count INTEGER, row_count INTEGER, payload_json TEXT NOT NULL,
      status TEXT NOT NULL, error TEXT
    );
    CREATE TABLE IF NOT EXISTS warehouse_receipts(
      code TEXT NOT NULL, trade_date TEXT NOT NULL, receipt REAL, change_value REAL,
      source TEXT NOT NULL, fetched_at TEXT NOT NULL,
      PRIMARY KEY(code, trade_date, source)
    );
    CREATE TABLE IF NOT EXISTS source_audit(
      id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, dataset TEXT NOT NULL,
      fetched_at TEXT NOT NULL, status TEXT NOT NULL, row_count INTEGER, latency_ms INTEGER, error TEXT
    );
    """)
    db.commit()
    return db


def audit(db: sqlite3.Connection, source: str, dataset: str, status: str, row_count: int = 0,
          latency_ms: int = 0, error: str | None = None) -> None:
    db.execute(
        "INSERT INTO source_audit(source,dataset,fetched_at,status,row_count,latency_ms,error) VALUES(?,?,?,?,?,?,?)",
        (source, dataset, now_iso(), status, row_count, latency_ms, error),
    )


def load_snapshot() -> dict[str, Any] | None:
    for path in (LIVE_SNAPSHOT, PUBLIC_SNAPSHOT):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("items"):
                return payload
        except (OSError, ValueError, TypeError):
            continue
    return None


def latest_review(db: sqlite3.Connection) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT reviewed_at,review_slot,code_count,row_count,status,error FROM iwencai_reviews ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def _realtime_frame(ak, name: str):
    """Sina intermittently returns a payload without the 'trade' column for one
    product (observed for PS at preopen/night slots: KeyError('trade')), which
    fails the whole slot. Retry once before treating it as a real gap."""
    for attempt in (1, 2):
        try:
            return ak.futures_zh_realtime(symbol=name)
        except KeyError:
            if attempt == 2:
                raise
            time.sleep(1.5)


def fetch_realtime() -> dict[str, Any]:
    import akshare as ak  # pyright: ignore[reportMissingImports]

    watchlist = refresh_watchlist()
    started = time.time()
    observed_at = now_iso()
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    with connect() as db:
        for meta in watchlist:
            try:
                frame = _realtime_frame(ak, meta["name"])
                records = frame.to_dict("records")
                continuous = next((r for r in records if str(r.get("symbol", "")).upper() == meta["continuous"]), None)
                monthly = [r for r in records if str(r.get("symbol", "")).upper().startswith(meta["code"]) and str(r.get("symbol", "")).upper() != meta["continuous"]]
                main = max(monthly, key=lambda r: number(r.get("volume")) or -1, default=continuous or {})
                row = continuous or main
                if not row:
                    raise RuntimeError("empty quote")
                change = number(row.get("changepercent"))
                if change is not None and abs(change) <= 1:
                    change *= 100
                price = number(row.get("trade"))
                high = number(row.get("high"))
                low = number(row.get("low"))
                prev_close = number(row.get("preclose"))
                open_interest = number(row.get("position"))
                trade_date = str(row.get("tradedate") or datetime.now(CN).date().isoformat()).replace("-", "")
                prior = db.execute(
                    "SELECT open_interest FROM daily_bars WHERE code=? AND replace(trade_date,'-','')<? "
                    "ORDER BY trade_date DESC LIMIT 1",
                    (meta["code"], trade_date),
                ).fetchone()
                prior_oi = number(prior["open_interest"]) if prior else None
                oi_change = open_interest - prior_oi if open_interest is not None and prior_oi is not None else None
                oi_change_pct = oi_change / prior_oi * 100 if oi_change is not None and prior_oi else None
                amplitude_pct = (high - low) / prev_close * 100 if high is not None and low is not None and prev_close else None
                if change is None or oi_change is None:
                    capital_state = "等待量仓确认"
                elif change > 0 and oi_change > 0:
                    capital_state = "增仓上涨"
                elif change < 0 and oi_change > 0:
                    capital_state = "增仓下跌"
                elif change > 0 and oi_change < 0:
                    capital_state = "减仓上涨"
                elif change < 0 and oi_change < 0:
                    capital_state = "减仓下跌"
                else:
                    capital_state = "量仓平衡"
                item = {
                    **meta,
                    "contract_code": main.get("symbol") or row.get("symbol"),
                    "contract_name": main.get("name") or row.get("name") or meta["name"],
                    "price": price,
                    "change_pct": round(change, 3) if change is not None else None,
                    "open": number(row.get("open")), "high": high,
                    "low": low, "prev_close": prev_close,
                    "amplitude_pct": round(amplitude_pct, 3) if amplitude_pct is not None else None,
                    "volume": number(row.get("volume")), "open_interest": open_interest,
                    "open_interest_change": oi_change,
                    "open_interest_change_pct": round(oi_change_pct, 3) if oi_change_pct is not None else None,
                    "capital_state": capital_state,
                    "quote_time": row.get("ticktime"), "trade_date": row.get("tradedate"),
                    "is_main": True, "source": "新浪期货",
                }
                items.append(item)
                db.execute(
                    "INSERT INTO instruments(code,continuous,name,exchange,main_contract,updated_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(code) DO UPDATE SET main_contract=excluded.main_contract,updated_at=excluded.updated_at",
                    (meta["code"], meta["continuous"], meta["name"], meta["exchange"], item["contract_code"], observed_at),
                )
                db.execute(
                    "INSERT OR IGNORE INTO quotes(code,observed_at,contract_code,contract_name,price,change_pct,open,high,low,prev_close,volume,open_interest,source) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (meta["code"], observed_at, item["contract_code"], item["contract_name"], item["price"], item["change_pct"],
                     item["open"], item["high"], item["low"], item["prev_close"], item["volume"], item["open_interest"], "sina-akshare"),
                )
            except Exception as exc:
                errors.append(f"{meta['code']}: {exc}")
        latency = round((time.time() - started) * 1000)
        status = "ok" if len(items) == len(watchlist) else "partial" if items else "error"
        audit(db, "sina-akshare", "realtime", status, len(items), latency, "; ".join(errors)[:500] or None)
        db.commit()
        items = [enrich_item(db, item) for item in items]
        review = latest_review(db)
    min_coverage = max(1, min(6, max(1, len(watchlist) - 3)))
    if len(items) < min_coverage:
        raise RuntimeError(f"realtime coverage too low: {len(items)}/{len(watchlist)}; {'; '.join(errors)}")
    payload = {
        "ok": True, "source": "新浪期货", "generated_at": observed_at,
        "fetched_at": time.time(), "latency_ms": latency, "count": len(items),
        "expected_count": len(watchlist), "stale": False, "errors": errors,
        "iwencai_review": review, "summary": build_summary(items), "items": items,
    }
    atomic_json(LIVE_SNAPSHOT, payload)
    return payload


def fetch_daily_bars() -> dict[str, Any]:
    import akshare as ak  # pyright: ignore[reportMissingImports]

    watchlist = refresh_watchlist()
    started = time.time(); rows = 0; errors = []
    with connect() as db:
        for meta in watchlist:
            try:
                frame = ak.futures_zh_daily_sina(symbol=meta["continuous"])
                for bar in frame.tail(60).to_dict("records"):
                    db.execute(
                        "INSERT INTO daily_bars(code,trade_date,open,high,low,close,volume,open_interest,settle,source,fetched_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code,trade_date,source) DO UPDATE SET "
                        "open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,volume=excluded.volume,"
                        "open_interest=excluded.open_interest,settle=excluded.settle,fetched_at=excluded.fetched_at",
                        (meta["code"], str(bar.get("date")), number(bar.get("open")), number(bar.get("high")),
                         number(bar.get("low")), number(bar.get("close")), number(bar.get("volume")),
                         number(bar.get("hold")), number(bar.get("settle")), "sina-akshare", now_iso()),
                    )
                    rows += 1
            except Exception as exc:
                errors.append(f"{meta['code']}: {exc}")
        latency = round((time.time() - started) * 1000)
        audit(db, "sina-akshare", "daily_bars", "ok" if not errors else "partial", rows, latency, "; ".join(errors)[:500] or None)
        db.commit()
    return {"status": "ok" if rows else "error", "rows": rows, "errors": errors}


def run_iwencai_review(slot: str) -> dict[str, Any]:
    watchlist = refresh_watchlist()
    # Space-joined names can be interpreted as all contracts for just a few products.
    names = "、".join(item["name"] for item in watchlist)
    query = f"{names} 期货主力合约 最新价 涨跌幅 成交量 持仓量"
    # The provider answers the whole contract curve (130 rows for 11 products) and
    # puts every month of the first product on page one, so a limit of 20 returned
    # only CU/PS as main contracts while the rest were queued behind it
    # (2026-12-08: coverage 2/11). Ask for the full curve and keep 是否主力合约.
    command = [str(IWENCAI_WRAPPER), "hithink-futures-query", "--query", query, "--limit", "200", "--timeout", "45"]
    started = time.time(); reviewed_at = now_iso()
    deadline = time.monotonic() + 60

    def request(*, retry: bool = False) -> tuple[dict[str, Any], str | None]:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (retry and remaining < 2):
            return {}, "iWenCai review timed out"
        argv = command
        if retry:
            argv = [*command[:-1], str(min(45, int(remaining) - 1)), "--call-type", "retry"]
        try:
            proc = subprocess.run(argv, cwd=ROOT, text=True, capture_output=True, timeout=remaining)
        except subprocess.TimeoutExpired:
            return {}, "iWenCai review timed out"
        if time.monotonic() >= deadline:
            return {}, "iWenCai review timed out"
        if proc.returncode:
            return {}, (proc.stderr or proc.stdout or "iWenCai failed").strip()[:500]
        try:
            body = json.loads(proc.stdout)
        except ValueError as exc:
            return {}, str(exc)
        if not isinstance(body, dict) or body.get("success", True) is not True:
            return {}, "iWenCai returned an invalid review response"
        count = body.get("code_count")
        if count is not None and (type(count) is not int or not 0 <= count < 2**63):
            return {}, "iWenCai returned an invalid review response"
        return body, None

    # One legal empty answer is not a blackout: the provider also returns an empty
    # envelope when its backend is still warming up or rate-limits us, and the same
    # query succeeds on the next attempt (observed 2026-12-02 15:59, where a single
    # retry was not enough). Three consecutive empties mean the query itself is
    # unanswered; stop there instead of burning the shared budget.
    EMPTY_ATTEMPTS = 3
    payload: dict[str, Any] = {}
    error: str | None = None
    for _ in range(EMPTY_ATTEMPTS):
        payload, error = request(retry=payload.get("success") is True)
        if error is not None or not (payload.get("success") is True and payload.get("datas") == []
                and type(payload.get("code_count")) is int and payload["code_count"] == 0
                and type(payload.get("returned_count")) is int and payload["returned_count"] == 0
                and payload.get("has_more") is False):
            break
    if error is None and payload.get("datas") == []:
        error, payload = "iWenCai returned empty result after retries", {}
    status = "ok" if error is None else "error"
    raw_rows = payload.get("datas")
    rows = raw_rows if isinstance(raw_rows, list) else []
    expected_codes = [item["code"] for item in watchlist]
    # Only the main contract carries the price the review is about; an older
    # envelope without the flag is still treated as eligible, an explicit false
    # is not.
    eligible = [row for row in rows
                if not isinstance(row, dict) or row.get("是否主力合约") is not False]
    parsed_codes = [iwencai_product_code(row) for row in eligible]
    covered_set = {code for code in parsed_codes if code in set(expected_codes)}
    covered_codes = [code for code in expected_codes if code in covered_set]
    missing_codes = [code for code in expected_codes if code not in covered_set]
    invalid_rows = sum(code is None for code in parsed_codes)
    if status == "ok":
        if not rows:
            status = "error"; error = "iWenCai returned empty result"
        elif missing_codes:
            status = "error"; error = f"iWenCai coverage insufficient: {len(covered_codes)}/{len(expected_codes)}; missing={missing_codes}"
    with connect() as db:
        db.execute(
            "INSERT INTO iwencai_reviews(reviewed_at,review_slot,query,code_count,row_count,payload_json,status,error) VALUES(?,?,?,?,?,?,?,?)",
            (reviewed_at, slot, query, payload.get("code_count"), len(rows), json.dumps(payload, ensure_ascii=False), status, error),
        )
        audit(db, "iwencai", "scheduled_review", status, len(rows), round((time.time() - started) * 1000), error)
        db.commit()
    return {
        "status": status, "reviewed_at": reviewed_at, "slot": slot,
        "code_count": payload.get("code_count"), "rows": len(rows),
        "covered_codes": covered_codes, "missing_codes": missing_codes,
        "invalid_rows": invalid_rows, "error": error,
    }


GFEX_RECEIPT_URL = "http://www.gfex.com.cn/u/interfacesWebTdWbillWeeklyQuotes/loadList"
GFEX_RECEIPT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
GFEX_CODES = ("LC", "PS", "SI")


def fetch_gfex_warehouse_receipt(day: str) -> dict[str, dict[str, float]]:
    """Fetch GFEX daily warehouse receipts straight from the exchange endpoint.

    AkShare's ``futures_gfex_warehouse_receipt`` still expects a ``whType`` /
    ``增减`` column layout the exchange retired, so every date raises
    KeyError and the GFEX rows froze at the last good report. The exchange
    endpoint answers with per-warehouse rows (``varietyOrder`` /
    ``lastWbillQty`` / ``wbillQty`` / ``diff``) plus one ``小计`` subtotal row
    per variety; sum the warehouse rows and cross-check both totals against
    the subtotal. Missing varieties, non-numeric cells or a subtotal mismatch
    fail closed so a drifted payload is never written as zero.
    """
    request = urllib.request.Request(
        GFEX_RECEIPT_URL,
        data=urllib.parse.urlencode({"gen_date": day}).encode("utf-8"),
        headers={"User-Agent": GFEX_RECEIPT_UA},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    rows = payload.get("data") or []
    result: dict[str, dict[str, float]] = {}
    for code in GFEX_CODES:
        matching = [row for row in rows if str(row.get("varietyOrder") or "").lower() == code.lower()]
        detail = [row for row in matching if str(row.get("whAbbr") or "").strip()]
        if not detail:
            raise RuntimeError(f"gfex {day} has no warehouse rows for {code}")
        today_values = [number(row.get("wbillQty")) for row in detail]
        previous_values = [number(row.get("lastWbillQty")) for row in detail]
        if any(value is None for value in today_values) or any(value is None for value in previous_values):
            raise RuntimeError(f"gfex {day} {code} has non-numeric warehouse quantities")
        today = sum(value or 0.0 for value in today_values)
        previous = sum(value or 0.0 for value in previous_values)
        subtotal = next((row for row in matching if not str(row.get("whAbbr") or "").strip()), None)
        if subtotal is None:
            raise RuntimeError(f"gfex {day} {code} subtotal row is missing")
        subtotal_today = number(subtotal.get("wbillQty"))
        subtotal_previous = number(subtotal.get("lastWbillQty"))
        if subtotal_today is None or subtotal_previous is None:
            raise RuntimeError(f"gfex {day} {code} subtotal is non-numeric")
        if abs(subtotal_today - today) > 0.001 or abs(subtotal_previous - previous) > 0.001:
            raise RuntimeError(
                f"gfex {day} {code} subtotal mismatch: rows={today}/{previous}, subtotal={subtotal_today}/{subtotal_previous}"
            )
        result[code] = {"today": today, "previous": previous, "change": today - previous}
    return result


def store_gfex_receipts(
    db: sqlite3.Connection,
    gfex: dict[str, dict[str, float]],
    gfex_day: date,
    errors: list[str] | None = None,
) -> int:
    """Persist one GFEX report day (today's row plus the previous report row).

    Per-variety write failures are appended to ``errors`` (when given) so the
    caller keeps writing SHFE rows and the audit trail; ``errors=None`` re-raises.
    """
    stored = 0
    for code in GFEX_CODES:
        try:
            totals = gfex.get(code)
            if not totals:
                continue
            receipt = totals["today"]
            previous = totals["previous"]
            # Summing row-level 增减 is unreliable because some exchange
            # payloads contain subtotal rows. The difference of the two
            # official total columns is the stable daily change.
            change = totals["change"]
            current_date = gfex_day.isoformat()
            previous_day = gfex_day - timedelta(days=1)
            while previous_day.weekday() >= 5:
                previous_day -= timedelta(days=1)
            # The retired AkShare source is superseded by the official rows;
            # drop its rows so a date never carries two competing sources.
            db.execute("DELETE FROM warehouse_receipts WHERE code=? AND source='gfex-akshare'", (code,))
            db.execute(
                "INSERT INTO warehouse_receipts(code,trade_date,receipt,change_value,source,fetched_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(code,trade_date,source) DO UPDATE SET receipt=excluded.receipt,change_value=excluded.change_value,fetched_at=excluded.fetched_at",
                (code, current_date, receipt, change, "gfex-official", now_iso()),
            )
            db.execute(
                "INSERT INTO warehouse_receipts(code,trade_date,receipt,change_value,source,fetched_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(code,trade_date,source) DO UPDATE SET receipt=excluded.receipt,fetched_at=excluded.fetched_at",
                (code, previous_day.isoformat(), previous, None, "gfex-official", now_iso()),
            )
            stored += 1
        except Exception as exc:
            if errors is None:
                raise RuntimeError(f"gfex store {code}: {exc}") from exc
            errors.append(f"gfex store {code}: {exc}")
    return stored


def fetch_warehouse_receipts(query_date: str | None = None) -> dict[str, Any]:
    import akshare as ak  # pyright: ignore[reportMissingImports]

    started = time.time(); rows = 0; errors = []
    requested = query_date or datetime.now(CN).strftime("%Y%m%d")
    requested_day = datetime.strptime(requested, "%Y%m%d").date()
    # Both exchange wrappers default to historical dates inside AkShare.
    # Request the current trade date explicitly; otherwise each daily run
    # relabels the same old report as today and creates identical day rows.
    query_date = requested

    # GFEX publishes after market close. Walk backwards to the latest report
    # that actually contains rows, and preserve both official 今日/昨日 totals.
    gfex: dict[str, dict[str, float]] = {}
    gfex_day = requested_day
    for offset in range(8):
        candidate = requested_day - timedelta(days=offset)
        if candidate.weekday() >= 5:
            continue
        try:
            candidate_data = fetch_gfex_warehouse_receipt(candidate.strftime("%Y%m%d"))
            if candidate_data:
                gfex = candidate_data
                gfex_day = candidate
                break
        except Exception as exc:
            errors.append(f"gfex {candidate}: {exc}")

    # SHFE (上期所): AG, AU, CU, AL
    shfe: dict[str, Any] = {}
    try:
        shfe = ak.futures_shfe_warehouse_receipt(date=query_date)
    except Exception as exc:
        # SHFE's dated endpoint can lag or return an HTML shell. The no-arg
        # endpoint currently returns the latest official report.
        try:
            shfe = ak.futures_shfe_warehouse_receipt()
        except Exception as fallback_exc:
            errors.append(f"shfe: {exc}; fallback: {fallback_exc}")

    SHFE_NAME_MAP = {"白银": "AG", "铜": "CU", "铝": "AL", "黄金": "AU", "中质含硫原油": "SC"}

    with connect() as db:
        # GFEX instruments
        rows += store_gfex_receipts(db, gfex, gfex_day, errors)

        # SHFE instruments
        import pandas as pd  # pyright: ignore[reportMissingImports]

        for name, code in SHFE_NAME_MAP.items():
            try:
                frame = shfe.get(name)
                if frame is None or (hasattr(frame, "empty") and frame.empty):
                    continue
                # SHFE includes warehouse rows, regional subtotals and a final
                # total. Prefer ROWORDER=200000 to avoid double-counting.
                if "ROWORDER" in frame.columns:
                    order = pd.to_numeric(frame["ROWORDER"], errors="coerce")
                    final_total = frame[order == 200000]
                else:
                    final_total = frame.iloc[0:0]
                if not final_total.empty:
                    receipt = pd.to_numeric(final_total["WRTWGHTS"], errors="coerce").sum()
                    change = pd.to_numeric(final_total["WRTCHANGE"], errors="coerce").sum()
                else:
                    detail = frame
                    if "ROWSTATUS" in frame.columns:
                        status = pd.to_numeric(frame["ROWSTATUS"], errors="coerce")
                        detail = frame[status == 0]
                    receipt = pd.to_numeric(detail["WRTWGHTS"], errors="coerce").sum()
                    change = pd.to_numeric(detail["WRTCHANGE"], errors="coerce").sum()
                if not (receipt > 0):
                    continue
                current_date = requested_day.isoformat()
                previous_day = requested_day - timedelta(days=1)
                while previous_day.weekday() >= 5:
                    previous_day -= timedelta(days=1)
                db.execute(
                    "INSERT INTO warehouse_receipts(code,trade_date,receipt,change_value,source,fetched_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(code,trade_date,source) DO UPDATE SET receipt=excluded.receipt,change_value=excluded.change_value,fetched_at=excluded.fetched_at",
                    (code, current_date, float(receipt), float(change), "shfe-akshare", now_iso()),
                )
                db.execute(
                    "INSERT INTO warehouse_receipts(code,trade_date,receipt,change_value,source,fetched_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(code,trade_date,source) DO UPDATE SET receipt=excluded.receipt,fetched_at=excluded.fetched_at",
                    (code, previous_day.isoformat(), float(receipt - change), None, "shfe-akshare", now_iso()),
                )
                rows += 1
            except Exception as exc:
                errors.append(f"{name}: {exc}")

        audit(db, "akshare", "warehouse_receipts", "ok" if rows else "error", rows,
              round((time.time() - started) * 1000), "; ".join(errors)[:500] or None)
        db.commit()
    return {"status": "ok" if rows else "error", "rows": rows, "errors": errors}


def snapshot_with_fallback() -> dict[str, Any]:
    try:
        return fetch_realtime()
    except Exception as exc:
        payload = load_snapshot()
        if not payload:
            raise
        payload = dict(payload)
        payload.update({"ok": True, "stale": True, "warning": str(exc)[:300]})
        with connect() as db:
            payload["iwencai_review"] = latest_review(db)
        return payload
