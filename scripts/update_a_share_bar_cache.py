#!/usr/bin/env python3
"""Incrementally import A-share ETF qfq bars into SQLite."""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import io
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as session_time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = Path.home() / ".hermes" / "scripts" / "iwencai-market-query"
RAW_ROOT = ROOT / "data" / "local" / "raw" / "iwencai"
if __package__:
    from . import check_a_share_cron_gate as calendar
    from .cf_baostock_client import CFBaoStockClient, CFBaoStockError, MAX_KLINE_SYMBOLS
    from .etf_bar_cache import DEFAULT_DB, audit, connect, get_bars, upsert_bars, upsert_instruments, utc_now, verified_window
    from .formal_etf_pool import ALL_NEW_MEMBERS, LATEST_POOL_SIZE, MINIMUM_MODEL_BARS, KRONOS_MINIMUM_HISTORY, KRONOS_LOOKBACK, SECOND_ADDITIONS, THIRD_ADDITIONS, TENCENT_NO_EXRIGHTS_CODES, formal_rows_at, iso_day, require_pool_rows
else:
    import check_a_share_cron_gate as calendar
    from cf_baostock_client import CFBaoStockClient, CFBaoStockError, MAX_KLINE_SYMBOLS
    from etf_bar_cache import DEFAULT_DB, audit, connect, get_bars, upsert_bars, upsert_instruments, utc_now, verified_window
    from formal_etf_pool import ALL_NEW_MEMBERS, LATEST_POOL_SIZE, MINIMUM_MODEL_BARS, KRONOS_MINIMUM_HISTORY, KRONOS_LOOKBACK, SECOND_ADDITIONS, THIRD_ADDITIONS, TENCENT_NO_EXRIGHTS_CODES, formal_rows_at, iso_day, require_pool_rows

FIELD_RE = re.compile(r"^(?:基金@)?(开盘价|最高价|最低价|收盘价|成交量|成交额)(?:(?:_|:)前复权)?\[(\d{8})\]$")
FIELD_MAP = {"开盘价": "open", "最高价": "high", "最低价": "low", "收盘价": "close", "成交量": "volume", "成交额": "amount"}
CN = ZoneInfo("Asia/Shanghai")
FINAL_CLOSE_TIME = session_time(15, 15)
STOCK_API_PACKAGE = "stock-api@2.7.3"
CF_BAR_FIELDS = "date,open,high,low,close,volume,amount,tradestatus"
CF_BAOSTOCK_ENV = Path("/root/.hermes/credentials/baostock-edge.env")
CF_CREDENTIAL_KEYS = ("CF_BAOSTOCK_BASE_URL", "CF_BAOSTOCK_TOKEN")
# BaoStock's own socket has no timeout, so a stuck upstream read would block
# forever and burn the whole nightly stage budget. Keep it finite.
LOCAL_BAOSTOCK_SOCKET_TIMEOUT = 30.0
# The completeness test compares a symbol's stored bars against the trading
# calendar the cache itself records. That calendar is only meaningful while
# it is fresh; a calendar that stopped days ago would exempt the very
# thin-cache symbols the nightly backfill exists to repair.
MAX_CALENDAR_STALENESS_DAYS = 7
# The CF gateway rejects a row whose numeric field is empty, and BaoStock
# reports an empty `turn` on a symbol's very first trading day. `turn` is not
# persisted in daily_bars, so the cache does not need it from the gateway.


def load_cf_credentials(path: Path = CF_BAOSTOCK_ENV) -> bool:
    """Export the CF BaoStock credentials the edge gateway depends on.

    The nightly cache stage runs with a bare environment, so without this the
    edge gateway is unreachable and every backfill falls through to the local
    BaoStock client, whose socket has no timeout.

    ``CF_BAOSTOCK_DISABLE_CREDENTIAL_FILE`` keeps host credentials out of unit
    tests, which must never reach a real provider through this helper.
    """
    if os.environ.get(CF_CREDENTIAL_KEYS[0]) and os.environ.get(CF_CREDENTIAL_KEYS[1]):
        return True
    if os.environ.get("CF_BAOSTOCK_DISABLE_CREDENTIAL_FILE") == "1":
        return False
    if not path.exists():
        return False
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.removeprefix("export ").split("=", 1)
            key = key.strip()
            if key in CF_CREDENTIAL_KEYS:
                os.environ[key] = value.strip().strip('"').strip("'")
    except OSError:
        return False
    return bool(os.environ.get(CF_CREDENTIAL_KEYS[0]) and os.environ.get(CF_CREDENTIAL_KEYS[1]))


def valid_ohlc(bar: dict[str, Any]) -> bool:
    try:
        open_, high, low, close = (float(bar[field]) for field in ("open", "high", "low", "close"))
    except (KeyError, TypeError, ValueError):
        return False
    return (
        all(math.isfinite(value) and value > 0 for value in (open_, high, low, close))
        and high >= max(open_, close)
        and low <= min(open_, close)
    )


def load_universe() -> list[dict[str, str]]:
    payload = json.loads((ROOT / "data/etf-universe.json").read_text(encoding="utf-8"))
    return [item for item in payload["items"] if item.get("tier") == "formal"]


def query_batch(items: list[dict[str, str]], days: int, timeout: int = 60) -> dict[str, Any]:
    query = iwencai_history_query(items, days)
    proc = subprocess.run(
        [str(WRAPPER), "--query", query, "--limit", str(max(10, len(items) + 2)), "--timeout", "45"],
        text=True, capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "iWenCai failed")[:500])
    payload = json.loads(proc.stdout)
    if not payload.get("success", True):
        raise RuntimeError(str(payload.get("message") or payload.get("error") or "iWenCai failed"))
    return payload


def iwencai_history_query(items: list[dict[str, str]], days: int) -> str:
    codes = " ".join(x["code"] for x in items)
    return f"{codes}近{days}日每天的前复权开盘价最高价最低价收盘价成交量成交额"


