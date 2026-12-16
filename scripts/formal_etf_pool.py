"""Version the A-share formal pool by its plan date, not the quote date."""
from __future__ import annotations

import math
from datetime import date
from typing import Any

# Production policy is versioned with the code. Set only in an approved
# release, before the open of the chosen exchange session (Shanghai date).
LAST_PUBLISHED_LEGACY_DATE = "2026-12-02"
PRODUCTION_97_EFFECTIVE_DATE: str | None = None
PRODUCTION_98_EFFECTIVE_DATE: str | None = "2026-12-04"
REHEARSAL_93_DATE = "2026-11-30"
REHEARSAL_97_DATE = "2026-12-01"
REHEARSAL_98_DATE = "2026-12-04"
LEGACY_POOL_SIZE = 91
EXPANDED_POOL_SIZE = 93
LATEST_POOL_SIZE = 98
# (canonical exchange, runtime market, stock-api symbol)
NEW_MEMBERS = {
    "588200": ("XSHG", "sh", "SH588200"),
    "159949": ("XSHE", "sz", "SZ159949"),
}
SECOND_ADDITIONS = {
    "159663": ("XSHE", "sz", "SZ159663"),
    "159723": ("XSHE", "sz", "SZ159723"),
    "515170": ("XSHG", "sh", "SH515170"),
    "563230": ("XSHG", "sh", "SH563230"),
}
THIRD_ADDITIONS = {"159845": ("XSHE", "sz", "SZ159845")}
ALL_NEW_MEMBERS = NEW_MEMBERS | SECOND_ADDITIONS | THIRD_ADDITIONS

# Prior research rows 159949 and 515170 already count in the earlier totals.
NEW_RESEARCH_IDENTITIES = {"588200", "159663", "159723", "563230"}
MINIMUM_COVERAGE = 82
KRONOS_MINIMUM_HISTORY = 96
KRONOS_LOOKBACK = 256
MINIMUM_MODEL_BARS = 26  # MA20 + 5-session trend comparison + current sample
# Frozen from the pre-cutover policy at 5648f0bf:data/etf-universe.json.
# Deliberately independent of runtime configuration and generated snapshots.
_LEGACY_GROUPS = {
    ("XSHG", "rotation"): """
        510050 510210 510310 510500 511380 512070 512100 512170 512200 512400
        512480 512580 512660 512690 512800 512880 512890 512980 513030 513060
        513080 513180 513310 513360 513400 513500 513520 513730 515000 515180
        515210 515220 515260 515790 515880 515980 516110 516150 516510 516520
        516530 516560 516950 517520 518880 560080 560280 560710 560800 561980
        562500 563300 563360 588000 588220""",
    ("XSHE", "rotation"): """
        159201 159206 159227 159309 159326 159329 159502 159566 159611 159667
        159732 159745 159755 159766 159825 159851 159852 159865 159869 159870
        159883 159915 159920 159928 159938 159939 159940 159941 159985 159992
        159996 159998 162411 164824""",
    ("XSHG", "defense"): "511110 511260",
}
LEGACY_MEMBERS = {code: identity for identity, codes in _LEGACY_GROUPS.items() for code in codes.split()}
_PINNED_THEMES = {"159869": "游戏", "159852": "软件", "588200": "科创芯片", "159949": "创业板50", "159845": "中证1000"}
# Legacy cache labels do not attest the returned adjustment mode.
# Tencent newfqkline/get returns a plain `day` key (never `qfqday`) for these codes, which
# Tencent reports as having no adjustment series. Admitted per code only; evidence in docs/etf-pool-data-cutover.md.
TENCENT_NO_EXRIGHTS_CODES = frozenset({"159723", "563230", "515170", "159949"})
VERIFIED_QFQ_SOURCES = (
    "tencent-qfqday", "cf-baostock-flag2", "local-baostock-flag2", "eastmoney-qfq", "iwencai-explicit-qfq",
    "tencent-day-no-exrights",
)


