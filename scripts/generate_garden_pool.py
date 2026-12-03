#!/usr/bin/env python3
"""Generate the dated formal compass pool from the canonical ETF universe.

The canonical universe lives in data/etf-universe.json.

Output:
- public/data/etf-garden-pool.json

K线 / 行情来自 stock-api package v2.7.3，结构与 etf-screening-report.json 保持一致，
方便 momentum.astro 切换 DATA_URL。
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

if __package__:
    from . import check_a_share_cron_gate as calendar
    from .etf_bar_cache import DEFAULT_DB, read_only as cache_read_only, connect as cache_connect, get_bars as cache_get_bars, upsert_bars as cache_upsert_bars, upsert_instruments
    from .formal_etf_pool import ALL_NEW_MEMBERS, MINIMUM_COVERAGE, MINIMUM_MODEL_BARS, NEW_RESEARCH_IDENTITIES, VERIFIED_QFQ_SOURCES, active_new_members, expected_pool_size, formal_rows_at, iso_day, positive_price, require_pool_rows, require_price_evidence
    from .update_a_share_bar_cache import fetch_verified_history, valid_ohlc
else:
    import check_a_share_cron_gate as calendar
    from etf_bar_cache import DEFAULT_DB, read_only as cache_read_only, connect as cache_connect, get_bars as cache_get_bars, upsert_bars as cache_upsert_bars, upsert_instruments
    from formal_etf_pool import ALL_NEW_MEMBERS, MINIMUM_COVERAGE, MINIMUM_MODEL_BARS, NEW_RESEARCH_IDENTITIES, VERIFIED_QFQ_SOURCES, active_new_members, expected_pool_size, formal_rows_at, iso_day, positive_price, require_pool_rows, require_price_evidence
    from update_a_share_bar_cache import fetch_verified_history, valid_ohlc

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DATA = ROOT / "public" / "data"
OUT_JSON = PUBLIC_DATA / "etf-garden-pool.json"
SCRATCH_ROOT = Path.home() / ".hermes/cache/scratch"
STOCK_API_PACKAGE = "stock-api@2.7.3"

# 71只基础池；加载规范研究宇宙后扩展为正式池。
GARDEN_POOL: list[dict[str, str]] = [
    # 第一张 28
    {"name": "上证50ETF华夏", "code": "510050", "market": "XSHG", "type": "宽基"},
    {"name": "沪深300ETF易方达", "code": "510310", "market": "XSHG", "type": "宽基"},
    {"name": "中证500ETF南方", "code": "510500", "market": "XSHG", "type": "宽基"},
    {"name": "中证1000ETF南方", "code": "512100", "market": "XSHG", "type": "宽基"},
    {"name": "中证2000ETF华泰柏瑞", "code": "563300", "market": "XSHG", "type": "宽基"},
    {"name": "创业板ETF易方达", "code": "159915", "market": "XSHE", "type": "宽基"},
    {"name": "科创50ETF华夏", "code": "588000", "market": "XSHG", "type": "宽基"},
    {"name": "恒生ETF华夏", "code": "159920", "market": "XSHE", "type": "海外"},
    {"name": "恒生科技ETF华夏", "code": "513180", "market": "XSHG", "type": "海外"},
    {"name": "恒生医疗ETF博时", "code": "513060", "market": "XSHG", "type": "海外"},
    {"name": "标普500ETF博时", "code": "513500", "market": "XSHG", "type": "海外"},
    {"name": "纳指ETF广发", "code": "159941", "market": "XSHE", "type": "海外"},
    {"name": "道琼斯ETF鹏华", "code": "513400", "market": "XSHG", "type": "海外"},
    {"name": "标普生物科技ETF嘉实", "code": "159502", "market": "XSHE", "type": "行业"},
    {"name": "德国ETF华安", "code": "513030", "market": "XSHG", "type": "海外"},
    {"name": "法国ETF华安", "code": "513080", "market": "XSHG", "type": "海外"},
    {"name": "日经ETF华夏", "code": "513520", "market": "XSHG", "type": "海外"},
    {"name": "沙特ETF南方", "code": "159329", "market": "XSHE", "type": "海外"},
    {"name": "印度基金LOF", "code": "164824", "market": "XSHE", "type": "海外"},
    {"name": "东南亚科技ETF华泰柏瑞", "code": "513730", "market": "XSHG", "type": "海外"},
    {"name": "中韩半导体ETF华泰柏瑞", "code": "513310", "market": "XSHG", "type": "海外"},
    {"name": "教育ETF博时", "code": "513360", "market": "XSHG", "type": "行业"},
    {"name": "消费ETF汇添富", "code": "159928", "market": "XSHE", "type": "行业"},
    {"name": "酒ETF鹏华", "code": "512690", "market": "XSHG", "type": "行业"},
    {"name": "医药ETF广发", "code": "159938", "market": "XSHE", "type": "行业"},
    {"name": "农业ETF富国", "code": "159825", "market": "XSHE", "type": "行业"},
    {"name": "半导体ETF国联安", "code": "512480", "market": "XSHG", "type": "行业"},
    {"name": "红利ETF易方达", "code": "515180", "market": "XSHG", "type": "行业"},
    # 第二张新增
    {"name": "养殖ETF国泰", "code": "159865", "market": "XSHE", "type": "行业"},
    {"name": "科技ETF华宝", "code": "515000", "market": "XSHG", "type": "行业"},
    {"name": "电子ETF华宝", "code": "515260", "market": "XSHG", "type": "行业"},
    {"name": "游戏ETF华夏", "code": "159869", "market": "XSHE", "type": "行业"},
    {"name": "创新药ETF银华", "code": "159992", "market": "XSHE", "type": "行业"},
    {"name": "航空航天ETF华夏", "code": "159227", "market": "XSHE", "type": "行业"},
    {"name": "房地产ETF南方", "code": "512200", "market": "XSHG", "type": "行业"},
    {"name": "金融地产ETF广发", "code": "159940", "market": "XSHE", "type": "行业"},
    {"name": "可转债ETF博时", "code": "511380", "market": "XSHG", "type": "行业"},
    {"name": "钢铁ETF国泰", "code": "515210", "market": "XSHG", "type": "行业"},
    {"name": "传媒ETF广发", "code": "512980", "market": "XSHG", "type": "行业"},
    {"name": "信息技术ETF广发", "code": "159939", "market": "XSHE", "type": "行业"},
    {"name": "物流ETF银华", "code": "516530", "market": "XSHG", "type": "行业"},
    {"name": "银行ETF华宝", "code": "512800", "market": "XSHG", "type": "行业"},
    {"name": "养老ETF华宝", "code": "516560", "market": "XSHG", "type": "行业"},
    {"name": "电池ETF广发", "code": "159755", "market": "XSHE", "type": "行业"},
    {"name": "化工ETF鹏华", "code": "159870", "market": "XSHE", "type": "行业"},
    {"name": "汽车ETF国泰", "code": "516110", "market": "XSHG", "type": "行业"},
    {"name": "基建ETF银华", "code": "516950", "market": "XSHG", "type": "行业"},
    {"name": "医疗ETF华宝", "code": "512170", "market": "XSHG", "type": "行业"},
    {"name": "军工ETF国泰", "code": "512660", "market": "XSHG", "type": "行业"},
    {"name": "数字经济ETF鹏扬", "code": "560800", "market": "XSHG", "type": "行业"},
    {"name": "计算机ETF天弘", "code": "159998", "market": "XSHE", "type": "行业"},
    {"name": "豆粕ETF华夏", "code": "159985", "market": "XSHE", "type": "商品"},
    {"name": "煤炭ETF国泰", "code": "515220", "market": "XSHG", "type": "行业"},
    {"name": "家电ETF国泰", "code": "159996", "market": "XSHE", "type": "行业"},
    {"name": "证券ETF国泰", "code": "512880", "market": "XSHG", "type": "行业"},
    {"name": "旅游ETF富国", "code": "159766", "market": "XSHE", "type": "行业"},
    # 第三张新增
    {"name": "稀土ETF嘉实", "code": "516150", "market": "XSHG", "type": "行业"},
    {"name": "金融科技ETF华宝", "code": "159851", "market": "XSHE", "type": "行业"},
    {"name": "上证指数ETF富国", "code": "510210", "market": "XSHG", "type": "宽基"},
    {"name": "软件ETF嘉实", "code": "159852", "market": "XSHE", "type": "行业"},
    {"name": "通信ETF国泰", "code": "515880", "market": "XSHG", "type": "行业"},
    {"name": "有色金属ETF南方", "code": "512400", "market": "XSHG", "type": "行业"},
    {"name": "华宝油气LOF", "code": "162411", "market": "XSHE", "type": "商品"},
    {"name": "人工智能ETF华富", "code": "515980", "market": "XSHG", "type": "行业"},
    {"name": "工业母机ETF国泰", "code": "159667", "market": "XSHE", "type": "行业"},
    {"name": "环保ETF广发", "code": "512580", "market": "XSHG", "type": "行业"},
    {"name": "黄金ETF华安", "code": "518880", "market": "XSHG", "type": "商品"},
    {"name": "电力ETF广发", "code": "159611", "market": "XSHE", "type": "行业"},
    {"name": "机器人ETF华夏", "code": "562500", "market": "XSHG", "type": "行业"},
    {"name": "电网设备ETF华夏", "code": "159326", "market": "XSHE", "type": "行业"},
    {"name": "光伏ETF华泰柏瑞", "code": "515790", "market": "XSHG", "type": "行业"},
]

UNIVERSE_PATH = ROOT / "data" / "etf-universe.json"
UNIVERSE = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
RESEARCH_POOL: list[dict[str, Any]] = UNIVERSE["items"]
FORMAL_POOL: list[dict[str, Any]] = [item for item in RESEARCH_POOL if item["tier"] == "formal"]
_base_codes = {item["code"] for item in GARDEN_POOL}
_expected_base_codes = {item["code"] for item in RESEARCH_POOL if item["origin"] == "base71"}
if _base_codes != _expected_base_codes:
    raise RuntimeError("base71 list and canonical ETF universe diverged")
GARDEN_POOL = FORMAL_POOL

PARAMS = {
    "ma_period": 20,
    "trend_window": 5,
    "short_days": 3,
    "short_threshold": -5.0,
    "sort_period": 20,
    "holding_count": 5,
    "slope_short_window": 20,
    "slope_long_window": 60,
}

DEFENSIVE_ASSETS = [
    {"name": "十年国债ETF国泰", "code": "511260", "role": "利率防守"},
    {"name": "公司债ETF易方达", "code": "511110", "role": "信用债防守"},
    {"name": "黄金ETF华安", "code": "518880", "role": "避险资产"},
    {"name": "红利低波ETF华泰柏瑞", "code": "512890", "role": "权益防守"},
]

# 正式池中的债券/防守观察代码；货币基金不在正式池内。
GARDEN_CASH = {"511260", "511110"}


def market_prefix(market: str) -> str:
    return "SH" if market == "XSHG" else "SZ"


def safe_float(v: Any) -> float:
    try:
        return float(v)
    except Exception:
        return math.nan


def sanitize_for_json(value: Any) -> Any:
    """Recursively convert non-finite numerics to JSON null."""
    if isinstance(value, dict):
        return {key: sanitize_for_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_for_json(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else math.nan


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    if not math.isfinite(value):
        return low
    return max(low, min(high, value))


def pct(a: float, b: float) -> float:
    return (a / b - 1) * 100 if b and math.isfinite(a) and math.isfinite(b) else math.nan


def calc_slope_momentum(closes: list[float]) -> float:
    valid = [x for x in closes if math.isfinite(x) and x > 0]
    if len(valid) < 3:
        return math.nan
    logs = [math.log(x) for x in valid]
    n = len(logs)
    xs = list(range(1, n + 1))
    mean_x = avg([float(x) for x in xs])
    mean_y = avg(logs)
    numerator = sum((x - mean_x) * (logs[i] - mean_y) for i, x in enumerate(xs))
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator == 0:
        return math.nan
    slope = numerator / denominator
    intercept = mean_y - slope * mean_x
    fitted = [intercept + slope * x for x in xs]
    ss_res = sum((logs[i] - fitted[i]) ** 2 for i in range(n))
    ss_tot = sum((y - mean_y) ** 2 for y in logs)
    r2 = 0.0 if ss_tot == 0 else max(0.0, 1 - ss_res / ss_tot)
    annualized_return = math.exp(slope * 250) - 1
    return annualized_return * r2


def trading_risk(row: dict[str, Any], risk_flags: list[str]) -> tuple[float, str]:
    """交易风险与趋势强度解耦：高动量不能自动等于低风险。"""
    ret3 = safe_float(row.get("ret3"))
    ret5 = safe_float(row.get("ret5"))
    ret20 = safe_float(row.get("ret20"))
    close_position = safe_float(row.get("close_position"))
    volume_ratio = safe_float(row.get("volume_ratio"))
    ma20 = safe_float(row.get("ma20"))
    price = safe_float(row.get("price"))
    distance_ma20 = pct(price, ma20) if math.isfinite(ma20) and ma20 > 0 else 0.0

    risk = 18.0
    risk += clamp(max(ret3 - 4, 0) * 3.0, 0, 18)
    risk += clamp(max(ret5 - 7, 0) * 2.4, 0, 18)
    risk += clamp(max(ret20 - 18, 0) * 1.1, 0, 24)
    risk += clamp(max(distance_ma20 - 8, 0) * 1.4, 0, 18)
    if close_position < 0.25:
        risk += 12
    elif close_position < 0.4:
        risk += 7
    if volume_ratio < 0.75 and ret3 > 2:
        risk += 10
    if not row.get("checks", {}).get("price_above_ma"):
        risk += 16
    risk += min(len(set(risk_flags)) * 5, 20)
    risk = round(clamp(risk), 1)
    level = "高" if risk >= 60 else ("中" if risk >= 35 else "低")
    return risk, level


def trade_state(row: dict[str, Any], risk_level: str, risk_flags: list[str]) -> tuple[str, str, int]:
    score = safe_float(row.get("signal_score"))
    status = row.get("status")
    cooldown = "止盈观察" if ("高位过热" in risk_flags or "缩量冲高" in risk_flags) else (
        "止损观察" if ("破位加速" in risk_flags or "跌破20日线" in risk_flags) else "正常"
    )
    if status != "core":
        return ("退出" if score < 48 else "观察", cooldown, 0)
    if risk_level == "高" or cooldown == "止盈观察":
        # "禁止追高" is presentation guidance, not an execution state.
        return "观察", "止盈观察", 0
    if risk_level == "中":
        return "回踩候选", cooldown, 0
    if score >= 76:
        return "可持有", cooldown, 15
    return "观察", cooldown, 0


def trading_agent_decision(row: dict[str, Any]) -> dict[str, Any]:
    ret3 = safe_float(row.get("ret3"))
    ret5 = safe_float(row.get("ret5"))
    ret20 = safe_float(row.get("ret20"))
    slope20 = safe_float(row.get("slope20_score"))
    slope60 = safe_float(row.get("slope60_score"))
    close_position = safe_float(row.get("close_position"))
    volume_ratio = safe_float(row.get("volume_ratio"))
    risk_flags = list(row.get("risk_flags") or [])
    checks = row.get("checks", {})

    short_score = clamp((ret5 + 5) / 15 * 100)
    trend_quality = clamp((slope20 + 0.2) / 1.6 * 100)
    medium_trend = clamp((slope60 + 0.2) / 1.4 * 100)
    relative_strength = clamp((ret20 + 8) / 28 * 100)
    flow_quality = clamp((volume_ratio - 0.6) / 1.2 * 100)
    position_score = clamp(close_position * 100)
    risk_score = clamp(100 - len(risk_flags) * 14)

    score = round(
        short_score * 0.18
        + trend_quality * 0.18
        + medium_trend * 0.12
        + relative_strength * 0.12
        + flow_quality * 0.13
        + position_score * 0.10
        + risk_score * 0.17,
        2,
    )

    if close_position > 0.9 and ret5 > 8:
        risk_flags.append("高位过热")
    if volume_ratio < 0.7 and ret3 > 3:
        risk_flags.append("缩量冲高")
    if ret3 < -5 and close_position < 0.25:
        risk_flags.append("破位加速")

    bull = []
    bear = []
    if ret5 > 0 and slope20 > 0:
        bull.append("短线动量与20日趋势同向")
    if checks.get("price_above_ma") and checks.get("ma_rising"):
        bull.append("价格站上MA20且均线抬升")
    if volume_ratio >= 1.2:
        bull.append("成交放量，资金参与度提升")
    if close_position >= 0.75:
        bull.append("收在日内高位，尾盘承接较强")
    if ret20 > 8:
        bull.append("20日相对强势延续")

    if not checks.get("price_above_ma"):
        bear.append("仍在MA20下方，趋势修复未完成")
    if close_position < 0.4:
        bear.append("收盘位置偏弱，次日承接需验证")
    if ret5 > 10 or close_position > 0.92:
        bear.append("短线位置偏高，追高性价比下降")
    if volume_ratio < 0.7:
        bear.append("成交不足，信号质量打折")
    if ret3 < -5:
        bear.append("近3日回撤较深，惯性风险仍在")

    # 趋势强度和交易风险分别计算，动作由两者共同决定。
    strength_level = "A" if score >= 78 else ("B" if score >= 65 else ("C" if score >= 52 else "D"))
    risk_value, risk_name = trading_risk({**row, "signal_score": score}, risk_flags)
    action, cooldown, weight = trade_state({**row, "signal_score": score}, risk_name, risk_flags)
    stance = "趋势占优" if row.get("status") == "core" else ("分歧观察" if score >= 48 else "风控占优")

    return {
        "signal_score": score,
        "score": score,
        "strength_level": strength_level,
        "trading_risk_score": risk_value,
        "action": action,
        "trade_state": action,
        "suggested_weight": weight,
        "cooldown_state": cooldown,
        "agent_bull": bull[:3] or ["暂无明确多头优势"],
        "agent_bear": bear[:3] or ["暂无主要空头压制"],
        "risk_flags": list(dict.fromkeys(risk_flags)),
        "risk_penalty": len(set(risk_flags)),
        "risk_level": risk_name,
        "portfolio_verdict": f"趋势{strength_level}｜{action}｜交易风险{risk_name}",
        "agent_scores": {
            "动量Agent": round((short_score + trend_quality) / 2, 1),
            "量能Agent": round(flow_quality, 1),
            "风险Agent": round(100 - risk_value, 1),
            "组合经理": score,
        },
    }


def detect_market_regime(rows: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [r for r in rows if math.isfinite(safe_float(r.get("signal_score")))]
    strong_count = len([r for r in valid if safe_float(r.get("signal_score")) >= 70])
    top5 = sorted(valid, key=lambda r: safe_float(r.get("signal_score")), reverse=True)[:5]
    top5_avg = avg([safe_float(r.get("signal_score")) for r in top5]) if top5 else 0.0
    if strong_count >= 10 and top5_avg >= 78:
        state, equity, defense = "进攻", "50%-70%", "10%-20%"
    elif strong_count >= 5 and top5_avg >= 65:
        state, equity, defense = "震荡", "30%-50%", "30%-40%"
    elif strong_count >= 2:
        state, equity, defense = "防御", "10%-30%", "50%-70%"
    else:
        state, equity, defense = "极弱", "0%-10%", "80%-100%"
    return {
        "state": state,
        "strong_count": strong_count,
        "top5_avg_score": round(top5_avg, 2),
        "equity_allocation": equity,
        "defense_allocation": defense,
        "defensive_assets": DEFENSIVE_ASSETS,
    }


def now_cn() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def local_today() -> str:
    """Trade date this evaluation applies to.

    An explicit `A_SHARE_EVALUATION_DATE` pins it for a historical replay of a
    missed trade date (weekend/holiday backfill); the default stays the local
    calendar day. The plan date selects pool membership; price series retain
    their own separate `latest_trade_date`.
    """
    override = (os.environ.get("A_SHARE_EVALUATION_DATE") or "").strip()
    if override:
        if not iso_day(override):
            raise SystemExit(
                f"A_SHARE_EVALUATION_DATE must be YYYY-MM-DD, got {override!r}"
            )
        return override
    return now_cn().date().isoformat()


def replay_paths() -> tuple[Path, Path]:
    raw = os.environ.get("A_SHARE_REPLAY_DIR")
    if not raw:
        raise ValueError("A_SHARE_REPLAY_DIR is required for historical replay")
    replay_dir = Path(raw).resolve()
    scratch = SCRATCH_ROOT.resolve()
    if scratch not in replay_dir.parents or any(part in {"public", ".git"} for part in replay_dir.relative_to(scratch).parts):
        raise ValueError("A_SHARE_REPLAY_DIR must be an isolated directory under the Hermes scratch root")
    output = replay_dir / "etf-garden-pool.json"
    database = replay_dir / "etf-compass.db"
    if (output.resolve() == OUT_JSON.resolve() or database.resolve() == DEFAULT_DB.resolve()
            or any(p.is_symlink() for p in (output, database))):
        raise ValueError("A_SHARE_REPLAY_DIR has an unsafe output or cache path")
    if not database.is_file() or database.stat().st_nlink != 1:
        raise ValueError("A_SHARE_REPLAY_DIR requires an independent etf-compass.db copy")
    if any(Path(str(database) + suffix).exists() or Path(str(database) + suffix).is_symlink()
           for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("replay needs a checkpointed independent SQLite file without sidecars")
    return output, database


def _stock_api_klines(item: dict[str, str], count: int, adjust: str, source: str, attempts: int = 1) -> list[dict[str, Any]]:
    stock_code = f"{market_prefix(item['market'])}{item['code']}"
    cmd = ["npx", "-y", STOCK_API_PACKAGE, "get-klines", stock_code,
           "--period", "day", "--count", str(count), "--adjust", adjust, "--source", source]
    for attempt in range(attempts):
        try:
            proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, timeout=45)
            if proc.returncode != 0 or not proc.stdout.strip():
                raise RuntimeError(proc.stderr.strip() or "empty stock-api response")
            out = json.loads(proc.stdout)
            raw = out if isinstance(out, list) else (out.get("klines") or out.get("data") or out.get("rows") or []) if isinstance(out, dict) else []
            if raw and all(isinstance(row, dict) for row in raw):
                parsed = []
                for row in raw:
                    close = safe_float(row.get("close")); observed = row.get("date")
                    if observed and math.isfinite(close):
                        parsed.append({
                            "date": str(observed), "open": safe_float(row.get("open")),
                            "high": safe_float(row.get("high")), "low": safe_float(row.get("low")),
                            "close": close, "volume": safe_float(row.get("volume")),
                            "source": row.get("source") or f"stock-api/{source}", "adjustment": adjust,
                        })
                if parsed:
                    return sorted(parsed, key=lambda row: row["date"])
        except Exception:
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
    return []


def fetch_klines(item: dict[str, str], count: int = 90) -> list[dict[str, Any]]:
    """Use qfq first, then a labelled raw Tencent fallback for coverage.

    The fallback stays explicit in every row so mixed-basis coverage is visible and
    can never be described as a fully qfq universe.
    """
    qfq = _stock_api_klines(item, count, "qfq", "auto", attempts=2)
    if qfq:
        return qfq
    return _stock_api_klines(item, count, "none", "tencent", attempts=1)


def cached_klines(db: Any, item: dict[str, str], count: int = 90, *, as_of: str | None = None, exact_end: bool = False) -> list[dict[str, Any]]:
    rows = cache_get_bars(db, item["market"], item["code"], "qfq", count, as_of=as_of, exact_end=exact_end,
                          minimum=MINIMUM_MODEL_BARS if exact_end else 1)
    return [{
        "date": row["trade_date"], "open": safe_float(row.get("open")),
        "high": safe_float(row.get("high")), "low": safe_float(row.get("low")),
        "close": safe_float(row.get("close")), "volume": safe_float(row.get("volume")),
        "source": f"{row.get('source')}-cache", "adjustment": "qfq",
    } for row in rows]


def store_remote_klines(db: Any, item: dict[str, str], rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    cache_upsert_bars(db, [{
        "market": item["market"], "symbol": item["code"], "trade_date": row["date"],
        "open": row.get("open"), "high": row.get("high"), "low": row.get("low"),
        "close": row["close"], "volume": row.get("volume"),
        "adjustment": row.get("adjustment") or "none",
        "source": row["source"] if row.get("source") in VERIFIED_QFQ_SOURCES else
                  ("stock-api" if row.get("adjustment") == "qfq" else "tencent"),
        "is_final": True,
    } for row in rows])


def fetch_quotes(items: list[dict[str, str]]) -> dict[str, dict[str, Any]]:
    """Tencent ETF wire fields are shared across SH/SZ; keep both clocks."""
    wanted = {market_prefix(item["market"]).lower() + item["code"] for item in items}
    result = {}
    symbols = sorted(wanted)
    waf_statuses = {403, 429, 501}
    for start in range(0, len(symbols), 40):
        if start > 0:
            time.sleep(0.16)
        batch = set(symbols[start:start + 40])
        url = "https://qt.gtimg.cn/q=" + ",".join(sorted(batch))
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"},
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.geturl() != url:
                    continue
                raw = response.read().decode("gbk", errors="replace")
                collected = now_cn()
        except urllib.error.HTTPError as exc:
            if exc.code in waf_statuses:
                break
            continue
        except (OSError, ValueError):
            continue
        if "waf.tencent.com/501page.html" in raw:
            break
        seen = set()
        for symbol, content in re.findall(r'v_((?:sh|sz)[0-9]{6})="([^"\r\n]*)";', raw):
            if symbol not in batch:
                continue
            code = symbol[2:]
            if symbol in seen:
                result.pop(code, None)
                continue
            seen.add(symbol)
            fields = content.split("~")
            if len(fields) < 35 or fields[2] != code or not fields[1]:
                continue
            try:
                market_time = dt.datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=collected.tzinfo)
                price, previous, high, low = (float(fields[i]) for i in (3, 4, 33, 34))
                change = float(fields[32]) / 100
            except ValueError:
                continue
            clock = collected.time()
            reference = (collected.replace(hour=11, minute=30, second=0, microsecond=0)
                         if dt.time(11, 30) <= clock < dt.time(13) else collected)
            if (market_time.date() != collected.date() or not dt.time(9, 30) <= market_time.time() <= dt.time(15, 15)
                    or market_time > collected or market_time < reference - dt.timedelta(minutes=10)
                    or not all(map(positive_price, (price, previous, high, low))) or not low <= price <= high
                    or not math.isfinite(change)):
                continue
            result[code] = {"code": symbol.upper(), "name": fields[1], "now": price, "yesterday": previous,
                            "percent": change, "high": high, "low": low, "source": "tencent-qt",
                            "quote_at": market_time.isoformat(), "quote_collected_at": collected.isoformat()}
    return result


def should_use_live_quote(evaluation_date: str, now: dt.datetime | None = None) -> bool:
    """Keep live-session quote semantics after the open; replay has no live quote."""
    if os.environ.get("A_SHARE_EVALUATION_DATE"):
        return False
    current = now or now_cn()
    return current.date().isoformat() == evaluation_date and dt.time(9, 30) <= current.time() < dt.time(15, 15)


def calc_row(item: dict[str, str], klines: list[dict[str, Any]], quote: dict[str, Any] | None, *,
             evaluation_date: str | None = None, use_live_quote: bool | None = None) -> dict[str, Any]:
    required = PARAMS["ma_period"] + PARAMS["trend_window"] + 1
    if evaluation_date:
        klines = [row for row in klines if iso_day(row.get("date")) and row["date"] <= evaluation_date]
    if len(klines) < required:
        return {
            **item,
            "status": "excluded",
            "exclude_reason": f"K线不足 {len(klines)}/{required}",
            "bars_count": len(klines),
        }
    closes = [k["close"] for k in klines]
    daily_close = closes[-1]
    active_quote = quote if use_live_quote is not False else None
    price = safe_float((active_quote or {}).get("now"))
    if math.isfinite(price) and price > 0:
        closes[-1] = price
    else:
        price = daily_close
    ma = avg(closes[-PARAMS["ma_period"]:])
    ma_prev = avg(closes[-PARAMS["ma_period"] - PARAMS["trend_window"]: -PARAMS["trend_window"]])
    ma60 = avg(closes[-60:])

    # 关键价位统一使用 qfq 日线计算，避免把自然语言中的数字误当成交易位。
    # ATR14 为真实波幅均值；前一收盘参与跳空波幅计算。
    true_ranges: list[float] = []
    for i in range(max(1, len(klines) - 14), len(klines)):
        high_i = safe_float(klines[i].get("high"))
        low_i = safe_float(klines[i].get("low"))
        prev_i = safe_float(klines[i - 1].get("close"))
        if all(math.isfinite(x) for x in (high_i, low_i, prev_i)):
            true_ranges.append(max(high_i - low_i, abs(high_i - prev_i), abs(low_i - prev_i)))
    atr14 = avg(true_ranges)
    if math.isfinite(atr14) and atr14 > 0:
        support = round(max(ma, price - 1.5 * atr14), 3)
        stop = round(min(ma, price - 2.0 * atr14), 3)
        target = round(price + 1.5 * atr14, 3)
        support_gap = round(pct(price, support), 2)
        target_gap = round(pct(target, price), 2)
        stop_gap = round(pct(price, stop), 2)
    else:
        atr14 = support = stop = target = math.nan
        support_gap = target_gap = stop_gap = math.nan

    ret3 = pct(price, closes[-1 - PARAMS["short_days"]])
    ret5 = pct(price, closes[-6])
    ret10 = pct(price, closes[-11])
    ret20 = pct(price, closes[-1 - PARAMS["sort_period"]])
    slope20 = calc_slope_momentum(closes[-PARAMS["slope_short_window"]:])
    slope60 = calc_slope_momentum(closes[-PARAMS["slope_long_window"]:])
    above_ma = price > ma
    ma_rising = ma > ma_prev
    ma20_above_ma60 = ma > ma60
    short_ok = ret3 > PARAMS["short_threshold"]
    dual_momentum = ret5 > 0 and slope20 > 0 and above_ma
    pass_abs = above_ma and ma_rising and short_ok and dual_momentum
    recent_volumes = [safe_float(x.get("volume")) for x in klines[-5:-1]]
    recent_volumes = [x for x in recent_volumes if math.isfinite(x) and x > 0]
    latest_volume = safe_float(klines[-1].get("volume"))
    volume_ratio = latest_volume / avg(recent_volumes) if recent_volumes and math.isfinite(latest_volume) and latest_volume > 0 else 1.0
    quote_high = safe_float((active_quote or {}).get("high"))
    quote_low = safe_float((active_quote or {}).get("low"))
    close_position = 0.5
    if math.isfinite(quote_high) and math.isfinite(quote_low) and quote_high > quote_low:
        close_position = (price - quote_low) / (quote_high - quote_low)
    risk_flags: list[str] = []
    if not above_ma:
        risk_flags.append("跌破20日线")
    if close_position < 0.4:
        risk_flags.append("收盘偏弱")
    if ret5 > 10:
        risk_flags.append("短线过热")
    stock_code = f"{market_prefix(item['market'])}{item['code']}"
    row = {
        **item,
        "market": "sh" if item["market"] == "XSHG" else "sz",
        "source_market": item["market"],
        "stock_code": stock_code,
        "status": "core" if pass_abs else "watch",
        "date": klines[-1]["date"],
        "evaluation_date": evaluation_date or local_today(),
        "price": round(price, 4),
        "daily_close": round(daily_close, 4),
        "prev_close": safe_float((active_quote or {}).get("yesterday")),
        "change_pct": round(safe_float((active_quote or {}).get("percent")) * 100, 2) if active_quote else None,
        "high": quote_high,
        "low": quote_low,
        "quote_name": (active_quote or {}).get("name"),
        "quote_at": (active_quote or {}).get("quote_at"),
        "quote_collected_at": (active_quote or {}).get("quote_collected_at"),
        "quote_source": ((active_quote or {}).get("source") or "stock-api") if active_quote else "daily-close",
        "kline_source": klines[-1].get("source") or "stock-api",
        "return_basis": klines[-1].get("adjustment") or "unknown",
        "bars_count": len(klines),
        "ret3": round(ret3, 2),
        "ret5": round(ret5, 2),
        "ret10": round(ret10, 2),
        "ret20": round(ret20, 2),
        "ma20": round(ma, 4),
        "ma20_prev": round(ma_prev, 4),
        "ma60": round(ma60, 4),
        "atr14": round(atr14, 4) if math.isfinite(atr14) else None,
        "support": support if math.isfinite(support) else None,
        "target": target if math.isfinite(target) else None,
        "stop": stop if math.isfinite(stop) else None,
        "support_gap": support_gap if math.isfinite(support_gap) else None,
        "target_gap": target_gap if math.isfinite(target_gap) else None,
        "stop_gap": stop_gap if math.isfinite(stop_gap) else None,
        "level_basis": f"{klines[-1].get('adjustment') or 'unknown'}日线：MA20与ATR14（支撑=max(MA20,现价-1.5ATR)，目标=现价+1.5ATR，失效=min(MA20,现价-2ATR)）",
        "level_model_version": "A ETF Garden Levels v1",
        "slope20_score": round(slope20, 4),
        "slope60_score": round(slope60, 4),
        "volume_ratio": round(volume_ratio, 2),
        "close_position": round(max(0, min(1, close_position)), 2),
        "risk_flags": risk_flags,
        "risk_penalty": len(risk_flags),
        "checks": {
            "price_above_ma": above_ma,
            "ma_rising": ma_rising,
            "ma20_above_ma60": ma20_above_ma60,
            "short_ok": short_ok,
            "dual_momentum": dual_momentum,
            "momentum": pass_abs,
        },
    }
    row.update(trading_agent_decision(row))
    return row


def main() -> int:
    start = now_cn()
    wall_day = start.date().isoformat()
    replay = "A_SHARE_EVALUATION_DATE" in os.environ
    evaluation_date = os.environ.get("A_SHARE_EVALUATION_DATE", wall_day)
    final_required = replay or start.time() >= dt.time(15, 15)
    output_path = OUT_JSON
    replay_db = None
    try:
        if replay:
            if not iso_day(os.environ["A_SHARE_EVALUATION_DATE"]) or evaluation_date > wall_day:
                raise ValueError("invalid or future A_SHARE_EVALUATION_DATE")
            if evaluation_date == wall_day and start.time() < dt.time(15, 15):
                raise ValueError("the requested close has not completed")
            output_path, replay_db = replay_paths()
        elif "A_SHARE_REPLAY_DIR" in os.environ:
            raise ValueError("A_SHARE_REPLAY_DIR requires A_SHARE_EVALUATION_DATE")
        if replay:
            # Offline: only supplied calendar evidence, no live state reads.
            calendar_path = output_path.parent / "calendar.json"
            if calendar_path.is_symlink():
                raise ValueError("unsafe replay calendar path")
            calendar_data = json.loads(calendar_path.read_text(encoding="utf-8"))
            opened = calendar_data.get(evaluation_date) if isinstance(calendar_data, dict) else None
        else:
            opened, _ = calendar.is_trading_day(evaluation_date)
        if opened is not True:
            raise ValueError(f"exchange calendar absent or closed for {evaluation_date}")
        cutoff = evaluation_date if final_required else calendar.previous_completed_trade_day(evaluation_date)
        if cutoff is None:
            raise ValueError("exchange calendar unavailable for previous completed session")
    except (OSError, ValueError) as exc:
        print(f"STAGING BLOCKER: {exc}", file=sys.stderr)
        return 2
    use_live_quote = should_use_live_quote(evaluation_date, start)
    formal_pool = formal_rows_at(GARDEN_POOL, evaluation_date)
    active_additions = active_new_members(evaluation_date)
    research_count = len(RESEARCH_POOL) - len(NEW_RESEARCH_IDENTITIES - active_additions.keys())
    try:
        require_pool_rows(formal_pool, len(formal_pool), expected_pool_size(evaluation_date), config=True)
    except ValueError as exc:
        print(f"STAGING BLOCKER: {exc}", file=sys.stderr)
        return 2
    pool_label = f"ETF罗盘{len(formal_pool)}只正式池"
    print(f"开始生成 {pool_label}数据；完整研究池 {research_count} 只")

    required = PARAMS["ma_period"] + PARAMS["trend_window"] + 1
    kline_map: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}

    def eligible(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_day = {row["date"]: row for row in rows
                  if iso_day(row.get("date")) and row["date"] <= cutoff and valid_ohlc(row)}
        return [by_day[day] for day in sorted(by_day)[-90:]]

    try:
        with (cache_read_only(replay_db, immutable=True) if replay_db else cache_connect()) as db:
            if not replay:
                upsert_instruments(db, formal_pool)
            for item in formal_pool:
                try:
                    cached = eligible(cached_klines(db, item, as_of=cutoff, exact_end=item["code"] in ALL_NEW_MEMBERS))
                except ValueError as exc:
                    errors[item["code"]] = str(exc)
                    continue
                if len(cached) >= required and cached[-1]["date"] == cutoff:
                    kline_map[item["code"]] = cached
    except (OSError, sqlite3.Error) as exc:
        print(f"STAGING BLOCKER: cache unavailable: {exc}", file=sys.stderr)
        return 2
    misses = [item for item in formal_pool if item["code"] not in kline_map]
    cache_hit_count = len(formal_pool) - len(misses)

    def fetch(item: dict[str, str]) -> list[dict[str, Any]]:
        if item["code"] not in ALL_NEW_MEMBERS:
            return eligible(fetch_klines(item))
        rows, _ = fetch_verified_history(item, required, end=cutoff, request_count=91)
        return eligible([{**row, "date": row["trade_date"]} for row in rows if row["is_final"]])

    if misses and not replay:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(fetch, item): item for item in misses}
            for f in concurrent.futures.as_completed(futs):
                item = futs[f]; code = item["code"]
                try:
                    kline_map[code] = f.result()
                except Exception as exc:
                    print(f"  K线失败 {code}: {exc}")
                    errors[code] = str(exc)
                    kline_map[code] = []
        with cache_connect() as db:
            for item in misses:
                store_remote_klines(db, item, kline_map.get(item["code"], []))
    failed = [item["code"] for item in formal_pool if not kline_map.get(item["code"])]
    if failed:
        print(f"⚠️ 多源失败 {len(failed)} 只：{failed[:10]}{'...' if len(failed)>10 else ''}")

    remote_count = 0 if replay else len(misses)
    print(f"K线准备完成：本地缓存 {cache_hit_count}，远程补充 {remote_count}")
    quotes = fetch_quotes(formal_pool) if use_live_quote else {}

    rows: list[dict[str, Any]] = []
    for item in formal_pool:
        row = calc_row(item, kline_map.get(item["code"], []), quotes.get(item["code"]),
                       evaluation_date=evaluation_date, use_live_quote=use_live_quote)
        row["asset_layer"] = item.get("asset_layer", "rotation")
        row["universe_tier"] = item.get("tier", "formal")
        row["category"] = item.get("category", item.get("type", "行业"))
        row["theme"] = item.get("theme", item.get("type", "其他"))
        rows.append(row)

    # 防守资产采用独立观察层；权益轮动排名保持同口径。
    for r in rows:
        if r.get("asset_layer") == "defense":
            r["status"] = "defense"
        elif r.get("code") in GARDEN_CASH:
            r["status"] = "cash"

    rows.sort(key=lambda r: (r.get("asset_layer") == "defense", -safe_float(r.get("signal_score"))))
    rotation_rows = [r for r in rows if r.get("asset_layer") == "rotation"]
    for idx, row in enumerate(rotation_rows, start=1):
        row["momentum_rank"] = idx
    defense = [x for x in rows if x.get("status") == "defense"]
    core = [x for x in rows if x.get("status") == "core"]
    watch = [x for x in rows if x.get("status") == "watch"]
    excluded = [x for x in rows if x.get("status") == "excluded"]
    cash = [x for x in rows if x.get("status") == "cash"]

    recommendations: list[dict[str, Any]] = []
    actionable = [
        r for r in core
        if safe_float(r.get("signal_score")) >= 52
        and r.get("trade_state") in {"可持有", "回踩候选", "观察"}
    ]
    # 主题去重：同一大主题最多一只，避免Top池被科技Beta重复占满。
    def theme(row: dict[str, Any]) -> str:
        name = str(row.get("name", ""))
        groups = {
            "科技": ("半导体", "科技", "科创", "信息技术", "计算机", "软件", "人工智能", "电子", "数字经济", "通信", "机器人"),
            "医药": ("医药", "医疗", "创新药", "生物"),
            "防御": ("银行", "煤炭", "红利", "电力", "黄金"),
            "消费": ("消费", "酒", "家电", "旅游"),
            "海外": ("恒生", "纳指", "标普", "道琼斯", "德国", "法国", "日经", "沙特", "印度", "东南亚"),
            "新能源制造": ("电池", "光伏", "汽车", "电网", "工业母机", "军工", "航空航天"),
        }
        for label, keys in groups.items():
            if any(key in name for key in keys):
                return label
        return str(row.get("theme") or row.get("category") or row.get("type") or "其他")

    used_themes: set[str] = set()
    for r in actionable:
        label = theme(r)
        if label in used_themes:
            continue
        rec = dict(r)
        rec["theme"] = label
        recommendations.append(rec)
        used_themes.add(label)
        if len(recommendations) >= PARAMS["holding_count"]:
            break

    latest_trade_date = cutoff
    rows_with_close = [row for row in rows if row.get("date") == cutoff and positive_price(row.get("daily_close"))]
    valid_count = len(rows_with_close)
    legacy_valid_count = sum(row["code"] not in ALL_NEW_MEMBERS for row in rows_with_close)
    try:
        require_pool_rows(rows, len(rows), expected_pool_size(evaluation_date))
        require_price_evidence({"latest_trade_date": cutoff, "all_rows": rows}, evaluation_date)
        if legacy_valid_count < MINIMUM_COVERAGE:
            raise ValueError(f"formal pool {cutoff} legacy valid coverage {legacy_valid_count}, requires {MINIMUM_COVERAGE}")
    except ValueError as exc:
        print(f"STAGING BLOCKER: {exc}; source failures={errors}", file=sys.stderr)
        return 2
    generated_at = now_cn().strftime("%Y-%m-%d %H:%M:%S UTC+08:00")

    payload = {
        "generated_at": generated_at,
        "run_date": evaluation_date,
        "evaluation_date": evaluation_date,
        "latest_trade_date": latest_trade_date,
        "session_phase": "close-replay" if replay else "close" if final_required else "intraday" if use_live_quote else "premarket",
        "history_as_of": "trade-date cutoff; same-session revisions not point-in-time",
        "source_page": "etf-garden-pool-local",
        "pool_source": f"{pool_label}（{research_count}只完整研究宇宙；本地SQLite交易日缓存，iWenCai qfq主补全）",
        "quote_source": "tencent-qt with daily-close fallback" if use_live_quote else "daily-close",
        "kline_source": "local SQLite cache (iWenCai qfq → stock-api → Tencent)",
        "params": PARAMS,
        "summary": {
            "universe_source": f"{pool_label} / {research_count}只完整研究池",
            "universe_count": len(formal_pool),
            "research_universe_count": research_count,
            "rotation_count": len([x for x in formal_pool if x.get("asset_layer") == "rotation"]),
            "defense_count": len(defense),
            "valid_count": valid_count,
            "legacy_valid_count": legacy_valid_count,
            "qfq_count": len([x for x in rows if x.get("return_basis") == "qfq"]),
            "raw_fallback_count": len([x for x in rows if x.get("return_basis") == "none"]),
            "cache_hit_count": cache_hit_count,
            "remote_fetch_count": remote_count,
            "core_count": len(core),
            "watch_count": len(watch),
            "excluded_count": len(excluded),
            "momentum_pass_count": len(core),
        },
        "market_regime": detect_market_regime(rotation_rows),
        "strategy_version": "Bruce ETF Trend Radar v3",
        "realtime_scope": ["当前价", "涨跌幅", "3/10/20日收益估算", "MA20趋势通过"],
        "snapshot_scope": ["综合分", "交易风险", "交易状态", "量能质量", "市场状态", "仓位区间"],
        "agent_pipeline": ["动量Agent", "量能Agent", "风险Agent", "多头研究员", "空头研究员", "组合经理"],
        "defensive_assets": DEFENSIVE_ASSETS,
        "recommendations": recommendations,
        "core_pool": core,
        "watch_pool": watch,
        "cash_pool": cash,
        "defense_pool": defense,
        "excluded_sample": excluded,
        "all_rows": rows,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(sanitize_for_json(payload), ensure_ascii=False, indent=2, allow_nan=False)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output_path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(encoded)
            handle.close()
            os.chmod(temporary, 0o644)
            os.replace(temporary, output_path)
        finally:
            temporary.unlink(missing_ok=True)
    elapsed = (now_cn() - start).total_seconds()
    print(
        f"✅ 完成：{len(formal_pool)}只正式池中有效 {payload['summary']['valid_count']}，动量通过 {len(core)}，"
        f"推荐 {len(recommendations)}，耗时 {elapsed:.0f}s，输出 {output_path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