def parse_payload(payload: dict[str, Any], item_map: dict[str, dict[str, str]]) -> tuple[list[dict[str, Any]], set[str]]:
    now = datetime.now(CN)
    today = now.date().isoformat()
    current_is_final = now.hour > 15 or (now.hour == 15 and now.minute >= 15)
    bars_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    symbols: set[str] = set()
    for record in payload.get("datas") or []:
        raw_code = str(record.get("基金代码") or record.get("股票代码") or "")
        symbol = raw_code.split(".")[0]
        item = item_map.get(symbol)
        if not item or symbol in ALL_NEW_MEMBERS:
            continue
        symbols.add(symbol)
        market = item["market"]
        for key, value in record.items():
            match = FIELD_RE.match(str(key))
            if not match:
                continue
            field_cn, raw_date = match.groups()
            observed = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            try:
                numeric = float(str(value).replace(",", ""))
            except (TypeError, ValueError):
                continue
            bar = bars_by_key.setdefault((symbol, observed), {
                "market": market, "symbol": symbol, "trade_date": observed,
                "adjustment": "qfq", "source": "iwencai",
                "is_final": observed < today or (observed == today and current_is_final),
            })
            bar[FIELD_MAP[field_cn]] = numeric
    bars = [x for x in bars_by_key.values() if valid_ohlc(x)]
    symbols = {x["symbol"] for x in bars}
    return bars, symbols


def parse_stock_api_rows(payload: Any, item: dict[str, str], now: datetime | None = None, source: str = "stock-api") -> list[dict[str, Any]]:
    current = now or datetime.now(CN)
    today = current.date().isoformat()
    current_is_final = current.hour > 15 or (current.hour == 15 and current.minute >= 15)
    rows = payload if isinstance(payload, list) else (payload.get("klines") or payload.get("data") or payload.get("rows") or [])
    parsed: list[dict[str, Any]] = []
    for row in rows:
        observed = str(row.get("date") or "")[:10]
        if item["code"] in ALL_NEW_MEMBERS and (not iso_day(row.get("date")) or observed > today):
            continue
        if item["code"] in ALL_NEW_MEMBERS and any(type(row.get(k)) is bool for k in ("open", "high", "low", "close")):
            continue
        try:
            close = float(row.get("close"))
        except (TypeError, ValueError):
            continue
        if not observed or not math.isfinite(close):
            continue
        bar = {
            "market": item["market"], "symbol": item["code"], "trade_date": observed,
            "close": close, "adjustment": "qfq", "source": source,
            "is_final": observed < today or (observed == today and current_is_final),
        }
        for field in ("open", "high", "low", "volume", "amount"):
            try:
                value = float(row.get(field))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                bar[field] = value
        if valid_ohlc(bar):
            parsed.append(bar)
    return parsed


def parse_explicit_iwencai_qfq(payload: dict[str, Any], item: dict[str, str]) -> list[dict[str, Any]]:
    """Admit only identity-bound bars whose four prices are explicitly qfq."""
    records = payload.get("datas")
    if (item.get("code") not in ALL_NEW_MEMBERS or ALL_NEW_MEMBERS[item["code"]][0] != item.get("market")
            or payload.get("success") is not True or payload.get("has_more") is not False
            or not isinstance(records, list) or len(records) != 1
            or not isinstance(records[0], dict) or records[0].get("基金代码") != cf_symbol(item)):
        raise ValueError("iWenCai qfq response identity or coverage differs from request")
    raw = records[0]
    prefix = "收盘价_前复权["
    price_keys = ("开盘价", "最高价", "最低价", "收盘价")
    rows = []
    for key in raw:
        if not re.fullmatch(r"收盘价_前复权\[[0-9]{8}\]", key):
            continue
        ymd = key[len(prefix):-1]
        day = iso_day(f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}")
        values = [raw.get(f"{label}_前复权[{ymd}]") for label in price_keys]
        if day is None or any(type(value) not in (int, float, str) for value in values):
            raise ValueError("iWenCai qfq bar lacks valid explicitly adjusted prices")
        row = dict(zip(("open", "high", "low", "close"), values), date=day)
        for key, label in (("volume", "成交量"), ("amount", "成交额")):
            value = raw.get(f"{label}[{ymd}]")
            if type(value) in (int, float, str):
                row[key] = value
        rows.append(row)
    parsed = parse_stock_api_rows(rows, item, source="iwencai-explicit-qfq")
    if not parsed or len(parsed) != len(rows):
        raise ValueError("iWenCai qfq response lacks valid explicit bars")
    return sorted(parsed, key=lambda row: row["trade_date"])


def parse_iwencai_qfq_batch(payload: dict[str, Any], items: list[dict[str, str]], count: int,
                            *, selected_code: str | None = None) -> dict[str, list[dict[str, Any]]]:
    requested = {cf_symbol(item): item for item in items}
    records = payload.get("datas")
    if (payload.get("query") != iwencai_history_query(items, count)
            or payload.get("success") is not True or payload.get("has_more") is not False
            or not isinstance(records, list) or len(records) != len(requested)
            or any(not isinstance(row, dict) for row in records)):
        raise ValueError("iWenCai qfq batch has incomplete or mismatched request evidence")
    returned = {row.get("基金代码"): row for row in records if isinstance(row.get("基金代码"), str)}
    if returned.keys() != requested.keys():
        raise ValueError("iWenCai qfq batch member identities differ from request")
    # Batch identity is checked for every row, but only the requested output
    # member is consumed. A companion may have a different adjustment defect.
    selected = {symbol: item for symbol, item in requested.items()
                if selected_code is None or item["code"] == selected_code}
    if not selected:
        raise ValueError("iWenCai qfq selected member is outside the request")
    return {item["code"]: parse_explicit_iwencai_qfq({**payload, "datas": [returned[symbol]]}, item)
            for symbol, item in selected.items()}


def fetch_intake_iwencai(item: dict[str, str], count: int) -> list[dict[str, Any]]:
    # These ordered cohorts were observed to return explicit OHLC fields.
    if item["code"] in THIRD_ADDITIONS:
        codes = (item["code"],)
    else:
        codes = ("159663", "159723", "515170", "563230") if item["code"] in SECOND_ADDITIONS else ("159949", "588200")
    items = [{"code": code, "market": ALL_NEW_MEMBERS[code][0]} for code in codes]
    return parse_iwencai_qfq_batch(query_batch(items, count), items, count, selected_code=item["code"])[item["code"]]


WAF_STATUSES = frozenset({401, 403, 405, 429, 501})
WAF_MARKER = "waf.tencent.com/501page.html"
_TENCENT_LOCK = threading.Lock()
_TENCENT_BLOCKED_HOSTS: set[str] = set()