def qfq_sources(code: str) -> tuple[str, ...]:
    return tuple(source for source in VERIFIED_QFQ_SOURCES
                 if (source != "eastmoney-qfq" or code == "159949")
                 and (source != "tencent-day-no-exrights" or code in TENCENT_NO_EXRIGHTS_CODES))


def positive_price(value: Any) -> bool:
    return type(value) in (int, float) and 0 < value <= 1.7976931348623157e308


def require_split_basis(code: str, bars: list[dict[str, Any]]) -> None:
    """Reject an unexplained cross-split raw-price splice in an intake window."""
    if code not in {"588200", "159663"} or not bars:
        return
    prices = {row["trade_date"]: row["close"] for row in bars}
    before, after, ratio, split = {
        "588200": ("2026-07-20", "2026-07-21", 1.349 / 1.180, "1:3"),
        "159663": ("2026-07-06", "2026-07-07", 1.252 / 1.272, "1:2"),
    }[code]
    if min(prices) < after <= max(prices):
        pre, post = prices.get(before), prices.get(after)
        if (not positive_price(pre) or not positive_price(post)
                or not math.isclose(float(post) / float(pre), ratio, rel_tol=0.01)):
            raise ValueError(f"{code}: unverified qfq bridge across {after} {split} split")


def iso_day(value: Any) -> str | None:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    return None


def snapshot_date(pool: dict[str, Any]) -> str | None:
    """Prefer evaluation_date; fall back only when it is absent or null."""
    for key in ("evaluation_date", "latest_trade_date"):
        value = pool.get(key)
        if value is None:
            continue
        if iso_day(value):
            return value
        raise ValueError(f"pool {key} must be YYYY-MM-DD, got {value!r}")
    return None


def expected_pool_size(evaluation_date: str | None) -> int:
    return LEGACY_POOL_SIZE + len(active_new_members(evaluation_date))


def active_new_members(evaluation_date: str | None) -> dict[str, tuple[str, str, str]]:
    if evaluation_date is None:
        return {}
    if not iso_day(evaluation_date):
        raise ValueError(f"formal pool date must be YYYY-MM-DD, got {evaluation_date!r}")
    if PRODUCTION_97_EFFECTIVE_DATE is None and PRODUCTION_98_EFFECTIVE_DATE is None:
        return {}
    for effective in (PRODUCTION_97_EFFECTIVE_DATE, PRODUCTION_98_EFFECTIVE_DATE):
        if effective is not None and (not iso_day(effective) or effective <= LAST_PUBLISHED_LEGACY_DATE):
            raise ValueError("production ETF cutover must be a session after the last published legacy date")
    if PRODUCTION_98_EFFECTIVE_DATE is not None and evaluation_date >= PRODUCTION_98_EFFECTIVE_DATE:
        return dict(ALL_NEW_MEMBERS)
    if PRODUCTION_97_EFFECTIVE_DATE is not None and evaluation_date >= PRODUCTION_97_EFFECTIVE_DATE:
        return dict(NEW_MEMBERS | SECOND_ADDITIONS)
    return {}


def rehearsal_new_members(evaluation_date: str | None) -> dict[str, tuple[str, str, str]]:
    """Explicit offline policy, never selected by a runtime flag or clock."""
    return {code: identity for code, identity in ALL_NEW_MEMBERS.items()
            if evaluation_date and evaluation_date >= (
                REHEARSAL_93_DATE if code in NEW_MEMBERS
                else REHEARSAL_98_DATE if code in THIRD_ADDITIONS
                else REHEARSAL_97_DATE)}


def formal_rows_at(rows: list[dict[str, Any]], evaluation_date: str) -> list[dict[str, Any]]:
    active = active_new_members(evaluation_date)
    return [row for row in rows if row["code"] not in ALL_NEW_MEMBERS or row["code"] in active]


