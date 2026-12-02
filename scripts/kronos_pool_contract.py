"""Frozen date-versioned membership for the Kronos rotation sidecar."""
from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from typing import Any, TypeGuard

from .formal_etf_pool import (
    KRONOS_LOOKBACK as LOOKBACK, KRONOS_MINIMUM_HISTORY as MINIMUM_HISTORY,
    expected_pool_size, formal_rows_at, require_pool_rows,
)

ROOT = Path(__file__).resolve().parents[1]
UNIVERSE_FILE = ROOT / "data" / "etf-universe.json"
HORIZON = 5
VALID_FINAL_QFQ = """adjustment='qfq' AND is_final=1
    AND open>0 AND high>0 AND low>0 AND close>0
    AND high>=max(open,close) AND low<=min(open,close)
    AND high<=1.7976931348623157e308"""


def decode_kronos_json(raw: bytes) -> dict[str, Any]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key!r}")
            result[key] = value
        return result

    def finite_number(text: str) -> float:
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        return value

    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                         parse_constant=finite_number, parse_float=finite_number)
    if not isinstance(payload, dict):
        raise ValueError("JSON root must be an object")
    return payload


def is_iso_date(value: Any) -> TypeGuard[str]:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def expected_rotation_size(trade_date: str | None) -> int:
    """Return the research rotation count for a finalized qfq session."""
    if not is_iso_date(trade_date):
        raise ValueError(f"Kronos qfq trade date must be YYYY-MM-DD, got {trade_date!r}")
    return expected_pool_size(trade_date) - 2  # two formal defense assets


def rotation_members(trade_date: str | None) -> list[dict[str, str]]:
    """Return the exact frozen rotation members for a finalized qfq session."""
    expected = expected_rotation_size(trade_date)
    if trade_date is None:  # keeps the direct helper contract explicit
        raise ValueError("Kronos qfq trade date is missing")
    universe: dict[str, Any] = json.loads(UNIVERSE_FILE.read_text(encoding="utf-8"))
    if not isinstance(universe, dict) or not isinstance(universe.get("items"), list):
        raise ValueError("Kronos canonical ETF universe requires an items array")
    configured = [item for item in universe["items"] if isinstance(item, dict) and item.get("tier") == "formal"]
    rows = formal_rows_at(configured, trade_date)
    require_pool_rows(rows, len(rows), expected + 2, config=True)
    return [{"symbol": row["code"], "name": row["name"]} for row in rows if row["asset_layer"] == "rotation"]


def _coverage_errors(payload: dict, expected_codes: set[str]) -> list[str]:
    expected = len(expected_codes)
    coverage = payload.get("coverage")
    basis = payload.get("data_basis")
    items = payload.get("items")
    errors = []
    counts = [coverage.get(key) if isinstance(coverage, dict) else None
              for key in ("expected_symbols", "predicted_symbols")]
    counts.append(basis.get("expected_symbols") if isinstance(basis, dict) else None)
    if (not isinstance(items, list) or len(items) != expected
            or any(type(count) is not int or count != expected for count in counts)):
        errors.append(f"Kronos snapshot requires {expected}/{expected} coverage")
    symbols = [row.get("symbol") if isinstance(row, dict) else None
               for row in items] if isinstance(items, list) else []
    if any(not isinstance(symbol, str) for symbol in symbols):
        return errors + ["Kronos membership contains malformed symbols"]
    actual = {symbol for symbol in symbols if isinstance(symbol, str)}
    if len(actual) != len(symbols):
        errors.append("Kronos membership contains duplicate symbols")
    if actual != expected_codes:
        errors.append(f"Kronos membership mismatch: missing={sorted(expected_codes - actual)}, "
                      f"unexpected={sorted(actual - expected_codes)}")
    return errors


