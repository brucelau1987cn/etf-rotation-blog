#!/usr/bin/env python3
"""Generate an offline shadow-model snapshot from the local A-share ETF qfq cache.

This research layer never mutates production recommendations or model weights.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if __package__:
    from .formal_etf_pool import expected_pool_size, formal_rows_at, require_pool_rows
else:
    from formal_etf_pool import expected_pool_size, formal_rows_at, require_pool_rows

DEFAULT_DB = ROOT / "data/local/etf-compass.db"
DEFAULT_OUT = ROOT / "public/data/model-lab/a-share-shadow.json"
DEFAULT_HISTORY = ROOT / "data/local/model-lab/a-share-shadow-history.jsonl"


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


def finite(value: Any, digits: int = 4) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return round(value, digits) if math.isfinite(value) else None


def zscore(series: pd.Series) -> pd.Series:
    std = series.std(ddof=0)
    return (series - series.mean()) / std if std and math.isfinite(std) else series * 0


def rolling_zscore(series: pd.Series, window: int = 20) -> pd.Series:
    mean = series.rolling(window, min_periods=window).mean()
    std = series.rolling(window, min_periods=window).std(ddof=0).replace(0, np.nan)
    return (series - mean) / std


def rsi_series(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
    rsi = rsi.mask((loss == 0) & (gain > 0), 100)
    return rsi.mask((loss == 0) & (gain == 0), 50)


def atr_series(df: pd.DataFrame, length: int = 14) -> pd.Series:
    previous = df["close"].shift(1)
    true_range = pd.concat([
        df["high"] - df["low"],
        (df["high"] - previous).abs(),
        (df["low"] - previous).abs(),
    ], axis=1).max(axis=1)
    return true_range.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()


def closed_weekly_frame(df: pd.DataFrame) -> pd.DataFrame:
    weekly = df.resample("W-FRI", label="right", closed="right").agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum", "amount": "sum",
    }).dropna(subset=["close"])
    # A bucket labelled with a future Friday is still an open higher-timeframe bar.
    return weekly[weekly.index <= df.index[-1]]


def multi_timeframe_alignment(df: pd.DataFrame) -> dict[str, Any]:
    close = df["close"]
    daily_rsi = rsi_series(close)
    weekly = closed_weekly_frame(df)
    weekly_close = weekly["close"]
    weekly_rsi = rsi_series(weekly_close)
    votes: list[dict[str, Any]] = []

    def add(timeframe: str, method: str, value: Any) -> None:
        if value is None or pd.isna(value):
            return
        votes.append({"timeframe": timeframe, "method": method, "bullish": bool(value)})

    add("D", "EMA12>EMA26", close.ewm(span=12, adjust=False).mean().iloc[-1] > close.ewm(span=26, adjust=False).mean().iloc[-1])
    add("D", "Close>SMA20", close.iloc[-1] > close.rolling(20).mean().iloc[-1])
    add("D", "RSI14>50", daily_rsi.iloc[-1] > 50)
    if len(weekly_close) >= 10:
        add("W", "EMA4>EMA10", weekly_close.ewm(span=4, adjust=False).mean().iloc[-1] > weekly_close.ewm(span=10, adjust=False).mean().iloc[-1])
        add("W", "Close>SMA10", weekly_close.iloc[-1] > weekly_close.rolling(10).mean().iloc[-1])
        add("W", "RSI14>50", weekly_rsi.iloc[-1] > 50 if len(weekly_rsi.dropna()) else None)
    add("60D", "Close>SMA60", close.iloc[-1] > close.rolling(60).mean().iloc[-1])
    add("60D", "SMA20>SMA60", close.rolling(20).mean().iloc[-1] > close.rolling(60).mean().iloc[-1])
    add("60D", "Return60>0", close.pct_change(60).iloc[-1] > 0)
    bullish = sum(v["bullish"] for v in votes)
    available = len(votes)
    score = (2 * bullish / available - 1) * 100 if available else math.nan
    if score >= 55:
        state = "strong_bullish"
    elif score >= 20:
        state = "bullish"
    elif score <= -55:
        state = "strong_bearish"
    elif score <= -20:
        state = "bearish"
    else:
        state = "mixed"
    return {
        "score": finite(score, 2), "state": state, "bullish_votes": bullish,
        "available_votes": available, "closed_week_trade_date": weekly.index[-1].date().isoformat() if len(weekly) else None,
        "votes": votes,
    }


def atr_trailing_frame(df: pd.DataFrame, multiplier: float = 2.0) -> pd.DataFrame:
    close = df["close"]
    atr = atr_series(df)
    trend_up = close.ewm(span=12, adjust=False).mean() > close.ewm(span=26, adjust=False).mean()
    trails: list[float] = []
    breaches: list[bool] = []
    previous_trail = math.nan
    for i, (price, current_atr, uptrend) in enumerate(zip(close, atr, trend_up)):
        if not math.isfinite(float(current_atr)):
            trails.append(math.nan); breaches.append(False); continue
        raw = float(price - multiplier * current_atr)
        breached = i > 0 and math.isfinite(previous_trail) and float(price) < previous_trail
        if not bool(uptrend) or breached or not math.isfinite(previous_trail):
            current_trail = raw
        else:
            current_trail = max(previous_trail, raw)
        trails.append(current_trail); breaches.append(breached)
        previous_trail = current_trail
    return pd.DataFrame({"atr": atr, "trail": trails, "breach": breaches}, index=df.index)


def atr_trailing_defense(df: pd.DataFrame) -> dict[str, Any]:
    trail = atr_trailing_frame(df)
    price = float(df["close"].iloc[-1])
    atr = float(trail["atr"].iloc[-1])
    defense = float(trail["trail"].iloc[-1])
    distance_atr = (price - defense) / atr if math.isfinite(atr) and atr > 0 else math.nan
    breached = bool(trail["breach"].iloc[-1])
    state = "breached" if breached else "near" if math.isfinite(distance_atr) and distance_atr <= 1 else "above"
    return {
        "atr14": finite(atr), "trailing_defense": finite(defense),
        "distance_atr": finite(distance_atr, 2), "state": state, "multiplier": 2.0,
    }


def rsi_zscore_take_profit(df: pd.DataFrame) -> dict[str, Any]:
    rsi = rsi_series(df["close"])
    score = rolling_zscore(rsi, 20)
    current = float(score.iloc[-1]) if pd.notna(score.iloc[-1]) else math.nan
    previous = float(score.iloc[-2]) if len(score) > 1 and pd.notna(score.iloc[-2]) else math.nan
    if math.isfinite(previous) and previous >= 2 and current < 2:
        state = "cooling_trigger"
    elif current >= 2:
        state = "overheated"
    elif current <= -2:
        state = "oversold"
    else:
        state = "neutral"
    return {"rsi14": finite(rsi.iloc[-1], 2), "zscore20": finite(current, 2), "previous_zscore20": finite(previous, 2), "state": state, "threshold": 2.0}


def break_retest_audit(df: pd.DataFrame, lookback: int = 20, expiry_bars: int = 10) -> dict[str, Any]:
    zone = df["high"].shift(1).rolling(lookback, min_periods=lookback).max()
    atr = atr_series(df)
    events: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None
    latest_state = "idle"
    for i in range(lookback, len(df)):
        price = float(df["close"].iloc[i]); opening = float(df["open"].iloc[i]); level = float(zone.iloc[i])
        current_atr = float(atr.iloc[i]) if pd.notna(atr.iloc[i]) else math.nan
        if active is None:
            previous_close = float(df["close"].iloc[i - 1])
            if math.isfinite(level) and math.isfinite(current_atr) and opening <= level < price and previous_close <= level:
                active = {"breakout_index": i, "breakout_date": df.index[i].date().isoformat(), "level": level, "atr": current_atr}
                latest_state = "armed"
            continue
        elapsed = i - int(active["breakout_index"])
        active_level = float(active["level"]); active_atr = float(active["atr"])
        if price < active_level - active_atr:
            events.append({**active, "status": "failed", "event_date": df.index[i].date().isoformat(), "bars": elapsed})
            active = None; latest_state = "failed"; continue
        if elapsed >= 1 and float(df["low"].iloc[i]) <= active_level + .25 * active_atr and price >= active_level:
            entry = price; stop = active_level - active_atr; risk = max(entry - stop, .01 * entry); target = entry + 2 * risk
            outcome = "open"; outcome_date = None
            horizon = df.iloc[i + 1:i + 1 + expiry_bars]
            for event_date, row in horizon.iterrows():
                stop_hit = float(row["low"]) <= stop; target_hit = float(row["high"]) >= target
                if stop_hit:
                    outcome = "loss"; outcome_date = event_date.date().isoformat(); break
                if target_hit:
                    outcome = "win"; outcome_date = event_date.date().isoformat(); break
            if outcome == "open" and len(horizon) >= expiry_bars:
                outcome = "expired"; outcome_date = horizon.index[-1].date().isoformat()
            events.append({**active, "status": "confirmed", "event_date": df.index[i].date().isoformat(), "bars": elapsed,
                           "entry": finite(entry), "stop": finite(stop), "target": finite(target), "outcome": outcome, "outcome_date": outcome_date})
            active = None; latest_state = "confirmed"; continue
        if elapsed > expiry_bars:
            events.append({**active, "status": "expired", "event_date": df.index[i].date().isoformat(), "bars": elapsed})
            active = None; latest_state = "expired"
    if active is not None:
        latest_state = "armed"
    elif events and events[-1].get("event_date") != df.index[-1].date().isoformat():
        latest_state = "idle"
    confirmed = [x for x in events if x["status"] == "confirmed"]
    wins = sum(x.get("outcome") == "win" for x in confirmed)
    losses = sum(x.get("outcome") == "loss" for x in confirmed)
    outcome_expired = sum(x.get("outcome") == "expired" for x in confirmed)
    outcome_open = sum(x.get("outcome") == "open" for x in confirmed)
    decided = wins + losses
    return {
        "state": latest_state, "active_level": finite(active["level"]) if active else None,
        "event_count": len(events), "confirmed_count": len(confirmed), "wins": wins, "losses": losses,
        "outcome_expired": outcome_expired, "outcome_open": outcome_open, "decided_count": decided,
        "win_rate": finite(wins / decided * 100, 1) if decided else None,
        "recent_events": events[-5:], "rules": {"lookback": lookback, "expiry_bars": expiry_bars, "retest_tolerance_atr": .25, "target_r": 2.0},
    }


PATTERN_SIGNAL_VERSION = "a-etf-pattern-shadow-v1"


def pattern_observation_gate(completed_days: int) -> dict[str, Any]:
    completed = max(int(completed_days), 0)
    status = "ACCUMULATING" if completed < 10 else "EVALUATING" if completed < 20 else "OBSERVING"
    return {
        "completed_days": completed,
        "minimum_completed_days": 10,
        "preferred_completed_days": 20,
        "eligible_for_evaluation": completed >= 10,
        "status": status,
    }


def sequoia_pattern_metric(df: pd.DataFrame) -> dict[str, Any]:
    """ETF-adapted price-pattern labels kept outside production decisions."""
    base = {"signal_version": PATTERN_SIGNAL_VERSION, "mode": "shadow_research_only", "production_change_allowed": False}
    if len(df) < 40:
        return {**base, "status": "UNAVAILABLE", "reason": "requires at least 40 completed qfq bars"}
    values: pd.DataFrame = df.loc[:, ["open", "high", "low", "close", "volume", "amount"]].apply(pd.to_numeric, errors="coerce")
    ohlc: pd.DataFrame = values.loc[:, ["open", "high", "low", "close"]]
    if (
        bool(ohlc.tail(40).isna().to_numpy().any())
        or not np.isfinite(ohlc.tail(40).to_numpy(dtype=float)).all()
        or bool((ohlc.tail(40) <= 0).to_numpy().any())
    ):
        return {**base, "status": "UNAVAILABLE", "reason": "recent OHLCV contains invalid values"}
    close = pd.Series(values["close"], index=df.index, dtype=float)
    current = values.iloc[-1]
    prior_high20 = float(values["high"].iloc[-21:-1].max())
    recent_amount = pd.Series(values.loc[:, "amount"].tail(21), index=values.index[-21:], dtype=float)
    amount_available = bool(
        not recent_amount.isna().to_numpy().any()
        and np.isfinite(recent_amount.to_numpy(dtype=float)).all()
        and not (recent_amount < 0).to_numpy().any()
    )
    amount_ma20 = float(recent_amount.iloc[:-1].mean()) if amount_available else math.nan
    amount_ratio = float(recent_amount.iloc[-1] / amount_ma20) if amount_available and amount_ma20 > 0 else math.nan
    turtle_triggered = bool(
        math.isfinite(prior_high20) and math.isfinite(amount_ratio)
        and current["close"] > prior_high20 and current["close"] > current["open"]
        and current["close"] > close.iloc[-2] and amount_ratio >= 1.0
    )
    tail40, tail10 = values.tail(40), values.tail(10)
    high40, low40 = float(tail40["high"].max()), float(tail40["low"].min())
    high10, low10 = float(tail10["high"].max()), float(tail10["low"].min())
    current_atr = atr_series(values).iloc[-1]
    atr_pct = float(current_atr / current["close"] * 100) if pd.notna(current_atr) and current["close"] > 0 else math.nan
    consolidation_limit = max(8.0, min(15.0, atr_pct * 4)) if math.isfinite(atr_pct) else 10.0
    range40_pct = (high40 / low40 - 1) * 100 if low40 > 0 else math.nan
    range10_pct = (high10 / low10 - 1) * 100 if low10 > 0 else math.nan
    htf_triggered = bool(
        math.isfinite(range40_pct) and range40_pct >= 20
        and math.isfinite(range10_pct) and range10_pct <= consolidation_limit
        and low10 >= high40 * .80 and math.isfinite(amount_ratio) and amount_ratio <= .70
    )
    return {
        **base, "status": "ok", "trade_date": df.index[-1].date().isoformat(),
        "turtle_confirmed": {
            "status": "ok" if amount_available else "UNAVAILABLE",
            "reason": None if amount_available else "21-session amount history is unavailable",
            "triggered": turtle_triggered, "prior_high_20": finite(prior_high20),
            "amount_ratio_20": finite(amount_ratio, 2),
            "rules": {"lookback": 20, "minimum_amount_ratio": 1.0, "requires_bullish_body": True},
        },
        "high_tight_flag": {
            "status": "ok" if amount_available else "UNAVAILABLE",
            "reason": None if amount_available else "21-session amount history is unavailable",
            "triggered": htf_triggered, "range_40_pct": finite(range40_pct, 2),
            "range_10_pct": finite(range10_pct, 2), "atr_pct": finite(atr_pct, 2),
            "consolidation_limit_pct": finite(consolidation_limit, 2),
            "amount_ratio_20": finite(amount_ratio, 2),
            "rules": {"minimum_40d_range_pct": 20, "high_level_ratio": .80, "maximum_amount_ratio": .70},
        },
    }


def rps_breakout_metrics(frames: dict[str, pd.DataFrame]) -> dict[str, dict[str, Any]]:
    """Cross-sectional 20/60/120-session RPS with a 120-day high proximity gate."""
    raw: dict[str, dict[str, float]] = {}
    result: dict[str, dict[str, Any]] = {}
    common_trade_date = max((df.index[-1] for df in frames.values() if len(df)), default=None)
    for symbol, df in frames.items():
        if common_trade_date is not None and (not len(df) or df.index[-1] != common_trade_date):
            result[symbol] = {"status": "UNAVAILABLE", "reason": "latest bar differs from common trade date"}
            continue
        close = pd.Series(pd.to_numeric(df["close"], errors="coerce"), index=df.index, dtype=float)
        high = pd.Series(pd.to_numeric(df["high"], errors="coerce"), index=df.index, dtype=float)
        if (
            len(df) < 121
            or close.tail(121).isna().any()
            or high.tail(120).isna().any()
            or not np.isfinite(close.tail(121).to_numpy(dtype=float)).all()
            or not np.isfinite(high.tail(120).to_numpy(dtype=float)).all()
            or (close.tail(121) <= 0).any()
        ):
            result[symbol] = {"status": "UNAVAILABLE", "reason": "requires 121 valid completed qfq bars"}
            continue
        raw[symbol] = {
            "ret20": float(close.iloc[-1] / close.iloc[-21] - 1),
            "ret60": float(close.iloc[-1] / close.iloc[-61] - 1),
            "ret120": float(close.iloc[-1] / close.iloc[-121] - 1),
            "close": float(close.iloc[-1]), "high120": float(high.tail(120).max()),
        }
    if raw:
        table = pd.DataFrame(raw).T
        for window in (20, 60, 120):
            table[f"rps{window}"] = table[f"ret{window}"].rank(pct=True, method="average") * 100
        for symbol, row in table.iterrows():
            near_high = bool(row["close"] >= row["high120"] * .90)
            result[symbol] = {
                "status": "ok", "rps20": finite(row["rps20"], 1),
                "rps60": finite(row["rps60"], 1), "rps120": finite(row["rps120"], 1),
                "return120_pct": finite(row["ret120"] * 100, 2),
                "distance_from_high120_pct": finite((row["close"] / row["high120"] - 1) * 100, 2),
                "near_high120": near_high, "triggered": bool(row["rps120"] >= 90 and near_high),
            }
    return result


def max_drawdown(returns: pd.Series) -> float:
    equity = (1 + returns.fillna(0)).cumprod()
    drawdown = equity / equity.cummax() - 1
    return float(drawdown.min()) if len(drawdown) else math.nan


def load_frames(db_path: Path, limit: int) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    names = {r["symbol"]: r["name"] for r in db.execute(
        "SELECT symbol,name FROM instruments WHERE market IN ('A','XSHG','XSHE') AND active=1"
    )}
    rows = db.execute(
        """SELECT symbol,trade_date,open,high,low,close,volume,amount,source FROM (
          SELECT *, ROW_NUMBER() OVER (
            PARTITION BY symbol,trade_date
            ORDER BY CASE source WHEN 'iwencai' THEN 1 WHEN 'stock-api' THEN 2 WHEN 'tencent' THEN 3 ELSE 9 END,
                     fetched_at DESC
          ) rn
          FROM daily_bars
          WHERE market IN ('A','XSHG','XSHE') AND adjustment='qfq' AND is_final=1
            AND open>0 AND high>0 AND low>0 AND close>0
            AND high>=max(open,close) AND low<=min(open,close)
        ) WHERE rn=1 ORDER BY symbol,trade_date"""
    ).fetchall()
    db.close()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["symbol"], []).append(dict(row))
    frames: dict[str, pd.DataFrame] = {}
    for symbol, data in grouped.items():
        df = pd.DataFrame(data).tail(limit).copy()
        if len(df) < 60:
            continue
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        df = df.set_index("trade_date").sort_index()
        for col in ("open", "high", "low", "close", "volume", "amount"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        frames[symbol] = df
    return frames, names


def symbol_metrics(df: pd.DataFrame) -> dict[str, Any]:
    close = df["close"]
    returns = close.pct_change()
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    rsi = rsi_series(close)
    hv20 = returns.rolling(20).std() * np.sqrt(252)
    hv_pct = hv20.rolling(120, min_periods=60).rank(pct=True) * 100
    vol_ma20 = df["volume"].rolling(20).mean()
    amount_ma20 = df["amount"].rolling(20).mean()
    ret20 = close.pct_change(20)
    ret60 = close.pct_change(60)
    trend = 1 if ema12.iloc[-1] > ema26.iloc[-1] else -1
    volume_confirm = 1 if df["volume"].iloc[-1] > vol_ma20.iloc[-1] else 0
    technical_vote = trend + volume_confirm
    if rsi.iloc[-1] < 30:
        technical_vote += 1
    elif rsi.iloc[-1] > 70:
        technical_vote -= 1
    return {
        "trade_date": df.index[-1].date().isoformat(),
        "close": finite(close.iloc[-1]),
        "ret20": finite(ret20.iloc[-1] * 100),
        "ret60": finite(ret60.iloc[-1] * 100),
        "rsi14": finite(rsi.iloc[-1], 2),
        "ema12": finite(ema12.iloc[-1]),
        "ema26": finite(ema26.iloc[-1]),
        "technical_vote": int(technical_vote),
        "hv20_annualized": finite(hv20.iloc[-1] * 100),
        "hv_percentile": finite(hv_pct.iloc[-1], 2),
        "max_drawdown60": finite(max_drawdown(returns.tail(60)) * 100),
        "amount_ma20": finite(amount_ma20.iloc[-1], 2),
        "signal_enhancement": {
            "multi_timeframe": multi_timeframe_alignment(df),
            "atr_defense": atr_trailing_defense(df),
            "rsi_take_profit": rsi_zscore_take_profit(df),
            "break_retest": break_retest_audit(df),
        },
    }


def sample_stats(values: list[float]) -> dict[str, Any]:
    clean = [float(x) for x in values if math.isfinite(float(x))]
    if not clean:
        return {"count": 0, "average_pct": None, "median_pct": None, "positive_rate": None}
    return {
        "count": len(clean), "average_pct": finite(np.mean(clean) * 100, 3),
        "median_pct": finite(np.median(clean) * 100, 3),
        "positive_rate": finite(sum(x > 0 for x in clean) / len(clean) * 100, 1),
    }


def alignment_score_series(df: pd.DataFrame) -> pd.Series:
    close = df["close"]
    weekly = closed_weekly_frame(df)
    weekly_close = weekly["close"]
    weekly_votes = pd.DataFrame(index=weekly.index)
    weekly_fast = weekly_close.ewm(span=4, adjust=False).mean(); weekly_slow = weekly_close.ewm(span=10, adjust=False).mean()
    weekly_sma = weekly_close.rolling(10).mean(); weekly_rsi = rsi_series(weekly_close)
    weekly_votes["ema"] = (weekly_fast > weekly_slow).astype(float)
    weekly_votes["sma"] = (weekly_close > weekly_sma).astype(float).where(weekly_sma.notna())
    weekly_votes["rsi"] = (weekly_rsi > 50).astype(float).where(weekly_rsi.notna())
    weekly_daily = weekly_votes.astype(float).reindex(df.index, method="ffill")
    votes = pd.DataFrame(index=df.index)
    votes["d_ema"] = (close.ewm(span=12, adjust=False).mean() > close.ewm(span=26, adjust=False).mean()).astype(float)
    daily_sma = close.rolling(20).mean(); daily_rsi = rsi_series(close)
    votes["d_sma"] = (close > daily_sma).astype(float).where(daily_sma.notna())
    votes["d_rsi"] = (daily_rsi > 50).astype(float).where(daily_rsi.notna())
    for column in weekly_daily:
        votes[f"w_{column}"] = weekly_daily[column]
    sma20 = close.rolling(20).mean(); sma60 = close.rolling(60).mean(); ret60 = close.pct_change(60)
    votes["l_close"] = (close > sma60).astype(float).where(sma60.notna())
    votes["l_sma"] = (sma20 > sma60).astype(float).where(sma60.notna())
    votes["l_ret"] = (ret60 > 0).astype(float).where(ret60.notna())
    available = votes.notna().sum(axis=1).replace(0, np.nan)
    return (2 * votes.sum(axis=1) / available - 1) * 100


def historical_feature_validation(frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    aligned: list[float] = []; mixed: list[float] = []; breaches: list[float] = []; cooling: list[float] = []
    for df in frames.values():
        close = df["close"]
        forward5 = close.shift(-5) / close - 1
        alignment = alignment_score_series(df)
        for value, future in zip(alignment, forward5):
            if not math.isfinite(float(future)) or not math.isfinite(float(value)):
                continue
            (aligned if value >= 55 else mixed).append(float(future))
        trail = atr_trailing_frame(df)
        breaches.extend(float(future) for flag, future in zip(trail["breach"], forward5) if bool(flag) and math.isfinite(float(future)))
        rsi_z = rolling_zscore(rsi_series(close), 20)
        cool = (rsi_z.shift(1) >= 2) & (rsi_z < 2)
        cooling.extend(float(future) for flag, future in zip(cool, forward5) if bool(flag) and math.isfinite(float(future)))
    aligned_stats = sample_stats(aligned); mixed_stats = sample_stats(mixed)
    return {
        "basis": "closed qfq daily bars; forward 5-session close return; research-only",
        "multi_timeframe": {
            "strong_alignment": aligned_stats, "other_states": mixed_stats,
            "average_return_lift_pct": finite((aligned_stats.get("average_pct") or 0) - (mixed_stats.get("average_pct") or 0), 3),
        },
        "atr_breach": {**sample_stats(breaches), "interpretation": "forward return after close breaches prior ratcheted ATR defense"},
        "rsi_cooling": {**sample_stats(cooling), "interpretation": "forward return after RSI Z-score cools below +2"},
    }


def enhancement_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    enhancements = [x["signal_enhancement"] for x in items]
    alignment_states = {state: sum(x["multi_timeframe"]["state"] == state for x in enhancements) for state in
                        ("strong_bullish", "bullish", "mixed", "bearish", "strong_bearish")}
    atr_states = {state: sum(x["atr_defense"]["state"] == state for x in enhancements) for state in ("above", "near", "breached")}
    rsi_states = {state: sum(x["rsi_take_profit"]["state"] == state for x in enhancements) for state in
                  ("overheated", "cooling_trigger", "neutral", "oversold")}
    break_states = {state: sum(x["break_retest"]["state"] == state for x in enhancements) for state in
                    ("armed", "confirmed", "failed", "expired", "idle")}
    confirmed = sum(x["break_retest"]["confirmed_count"] for x in enhancements)
    wins = sum(x["break_retest"]["wins"] for x in enhancements)
    losses = sum(x["break_retest"]["losses"] for x in enhancements)
    outcome_expired = sum(x["break_retest"]["outcome_expired"] for x in enhancements)
    outcome_open = sum(x["break_retest"]["outcome_open"] for x in enhancements)
    decided = wins + losses
    return {
        "multi_timeframe": alignment_states, "atr_defense": atr_states, "rsi_take_profit": rsi_states,
        "break_retest": {**break_states, "historical_confirmed": confirmed, "decided_count": decided,
                         "wins": wins, "losses": losses, "outcome_expired": outcome_expired, "outcome_open": outcome_open,
                         "win_rate": finite(wins / decided * 100, 1) if decided else None},
    }


def history_coverage(frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    counts = [len(frame) for frame in frames.values()]
    dates = [index for frame in frames.values() for index in (frame.index.min(), frame.index.max()) if pd.notna(index)]
    return {
        "symbols": len(counts), "minimum_bars": min(counts, default=0),
        "median_bars": int(np.median(counts)) if counts else 0, "maximum_bars": max(counts, default=0),
        "symbols_at_least_260": sum(count >= 260 for count in counts),
        "start_date": min(dates).date().isoformat() if dates else None,
        "end_date": max(dates).date().isoformat() if dates else None,
    }


def portfolio_risk(frames: dict[str, pd.DataFrame], symbols: list[str]) -> dict[str, Any]:
    returns = pd.concat({s: frames[s]["close"].pct_change() for s in symbols}, axis=1).dropna().tail(120)
    if returns.empty:
        return {}
    portfolio = returns.mean(axis=1)
    var95 = float(portfolio.quantile(.05))
    tail = portfolio[portfolio <= var95]
    return {
        "symbols": symbols,
        "observations": len(portfolio),
        "annualized_volatility_pct": finite(portfolio.std() * np.sqrt(252) * 100),
        "var95_daily_pct": finite(var95 * 100),
        "cvar95_daily_pct": finite(tail.mean() * 100),
        "max_drawdown_pct": finite(max_drawdown(portfolio) * 100),
    }


def correlation_summary(frames: dict[str, pd.DataFrame], symbols: list[str]) -> dict[str, Any]:
    returns = pd.concat({s: frames[s]["close"].pct_change() for s in symbols}, axis=1).dropna().tail(120)
    if returns.empty:
        return {}
    corr = returns.corr()
    pairs = []
    for i, left in enumerate(corr.columns):
        for right in corr.columns[i + 1:]:
            pairs.append({"left": left, "right": right, "correlation": finite(corr.loc[left, right], 3)})
    pairs.sort(key=lambda x: abs(x["correlation"] or 0), reverse=True)
    mask = np.triu(np.ones(corr.shape, dtype=bool), 1)
    values = corr.where(mask).stack()
    return {
        "observations": len(returns),
        "mean_pairwise_correlation": finite(values.mean(), 3),
        "highest_pairs": pairs[:10],
    }


def execution_estimate(metric: dict[str, Any], order_cny: float) -> dict[str, Any]:
    avg_amount = metric.get("amount_ma20") or 0
    participation = order_cny / avg_amount if avg_amount > 0 else math.nan
    # Conservative research-only square-root impact proxy; calibrated later from independently archived market-impact samples.
    impact_bps = 2 + 10 * math.sqrt(max(participation, 0)) if math.isfinite(participation) else math.nan
    return {
        "order_cny": order_cny,
        "participation_pct": finite(participation * 100, 3),
        "estimated_impact_bps": finite(impact_bps, 2),
        "formula": "2 + 10*sqrt(order/avg_amount_20d)",
    }


def generate(db_path: Path, out_path: Path, history_path: Path, limit: int = 320) -> dict[str, Any]:
    frames, names = load_frames(db_path, limit)
    metrics = {symbol: symbol_metrics(df) for symbol, df in frames.items()}
    formal_count = len(metrics)
    defense_monitor: list[dict[str, Any]] = []
    universe_path = ROOT / "data/etf-universe.json"
    if universe_path.exists():
        universe = json.loads(universe_path.read_text(encoding="utf-8"))
        if db_path.resolve() == DEFAULT_DB.resolve():
            day = max((metric["trade_date"] for metric in metrics.values()), default=None)
            if day is None:
                raise ValueError("model-lab has no finalized qfq session")
            formal = formal_rows_at([row for row in universe["items"] if row["tier"] == "formal"], day)
            formal_count = expected_pool_size(day)
            require_pool_rows(formal, len(formal), formal_count, config=True)
            rotation_codes = {row["code"] for row in formal if row["asset_layer"] == "rotation"}
            defense_codes = {row["code"] for row in formal if row["asset_layer"] == "defense"}
            defense_monitor = [
                {"symbol": symbol, "name": names.get(symbol, symbol), **metrics[symbol]}
                for symbol in sorted(set(metrics) & defense_codes)
            ]
            frames = {symbol: frame for symbol, frame in frames.items() if symbol in rotation_codes}
            metrics = {symbol: metric for symbol, metric in metrics.items() if symbol in rotation_codes}
    table = pd.DataFrame(metrics).T
    for col in ("ret20", "ret60", "technical_vote", "hv20_annualized", "max_drawdown60"):
        table[col] = pd.to_numeric(table[col], errors="coerce")
    table["factor_score"] = (
        .35 * zscore(table["ret20"]) + .25 * zscore(table["ret60"])
        + .20 * zscore(table["technical_vote"]) - .10 * zscore(table["hv20_annualized"])
        + .10 * zscore(table["max_drawdown60"])
    )
    ranked = list(table.sort_values("factor_score", ascending=False).index)
    top = ranked[:12]
    rps_metrics = rps_breakout_metrics(frames)
    pattern_metrics = {symbol: sequoia_pattern_metric(frame) for symbol, frame in frames.items()}
    prior_pattern_dates: set[str] = set()
    if history_path.exists():
        for line in history_path.read_text(encoding="utf-8").splitlines():
            try:
                prior = json.loads(line)
            except json.JSONDecodeError:
                continue
            research = prior.get("pattern_research") if isinstance(prior, dict) else None
            if isinstance(research, dict) and prior.get("latest_trade_date"):
                prior_pattern_dates.add(str(prior["latest_trade_date"]))
    current_trade_date = max((metric["trade_date"] for metric in metrics.values()), default=None)
    completed_pattern_days = len(prior_pattern_dates | ({current_trade_date} if current_trade_date else set()))
    items = []
    for symbol in ranked:
        metric = metrics[symbol]
        items.append({
            "symbol": symbol,
            "name": names.get(symbol, symbol),
            **metric,
            "factor_score": finite(table.loc[symbol, "factor_score"]),
            "shadow_rank": ranked.index(symbol) + 1,
            "execution": execution_estimate(metric, 100_000),
        })
    snapshot = {
        "schema_version": 1,
        "mode": "shadow_research_only",
        "production_weights_changed": False,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "latest_trade_date": max((x["trade_date"] for x in metrics.values()), default=None),
        "universe_count": len(items),
        "formal_universe_count": formal_count,
        "rotation_universe_count": len(items),
        "defense_monitor": defense_monitor,
        "minimum_observations": 60,
        "factor_definition": {
            "ret20": .35, "ret60": .25, "technical_vote": .20,
            "volatility_penalty": -.10, "drawdown_quality": .10,
        },
        "shadow_top12": top,
        "portfolio_risk": portfolio_risk(frames, top),
        "correlation": correlation_summary(frames, top),
        "items": items,
        "pattern_research": {
            "schema_version": 1,
            "signal_version": PATTERN_SIGNAL_VERSION,
            "mode": "shadow_research_only",
            "production_change_allowed": False,
            "production_weights_changed": False,
            "formal_signal_logic_changed": False,
            "basis": "completed qfq daily bars; cross-sectional ETF RPS and ATR-adaptive price patterns",
            "signals": {
                "rps_breakout": {"rps_window": 120, "threshold": 90, "minimum_high_proximity": .90},
                "high_tight_flag": {"momentum_range_40d_pct": 20, "consolidation": "clamp(4*ATR%,8%,15%)", "maximum_amount_ratio": .70},
                "turtle_confirmed": {"lookback": 20, "minimum_amount_ratio": 1.0, "requires_bullish_body": True},
            },
            "coverage": {
                "requested": len(frames),
                "evaluated": sum(value.get("status") == "ok" for value in pattern_metrics.values()),
                "amount_evaluated": sum(value.get("turtle_confirmed", {}).get("status") == "ok" for value in pattern_metrics.values()),
                "rps_evaluated": sum(value.get("status") == "ok" for value in rps_metrics.values()),
                "unavailable": sum(value.get("status") != "ok" for value in pattern_metrics.values()),
            },
            "summary": {
                "rps_breakout": sum(value.get("triggered") is True for value in rps_metrics.values()),
                "high_tight_flag": sum(value.get("high_tight_flag", {}).get("triggered") is True for value in pattern_metrics.values()),
                "turtle_confirmed": sum(value.get("turtle_confirmed", {}).get("triggered") is True for value in pattern_metrics.values()),
            },
            "observation_gate": pattern_observation_gate(completed_pattern_days),
            "items": [
                {
                    "symbol": symbol,
                    "name": names.get(symbol, symbol),
                    "rps_breakout": rps_metrics.get(symbol, {"status": "UNAVAILABLE"}),
                    "high_tight_flag": pattern_metrics[symbol].get("high_tight_flag"),
                    "turtle_confirmed": pattern_metrics[symbol].get("turtle_confirmed"),
                    "status": pattern_metrics[symbol].get("status", "UNAVAILABLE"),
                }
                for symbol in ranked
            ],
        },
        "signal_enhancement": {
            "version": "A ETF Sidecar Signals v1",
            "production_role": "shadow_filter_and_audit_only",
            "formal_signal_logic_changed": False,
            "methodology_provenance": "independent Python implementation from public methodology descriptions; no Pine source embedded",
            "coverage": history_coverage(frames),
            "feature_parameters": {
                "multi_timeframe": {"timeframes": ["D", "closed W-FRI", "60D"], "strong_threshold": 55, "methods_per_timeframe": 3},
                "atr_defense": {"atr_method": "Wilder EMA", "atr_length": 14, "multiple": 2.0, "trigger": "close below prior ratcheted trail"},
                "rsi_take_profit": {"rsi_length": 14, "zscore_window": 20, "threshold": 2.0, "trigger": "cross below +2 from above"},
                "break_retest": {"breakout_lookback": 20, "retest_tolerance_atr": .25, "expiry_bars": 10, "stop_atr": 1.0, "target_r": 2.0},
            },
            "summary": enhancement_summary(items),
            "historical_validation": historical_feature_validation(frames),
            "features": [
                "closed multi-timeframe alignment",
                "2x ATR ratcheted defense",
                "RSI14 rolling Z-score take-profit",
                "20-session breakout-retest state machine",
            ],
        },
        "promotion_gate": {
            "minimum_trading_days": 20,
            "required_checks": ["rank_ic", "hit_rate", "max_drawdown", "turnover", "net_of_cost_increment"],
        },
    }
    # Prepare both destinations before publishing either artifact. The public
    # snapshot is replaced last, after the matching history row is durable.
    out_path.parent.mkdir(parents=True, exist_ok=True)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history: list[dict[str, Any]] = []
    if history_path.exists():
        for line in history_path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                if item.get("latest_trade_date") != snapshot["latest_trade_date"]:
                    history.append(item)
            except json.JSONDecodeError:
                continue
    history.append(snapshot)
    history = sorted(history, key=lambda x: x.get("latest_trade_date") or "")[-500:]
    snapshot_text = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    history_text = "".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n" for x in history)
    atomic_write_text(history_path, history_text)
    atomic_write_text(out_path, snapshot_text)
    return snapshot


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--history", type=Path, default=DEFAULT_HISTORY)
    parser.add_argument("--limit", type=int, default=320)
    args = parser.parse_args()
    snapshot = generate(args.db, args.out, args.history, args.limit)
    print(json.dumps({
        "status": "ok", "mode": snapshot["mode"], "universe": snapshot["universe_count"],
        "trade_date": snapshot["latest_trade_date"], "top12": snapshot["shadow_top12"],
    }, ensure_ascii=False))
    return 0 if snapshot["universe_count"] >= 82 else 2


if __name__ == "__main__":
    raise SystemExit(main())