def require_pool_rows(rows: Any, declared_count: Any, expected: int, *, config: bool = False) -> None:
    if not isinstance(rows, list) or len(rows) != expected or type(declared_count) is not int or declared_count != expected:
        raise ValueError(
            f"formal pool requires exactly {expected} formal rows: "
            f"rows={len(rows) if isinstance(rows, list) else 'missing'}, summary={declared_count!r}"
        )
    codes = [row.get("code") if isinstance(row, dict) else None for row in rows]
    if any(not isinstance(code, str) or not code.strip() or code != code.strip() for code in codes):
        raise ValueError(f"{expected}-row formal pool requires non-empty codes")
    if len(set(codes)) != expected:
        raise ValueError(f"{expected}-row formal pool requires unique codes")
    identities = dict(LEGACY_MEMBERS)
    additions = {LEGACY_POOL_SIZE: {}, EXPANDED_POOL_SIZE: NEW_MEMBERS,
                 97: NEW_MEMBERS | SECOND_ADDITIONS,
                 LATEST_POOL_SIZE: ALL_NEW_MEMBERS}.get(expected)
    if additions is None:
        raise ValueError(f"unknown formal pool size {expected}")
    identities.update({code: (identity[0], "rotation") for code, identity in additions.items()})
    actual = set(code for code in codes if isinstance(code, str))
    if actual != identities.keys():
        raise ValueError(f"formal pool membership mismatch: missing={sorted(identities.keys() - actual)}, "
                         f"unexpected={sorted(actual - identities.keys())}")
    for row in rows:
        code = row["code"]
        exchange, layer = identities[code]
        market = "sh" if exchange == "XSHG" else "sz"
        symbol = market.upper() + code
        strict = not config and code in ALL_NEW_MEMBERS
        if (
            row.get("tier") != "formal"
            or row.get("asset_layer") != layer
            or row.get("market") not in ((exchange,) if config else (exchange, market))
            or row.get("universe_tier", None if strict else "formal") != "formal"
            or row.get("source_market", None if strict else exchange) != exchange
            or row.get("stock_code", None if strict else symbol) != symbol
            or (code in _PINNED_THEMES and row.get("theme") != _PINNED_THEMES[code])
        ):
            raise ValueError(f"formal pool membership requires {code} as a formal {layer} member of {exchange}")


def require_price_evidence(pool: dict[str, Any], evaluation_date: str) -> None:
    """Check snapshot dates and, from cutover, independent new-member coverage."""
    latest = iso_day(pool.get("latest_trade_date"))
    if latest is None or latest > evaluation_date:
        raise ValueError(f"formal pool latest_trade_date {pool.get('latest_trade_date')!r} invalid for {evaluation_date}")
    phase = pool.get("session_phase")
    if phase is not None:
        if phase not in ("premarket", "intraday", "close", "close-replay"):
            raise ValueError(f"formal pool session_phase invalid: {phase!r}")
        if (phase in ("close", "close-replay")) != (latest == evaluation_date):
            raise ValueError(f"formal pool {phase} window end {latest} invalid for {evaluation_date}")
    by_code = {}
    for row in pool.get("all_rows") or []:
        if not isinstance(row, dict):
            continue
        observed = row.get("date")
        if observed is not None and (not iso_day(observed) or observed > latest):
            raise ValueError(f"formal pool {row.get('code')} bar date {observed!r} exceeds or is invalid for {latest}")
        by_code[row.get("code")] = row
    failures = []
    for code in active_new_members(evaluation_date):
        sources = qfq_sources(code)
        allowed_sources = set(sources) | {f"{s}-cache" for s in sources}
        row = by_code.get(code, {})
        count, price, source = (row.get(key) for key in ("bars_count", "daily_close", "kline_source"))
        live_price = row.get("price")
        if (row.get("return_basis") != "qfq" or not isinstance(source, str) or source not in allowed_sources
                or type(count) is not int or count < MINIMUM_MODEL_BARS
                or not positive_price(price)
                or not positive_price(live_price)
                or row.get("date") != latest or row.get("status") not in ("core", "watch")):
            failures.append(f"{code}: verified qfq requires {MINIMUM_MODEL_BARS} valid bars ending {latest} "
                            f"(got {count} bars, {row.get('date')}, source={source})")
    if failures:
        raise ValueError("; ".join(failures))