def fetch_tencent_history(item: dict[str, str], count: int) -> list[dict[str, Any]]:
    symbol = ("sh" if item["market"] == "XSHG" else "sz") + item["code"]
    last_error: Exception | None = None
    parsed_empty = False
    strict = item["code"] in ALL_NEW_MEMBERS
    # `web.ifzq.gtimg.cn` 间歇性返 HTTP 501（WAF），`ifzq.gtimg.cn` 同一时刻正常。
    for host in ("ifzq.gtimg.cn", "web.ifzq.gtimg.cn"):
        with _TENCENT_LOCK:
            if host in _TENCENT_BLOCKED_HOSTS:
                last_error = RuntimeError(f"{symbol}: {host} disabled after WAF block")
                continue
        url = f"https://{host}/appstock/app/fqkline/get?param={symbol},day,,,{count},qfq"
        for attempt in range(3):
            try:
                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"},
                )
                with urllib.request.urlopen(request, timeout=30) as response:
                    body = response.read()
                    if strict and response.geturl() != url:
                        raise RuntimeError(f"{symbol}: Tencent qfqday response URL differs from request")
                if WAF_MARKER.encode() in body:
                    with _TENCENT_LOCK:
                        _TENCENT_BLOCKED_HOSTS.add(host)
                    last_error = RuntimeError(f"{symbol}: {host} returned Tencent WAF redirect")
                    break
                payload = json.loads(body.decode("utf-8"))
                if strict and (not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0):
                    raise RuntimeError(f"{symbol}: Tencent qfqday response status invalid")
                data = payload.get("data") or {}
                if not data or data == "":
                    if attempt < 2:
                        time.sleep(1 * (attempt + 1))
                        continue
                    parsed_empty = True
                    break
                node = data.get(symbol) or {}
                if strict and set(data) != {symbol}:
                    raise RuntimeError(f"{symbol}: Tencent qfqday response identity differs from request")
                raw_rows = node.get("qfqday")
                if strict and (not isinstance(raw_rows, list) or not raw_rows):
                    last_error = RuntimeError(f"{symbol}: Tencent returned no qfqday evidence")
                    break
                raw_rows = raw_rows or node.get("day") or []
                normalized = [{"date": row[0], "open": row[1], "close": row[2], "high": row[3], "low": row[4], "volume": row[5]}
                              for row in raw_rows if isinstance(row, list) and len(row) >= 6]
                return parse_stock_api_rows(normalized, item, source="tencent-qfqday" if strict else "tencent")
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in WAF_STATUSES:
                    with _TENCENT_LOCK:
                        _TENCENT_BLOCKED_HOSTS.add(host)
                    break
                if attempt < 2:
                    time.sleep(1 * (attempt + 1))
            except Exception as exc:  # noqa: BLE001 - host fallback below
                last_error = exc
                if attempt < 2:
                    time.sleep(1 * (attempt + 1))
    if parsed_empty and item["code"] not in ALL_NEW_MEMBERS:
        # 业务级空响应 = 该标的当前无 K 线，不是传输故障；保持调用方原有的空列表语义。
        return []
    if last_error:
        raise last_error
    return []


class _DeterministicSourceError(RuntimeError):
    """The source answered with invalid content; retrying the same request cannot change the answer."""


def fetch_tencent_newfq_history(item: dict[str, str], count: int) -> list[dict[str, Any]]:
    """Tencent newfqkline/get for codes in TENCENT_NO_EXRIGHTS_CODES.

    An explicit `qfqday` key is taken as adjusted. A plain `day` key is accepted only for
    admitted codes, on the observed basis that Tencent returned no adjusted series for them.
    Corporate-action coverage is not independently verified (see docs/etf-pool-data-cutover.md).
    """
    code, market = item["code"], item["market"]
    if code not in TENCENT_NO_EXRIGHTS_CODES or ALL_NEW_MEMBERS.get(code, (None,))[0] != market:
        raise ValueError(f"Tencent newfqkline route is not admitted for {code}.{market}")
    symbol = ("sh" if market == "XSHG" else "sz") + code
    last_error: Exception | None = None
    # web.ifzq.gtimg.cn is tried first; ifzq.gtimg.cn is the fallback host, as in the legacy route.
    for host in ("web.ifzq.gtimg.cn", "ifzq.gtimg.cn"):
        with _TENCENT_LOCK:
            if host in _TENCENT_BLOCKED_HOSTS:
                last_error = RuntimeError(f"{symbol}: {host} disabled after WAF block")
                continue
        url = f"https://{host}/appstock/app/newfqkline/get?param={symbol},day,,,{count},qfq"
        for attempt in range(3):
            try:
                # Referer gu.qq.com is the one observed to serve newfqkline for these codes.
                request = urllib.request.Request(
                    url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                )
                with urllib.request.urlopen(request, timeout=30) as response:
                    body = response.read()
                    if response.geturl() != url:
                        raise _DeterministicSourceError(f"{symbol}: Tencent newfqkline response URL differs from request")
                if WAF_MARKER.encode() in body:
                    with _TENCENT_LOCK:
                        _TENCENT_BLOCKED_HOSTS.add(host)
                    last_error = RuntimeError(f"{symbol}: {host} returned Tencent WAF redirect")
                    break
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0:
                    raise _DeterministicSourceError(f"{symbol}: Tencent newfqkline response status invalid")
                data = payload.get("data")
                if not isinstance(data, dict) or set(data) != {symbol}:
                    raise _DeterministicSourceError(f"{symbol}: Tencent newfqkline response identity differs from request")
                node = data[symbol] or {}
                if isinstance(node.get("qfqday"), list):
                    raw_rows, source = node["qfqday"], "tencent-qfqday"
                elif isinstance(node.get("day"), list):
                    raw_rows, source = node["day"], "tencent-day-no-exrights"
                else:
                    raise _DeterministicSourceError(f"{symbol}: Tencent newfqkline returned neither qfqday nor day")
                normalized = [{"date": row[0], "open": row[1], "close": row[2], "high": row[3], "low": row[4],
                               "volume": row[5]}
                              for row in raw_rows if isinstance(row, list) and len(row) >= 6]
                if not normalized:
                    raise _DeterministicSourceError(f"{symbol}: Tencent newfqkline returned no bars")
                rows = parse_stock_api_rows(normalized, item, source=source)
                if not rows:
                    raise _DeterministicSourceError(f"{symbol}: Tencent newfqkline bars failed validation")
                return rows
            except _DeterministicSourceError:
                raise
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in WAF_STATUSES:
                    with _TENCENT_LOCK:
                        _TENCENT_BLOCKED_HOSTS.add(host)
                    break
                if attempt < 2:
                    time.sleep(1 * (attempt + 1))
            except Exception as exc:  # noqa: BLE001 - transient transport errors fall through to host fallback
                last_error = exc
                if attempt < 2:
                    time.sleep(1 * (attempt + 1))
    if last_error:
        raise last_error
    raise RuntimeError(f"{symbol}: Tencent newfqkline unavailable")


