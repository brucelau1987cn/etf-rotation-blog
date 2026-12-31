#!/usr/bin/env python3
"""Generate a deterministic Kronos ETF forecast sidecar.

The artifact is display-and-audit only. It never imports or mutates production
recommendations, scores, weights, actions, positions, or execution rules.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import random
import sqlite3
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.kronos_pool_contract import (
    HORIZON, LOOKBACK, MINIMUM_HISTORY, VALID_FINAL_QFQ, decode_kronos_json, expected_rotation_size, future_session_errors,
    rotation_members, validate_kronos_snapshot,
)
from scripts.etf_bar_cache import get_bars, read_only
from scripts.formal_etf_pool import ALL_NEW_MEMBERS, LEGACY_MEMBERS
from scripts.path_shadow_public_schema import project_public_payload, validate_public_payload
try:
    from scripts.cf_baostock_client import CFBaoStockClient
except ImportError:  # pragma: no cover - direct script fallback
    from cf_baostock_client import CFBaoStockClient

DEFAULT_DB = ROOT / "data/local/etf-compass.db"
DEFAULT_OUT = ROOT / "public/data/model-lab/a-share-path-shadow.json"
DEFAULT_HISTORY = ROOT / "data/local/model-lab/a-share-kronos-shadow-history.jsonl"
DEFAULT_RUNTIME = Path("/root/.cache/etf-kronos")

MODEL_ID = "NeoQuasar/Kronos-mini"
MODEL_REVISION = "f4e68697d9d5aed55cef5c96aabc3376bcad9f81"
TOKENIZER_ID = "NeoQuasar/Kronos-Tokenizer-2k"
TOKENIZER_REVISION = "26966d0035065a0cae0ebad7af8ece35bc1fb51c"
KRONOS_CODE_REVISION = "67b630e67f6a18c9e9be918d9b4337c960db1e9a"
SEED = 20260716


def finite(value: Any, digits: int = 6) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, digits) if math.isfinite(number) else None


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def latest_qfq_session(db_path: Path) -> str:
    # Match the nightly gate's as-of date independently of rotation coverage.
    # Deriving it from eligible model frames could hide an incomplete cutover.
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        trade_date = db.execute(f"SELECT max(trade_date) FROM daily_bars WHERE {VALID_FINAL_QFQ}").fetchone()[0]
    expected_rotation_size(trade_date)  # reject absent or malformed qfq dates
    return trade_date


def load_frames(
    db_path: Path,
    universe: list[dict[str, str]],
    lookback: int = LOOKBACK,
    minimum_history: int = MINIMUM_HISTORY,
    *,
    trade_date: str,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    symbols = [item["symbol"] for item in universe]
    names = {item["symbol"]: item["name"] for item in universe}
    legacy = [symbol for symbol in symbols if symbol not in ALL_NEW_MEMBERS]
    placeholders = ",".join("(?,?)" for _ in legacy) or "(NULL,NULL)"
    expected = [(symbol, LEGACY_MEMBERS.get(symbol, ("A",))[0]) for symbol in legacy]
    with read_only(db_path) as db:
        rows = db.execute(
            f"""WITH expected(symbol,market) AS (VALUES {placeholders})
            SELECT symbol,trade_date,open,high,low,close FROM (
              SELECT *, ROW_NUMBER() OVER (
                PARTITION BY symbol,trade_date
                ORDER BY CASE source WHEN 'iwencai' THEN 1 WHEN 'stock-api' THEN 2 WHEN 'tencent' THEN 3 ELSE 9 END,
                         fetched_at DESC
              ) rn
              FROM daily_bars
              WHERE market IN ('A','XSHG','XSHE') AND {VALID_FINAL_QFQ}
                AND ((symbol,market) IN (SELECT symbol,market FROM expected)
                     OR (market='A' AND symbol IN (SELECT symbol FROM expected)))
            ) WHERE rn=1 ORDER BY symbol,trade_date""",
            [part for pair in expected for part in pair],
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            grouped[row["symbol"]].append(dict(row))
        for symbol in symbols:
            if symbol in ALL_NEW_MEMBERS:
                try:
                    grouped[symbol] = get_bars(
                        db, ALL_NEW_MEMBERS[symbol][0], symbol,
                        as_of=trade_date, exact_end=True, minimum=minimum_history, limit=lookback,
                    )
                except ValueError as exc:
                    raise RuntimeError(f"{symbol}: invalid Kronos qfq history: {exc}") from exc
    frames: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        data = grouped.get(symbol, [])
        if len(data) < minimum_history:
            continue
        frame = pd.DataFrame(data).tail(lookback).copy()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        frame = frame.set_index("trade_date").sort_index()
        for column in ("open", "high", "low", "close"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        if frame[["open", "high", "low", "close"]].isna().any().any():
            continue
        values = frame[["open", "high", "low", "close"]].to_numpy(dtype=float)
        if not np.isfinite(values).all() or (values <= 0).any():
            continue
        frames[symbol] = frame
    return frames, names


def _calendar_from_cf(start: date, end: date) -> list[pd.Timestamp]:
    rows = CFBaoStockClient.from_env().calendar(start.isoformat(), end.isoformat())
    sessions: list[pd.Timestamp] = []
    for row in rows:
        if row.get("is_open"):
            sessions.append(pd.Timestamp(date.fromisoformat(str(row["trade_date"]))))
    return sessions


def _calendar_from_local_baostock(start: date, end: date) -> list[pd.Timestamp]:
    try:
        import baostock as bs
    except ImportError as exc:
        raise RuntimeError("baostock is required for the local CN exchange calendar fallback") from exc
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        login = bs.login()
        if login.error_code != "0":
            raise RuntimeError(f"baostock calendar login failed: {login.error_msg}")
        try:
            result = bs.query_trade_dates(start_date=start.isoformat(), end_date=end.isoformat())
            sessions: list[pd.Timestamp] = []
            while result.error_code == "0" and result.next():
                row = result.get_row_data()
                if len(row) > 1 and row[1] == "1":
                    sessions.append(pd.Timestamp(row[0]))
            if result.error_code != "0":
                raise RuntimeError(f"baostock calendar query failed: {result.error_msg}")
            return sessions
        finally:
            bs.logout()


PUBLIC_CALENDAR_URL = "https://etf.peekabo.cc/api/public/v1/market-calendar"


def _calendar_from_public_market_calendar(start: date, end: date) -> list[pd.Timestamp]:
    """Future CN sessions from the site's D1 exchange calendar (exchange_calendars XSHG).

    Third source: when both BaoStock routes answer (blacklist / edge failure) the public
    calendar still covers the year end, and the official SSE 2027 notice bridge extends
    it past its horizon.
    """
    limit = (end - start).days + 1
    query = urllib.parse.urlencode({"market": "CN_A", "from": start.isoformat(), "limit": limit})
    request = urllib.request.Request(
        f"{PUBLIC_CALENDAR_URL}?{query}",
        headers={"User-Agent": "ETF-Compass-Kronos-Calendar/1.0", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    rows = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("public calendar response lacks sessions")
    sessions: list[pd.Timestamp] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("trade_date"):
            continue
        value = row.get("is_open")
        if type(value) not in (int, bool) or value not in (0, 1):
            continue
        day = date.fromisoformat(str(row["trade_date"]))
        if start <= day <= end and bool(value):
            sessions.append(pd.Timestamp(day))
    return sorted(set(sessions))


# 上交所《关于2027年部分节假日休市安排的通知》（上证函〔2026〕4229号，2026-12-23）
# Official source: https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml
# BaoStock 与 exchange_calendars 的预置交易日历常滞后于年末公告；主源返回不足 count 天时，
# 仅在主源已验证覆盖范围之外、且属于本通知覆盖年份内，用工作日减去官方休市区间桥接。
SSE_2027_NOTICE_COVERAGE = (date(2027, 1, 1), date(2027, 12, 31))
SSE_2027_CLOSED_RANGES = (
    (date(2027, 1, 1), date(2027, 1, 3)),    # 元旦：1月4日（周一）起照常开市
    (date(2027, 2, 5), date(2027, 2, 13)),   # 春节：2月15日起开市（2月14日周日休市）
    (date(2027, 4, 3), date(2027, 4, 5)),    # 清明节：4月6日起开市
    (date(2027, 5, 1), date(2027, 5, 5)),    # 劳动节：5月6日起开市
    (date(2027, 6, 9), date(2027, 6, 9)),    # 端午节：6月10日起开市
    (date(2027, 9, 15), date(2027, 9, 15)),  # 中秋节：9月16日起开市
    (date(2027, 10, 1), date(2027, 10, 7)),  # 国庆节：10月8日起开市
)


def _is_sse_2027_closed_day(day: date) -> bool:
    return any(start <= day <= end for start, end in SSE_2027_CLOSED_RANGES)


def _assert_no_official_closed_conflict(primary_sessions: list[pd.Timestamp]) -> None:
    conflicts = sorted({pd.Timestamp(ts).date().isoformat() for ts in primary_sessions
                        if _is_sse_2027_closed_day(pd.Timestamp(ts).date())})
    if conflicts:
        raise RuntimeError(
            f"official SSE notice closed-date conflict on primary calendar dates: {conflicts}"
        )


def _bridge_cn_sessions_official_notice(
    after: date, count: int, primary_sessions: list[pd.Timestamp], errors: list[str]
) -> list[pd.Timestamp]:
    detail = "; ".join(errors) or "primary calendar horizon shorter than requested count"
    by_day: dict[date, pd.Timestamp] = {}
    for ts in primary_sessions:
        stamp = pd.Timestamp(ts)
        by_day.setdefault(stamp.date(), stamp)
    notice_start, notice_end = SSE_2027_NOTICE_COVERAGE
    if not by_day:
        # Year-end: the D1 calendar stops at the last 2026 session and both BaoStock routes
        # can be blocked, so no primary session exists to anchor on. When the request starts
        # exactly at the notice boundary, anchor on `after` and use the official notice.
        anchored = after == notice_start - timedelta(days=1) or notice_start <= after <= notice_end
        if not anchored:
            raise RuntimeError(
                f"official SSE notice bridge refused: primary calendar returned no sessions ({detail})"
            )
        max_primary = after
    else:
        max_primary = max(by_day)
    out: list[pd.Timestamp] = []
    day = after + timedelta(days=1)
    while day <= notice_end and len(out) < count:
        if day <= max_primary:
            if day in by_day:
                out.append(by_day[day])
        elif day >= notice_start and day.weekday() < 5 and not _is_sse_2027_closed_day(day):
            out.append(pd.Timestamp(day))
        day += timedelta(days=1)
    if len(out) < count:
        raise RuntimeError(
            f"official SSE notice bridge returned {len(out)}/{count} sessions within notice "
            f"coverage through {notice_end.isoformat()} ({detail})"
        )
    extended = [s.date().isoformat() for s in out if s.date() > max_primary]
    if extended:
        print(
            f"[kronos-calendar] official SSE 2027 notice bridge beyond primary coverage "
            f"({max_primary.isoformat()}): {','.join(extended)}",
            file=sys.stderr,
            flush=True,
        )
    return out


def next_cn_sessions(after: date, count: int = HORIZON) -> list[pd.Timestamp]:
    start = after + timedelta(days=1)
    end = after + timedelta(days=max(20, count * 5))
    errors: list[str] = []
    sessions: list[pd.Timestamp] = []
    if os.environ.get("CF_BAOSTOCK_BASE_URL") and os.environ.get("CF_BAOSTOCK_TOKEN"):
        try:
            sessions = _calendar_from_cf(start, end)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"CF calendar: {type(exc).__name__}: {exc}")
    if len(sessions) < count:
        try:
            sessions = _calendar_from_local_baostock(start, end)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"local calendar: {type(exc).__name__}: {exc}")
    if len(sessions) < count:
        try:
            public_sessions = _calendar_from_public_market_calendar(start, end)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"public calendar: {type(exc).__name__}: {exc}")
        else:
            if len(public_sessions) > len(sessions):
                sessions = public_sessions
    _assert_no_official_closed_conflict(sessions)
    if len(sessions) < count:
        return _bridge_cn_sessions_official_notice(after, count, sessions, errors)
    return sessions[:count]


def input_fingerprint(
    frames: dict[str, pd.DataFrame], future_sessions: list[pd.Timestamp], parameters: dict[str, Any]
) -> str:
    digest = hashlib.sha256(json.dumps(parameters, sort_keys=True, separators=(",", ":")).encode())
    for symbol in sorted(frames):
        digest.update(symbol.encode())
        frame = frames[symbol]
        digest.update(frame.index.strftime("%Y-%m-%d").str.cat(sep=",").encode())
        digest.update(np.asarray(frame[["open", "high", "low", "close"]], dtype="<f8").tobytes())
    digest.update(",".join(item.date().isoformat() for item in future_sessions).encode())
    return digest.hexdigest()


def validate_raw_prediction(prediction: pd.DataFrame, horizon: int = HORIZON) -> tuple[bool, list[str]]:
    errors: list[str] = []
    required = ["open", "high", "low", "close"]
    if len(prediction) != horizon:
        errors.append(f"expected {horizon} rows, got {len(prediction)}")
    if any(column not in prediction for column in required):
        errors.append("missing OHLC columns")
        return False, errors
    values = prediction[required].to_numpy(dtype=float)
    if not np.isfinite(values).all():
        errors.append("non-finite OHLC")
    if (values <= 0).any():
        errors.append("non-positive OHLC")
    valid_high = prediction["high"] >= prediction[["open", "close"]].max(axis=1)
    valid_low = prediction["low"] <= prediction[["open", "close"]].min(axis=1)
    if not bool((valid_high & valid_low).all()):
        errors.append("OHLC envelope violation")
    return not errors, errors


class KronosRuntime:
    def __init__(
        self,
        runtime_dir: Path = DEFAULT_RUNTIME,
        allow_download: bool = False,
        threads: int = 2,
        batch_size: int = 8,
    ) -> None:
        self.runtime_dir = runtime_dir
        self.allow_download = allow_download
        self.batch_size = batch_size
        code_dir = runtime_dir / "Kronos"
        if not code_dir.exists():
            raise RuntimeError(f"Kronos source is missing: {code_dir}")
        sys.path.insert(0, str(code_dir))
        import torch
        from model import Kronos, KronosPredictor, KronosTokenizer

        random.seed(SEED)
        np.random.seed(SEED)
        torch.manual_seed(SEED)
        torch.use_deterministic_algorithms(True)
        torch.set_num_threads(max(1, threads))
        kwargs = {
            "cache_dir": str(runtime_dir / "hf"),
            "map_location": "cpu",
            "strict": True,
            "local_files_only": not allow_download,
        }
        tokenizer = KronosTokenizer.from_pretrained(
            TOKENIZER_ID, revision=TOKENIZER_REVISION, **kwargs
        )
        model = Kronos.from_pretrained(MODEL_ID, revision=MODEL_REVISION, **kwargs)
        tokenizer.eval()
        model.eval()
        self.torch = torch
        self.predictor = KronosPredictor(model, tokenizer, device="cpu", max_context=2048)
        self.torch_version = torch.__version__

    def predict(
        self, frames: dict[str, pd.DataFrame], future_sessions: list[pd.Timestamp]
    ) -> dict[str, pd.DataFrame]:
        grouped: dict[int, list[str]] = defaultdict(list)
        for symbol, frame in frames.items():
            grouped[len(frame)].append(symbol)
        results: dict[str, pd.DataFrame] = {}
        for length in sorted(grouped, reverse=True):
            symbols = sorted(grouped[length])
            for start in range(0, len(symbols), self.batch_size):
                chunk = symbols[start : start + self.batch_size]
                data = [frames[symbol][["open", "high", "low", "close"]].reset_index(drop=True) for symbol in chunk]
                x_times = [pd.Series(frames[symbol].index).reset_index(drop=True) for symbol in chunk]
                y_times = [pd.Series(future_sessions) for _ in chunk]
                self.torch.manual_seed(SEED)
                with self.torch.inference_mode():
                    predictions = self.predictor.predict_batch(
                        data, x_times, y_times, pred_len=HORIZON,
                        T=1.0, top_k=1, top_p=1.0, sample_count=1, verbose=False,
                    )
                results.update(zip(chunk, predictions))
        return results


def item_from_prediction(
    symbol: str,
    name: str,
    frame: pd.DataFrame,
    prediction: pd.DataFrame,
    future_sessions: list[pd.Timestamp],
) -> dict[str, Any]:
    raw_valid, raw_errors = validate_raw_prediction(prediction)
    close = float(frame["close"].iloc[-1])
    steps = []
    for index, (_, row) in enumerate(prediction.iterrows(), start=1):
        steps.append({
            "session": index,
            "date": future_sessions[index - 1].date().isoformat(),
            "open": finite(row["open"]),
            "high": finite(row["high"]),
            "low": finite(row["low"]),
            "close": finite(row["close"]),
        })
    predicted_close = float(prediction["close"].iloc[-1])
    predicted_high = float(prediction["high"].max())
    predicted_low = float(prediction["low"].min())
    return {
        "symbol": symbol,
        "name": name,
        "as_of": frame.index[-1].date().isoformat(),
        "history_bars": len(frame),
        "close": finite(close),
        "steps": steps,
        "five_day": {
            "predicted_close": finite(predicted_close),
            "predicted_return_pct": finite((predicted_close / close - 1) * 100, 4),
            "path_high_pct": finite((predicted_high / close - 1) * 100, 4),
            "path_low_pct": finite((predicted_low / close - 1) * 100, 4),
        },
        "quality": {
            "raw_ohlc_valid": raw_valid,
            "raw_errors": raw_errors,
            "input_columns": ["open", "high", "low", "close"],
        },
    }


def append_history(path: Path, payload: dict[str, Any], keep: int = 500) -> None:
    records: list[dict[str, Any]] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    key = (payload["latest_trade_date"], payload["input_fingerprint"])
    records = [
        record for record in records
        if (record.get("latest_trade_date"), record.get("input_fingerprint")) != key
    ]
    records.append(payload)
    content = "\n".join(json.dumps(record, ensure_ascii=False, separators=(",", ":")) for record in records[-keep:]) + "\n"
    atomic_write_text(path, content)


def validate_payload(payload: dict[str, Any], *, expected_codes: set[str] | None = None) -> list[str]:
    errors = validate_kronos_snapshot(payload, payload.get("latest_trade_date"), expected_codes=expected_codes)
    if errors:
        return errors
    for item in payload["items"]:
        five_day = item.get("five_day") or {}
        if any(not isinstance(five_day.get(field), (int, float)) or not math.isfinite(five_day[field]) for field in ("predicted_close", "predicted_return_pct", "path_high_pct", "path_low_pct")):
            errors.append(f"invalid five_day summary {item.get('symbol')}")
    return errors


def generate(
    db_path: Path = DEFAULT_DB,
    out_path: Path = DEFAULT_OUT,
    history_path: Path = DEFAULT_HISTORY,
    runtime: Any | None = None,
    runtime_dir: Path = DEFAULT_RUNTIME,
    allow_download: bool = False,
    lookback: int = LOOKBACK,
    minimum_history: int = MINIMUM_HISTORY,
    expected_symbols: int | None = None,
    universe: list[dict[str, str]] | None = None,
    future_sessions: list[pd.Timestamp] | None = None,
    reuse_cache: bool = True,
    batch_size: int = 8,
    expected_qfq_date: str | None = None,
) -> dict[str, Any]:
    if not MINIMUM_HISTORY <= minimum_history <= lookback <= LOOKBACK:
        raise ValueError(f"Kronos requires {MINIMUM_HISTORY} <= minimum_history <= lookback <= {LOOKBACK}")
    trade_date = latest_qfq_session(db_path)
    if expected_qfq_date is not None and trade_date != expected_qfq_date:
        raise RuntimeError(f"expected final qfq {expected_qfq_date}, got {trade_date}")
    # The explicit universe is an offline Python injection; the CLI always
    # resolves the frozen formal membership for the qfq session.
    if universe is None:
        universe = rotation_members(trade_date)
    expected_codes = {item["symbol"] for item in universe}
    if not universe or len(expected_codes) != len(universe):
        raise RuntimeError("formal rotation universe requires nonempty unique symbols")
    if expected_symbols is not None and expected_symbols != len(expected_codes):
        raise RuntimeError(f"formal rotation universe is {len(expected_codes)}, expected {expected_symbols}")
    expected_symbols = len(expected_codes)
    frames, names = load_frames(db_path, universe, lookback, minimum_history, trade_date=trade_date)
    missing = sorted(expected_codes - set(frames))
    if missing:
        raise RuntimeError(f"insufficient or invalid history for {len(missing)} symbols: {missing}")
    latest_trade_date = date.fromisoformat(trade_date)
    stale = sorted(symbol for symbol, frame in frames.items() if frame.index[-1].date() != latest_trade_date)
    if stale:
        raise RuntimeError(f"stale symbol histories: {stale}")
    future_sessions = next_cn_sessions(latest_trade_date, HORIZON) if future_sessions is None else future_sessions
    future_dates = [session.date().isoformat() for session in future_sessions]
    session_errors = future_session_errors(future_dates, latest_trade_date.isoformat())
    if session_errors:
        raise RuntimeError("invalid Kronos future sessions: " + "; ".join(session_errors))
    parameters = {
        "model_id": MODEL_ID,
        "model_revision": MODEL_REVISION,
        "tokenizer_id": TOKENIZER_ID,
        "tokenizer_revision": TOKENIZER_REVISION,
        "code_revision": KRONOS_CODE_REVISION,
        "lookback": lookback,
        "minimum_history": minimum_history,
        "horizon_sessions": HORIZON,
        "seed": SEED,
        "T": 1.0,
        "top_k": 1,
        "top_p": 1.0,
        "sample_count": 1,
        "input_columns": ["open", "high", "low", "close"],
    }
    fingerprint = input_fingerprint(frames, future_sessions, parameters)
    if reuse_cache and out_path.exists():
        try:
            existing = decode_kronos_json(out_path.read_bytes())
        except (OSError, ValueError, RecursionError):
            existing = None
        if (
            isinstance(existing, dict)
            and existing.get("input_fingerprint") == fingerprint
            and not validate_kronos_snapshot(existing, trade_date, expected_codes=expected_codes)
            and existing["forecast_definition"]["future_sessions"] == future_dates
        ):
            projected = project_public_payload(existing)
            if not validate_payload(projected, expected_codes=expected_codes) and not validate_public_payload(projected):
                if projected != existing:
                    atomic_write_text(out_path, json.dumps(projected, ensure_ascii=False, separators=(",", ":")) + "\n")
                return projected
    runtime = runtime or KronosRuntime(runtime_dir, allow_download=allow_download, batch_size=batch_size)
    predictions = runtime.predict(frames, future_sessions)
    if set(predictions) != set(frames):
        missing_predictions = sorted(set(frames) - set(predictions))
        raise RuntimeError(f"missing predictions: {missing_predictions}")
    items = [
        item_from_prediction(symbol, names.get(symbol, symbol), frames[symbol], predictions[symbol], future_sessions)
        for symbol in sorted(frames)
    ]
    returns = [item["five_day"]["predicted_return_pct"] for item in items]
    payload = {
        "schema_version": 1,
        "mode": "shadow_research_only",
        "model_family": "sequence_path_model",
        "production_weights_changed": False,
        "formal_signal_logic_changed": False,
        "production_role": "display_and_audit_only",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "latest_trade_date": latest_trade_date.isoformat(),
        "input_fingerprint": fingerprint,
        "data_basis": {
            "adjustment": "qfq",
            "is_final": True,
            "universe": "formal_rotation",
            "expected_symbols": expected_symbols,
        },
        "forecast_definition": {
            "target": "future_ohlc_path",
            "horizon_sessions": HORIZON,
            "future_sessions": future_dates,
            "interpretation": "deterministic research path; display only",
        },
        "model": {
            "parameters": {
                "lookback": parameters["lookback"],
                "minimum_history": parameters["minimum_history"],
                "horizon_sessions": parameters["horizon_sessions"],
                "input_columns": parameters["input_columns"],
            },
        },
        "coverage": {
            "expected_symbols": expected_symbols,
            "predicted_symbols": len(items),
            "failed_symbols": [],
            "raw_ohlc_valid_symbols": sum(bool(item["quality"]["raw_ohlc_valid"]) for item in items),
            "minimum_history_bars": min(item["history_bars"] for item in items),
            "median_history_bars": int(np.median([item["history_bars"] for item in items])),
        },
        "summary": {
            "bullish_symbols": sum(value > 0 for value in returns),
            "bearish_symbols": sum(value < 0 for value in returns),
            "median_predicted_return_pct": finite(np.median(returns), 4),
            "mean_predicted_return_pct": finite(np.mean(returns), 4),
            "top_predicted": [
                {"symbol": item["symbol"], "name": item["name"], "predicted_return_pct": item["five_day"]["predicted_return_pct"]}
                for item in sorted(items, key=lambda row: row["five_day"]["predicted_return_pct"], reverse=True)[:10]
            ],
        },
        "validation": {
            "status": "shadow_accumulation",
            "formal_promotion_eligible": False,
            "required_checks": ["walk_forward_rank_ic", "directional_hit_rate", "max_drawdown", "turnover", "net_of_cost_increment"],
        },
        "items": items,
    }
    payload = project_public_payload(payload)
    errors = validate_payload(payload, expected_codes=expected_codes) + validate_public_payload(payload)
    if errors:
        raise RuntimeError("invalid public path payload: " + "; ".join(errors[:10]))
    append_history(history_path, payload)
    atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--history", type=Path, default=DEFAULT_HISTORY)
    parser.add_argument("--runtime", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--expected-qfq-date")
    parser.add_argument("--batch-size", type=int, default=8)
    args = parser.parse_args()
    try:
        payload = generate(
            db_path=args.db, out_path=args.out, history_path=args.history,
            runtime_dir=args.runtime, allow_download=args.download,
            reuse_cache=not args.no_cache, batch_size=args.batch_size, expected_qfq_date=args.expected_qfq_date,
        )
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({
        "status": "ok",
        "mode": payload["mode"],
        "trade_date": payload["latest_trade_date"],
        "universe": payload["coverage"]["predicted_symbols"],
        "horizon_sessions": payload["forecast_definition"]["horizon_sessions"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