def future_session_errors(sessions: Any, trade_date: Any) -> list[str]:
    if not isinstance(sessions, list) or len(sessions) != HORIZON:
        return ["Kronos future_sessions must contain exactly five dates"]
    if not all(is_iso_date(session) for session in sessions):
        return ["Kronos future_sessions must contain real YYYY-MM-DD dates"]
    if not is_iso_date(trade_date) or sessions[0] <= trade_date or any(
        left >= right for left, right in zip(sessions, sessions[1:])
    ):
        return ["Kronos future_sessions must be strictly increasing and later than latest_trade_date"]
    return []


def _forecast_date_errors(payload: dict) -> list[str]:
    definition = payload.get("forecast_definition")
    definition = definition if isinstance(definition, dict) else {}
    sessions = definition.get("future_sessions")
    horizon = definition.get("horizon_sessions")
    errors = future_session_errors(sessions, payload.get("latest_trade_date"))
    if type(horizon) is not int or horizon != HORIZON:
        errors.append("Kronos horizon_sessions must be the integer 5")
    if errors or not isinstance(sessions, list):
        return errors
    items = payload.get("items")
    for item in items if isinstance(items, list) else []:
        steps = item.get("steps") if isinstance(item, dict) else None
        if not isinstance(steps, list) or len(steps) != HORIZON or any(
            not isinstance(step, dict) or type(step.get("session")) is not int
            or step["session"] != index or step.get("date") != session
            for index, (step, session) in enumerate(zip(steps, sessions), 1)
        ):
            errors.append("Kronos item steps must match future_sessions with integer sessions 1..5")
            break
    return errors


def validate_kronos_snapshot(
    payload: Any, trade_date: str | None, *, expected_codes: set[str] | None = None,
) -> list[str]:
    """Check a snapshot against final qfq and, by default, canonical membership."""
    if not isinstance(payload, dict):
        return ["Kronos snapshot must be an object"]
    errors = []
    if payload.get("mode") != "shadow_research_only" or payload.get("production_weights_changed") is not False:
        errors.append("Kronos snapshot must remain shadow_research_only with unchanged production weights")
    if payload.get("formal_signal_logic_changed") is not False or payload.get("production_role") != "display_and_audit_only":
        errors.append("Kronos snapshot must remain display-and-audit only")
    if payload.get("latest_trade_date") != trade_date:
        errors.append("Kronos latest_trade_date differs from gate qfq_date")
    basis = payload.get("data_basis")
    if (not isinstance(basis, dict) or basis.get("adjustment") != "qfq"
            or basis.get("is_final") is not True or basis.get("universe") != "formal_rotation"):
        errors.append("Kronos snapshot requires final qfq formal_rotation data")
    errors.extend(_forecast_date_errors(payload))
    try:
        if expected_codes is None:
            expected_codes = {row["symbol"] for row in rotation_members(trade_date)}
        else:
            expected_rotation_size(trade_date)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        errors.append(f"Kronos rotation contract unavailable: {exc}")
    else:
        errors.extend(_coverage_errors(payload, expected_codes))
    items = payload.get("items")
    history_lengths = []
    for item in items if isinstance(items, list) else []:
        history = item.get("history_bars") if isinstance(item, dict) else None
        if type(history) is not int or not MINIMUM_HISTORY <= history <= LOOKBACK:
            errors.append("Kronos item history_bars must be within 96..256")
            break
        history_lengths.append(history)
        steps = item.get("steps") if isinstance(item, dict) else None
        if (not isinstance(steps, list) or len(steps) != HORIZON or item.get("as_of") != trade_date
                or any(not isinstance(step, dict) for step in steps)):
            errors.append("Kronos snapshot contains stale or malformed items")
            break
        values = [step.get(field) for step in steps for field in ("open", "high", "low", "close")]
        try:
            finite = all(type(value) in (int, float) and math.isfinite(value) for value in values)
        except OverflowError:
            finite = False
        if not finite:
            errors.append("Kronos snapshot contains non-finite predictions")
            break
    coverage = payload.get("coverage")
    if history_lengths and isinstance(coverage, dict) and (
        type(coverage.get("minimum_history_bars")) is not int or coverage["minimum_history_bars"] != min(history_lengths)
    ):
        errors.append("Kronos minimum_history_bars differs from item history lengths")
    return errors