def fetch_eastmoney_history(item: dict[str, str], count: int, *, end: str | None = None) -> list[dict[str, Any]]:
    """Verified Eastmoney fqt=1 route, admitted only for 159949.SZ."""
    if (item["code"], item["market"]) != ("159949", "XSHE"):
        raise ValueError("Eastmoney qfq fallback is scoped to 159949.SZ")
    end = end or datetime.now(CN).date().isoformat()
    start = (date.fromisoformat(end) - timedelta(days=max(count * 2, count + 24))).isoformat()
    query = urlencode(dict(secid="0.159949", klt=101, fqt=1, beg=start.replace("-", ""),
                           end=end.replace("-", ""), lmt=count, fields1="f1,f2,f3,f4,f5,f6",
                           fields2="f51,f52,f53,f54,f55,f56", ut="7eea3edcaed734bea9cbfc24409ed989"))
    url = f"https://push2his.eastmoney.com/api/qt/stock/kline/get?{query}"
    request = urllib.request.Request(url, headers={"Referer": "https://quote.eastmoney.com/",
                                                   "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=15) as response:
        if response.geturl() != url:
            raise RuntimeError("Eastmoney qfq response URL differs from request")
        payload = json.loads(response.read())
    node = payload.get("data") or {}
    raw = node.get("klines")
    if payload.get("rc") != 0 or node.get("code") != "159949" or node.get("market") != 0 or not isinstance(raw, list):
        raise RuntimeError("Eastmoney qfq response lacks 159949.SZ history")
    rows = []
    previous = ""
    for line in raw:
        day, open_, close, high, low, volume = line.split(",")
        if not iso_day(day) or not start <= day <= end or day <= previous:
            raise RuntimeError("Eastmoney qfq response has invalid history dates")
        previous = day
        rows.append(dict(date=day, open=open_, close=close, high=high, low=low, volume=volume))
    return parse_stock_api_rows(rows[-count:], item, source="eastmoney-qfq")


def fetch_baostock_history(item: dict[str, Any], count: int) -> list[dict[str, Any]]:
    """Fetch qfq history from a local BaoStock installation."""
    import baostock as bs  # type: ignore[import-not-found]

    market_code = "sh." + item["code"] if item["market"] == "XSHG" else "sz." + item["code"]
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        login = bs.login()
        if getattr(login, "error_code", "1") != "0":
            raise RuntimeError(f"BaoStock login failed: {getattr(login, 'error_msg', 'unknown error')}")
        try:
            _apply_local_baostock_socket_timeout(bs)
            rs = bs.query_history_k_data_plus(
                market_code,
                "date,code,open,high,low,close,volume,amount,adjustflag",
                start_date=(datetime.now(CN) - timedelta(days=count * 2)).strftime("%Y-%m-%d"),
                end_date="2099-12-31", frequency="d", adjustflag="2",
            )
            rows = []
            while getattr(rs, "error_code", "1") == "0" and rs.next():
                rows.append(rs.get_row_data())
            if getattr(rs, "error_code", "1") != "0":
                return []
            if any(len(row) != 9 or row[1] != market_code or row[8] != "2" for row in rows):
                raise RuntimeError(f"{market_code}: BaoStock response lacks adjustflag=2 evidence")
            normalized = [
                {"date": row[0], "open": row[2], "high": row[3], "low": row[4],
                 "close": row[5], "volume": row[6], "amount": row[7]}
                for row in rows if row[0] and row[5] != ""
            ]
            source = "local-baostock-flag2" if item["code"] in ALL_NEW_MEMBERS else "local-baostock"
            return parse_stock_api_rows(normalized, item, source=source)
        finally:
            bs.logout()


def _apply_local_baostock_socket_timeout(bs: Any) -> None:
    """Give the local BaoStock socket a finite timeout.

    BaoStock opens its socket without a timeout, so a stalled upstream read
    blocks forever. In the nightly chain that consumes the entire stage
    budget and fails the whole publish. Bound it and let the caller observe a
    normal timeout error instead.
    """
    context_module = sys.modules.get("baostock.common.context")
    if context_module is None:
        try:
            from baostock.common import context as context_module
        except ImportError:
            return
    socket_obj = getattr(context_module, "default_socket", None)
    if socket_obj is None:
        return
    setter = getattr(socket_obj, "settimeout", None)
    if not callable(setter):
        return
    try:
        setter(LOCAL_BAOSTOCK_SOCKET_TIMEOUT)
    except OSError:
        pass


def cf_symbol(item: dict[str, str]) -> str:
    suffix = "SH" if item["market"] == "XSHG" else "SZ"
    return f"{item['code']}.{suffix}"


def _cf_date_range(count: int, end: datetime) -> tuple[str, str]:
    if count < 1:
        raise ValueError("history count must be positive")
    return (end.date() - timedelta(days=count * 2)).isoformat(), end.date().isoformat()


def first_known_trading_day(db: sqlite3.Connection, items: list[dict[str, Any]]) -> str | None:
    """Earliest qfq trading day already stored for the given symbols."""
    codes = [str(item["code"]) for item in items]
    if not codes:
        return None
    placeholders = ",".join("?" for _ in codes)
    row = db.execute(
        f"SELECT min(trade_date) FROM daily_bars WHERE adjustment='qfq' AND is_final=1 "
        f"AND symbol IN ({placeholders})",
        tuple(codes),
    ).fetchone()
    if not row or not row[0]:
        return None
    return str(row[0])


def first_known_bar_day(db: sqlite3.Connection, items: list[dict[str, Any]]) -> str | None:
    """Earliest stored bar of any adjustment for the given symbols.

    This approximates the listing date: a symbol whose whole recorded history
    starts recently cannot possibly have the long history the backfill
    minimum demands.
    """
    codes = [str(item["code"]) for item in items]
    if not codes:
        return None
    placeholders = ",".join("?" for _ in codes)
    row = db.execute(
        f"SELECT min(trade_date) FROM daily_bars WHERE symbol IN ({placeholders})",
        tuple(codes),
    ).fetchone()
    if not row or not row[0]:
        return None
    return str(row[0])


def _cf_date_range_for(
    count: int, end: datetime, *, db: sqlite3.Connection | None = None,
    items: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Resolve the CF request window without reaching before the listing date.

    The edge gateway rejects (502) any window that starts before a symbol
    listed, so a blind ``count * 2`` look-back makes every newly listed symbol
    fail its first CF window and fall back to the local BaoStock client.
    Clamp the window to the first day the symbol actually traded.
    """
    start, end_date = _cf_date_range(count, end)
    if db is None or not items:
        return start, end_date
    try:
        first_day = first_known_trading_day(db, items)
    except sqlite3.Error:
        return start, end_date
    if not first_day:
        return start, end_date
    if first_day > start:
        return first_day, end_date
    return start, end_date


def _map_cf_rows(
    rows_by_symbol: dict[str, list[dict[str, Any]]], items: list[dict[str, str]], now: datetime,
) -> dict[str, list[dict[str, Any]]]:
    items_by_symbol = {cf_symbol(item): item for item in items}
    if set(rows_by_symbol) != set(items_by_symbol):
        raise CFBaoStockError("CF BaoStock qfq response is partial")
    parsed = {item["code"]: [] for item in items}
    today = now.date().isoformat()
    current_is_final = now.hour > 15 or (now.hour == 15 and now.minute >= 15)
    for symbol, rows in rows_by_symbol.items():
        item = items_by_symbol[symbol]
        strict = item["code"] in ALL_NEW_MEMBERS
        for row in rows:
            flag = row.get("adjustflag")
            if (strict or "adjustflag" in row) and str(flag) != "2":
                raise CFBaoStockError(f"{symbol}: CF BaoStock response lacks adjustflag=2 evidence")
            observed = str(row.get("date") or "")
            try:
                datetime.strptime(observed, "%Y-%m-%d")
            except ValueError as exc:
                raise CFBaoStockError(f"CF BaoStock invalid row for {item['code']}") from exc
            status = str(row.get("tradestatus") or "")
            if status not in ("0", "1"):
                raise CFBaoStockError(f"CF BaoStock invalid row for {item['code']}")
            if status == "0":
                continue
            numeric: dict[str, float] = {}
            try:
                for field in ("open", "high", "low", "close", "volume", "amount"):
                    numeric[field] = float(row[field])
            except (KeyError, TypeError, ValueError) as exc:
                raise CFBaoStockError(f"CF BaoStock invalid row for {item['code']}") from exc
            if (
                not all(math.isfinite(value) for value in numeric.values())
                or any(numeric[field] <= 0 for field in ("open", "high", "low", "close"))
                or any(numeric[field] < 0 for field in ("volume", "amount"))
                or numeric["high"] < max(numeric["open"], numeric["close"])
                or numeric["low"] > min(numeric["open"], numeric["close"])
            ):
                raise CFBaoStockError(f"CF BaoStock invalid row for {item['code']}")
            parsed[item["code"]].append({
                "market": item["market"], "symbol": item["code"], "trade_date": observed,
                **numeric, "tradestatus": status, "adjustment": "qfq",
                "source": "cf-baostock-flag2" if strict else "cf-baostock",
                "is_final": observed < today or (observed == today and current_is_final),
            })
    return parsed


def fetch_cf_baostock_batch(
    items: list[dict[str, Any]], count: int, *, client: CFBaoStockClient | None = None,
    now: datetime | None = None, db: sqlite3.Connection | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if not items or len(items) > MAX_KLINE_SYMBOLS:
        raise ValueError(f"CF BaoStock batch requires 1 to at most {MAX_KLINE_SYMBOLS} symbols")
    current = now or datetime.now(CN)
    gateway = client or CFBaoStockClient.from_env()
    symbols = [cf_symbol(item) for item in items]
    fields = [str(field) for field in CF_BAR_FIELDS.split(",")]
    if any(item["code"] in ALL_NEW_MEMBERS for item in items):
        fields.append("adjustflag")
    start, end = _cf_date_range_for(count, current, db=db, items=items)
    rows_by_symbol = gateway.klines(symbols, start, end, fields=fields)
    return _map_cf_rows(rows_by_symbol, items, current)


def fetch_cf_baostock_history(
    item: dict[str, str], count: int, *, client: CFBaoStockClient | None = None,
) -> list[dict[str, Any]]:
    return fetch_cf_baostock_batch([item], count, client=client)[item["code"]]


def fetch_cf_baostock_backfill(
    items: list[dict[str, Any]], count: int, *, client: CFBaoStockClient | None = None,
    db: sqlite3.Connection | None = None,
) -> tuple[list[dict[str, Any]], set[str], list[str]]:
    gateway = client or CFBaoStockClient.from_env()
    bars: list[dict[str, Any]] = []
    succeeded: set[str] = set()
    errors: list[str] = []
    failed_batches: list[list[dict[str, Any]]] = []
    legacy = [item for item in items if item["code"] not in ALL_NEW_MEMBERS]
    batches = [legacy[start:start + MAX_KLINE_SYMBOLS] for start in range(0, len(legacy), MAX_KLINE_SYMBOLS)]
    batches.extend([item] for item in items if item["code"] in ALL_NEW_MEMBERS)
    for index, batch in enumerate(batches, 1):
        try:
            result = fetch_cf_baostock_batch(batch, count, client=gateway, db=db)
            for item in batch:
                rows = result[item["code"]]
                if rows:
                    bars.extend(rows)
                    succeeded.add(item["code"])
        except Exception as exc:
            errors.append(f"batch {index}: {type(exc).__name__}: {exc}")
            failed_batches.append(batch)
    for batch in failed_batches:
        for item in batch:
            try:
                rows = fetch_cf_baostock_batch([item], count, client=gateway, db=db)[item["code"]]
                if rows:
                    bars.extend(rows)
                    succeeded.add(item["code"])
            except Exception as exc:
                errors.append(f"singleton {item['code']}: {type(exc).__name__}: {exc}")
    return bars, succeeded, errors


def fetch_baostock_backfill(
    items: list[dict[str, Any]], count: int, *, client: CFBaoStockClient | None = None,
    workers: int = 4, db: sqlite3.Connection | None = None,
) -> tuple[list[dict[str, Any]], set[str], list[str]]:
    """Backfill through CF first, then repair every unresolved symbol locally."""
    legacy = [item for item in items if item["code"] not in ALL_NEW_MEMBERS]
    try:
        bars, succeeded, errors = fetch_cf_baostock_backfill(legacy, count, client=client, db=db) if legacy else ([], set(), [])
        bars = list(bars)
        succeeded = set(succeeded)
        errors = list(errors)
    except Exception as exc:
        bars, succeeded = [], set()
        errors = [f"CF BaoStock setup: {type(exc).__name__}: {exc}"]

    unresolved = [item for item in items if item["code"] not in succeeded]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        def repair(item):
            if item["code"] in ALL_NEW_MEMBERS:
                return fetch_verified_history(item, MINIMUM_MODEL_BARS, request_count=max(count, MINIMUM_MODEL_BARS), client=client)[0]
            return fetch_baostock_history(item, count)

        futures = {executor.submit(repair, item): item for item in unresolved}
        for future in concurrent.futures.as_completed(futures):
            item = futures[future]
            try:
                rows = future.result()
                if rows:
                    bars.extend(rows)
                    succeeded.add(item["code"])
                else:
                    errors.append(f"local {item['code']}: no history rows")
            except Exception as exc:
                errors.append(f"local {item['code']}: {type(exc).__name__}: {exc}")
    return bars, succeeded, errors


def fetch_primary_history(item: dict[str, str], count: int, *, end: str | None = None) -> tuple[list[dict[str, Any]], str]:
    if item["code"] in ALL_NEW_MEMBERS:
        return fetch_verified_history(item, MINIMUM_MODEL_BARS, end=end, request_count=max(count + 1, MINIMUM_MODEL_BARS + 1))
    try:
        rows = fetch_tencent_history(item, count)
        if rows:
            return rows, "tencent"
    except Exception:
        pass
    try:
        rows = fetch_cf_baostock_history(item, count)
        if rows:
            return rows, "cf-baostock"
    except Exception:
        pass
    rows = fetch_baostock_history(item, count)
    return rows, "local-baostock"


def fetch_verified_history(item: dict[str, str], count: int, *, end: str | None = None,
                           request_count: int | None = None, client: CFBaoStockClient | None = None) -> tuple[list[dict[str, Any]], str]:
    """New-member source chain. Require an adequate single-provider series."""
    errors = []
    window = request_count or count
    providers = [("Tencent qfqday", lambda: fetch_tencent_history(item, window))]
    if item["code"] in ALL_NEW_MEMBERS:
        # Captured iWenCai cohorts have different proven lookbacks. The strict
        # selector still requires the requested model minimum and exact end.
        iwencai_window = min(window, 120 if item["code"] in SECOND_ADDITIONS else 260)
        providers.append(("iWenCai explicit qfq", lambda: fetch_intake_iwencai(item, iwencai_window)))
    if item["code"] in TENCENT_NO_EXRIGHTS_CODES:
        providers.append(("Tencent newfqkline", lambda: fetch_tencent_newfq_history(item, window)))
    if item["code"] == "159949":
        providers.append(("Eastmoney fqt=1", lambda: fetch_eastmoney_history(item, window, end=end)))
    providers.extend([("CF BaoStock", lambda: fetch_cf_baostock_history(item, window, client=client)),
                      ("local BaoStock", lambda: fetch_baostock_history(item, window))])
    for name, fetch in providers:
        try:
            rows = verified_window(fetch(), item["market"], item["code"], cutoff=end,
                                   exact_end=end is not None, limit=window, minimum=count)
            if rows:
                return rows, rows[-1]["source"]
            errors.append(f"{name}: need {count} eligible bars ending {end or 'latest'}")
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError(f"{item['code']} verified qfq unavailable: {'; '.join(errors)}")


def summarize_source_coverage(bars: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    seen: set[str] = set()
    for bar in reversed(bars):
        sym = bar.get("symbol", "")
        src = bar.get("source", "")
        if sym and src and sym not in seen:
            counts[src] = counts.get(src, 0) + 1
            seen.add(sym)
    return counts


def fetch_stock_api_history(item: dict[str, str], count: int) -> list[dict[str, Any]]:
    if item["code"] in ALL_NEW_MEMBERS:
        return fetch_verified_history(item, count)[0]
    market_code = ("SH" if item["market"] == "XSHG" else "SZ") + item["code"]
    command = ["npx", "-y", STOCK_API_PACKAGE, "get-klines", market_code,
               "--period", "day", "--count", str(count), "--adjust", "qfq", "--source", "tencent"]
    proc = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError((proc.stderr or proc.stdout or "stock-api failed")[-500:])
    rows = parse_stock_api_rows(json.loads(proc.stdout), item)
    return rows or fetch_tencent_history(item, count)


def symbols_needing_backfill(
    db: sqlite3.Connection, universe: list[dict[str, Any]], minimum: int,
    today: str | None = None,
) -> list[dict[str, Any]]:
    """Select symbols whose stored history is shorter than the minimum.

    A symbol listed after the minimum-history window can never satisfy that
    minimum (560710 listed 2026-02-06 and can reach at most ~166 trading
    days against a 260-bar minimum). Selecting it every night re-enters the
    backfill branch forever, which is what pushed the nightly chain into its
    480s timeout.

    Completeness is judged against the trading calendar the cache itself
    records: the set of distinct qfq trading days present in the database. A
    symbol is exempt only when it holds a bar for EVERY trading day on or
    after its first stored day. That is an exact test of "this symbol's
    history is complete for every day it has existed" — it cannot be
    satisfied by a long-listed symbol whose cache is merely thin, and it
    does not depend on an assumed trading-day density.
    """
    counts = {row[0]: int(row[1]) for row in db.execute(
        "SELECT symbol,count(distinct trade_date) FROM daily_bars WHERE adjustment='qfq' AND is_final=1 GROUP BY symbol"
    )}
    strict_short = []
    for item in universe:
        if item["code"] not in ALL_NEW_MEMBERS:
            continue
        try:
            enough = bool(get_bars(db, item["market"], item["code"], limit=minimum, as_of=today, minimum=minimum))
        except ValueError:
            enough = False
        if not enough:
            strict_short.append(item)
    short = [item for item in universe if item["code"] not in ALL_NEW_MEMBERS and counts.get(item["code"], 0) < minimum]
    if not short or not today:
        return short + strict_short
    try:
        reference = datetime.fromisoformat(str(today)).date()
    except ValueError:
        return short + strict_short
    calendar = trading_calendar(db)
    if not calendar:
        return short + strict_short
    # The calendar is the union of the trading days the cache knows about. It
    # can only judge completeness while it is fresh: a stale calendar would
    # make every symbol look "complete" against a window that stopped weeks
    # ago, which silently exempts exactly the thin-cache symbols we need to
    # repair. When the calendar is stale we fall back to the rigorous bound
    # below, which needs no calendar at all.
    calendar_is_fresh = (reference - calendar[-1]).days <= MAX_CALENDAR_STALENESS_DAYS
    first_days = {row[0]: row[1] for row in db.execute(
        "SELECT symbol,min(trade_date) FROM daily_bars WHERE adjustment='qfq' AND is_final=1 GROUP BY symbol"
    )}
    eligible: list[dict[str, Any]] = []
    for item in short:
        code = str(item["code"])
        first_day = first_days.get(code)
        if not first_day:
            eligible.append(item)
            continue
        try:
            listed_on = datetime.fromisoformat(str(first_day)).date()
        except ValueError:
            eligible.append(item)
            continue
        if listed_on > reference:
            eligible.append(item)
            continue
        # The "minimum is structurally impossible" exemption needs a calendar
        # that actually spans the symbol's lifetime AND enough trading days in
        # it to tell "the symbol is too young" from "the calendar is too
        # short". Otherwise the count UNDERCOUNTS and a symbol gets exempted
        # because the calendar is sparse rather than because its lifetime is
        # genuinely too short — which is how a thin cache silently stopped
        # being repaired.
        #
        # The number of trading days a symbol could possibly have is bounded
        # by the days in the calendar that follow its listing date, but that
        # bound is only tight when the calendar covers the whole span. A
        # calendar-day bound is always safe: trading days never exceed
        # calendar days. Use the calendar-day bound first, and only trust the
        # trading-day count when the calendar demonstrably covers the symbol's
        # whole life.
        if (reference - listed_on).days < minimum:
            # Listed fewer than `minimum` calendar days ago: structurally
            # impossible to reach `minimum` trading days.
            continue
        if calendar_is_fresh and calendar[0] <= listed_on and len(calendar) >= minimum:
            expected = sum(1 for day in calendar if day >= listed_on)
            if expected < minimum:
                # Even every trading day since listing falls short of the
                # minimum: it is structurally impossible for this symbol.
                continue
            if counts.get(code, 0) >= expected:
                # Holds a bar for every trading day on or after its first
                # stored day: its history is complete for every day it has
                # existed.
                continue
        eligible.append(item)
    return eligible + strict_short


def trading_calendar(db: sqlite3.Connection) -> list[date]:
    """Distinct qfq trading days already recorded in the cache, as dates.

    The cache stores a bar for every formal symbol on every trading day, so
    the distinct date set is the exchange trading calendar the cache knows
    about. It is used to tell a genuinely short history (a recent listing)
    apart from a merely thin cache.

    Returns ``date`` objects, not strings: the caller compares these against a
    symbol's first stored day, which is parsed to ``date``. Returning strings
    raised ``TypeError: '>=' not supported between 'str' and 'datetime.date'``.
    """
    days: list[date] = []
    for row in db.execute(
        "SELECT DISTINCT trade_date FROM daily_bars WHERE adjustment='qfq' AND is_final=1"
    ):
        try:
            days.append(datetime.fromisoformat(str(row[0])).date())
        except (TypeError, ValueError):
            continue
    return sorted(days)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--symbols", help="comma-separated subset for repair runs")
    parser.add_argument("--backfill-days", type=int, default=0, help="qfq history count for short-history symbols")
    parser.add_argument("--backfill-workers", type=int, default=4)
    parser.add_argument("--minimum-history", type=int, default=260)
    parser.add_argument("--source", choices=["tencent", "iwencai"], default="tencent",
                        help="qfq data source (default: tencent)")
    parser.add_argument("--workers", type=int, default=4, help="parallel workers for tencent source")
    parser.add_argument("--kronos-window", action="store_true", help="refresh expanded members using the Kronos history contract")
    parser.add_argument("--prewarm-next", action="store_true", help="include configured next-version additions for controlled pre-cutover cache warmup")
    args = parser.parse_args()
    def blocked(reason: str) -> int:
        print(json.dumps({"status": "blocked", "errors": [reason]}, ensure_ascii=False))
        return 2

    if args.kronos_window and args.source != "tencent":
        return blocked("--kronos-window requires the Tencent-first source chain")
    if "A_SHARE_EVALUATION_DATE" in os.environ:
        return blocked("A_SHARE_EVALUATION_DATE is unsupported by the rolling importer; use isolated generator replay")
    current = datetime.now(CN)
    today = current.date().isoformat()
    wanted = {x.strip() for x in (args.symbols or "").split(",") if x.strip()}
    try:
        configured = load_universe()
        require_pool_rows(configured, len(configured), LATEST_POOL_SIZE, config=True)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return blocked(str(exc))
    full_universe = formal_rows_at(configured, today)
    active_codes = {item["code"] for item in full_universe}
    allowed_codes = set(active_codes)
    if args.prewarm_next:
        allowed_codes.update(ALL_NEW_MEMBERS)
    if wanted - allowed_codes:
        return blocked(f"symbols outside dated formal pool: {sorted(wanted - allowed_codes)}")
    universe = [item for item in full_universe if not wanted or item["code"] in wanted]
    if args.prewarm_next:
        universe.extend(dict(item) for item in configured
                        if item["code"] in ALL_NEW_MEMBERS and item["code"] not in active_codes
                        and (not wanted or item["code"] in wanted))
    item_map = {item["code"]: item for item in universe}
    target, _ = calendar.completed_session(today, include_today=current.time() >= FINAL_CLOSE_TIME)
    if target is None:
        return blocked("exchange calendar unavailable for completed session")
    cf_credentials_ready = load_cf_credentials()
    run_id = f"{args.source}-" + current.strftime("%Y%m%d-%H%M%S-%f")
    started = utc_now()
    t0 = time.monotonic()
    all_bars: list[dict[str, Any]] = []
    succeeded: set[str] = set()
    errors: list[str] = []

    def fetch_current(item):
        if args.kronos_window and item["code"] in ALL_NEW_MEMBERS:
            return fetch_verified_history(item, KRONOS_MINIMUM_HISTORY, end=target, request_count=KRONOS_LOOKBACK + 1)
        return fetch_primary_history(item, args.days, end=target)

    if args.source == "tencent":
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
            futures = {executor.submit(fetch_current, item): item for item in universe}
            for future in concurrent.futures.as_completed(futures):
                item = futures[future]
                try:
                    rows, src = future.result()
                    if not rows:
                        errors.append(f"{item['code']}: no data from {src}")
                        continue
                    all_bars.extend(rows)
                    succeeded.add(item["code"])
                except Exception as exc:
                    errors.append(f"{item['code']}: {type(exc).__name__}: {exc}")
    else:
        # The iWenCai wire format is admitted for legacy members only.
        for item in universe:
            if item["code"] not in ALL_NEW_MEMBERS:
                continue
            try:
                rows, _ = fetch_primary_history(item, args.days, end=target)
                all_bars.extend(rows)
            except Exception as exc:
                errors.append(f"{item['code']}: {exc}")
        universe_legacy = [item for item in universe if item["code"] not in ALL_NEW_MEMBERS]
        RAW_ROOT.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 90 * 86400
        for old in RAW_ROOT.glob("*.json"):
            if old.stat().st_mtime < cutoff:
                old.unlink()
        for start in range(0, len(universe_legacy), args.batch_size):
            batch = universe_legacy[start:start + args.batch_size]
            try:
                payload = query_batch(batch, args.days)
                bars, symbols = parse_payload(payload, item_map)
                all_bars.extend(bars); succeeded.update(symbols)
                raw_path = RAW_ROOT / f"{run_id}-{start // args.batch_size + 1:02d}.json"
                raw_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            except Exception as exc:
                errors.append(f"batch {start // args.batch_size + 1}: {type(exc).__name__}: {exc}")
        missing = [x for x in universe_legacy if x["code"] not in succeeded]
        for start in range(0, len(missing), 4):
            batch = missing[start:start + 4]
            try:
                payload = query_batch(batch, args.days)
                bars, symbols = parse_payload(payload, item_map)
                all_bars.extend(bars); succeeded.update(symbols)
            except Exception as exc:
                errors.append(f"repair {start // 4 + 1}: {type(exc).__name__}: {exc}")
        remaining = [x for x in universe_legacy if x["code"] not in succeeded]
        for index, item in enumerate(remaining, 1):
            try:
                payload = query_batch([item], args.days)
                bars, symbols = parse_payload(payload, item_map)
                all_bars.extend(bars); succeeded.update(symbols)
            except Exception as exc:
                errors.append(f"singleton {item['code']}: {type(exc).__name__}: {exc}")

    failed_symbols = [x["code"] for x in universe if x["code"] not in succeeded]
    backfill_bars: list[dict[str, Any]] = []
    backfill_errors: list[str] = []
    backfill_symbols: list[str] = []
    if args.backfill_days > 0 and args.source == "tencent":
        with connect(args.db) as db:
            # The strict primary chain already tried the intake symbols over the full model window.
            backfill_universe = [item for item in universe if not args.kronos_window or item["code"] not in ALL_NEW_MEMBERS]
            short_history = symbols_needing_backfill(db, backfill_universe, args.minimum_history, today=today)
            short_codes = {item["code"] for item in short_history}
            short_history.extend(item for item in universe if item["code"] in ALL_NEW_MEMBERS
                                 and not args.kronos_window and item["code"] in failed_symbols and item["code"] not in short_codes)
            backfill_bars, backfill_succeeded, backfill_errors = fetch_baostock_backfill(
                short_history, args.backfill_days, workers=args.backfill_workers, db=db,
            )
        backfill_symbols = sorted(backfill_succeeded)
        all_bars.extend(backfill_bars)

    # Count independent current-run evidence at the calendar's completed session.
    # Keeping partial history is useful for repair; it never grants coverage.
    requested_new = {code: ALL_NEW_MEMBERS[code] for code in item_map if code in ALL_NEW_MEMBERS}
    legacy_codes = set(item_map) - ALL_NEW_MEMBERS.keys()
    required = math.ceil(len(legacy_codes) * 0.90)
    new_members = {}
    accepted = [row for row in all_bars if row.get("symbol") in legacy_codes
                and row.get("market") == item_map[row["symbol"]]["market"]
                and row.get("adjustment") == "qfq" and iso_day(row.get("trade_date"))
                and row["trade_date"] <= target and valid_ohlc(row)]
    legacy_successful = {row["symbol"] for row in accepted if row["trade_date"] == target and row["is_final"]}
    legacy_succeeded = len(legacy_successful)
    new_minimum = KRONOS_MINIMUM_HISTORY if args.kronos_window else MINIMUM_MODEL_BARS
    for code, (market, _, _) in requested_new.items():
        error = None
        try:
            window = verified_window((row for row in all_bars if row.get("symbol") == code), market, code,
                                     cutoff=target, exact_end=True, minimum=new_minimum,
                                     limit=max(args.days, args.backfill_days, KRONOS_LOOKBACK if args.kronos_window else new_minimum))
        except ValueError as exc:
            window, error = [], str(exc)
        if window:
            accepted.extend(window)
        else:
            error = error or f"{code}: verified qfq requires {new_minimum} bars ending {target}"
            errors.append(error)
        new_members[code] = {"ok": bool(window), "bars": len(window), "source": window[-1]["source"] if window else None,
                             "date": target if window else None, "error": error}
    successful = legacy_successful | {c for c, state in new_members.items() if state["ok"]}
    failed_symbols = sorted(set(item_map) - successful)
    ok = legacy_succeeded >= required and all(state["ok"] for state in new_members.values())
    if legacy_succeeded < required:
        errors.append(f"legacy coverage {legacy_succeeded}/{len(legacy_codes)} requires {required}")
    elapsed = int((time.monotonic() - t0) * 1000)
    with connect(args.db) as db:
        upsert_instruments(db, universe)
        written = upsert_bars(db, accepted)
        result = {"run_id": run_id, "status": "ok" if ok else "blocked", "required_qfq_date": target,
                  "requested": len(universe), "succeeded": len(successful), "failed": len(failed_symbols),
                  "failed_symbols": failed_symbols, "legacy_succeeded": legacy_succeeded, "legacy_required": required,
                  "bars_written": written, "new_members": new_members,
                  "new_member_blockers": [state["error"] for state in new_members.values() if not state["ok"]],
                  "backfill_symbols": len(backfill_symbols), "backfill_errors": backfill_errors,
                  "source_counts": summarize_source_coverage(accepted), "cf_credentials_ready": cf_credentials_ready,
                  "latency_ms": elapsed, "errors": errors}
        audit(db, run_id=run_id, source=f"import:{args.source}", started_at=started,
              requested=len(universe), succeeded=len(successful), failed=len(failed_symbols), adjustment="qfq",
              latency_ms=elapsed, status=result["status"], detail=result)
    backup_dir = args.db.parent / "backups"; backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"etf-compass-{datetime.now(CN).date().isoformat()}.db"
    with sqlite3.connect(args.db) as source, sqlite3.connect(backup_path) as backup:
        source.backup(backup)
    backup_cutoff = time.time() - 30 * 86400
    for old in backup_dir.glob("etf-compass-*.db"):
        if old.stat().st_mtime < backup_cutoff:
            old.unlink()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
