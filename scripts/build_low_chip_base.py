#!/usr/bin/env python3
"""Build low-chip JSON from iWenCai period queries.

Membership stays week/month/quarter AND. Year-line data is an optional UI filter.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "public/data/a-low-chip-stocks.json"
def _resolve_trade_date() -> str:
    # CLI 运行：sys.argv[1]；import 复用（年线脚本/测试）：LOW_CHIP_TRADE_DATE 环境变量；否则默认
    if len(sys.argv) > 1 and Path(sys.argv[0]).name == "build_low_chip_base.py":
        return sys.argv[1]
    return os.environ.get("LOW_CHIP_TRADE_DATE", "2026-08-07")


DATE = _resolve_trade_date()

# 补跑声明：当生成日期晚于数据交易日时（人工补历史快照），必须显式标注，
# 让下游门禁能区分「合法补跑」与「日期错标」。当日正常运行时该字段为 None。
_GENERATED_AT = datetime.datetime.now(CN)
_BACKFILL = None
if _GENERATED_AT.date().isoformat() > DATE:
    _BACKFILL = {
        "is_backfill": True,
        "generated_date": _GENERATED_AT.date().isoformat(),
        "reason": os.environ.get("LOW_CHIP_BACKFILL_REASON", "manual historical backfill"),
    }

# 新股（上市不足 90 天）没有完整季线周期 K 线，iWenCai 返回的周/月/季
# 获利比例是失真值（0.1~0.5% 极易误入选）。cutoff 用于查询条件与审计。
MIN_LISTING_DAYS = 90
CUTOFF = (datetime.date.fromisoformat(DATE) - datetime.timedelta(days=MIN_LISTING_DAYS)).isoformat()

PROFIT_THRESHOLD = 1.5

# iWenCai returns 100 rows per page. The cap exists only to bound a runaway
# loop; it must be far above any real result set. A broad selloff can put well
# over 1000 stocks under the profit threshold, and silently stopping at the cap
# publishes a truncated pool that looks complete.
MAX_PAGES = 200

PERIODS = [
    ("week", "周线收盘获利", f"A股 周线收盘获利小于{PROFIT_THRESHOLD:g}%，非ST，非退市，上市日期早于{CUTOFF}"),
    ("month", "月线收盘获利", f"A股 月线收盘获利小于{PROFIT_THRESHOLD:g}%，非ST，非退市，上市日期早于{CUTOFF}"),
    ("quarter", "季线收盘获利", f"A股 季线收盘获利小于{PROFIT_THRESHOLD:g}%，非ST，非退市，上市日期早于{CUTOFF}"),
]


# iWenCai fails in many transient ways — SSL DECRYPTION_FAILED_OR_BAD_RECORD_MAC,
# "TLS/SSL connection has been closed (EOF)", "Remote end closed connection",
# bare 429/502/503/504. Enumerating them is a losing game: every new TLS variant
# silently kills the release. Invert the test — only known-terminal failures
# (quota exhaustion, auth) skip retrying, because those burn the key pool.
# The per-page call is idempotent, so a retry costs nothing but time.
TERMINAL_MARKERS = (
    "code=113",       # mx-data daily quota exhausted
    "额度",
    "quota",
    "未授权",
    "unauthorized",
    "401",
    "403",
    "invalid key",
    "key pool",
)
FETCH_ATTEMPTS = 4
FETCH_BACKOFF_S = 3.0

# Pagination integrity retries: iWenCai sheds load for tens of seconds at a
# time. 2026-12-18 page 1 declared 630 rows and a later page answered 152; the
# old three linear retries (3+6s) all landed inside the same window and killed
# the release. Exponential backoff (3/6/12/24/48s, 93s total) rides out the
# window while the cap bounds a genuinely broken upstream.
INTEGRITY_ATTEMPTS = 6
INTEGRITY_BACKOFF_CAP_S = 60.0


def _integrity_backoff_s(attempt: int) -> float:
    return min(FETCH_BACKOFF_S * 2 ** (attempt - 1), INTEGRITY_BACKOFF_CAP_S)


class PeriodFieldPageError(SystemExit):
    """A page exhausted its metric retries; paginate may retry its integrity."""


def _is_transient(detail: str) -> bool:
    lowered = detail.lower()
    return not any(marker.lower() in lowered for marker in TERMINAL_MARKERS)


def fetch(query, page):
    safe = query.replace("/", "_").replace(" ", "_")
    out = Path(f"/tmp/lc_q_{safe}_p{page}.json")
    detail = ""
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        r = subprocess.run(
            [
                "/root/.hermes/scripts/iwencai-market-query",
                "-q", query,
                "--page", str(page),
                "--limit", "100",
                "--timeout", "90",
            ],
            capture_output=True, text=True, check=False,
        )
        if r.returncode == 0:
            payload = json.loads(r.stdout)
            expected = next((prefix for _, prefix, _ in PERIODS if prefix in query), None)
            rows = payload.get('datas') or []
            if expected and isinstance(rows, list) and all(isinstance(row, dict) for row in rows) and any(
                not any(str(key).startswith(expected + '[') for key in row)
                for row in rows
            ):
                detail = f'STAGING BLOCKER: missing explicit {expected} on page {page}'
                if attempt == FETCH_ATTEMPTS:
                    raise PeriodFieldPageError(detail)
                time.sleep(FETCH_BACKOFF_S * attempt)
                continue
            out.write_text(r.stdout, encoding="utf-8")
            return payload
        detail = (r.stderr or r.stdout or "").strip()
        # 输出完整的短错误分类，便于区分额度耗尽、鉴权、限流和瞬时故障。
        if not _is_transient(detail) or attempt == FETCH_ATTEMPTS:
            raise SystemExit(f"iWenCai error: {detail[:500]}")
        time.sleep(FETCH_BACKOFF_S * attempt)
    raise SystemExit(f"iWenCai error: {detail[:500]}")


def paginate(query, *, require_rows=False):
    """Fetch every page iWenCai reports as having more rows.

    The old version stopped at page 10 (1000 rows) and returned silently, so a
    broad market selloff — where far more than 1000 stocks fall under the 1.5%
    profit threshold — produced a truncated pool that looked complete. On
    2026-10-22 week/month both hit exactly 1000 and the intersection ballooned
    to 214 with 22 BJ codes, while page 11 still reported has_more=True.

    Raise instead of returning a partial list: a truncated screen is worse than
    a failed stage, because it silently publishes a wrong pool.
    """
    rows = []
    p = 1
    declared_total = None
    while True:
        # Separate integrity budget: each attempt re-fetches this page while
        # accepted rows and their declared total remain unchanged.
        for attempt in range(1, INTEGRITY_ATTEMPTS + 1):
            try:
                d = fetch(query, p)
            except PeriodFieldPageError:
                if attempt == INTEGRITY_ATTEMPTS:
                    raise
                time.sleep(_integrity_backoff_s(attempt))
                continue
            page_total = d.get('code_count')
            page_rows = d.get('datas') or []
            blocker = None
            if type(page_total) is not int or page_total < 0:
                blocker = 'STAGING BLOCKER: pagination code_count must be a nonnegative integer'
            elif declared_total is not None and page_total != declared_total:
                blocker = f'STAGING BLOCKER: pagination total changed {declared_total}->{page_total}'
            elif not isinstance(page_rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get('股票代码'), str)
                or not re.fullmatch(r'[0-9]{6}(?:\.(?:SH|SZ|BJ))?', row['股票代码'])
                for row in page_rows
            ):
                blocker = 'STAGING BLOCKER: pagination invalid stock code'
            elif len({row['股票代码'] for row in page_rows}) != len(page_rows) or (
                {row['股票代码'] for row in page_rows} & {row['股票代码'] for row in rows}
            ):
                blocker = 'STAGING BLOCKER: pagination duplicate stock code'
            elif require_rows and p == 1 and page_total == 0 and not page_rows:
                # iWenCai 在限流时会把仍可服务的页面答成 code_count=0 的空信封。
                # 周/月/季获利查询的样本恒为数百只，0 只只可能是坏载荷；静默接受
                # 会产出空交集并当成正常名单发布（2026-12-04 的 week: rows=0）。
                blocker = 'STAGING BLOCKER: pagination empty universe (code_count=0)'
            elif not page_rows and (d.get('has_more') or len(rows) < page_total):
                blocker = f'STAGING BLOCKER: pagination empty page {p} before expected {page_total}'
            elif not d.get('has_more'):
                candidate = rows + page_rows
                codes = [row.get('股票代码') for row in candidate]
                if len(candidate) != page_total or len(set(codes)) != page_total or any(not c for c in codes):
                    blocker = (
                        f'STAGING BLOCKER: pagination incomplete: expected {page_total}, '
                        f'rows={len(candidate)}, unique={len(set(codes))}'
                    )
            if blocker is None:
                declared_total = page_total
                rows.extend(page_rows)
                if not d.get('has_more'):
                    return rows, len(rows)
                break
            if attempt == INTEGRITY_ATTEMPTS:
                raise SystemExit(blocker)
            # iWenCai answers a page it is still willing to serve with an empty
            # envelope (code_count=0, has_more=false) while it is shedding load.
            # Back-to-back refetches land inside the same bad window, so the
            # integrity retry must back off exactly like the transport retry
            # above — 2026-10-30 died on "pagination total changed 2379->0"
            # after three no-wait attempts, and 2026-12-18 on 630->152 after
            # three linear ones.
            time.sleep(_integrity_backoff_s(attempt))
        p += 1
        if p > MAX_PAGES:
            raise SystemExit(
                f"iWenCai pagination exceeded {MAX_PAGES} pages ({len(rows)} rows) "
                f"for query: {query}. Refusing to screen on a truncated pool."
            )


def period_field(rows, prefix):
    if not rows:
        return None
    for k in rows[0].keys():
        if k.startswith(prefix) and "[" in k:
            return k
    return None


def _year_profit_value(row: dict) -> float | None:
    """提取年线收盘获利值，兼容批量返回的「收盘获利」与单只返回的「年线收盘获利」。"""
    for key, value in row.items():
        if "[" in key and ("年线收盘获利" in key or key.startswith("收盘获利")):
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
    return None


def fetch_year_overlay(codes: list[str]) -> list[dict]:
    """Fetch year-line values for the 3-period pool only.

    iWenCai 批量查询会把「年线收盘获利」字段简写为「收盘获利」，且可能把部分
    6 位代码误识别成基金(.OF)而遗漏。因此批量后逐只核对：字段缺失或代码遗漏
    的股票单只重查（单只返回完整字段名「年线收盘获利」）。
    """
    compact_date = DATE.replace("-", "")
    by_symbol: dict[str, dict] = {}
    for start in range(0, len(codes), 20):
        batch = codes[start:start + 20]
        bare = [code.split(".")[0] for code in batch]
        rows, _ = paginate("、".join(bare) + f" 年线收盘获利[{compact_date}]")
        for code in batch:
            matched = next((r for r in rows if r.get("股票代码") == code), None)
            if matched is not None and _year_profit_value(matched) is not None:
                by_symbol[code] = matched
                continue
            # 批量遗漏（.OF 误识别）或字段缺失 → 单只重查
            rows2, _ = paginate(code.split(".")[0] + f" 年线收盘获利[{compact_date}]")
            m2 = next((r for r in rows2 if r.get("股票代码") == code), None)
            if m2 is not None and _year_profit_value(m2) is not None:
                by_symbol[code] = m2

    result = []
    for code in codes:
        row = by_symbol.get(code) or {}
        value = _year_profit_value(row)
        if value is None or value > 2.5:
            continue
        result.append({
            "symbol": code,
            "name": row.get("股票简称") or "",
            "value": round(value, 4),
            "price": float(row.get("最新价") or 0),
            "change_percent": round(float(row.get("最新涨跌幅") or 0), 6),
        })
    return result


def main() -> int:
    periods = {}
    counts = {}
    for label, prefix, query in PERIODS:
        rows, count = paginate(query, require_rows=True)
        field = period_field(rows, prefix)
        if rows and field is None:
            raise SystemExit(
                f"STAGING BLOCKER: missing explicit {prefix} field; "
                "upstream may have changed the metric; refusing to substitute zero"
            )
        counts[label] = count
        seen = set()
        period_rows = []
        for r in rows:
            symbol = r.get("股票代码") or ""
            name = r.get("股票简称") or ""
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)
            v = r.get(field)
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise SystemExit(f"STAGING BLOCKER: invalid {prefix} for {symbol}") from None
            if not math.isfinite(v):
                raise SystemExit(f"STAGING BLOCKER: non-finite {prefix} for {symbol}")
            # 服务端查询负责初筛，本地门禁再次保证严格小于阈值。
            if not 0 <= v < PROFIT_THRESHOLD:
                continue
            period_rows.append({
                "symbol": symbol,
                "name": name,
                "value": round(v, 4),
                "price": float(r.get("最新价") or 0),
                "change_percent": round(float(r.get("最新涨跌幅") or 0), 6),
            })
        periods[label] = period_rows
        print(f"{label}: rows={count} field={field} unique={len(period_rows)}", flush=True)

    week_codes = {r["symbol"] for r in periods["week"]}
    month_codes = {r["symbol"] for r in periods["month"]}
    quarter_codes = {r["symbol"] for r in periods["quarter"]}
    # 年线仅供页面独立开关使用，不参与正式入池交集。
    inter_raw = sorted(week_codes & month_codes & quarter_codes)
    # 年线 overlay 已彻底移到流水线最后的 attach_low_chip_year_line.py（先入库→其他条件→年线最后）。
    # 这里 periods["year"] 留空，由最后一步回填；年线失败不阻塞入库。
    periods["year"] = []
    counts["year"] = 0
    print(f"year: pool={len(inter_raw)} matched=0 (deferred to year-line step)", flush=True)
    # Pre-filter .BJ out of intersection (enrich_low_chip_stocks.py will read it from here)
    excluded_bj_initial = [c for c in inter_raw if c.endswith(".BJ")]
    inter_pre = [c for c in inter_raw if not c.endswith(".BJ")]

    # 审计：无上市日期过滤的周线查询，识别被 cutoff 排除的新股（上市不足 90 天）
    excluded_new_listing = []
    new_listing_audit = {'status': 'AVAILABLE'}
    try:
        raw_rows, _ = paginate(f"A股 周线收盘获利小于{PROFIT_THRESHOLD:g}%，非ST，非退市", require_rows=True)
        raw_week_codes = {r.get("股票代码") or "" for r in raw_rows} - {""}
        excluded_new_listing = sorted(raw_week_codes - week_codes)
    except (Exception, SystemExit) as exc:  # 独立审计失败保持核心名单有效
        new_listing_audit = {'status': 'UNAVAILABLE', 'reason': str(exc)[:300]}
        print(f"new-listing audit UNAVAILABLE: {exc}", flush=True)
    print(f"excluded_new_listing: {excluded_new_listing}", flush=True)
    print(f"intersection_raw: {inter_raw}", flush=True)
    print(f"excluded_bj: {excluded_bj_initial}", flush=True)

    payload = {
        "schema_version": "a-low-profit-v3",
        "data_as_of": DATE,
        "generated_at": _GENERATED_AT.isoformat(timespec="seconds"),
        "source": "iWenCai SkillHub",
        "universe": "沪深A股，非ST，非退市，不含北交所",
        "metric": "收盘获利比例",
        "threshold": PROFIT_THRESHOLD,
        "counts": counts,
        "periods": periods,
        "intersection_before_filters": inter_raw,
        "intersection": inter_pre,
        "screened_count": len(inter_pre),
        "filters": {
            "exclude_bj": True,
            "excluded_bj": excluded_bj_initial,
            "listing_min_days": MIN_LISTING_DAYS,
            "listing_cutoff": CUTOFF,
            "exclude_new_listing": True,
            "excluded_new_listing": excluded_new_listing,
            "new_listing_audit": new_listing_audit,
            "unlock_window": "未来3个月",
            "exclude_unlock_risk": True,
            "excluded_unlock_risk": [],
            "quality_shareholder_definition": "十大流通股东中的社保、基本养老、国家大基金、国新投资、深创投、科威特政府投资局、澳门金融管理局",
            "institutional_shareholder_definition": "十大流通股东中的公募基金、保险资金、阳光私募、QFII/外资机构、香港中央结算及产业资本；与长期资本型优质股东分级展示",
        },
        "enrichments": {},
        "financial_filters": {},
        "shareholder_metrics": {},
    }
    if _BACKFILL is not None:
        payload["backfill"] = _BACKFILL

    DATA.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(json.dumps({"data_as_of": DATE, "counts": counts, "intersection_before_filters": inter_raw, "intersection": inter_pre}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())