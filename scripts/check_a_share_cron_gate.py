#!/usr/bin/env python3
"""Deterministic preflight gate for A-share ETF article cron stages."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import time as time_module
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__:
    from scripts.etf_bar_cache import get_bars, read_only
    from scripts.formal_etf_pool import ALL_NEW_MEMBERS, LEGACY_MEMBERS, MINIMUM_MODEL_BARS, MINIMUM_COVERAGE, active_new_members, expected_pool_size, iso_day, positive_price, require_pool_rows, require_price_evidence, snapshot_date
else:
    from etf_bar_cache import get_bars, read_only
    from formal_etf_pool import ALL_NEW_MEMBERS, LEGACY_MEMBERS, MINIMUM_MODEL_BARS, MINIMUM_COVERAGE, active_new_members, expected_pool_size, iso_day, positive_price, require_pool_rows, require_price_evidence, snapshot_date

try:
    from a_share_nightly_contract import SNAPSHOT_FILES, nightly_content_files
    from cf_baostock_client import CFBaoStockClient, CFBaoStockError
    from wait_a_share_nightly_state import CHAIN_READY, chain_ready, load_json
except ModuleNotFoundError:
    from scripts.a_share_nightly_contract import SNAPSHOT_FILES, nightly_content_files
    from scripts.cf_baostock_client import CFBaoStockClient, CFBaoStockError
    from scripts.wait_a_share_nightly_state import CHAIN_READY, chain_ready, load_json

ROOT = Path(__file__).resolve().parents[1]
POOL = ROOT / "public/data/etf-garden-pool.json"
DB = ROOT / "data/local/etf-compass.db"
NIGHTLY_STATUS = Path("/root/.hermes/state/a-share-nightly-trigger-status.json")
NIGHTLY_CHAIN_READY = CHAIN_READY
CN = ZoneInfo("Asia/Shanghai")

PUBLIC_CALENDAR_URL = "https://etf.peekabo.cc/api/public/v1/market-calendar"
CF_BAOSTOCK_ENV = Path("/root/.hermes/credentials/baostock-edge.env")
# The exchange calendar decides whether a whole night of output exists, so the
# fail-closed verdict must rest on a chain that is actually multi-source. cron
# does not export the CF BaoStock credentials, which silently reduced this
# chain to a single source: one transient blip on the public calendar then cost
# the entire period (2026-10-08). Credentials are loaded here, and the retry
# budget is sized to outlast a real transient outage rather than a few seconds.
CALENDAR_TOTAL_BUDGET_S = 75.0
PUBLIC_CALENDAR_ATTEMPTS = 4
PUBLIC_CALENDAR_TIMEOUT_S = 10
CF_CALENDAR_ATTEMPTS = 3
BAOSTOCK_ATTEMPTS = 2
CALENDAR_BACKOFF_S = (1.0, 2.0, 4.0)
# Canonical stage keys. "07:30" remains accepted as a legacy alias of the
# 08:30 pre-open plan so old prompts/tests keep working during migration.
STAGE_ORDER = {"08:30": 1, "07:30": 1, "11:30": 2, "14:30": 3, "22:00": 4}
WINDOWS = {
    "08:30": (time(7, 0), time(9, 20)),
    "07:30": (time(7, 0), time(9, 20)),
    "11:30": (time(11, 30), time(12, 59, 59)),
    "14:30": (time(14, 25), time(15, 0)),
    "22:00": (time(15, 15), time(23, 59, 59)),
}


@dataclass
class GateInput:
    stage: str
    now: datetime
    trading_day: bool | None
    pending_publish: bool
    article_stage_rank: int
    pool_count: int
    valid_count: int
    quote_date: str | None
    qfq_date: str | None
    qfq_coverage: int
    nightly_precheck_ready: bool = True
    pool_snapshot_date: str | None = None
    pool_error: str | None = None
    legacy_valid_count: int | None = None
    pool_qfq_date: str | None = None
    required_qfq_date: str | None = None
    new_member_qfq_dates: dict[str, str | None] | None = None


def stage_rank(value: str | None) -> int:
    text = value or ""
    # Prefer longer/more specific keys first so "08:30盘前版" ranks before
    # any residual "07:30" text that may still appear in old bodies.
    for key, rank in sorted(STAGE_ORDER.items(), key=lambda item: -len(item[0])):
        if key in text:
            return rank
    if "盘前" in text or "早盘" in text:
        return 1
    if "上午收盘" in text:
        return 2
    if "尾盘" in text or "下午收盘" in text:
        return 3
    if "夜间最终" in text:
        return 4
    return 0


def evaluate_gate(data: GateInput) -> tuple[str, str]:
    target = STAGE_ORDER[data.stage]
    if data.trading_day is False:
        return "idempotent", "exchange calendar is closed"
    if data.trading_day is None:
        return "blocked", "exchange calendar unavailable"
    already_complete = data.article_stage_rank >= target and not (data.stage == "22:00" and data.pending_publish)
    today = data.now.date().isoformat()
    additions = active_new_members(today)
    expected_today = expected_pool_size(today)
    # Article completion suppresses a rerun, but cannot attest the dated
    # pool/cache evidence for the expanded pool or the close gate.
    check_completed_data = bool(additions) or (
        data.stage == "22:00" and (data.required_qfq_date is not None or data.pool_error is not None)
    )
    if already_complete and not check_completed_data:
        return "idempotent", "article stage already complete"
    start, end = WINDOWS[data.stage]
    current = data.now.timetz().replace(tzinfo=None)
    if not already_complete and not (start <= current <= end):
        return "blocked", f"outside {data.stage} execution window"
    if data.pool_error:
        return "blocked", data.pool_error
    if data.pool_snapshot_date is None and (bool(additions) or data.required_qfq_date is not None):
        return "blocked", "formal pool evaluation date is missing"
    expected = expected_pool_size(data.pool_snapshot_date)
    legacy_valid = data.valid_count if data.legacy_valid_count is None else data.legacy_valid_count
    if data.pool_count != expected or legacy_valid < MINIMUM_COVERAGE:
        return "blocked", f"formal pool legacy coverage {legacy_valid}/{len(LEGACY_MEMBERS)}, expected {expected} total"
    # On the first morning the gate runs before pool regeneration. Subsequent
    # mornings may use yesterday's snapshot of the already-active version.
    cutover_input = (target == STAGE_ORDER["08:30"] and expected < expected_today
                     and data.pool_snapshot_date == data.required_qfq_date
                     and expected_pool_size(data.required_qfq_date) < expected_today)
    if expected != expected_today and not cutover_input:
        return "blocked", f"pool date {data.pool_snapshot_date} has {expected} rows; {today} requires {expected_today}"
    if data.pool_snapshot_date and data.pool_snapshot_date > today:
        return "blocked", f"pool date {data.pool_snapshot_date} is later than {today}"
    if bool(additions) or data.required_qfq_date is not None:
        required_qfq = data.required_qfq_date
        if required_qfq is None:
            return "blocked", "exchange calendar unavailable for previous completed session"
        if data.qfq_date != required_qfq or data.qfq_coverage < MINIMUM_COVERAGE:
            return "blocked", f"final qfq {required_qfq} legacy coverage {data.qfq_coverage}"
        missing = sorted(code for code in additions
                         if (data.new_member_qfq_dates or {}).get(code) != required_qfq)
        if missing:
            return "blocked", f"new-member qfq {required_qfq} missing or stale: {','.join(missing)}"
        allowed_pool_dates = {today, required_qfq} if target == STAGE_ORDER["08:30"] else {today}
        if data.pool_snapshot_date not in allowed_pool_dates:
            return "blocked", f"formal pool plan {data.pool_snapshot_date} invalid for {data.stage} on {today}"
        if data.pool_qfq_date != required_qfq:
            return "blocked", f"formal pool close {data.pool_qfq_date} differs from {required_qfq}"
    if already_complete:
        return "idempotent", "article stage already complete"
    if data.stage in {"11:30", "14:30", "22:00"} and data.quote_date != today:
        return "blocked", f"quote date {data.quote_date} differs from {today}"
    if data.stage == "22:00" and not data.nightly_precheck_ready:
        return "blocked", "nightly precheck-cache not completed"
    if data.stage == "22:00" and (data.qfq_date != today or data.qfq_coverage < MINIMUM_COVERAGE):
        return "blocked", f"final qfq {data.qfq_date} coverage {data.qfq_coverage}"
    return "run", "all mandatory gates passed"


def read_article_stage(day: str) -> str | None:
    path = ROOT / f"src/content/blog/{day}.md"
    if not path.exists():
        return None
    match = re.search(r"^stage:\s*['\"]?([^'\"\n]+)", path.read_text(encoding="utf-8"), re.MULTILINE)
    return match.group(1).strip() if match else None


def quote_timestamp() -> str | None:
    try:
        request = urllib.request.Request(
            "https://qt.gtimg.cn/q=sh510300",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"},
        )
        raw = urllib.request.urlopen(request, timeout=15).read().decode("gbk", errors="replace")
        if "waf.tencent.com/501page.html" in raw:
            return None
        match = re.fullmatch(r'v_sh510300="([^"\r\n]+)";\s*', raw)
        parts = match[1].split("~") if match else []
        value = parts[30] if len(parts) > 30 and parts[2] == "510300" else ""
        return value if re.fullmatch(r"\d{14}", value) else None
    except (OSError, TimeoutError):
        return None


def load_cf_credentials(path: Path = CF_BAOSTOCK_ENV) -> bool:
    """Export the CF BaoStock credentials the calendar fallback depends on.

    cron does not export these, so without this the second calendar source is
    never reachable and the fail-closed gate has a single point of failure.
    Returns True when both variables are present after loading.

    ``CF_BAOSTOCK_DISABLE_CREDENTIAL_FILE`` keeps host credentials out of unit
    tests, which must never reach a real provider through this helper.
    """
    if os.environ.get("CF_BAOSTOCK_BASE_URL") and os.environ.get("CF_BAOSTOCK_TOKEN"):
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
            if key in {"CF_BAOSTOCK_BASE_URL", "CF_BAOSTOCK_TOKEN"}:
                os.environ[key] = value.strip().strip('"').strip("'")
    except OSError:
        return False
    return bool(os.environ.get("CF_BAOSTOCK_BASE_URL") and os.environ.get("CF_BAOSTOCK_TOKEN"))


def _backoff(attempt: int) -> None:
    if attempt < len(CALENDAR_BACKOFF_S):
        time_module.sleep(CALENDAR_BACKOFF_S[attempt])


def public_calendar_trading_day(day: str) -> bool | None:
    query = urllib.parse.urlencode({"market": "CN_A", "from": day, "limit": 1})
    request = urllib.request.Request(
        f"{PUBLIC_CALENDAR_URL}?{query}",
        headers={"User-Agent": "ETF-Compass-Cron-Gate/1.0", "Cache-Control": "no-cache"},
    )
    for attempt in range(PUBLIC_CALENDAR_ATTEMPTS):
        try:
            payload = json.loads(
                urllib.request.urlopen(request, timeout=PUBLIC_CALENDAR_TIMEOUT_S).read().decode("utf-8")
            )
            sessions = payload.get("sessions") if isinstance(payload, dict) else None
            if isinstance(sessions, list) and sessions:
                session = sessions[0]
                if isinstance(session, dict) and session.get("trade_date") == day:
                    value = session.get("is_open")
                    if type(value) in (int, bool) and value in (0, 1):
                        return bool(value)
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError):
            pass
        _backoff(attempt)
    return None


def cf_baostock_trading_day(day: str) -> bool | None:
    for attempt in range(CF_CALENDAR_ATTEMPTS):
        try:
            value = CFBaoStockClient.from_env().is_trading_day(day)
            if value is not None:
                return bool(value)
        except (CFBaoStockError, RuntimeError, OSError, TimeoutError, ValueError):
            pass
        _backoff(attempt)
    return None


def baostock_trading_day(day: str) -> bool | None:
    # The scheduler runtime lacks baostock; /usr/bin/python3 is the verified
    # dependency-complete runtime. A separate process bounds SDK socket hangs.
    code = (
        "import json,sys; "
        "from scripts.check_a_share_cron_gate import _baostock_sdk_day; "
        "print(json.dumps(_baostock_sdk_day(sys.argv[1])))"
    )
    for attempt in range(BAOSTOCK_ATTEMPTS):
        try:
            result = subprocess.run(
                ["/usr/bin/python3", "-c", code, day], cwd=ROOT,
                capture_output=True, text=True, timeout=10, check=False,
            )
            if result.returncode == 0:
                value = json.loads(result.stdout)
                if type(value) is bool:
                    return value
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        _backoff(attempt)
    return None


def _baostock_sdk_day(day: str) -> bool | None:
    """Single-date SDK lookup, executed only in the bounded child."""
    import baostock as bs  # type: ignore[import-not-found]
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        login = bs.login()
        if login.error_code != "0":
            return None
        try:
            result = bs.query_trade_dates(start_date=day, end_date=day)
            # A one-day calendar has at most one record, strictly below the
            # SDK page threshold. Reject unexpected coverage before iteration.
            if result.error_code != "0" or len(result.data) != 1 or not result.next():
                return None
            row = result.get_row_data()
            if len(row) != 2 or row[0] != day or row[1] not in {"0", "1"}:
                return None
            return row[1] == "1"
        finally:
            bs.logout()


def is_trading_day(day: str) -> tuple[bool | None, str]:
    """Resolve exchange-open status through every available calendar source.

    Order: public edge calendar -> CF BaoStock edge -> local BaoStock. Each
    source retries with backoff, and the chain stops consulting further sources
    once the total budget is spent so a hung provider cannot outlast the cron
    window. The fail-closed verdict itself is unchanged: an unknown result still
    returns ``(None, "unavailable")``.
    """
    deadline = time_module.monotonic() + CALENDAR_TOTAL_BUDGET_S
    sources: list[tuple[str, str]] = []

    public_value = public_calendar_trading_day(day)
    if public_value is not None:
        return public_value, "d1_exchange_calendar"
    sources.append(("d1_exchange_calendar", "no verdict"))

    if time_module.monotonic() < deadline and load_cf_credentials():
        cf_value = cf_baostock_trading_day(day)
        if cf_value is not None:
            return cf_value, "cf_baostock"
        sources.append(("cf_baostock", "no verdict"))
    else:
        sources.append(("cf_baostock", "unavailable: credentials or budget"))

    if time_module.monotonic() < deadline:
        baostock_value = baostock_trading_day(day)
        if baostock_value is not None:
            return baostock_value, "baostock"
        sources.append(("baostock", "no verdict"))
    else:
        sources.append(("baostock", "skipped: budget exhausted"))

    return None, "unavailable(" + "; ".join(f"{name}: {note}" for name, note in sources) + ")"


def resolve_trading_day(
    calendar_value: bool | None, *, stage: str, now: datetime,
    quote_date: str | None, qfq_date: str | None, qfq_coverage: int,
    calendar_source: str = "exchange_calendar",
) -> tuple[bool | None, str]:
    if calendar_value is not None:
        return calendar_value, calendar_source
    return None, "unavailable"


def qfq_member_state(target_date: str) -> dict[str, str | None]:
    result: dict[str, str | None] = dict.fromkeys(ALL_NEW_MEMBERS)
    try:
        with read_only(DB) as db:
            for code, (market, _, _) in ALL_NEW_MEMBERS.items():
                try:
                    rows = get_bars(db, market, code, as_of=target_date, exact_end=True,
                                    minimum=MINIMUM_MODEL_BARS)
                    if rows:
                        result[code] = rows[-1]["trade_date"]
                except ValueError:
                    continue
    except (OSError, sqlite3.Error):
        pass
    return result


def previous_completed_trade_day(day: str) -> str | None:
    """Use the exchange calendar for the immediately preceding session."""
    try:
        current = datetime.fromisoformat(day).date()
    except ValueError:
        return None
    for offset in range(1, 15):
        candidate = (current - timedelta(days=offset)).isoformat()
        value, _ = is_trading_day(candidate)
        if value is None:
            return None
        if value is True:
            return candidate
    return None


def completed_session(day: str, *, include_today: bool) -> tuple[str | None, str]:
    opened, source = is_trading_day(day)
    if opened is True and include_today:
        return day, source
    if opened is None:
        return None, source
    return previous_completed_trade_day(day), source


def pending_public_changes(day: str) -> bool:
    paths = [*SNAPSHOT_FILES, *nightly_content_files(day)]
    # Include staged and untracked files. `git diff --quiet` only sees
    # unstaged changes and can miss a generated snapshot already in the index.
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=normal", "--", *paths],
        cwd=ROOT,
        check=False,
        text=True,
        capture_output=True,
    )
    return result.returncode != 0 or bool(result.stdout.strip())


def qfq_state(target_date: str) -> tuple[str | None, int]:
    """Legacy coverage by frozen member and exchange on the exact session."""
    try:
        with read_only(DB) as db:
            rows = db.execute(
                "SELECT DISTINCT symbol,market FROM daily_bars WHERE trade_date=? "
                "AND adjustment='qfq' AND is_final=1 AND open>0 AND high>0 AND low>0 AND close>0 "
                "AND high>=max(open,close) AND low<=min(open,close) AND high<=1.7976931348623157e308",
                (target_date,),
            )
            coverage = sum(LEGACY_MEMBERS.get(code, (None,))[0] == market for code, market in rows)
        return target_date if coverage else None, coverage
    except (OSError, sqlite3.Error):
        return None, 0


def nightly_precheck_ready(day: str) -> bool:
    # The durable completion receipt survives later standalone stage runs.
    if chain_ready(load_json(NIGHTLY_CHAIN_READY), day):
        return True
    try:
        payload = load_json(NIGHTLY_STATUS)
        finished = datetime.fromisoformat(str(payload.get("finished_at") or ""))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False
    return bool(
        payload.get("requested_stage") == "precheck-cache"
        and payload.get("ok") is True
        and payload.get("status") != "running"
        and finished.astimezone(CN).date().isoformat() == day
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=STAGE_ORDER, required=True)
    parser.add_argument("--now", help="ISO timestamp for deterministic tests")
    parser.add_argument("--quote-timestamp", help="YYYYMMDDhhmmss override")
    parser.add_argument("--article-stage", help="frontmatter stage override")
    args = parser.parse_args()
    now = datetime.fromisoformat(args.now).astimezone(CN) if args.now else datetime.now(CN)
    day = now.date().isoformat()
    payload: dict[str, Any] = {}
    pool_date = pool_error = None
    pool_count = valid_count = 0
    legacy_valid_count = None
    try:
        payload = json.loads(POOL.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            payload = {}
            raise ValueError("formal pool must be a JSON object")
        summary = payload.get("summary") or {}
        pool_date = snapshot_date(payload)
        raw_pool_count = summary.get("universe_count")
        raw_valid_count = summary.get("valid_count")
        if isinstance(raw_pool_count, bool) or not isinstance(raw_pool_count, int):
            raise ValueError(f"formal pool universe_count must be an integer, got {raw_pool_count!r}")
        if isinstance(raw_valid_count, bool) or not isinstance(raw_valid_count, int):
            raise ValueError(f"formal pool valid_count must be an integer, got {raw_valid_count!r}")
        pool_count = raw_pool_count
        valid_count = raw_valid_count
        if pool_date is None:
            raise ValueError("formal pool evaluation date is missing")
        require_pool_rows(payload.get("all_rows"), pool_count, expected_pool_size(pool_date))
        if pool_date:
            require_price_evidence(payload, pool_date)
            legacy_valid_count = sum(row["code"] in LEGACY_MEMBERS and row.get("date") == payload["latest_trade_date"]
                                     and positive_price(row.get("price")) and positive_price(row.get("daily_close"))
                                     for row in payload["all_rows"])
    except (OSError, AttributeError, TypeError, ValueError, OverflowError) as exc:
        pool_error = str(exc)
    calendar_value, calendar_source = is_trading_day(day)
    trading_day = calendar_value
    required_qfq_date = None
    if trading_day is True and not pool_error:
        if args.stage == "22:00":
            required_qfq_date = day
        elif pool_date is not None or bool(active_new_members(day)):
            required_qfq_date = previous_completed_trade_day(day)
            if required_qfq_date is None:
                pool_error = "exchange calendar unavailable for previous completed session"
    qfq_date, qfq_coverage = (None, 0)
    member_dates = None
    if required_qfq_date:
        qfq_date, qfq_coverage = qfq_state(required_qfq_date)
        if active_new_members(day):
            observed = qfq_member_state(required_qfq_date)
            member_dates = {code: observed.get(code) for code in active_new_members(day)}
    timestamp = args.quote_timestamp or quote_timestamp()
    quote_date = iso_day(f"{timestamp[:4]}-{timestamp[4:6]}-{timestamp[6:8]}") if timestamp and re.fullmatch(r"[0-9]{14}", timestamp) else None
    article_stage = args.article_stage if args.article_stage is not None else read_article_stage(day)
    gate = GateInput(
        stage=args.stage,
        now=now,
        trading_day=trading_day,
        pending_publish=pending_public_changes(day),
        article_stage_rank=stage_rank(article_stage),
        pool_count=pool_count,
        valid_count=valid_count,
        quote_date=quote_date,
        qfq_date=qfq_date,
        qfq_coverage=qfq_coverage,
        nightly_precheck_ready=nightly_precheck_ready(day),
        pool_snapshot_date=pool_date,
        pool_error=pool_error,
        legacy_valid_count=legacy_valid_count,
        pool_qfq_date=payload.get("latest_trade_date"),
        required_qfq_date=required_qfq_date,
        new_member_qfq_dates=member_dates,
    )
    decision, reason = evaluate_gate(gate)
    result = {
        "decision": decision,
        "reason": reason,
        "article_stage": article_stage,
        "quote_timestamp": timestamp,
        "calendar_source": calendar_source,
        "expected_plan_pool_count": expected_pool_size(day),
        "expected_plan_rotation_count": expected_pool_size(day) - 2,
        "expected_qfq_rotation_count": expected_pool_size(required_qfq_date) - 2 if required_qfq_date else None,
        **{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in asdict(gate).items() if k != "pool_error"},
    }
    print(json.dumps(result, ensure_ascii=False))
    return 2 if decision == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
