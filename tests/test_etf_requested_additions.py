"""Independent membership acceptance for the next proposed formal pool."""
import json
from pathlib import Path

import pytest
from etf_pool_test_policy import etf_pool_rehearsal

from scripts import formal_etf_pool as pool
from scripts import update_a_share_bar_cache as importer

ROOT = Path(__file__).resolve().parents[1]
ADDITIONS = {"159663", "159723", "515170", "563230"}
REQUESTED = ADDITIONS | {"512980", "159227"}


def config():
    return json.loads((ROOT / "data/etf-universe.json").read_text())


def test_requested_codes_are_unique_and_formal():
    payload = config()
    rows = payload["items"]
    formal = [r for r in rows if r["tier"] == "formal"]
    assert payload["counts"] == {"total": 126, "formal": 98, "research": 28, "rotation": 96, "defense": 2}
    assert len({r["code"] for r in rows}) == len(rows) == 126
    assert REQUESTED | {"159845"} <= {r["code"] for r in formal}
    assert {r["code"] for r in formal if r["asset_layer"] == "defense"} == {"511110", "511260"}
    pool.require_pool_rows(formal, 98, 98, config=True)


@pytest.mark.parametrize("day,size", [("2026-11-27", 91), ("2026-11-30", 93), ("2026-12-01", 97), ("2026-12-02", 97), ("2026-12-03", 97), ("2026-12-04", 98)])
def test_dated_formal_membership_preserves_both_prior_versions(day, size, etf_pool_rehearsal):
    assert pool.expected_pool_size(day) == size
    active = pool.active_new_members(day)
    assert set(active) == (set() if size == 91 else {"588200", "159949"} | (ADDITIONS if size >= 97 else set()) | ({"159845"} if size == 98 else set()))


def test_proposed_cutover_rejects_missing_new_member_evidence(etf_pool_rehearsal):
    with pytest.raises(ValueError) as exc:
        pool.require_price_evidence({"latest_trade_date": "2026-11-30", "all_rows": []}, "2026-12-01")
    assert ADDITIONS <= {part.split(":", 1)[0] for part in str(exc.value).split("; ")}


def explicit_qfq_fixture():
    item = {"code": "515170", "market": "XSHG"}
    row = {"基金代码": "515170.SH", "开盘价_前复权[20261130]": "1.02",
           "最高价_前复权[20261130]": "1.1", "最低价_前复权[20261130]": "0.9",
           "收盘价_前复权[20261130]": 1.0, "成交额[20261130]": "1000"}
    payload = {"query": importer.iwencai_history_query([item], 1), "success": True,
               "has_more": False, "datas": [row]}
    return item, row, payload


def test_explicit_iwencai_qfq_parses_identity_bound_prices():
    item, _, payload = explicit_qfq_fixture()
    row, = importer.parse_iwencai_qfq_batch(payload, [item], 1)["515170"]
    assert (row["market"], row["trade_date"], row["close"], row["source"], row["amount"]) == (
        "XSHG", "2026-11-30", 1.0, "iwencai-explicit-qfq", 1000.0)


@pytest.mark.parametrize("mutation", ["wrong-market", "raw-price", "mismatched-query", "partial", "duplicate", "bool-price"])
def test_explicit_iwencai_qfq_rejects_unverified_wire_evidence(mutation):
    item, row, payload = explicit_qfq_fixture()
    if mutation == "wrong-market":
        row["基金代码"] = "515170.SZ"
    elif mutation == "raw-price":
        row["开盘价[20261130]"] = row.pop("开盘价_前复权[20261130]")
    elif mutation == "mismatched-query":
        payload["query"] += "其他"
    elif mutation == "partial":
        payload["has_more"] = True
    elif mutation == "duplicate":
        payload["datas"].append(dict(row))
    else:
        row["收盘价_前复权[20261130]"] = True
    with pytest.raises(ValueError, match="iWenCai qfq"):
        importer.parse_iwencai_qfq_batch(payload, [item], 1)


@pytest.mark.parametrize("day", ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"])
def test_published_legacy_dates_remain_legacy(day):
    assert pool.expected_pool_size(day) == 91


@pytest.mark.parametrize("day", ["2026-12-03"])
def test_pending_cutover_uses_legacy_pool(day):
    from scripts.kronos_pool_contract import rotation_members

    assert pool.expected_pool_size(day) == 91
    assert len(rotation_members(day)) == 89


def test_159845_fallback_uses_its_own_iwencai_request(monkeypatch):
    from scripts import update_a_share_bar_cache as importer

    item = {"code": "159845", "market": "XSHE"}
    calls = []

    def query(items, count):
        calls.append((items, count))
        prices = {f"{field}_前复权[20261202]": value for field, value in (
            ("开盘价", 2.59), ("最高价", 2.65), ("最低价", 2.58), ("收盘价", 2.615),
        )}
        return {"query": importer.iwencai_history_query(items, count), "success": True,
                "has_more": False, "datas": [{**prices, "基金代码": "159845.SZ"}]}

    monkeypatch.setattr(importer, "query_batch", query)
    rows = importer.fetch_intake_iwencai(item, 26)
    assert calls == [([item], 26)]
    assert rows[0]["close"] == 2.615 and rows[0]["source"] == "iwencai-explicit-qfq"


def test_explicit_production_cutover_jumps_directly_to_97(monkeypatch):
    monkeypatch.setattr(pool, "PRODUCTION_98_EFFECTIVE_DATE", None)
    monkeypatch.setattr(pool, "PRODUCTION_97_EFFECTIVE_DATE", "2026-12-03")
    from scripts.kronos_pool_contract import rotation_members

    assert pool.expected_pool_size("2026-12-02") == 91
    assert pool.expected_pool_size("2026-12-03") == 97
    assert pool.expected_pool_size("2026-12-04") == 97
    prior = {row["symbol"] for row in rotation_members("2026-12-02")}
    current = {row["symbol"] for row in rotation_members("2026-12-03")}
    assert len(prior) == 89 and len(current) == 95
    assert current - prior == set(pool.NEW_MEMBERS | pool.SECOND_ADDITIONS)
    assert not ({"511110", "511260"} & current)


def test_requested_159845_joins_rotation_on_2026_12_04():
    from scripts.kronos_pool_contract import rotation_members

    assert pool.expected_pool_size("2026-12-03") == 91
    assert pool.expected_pool_size("2026-12-04") == 98
    prior = {row["symbol"] for row in rotation_members("2026-12-03")}
    current = {row["symbol"] for row in rotation_members("2026-12-04")}
    assert len(prior) == 89 and len(current) == 96
    assert current - prior == set(pool.ALL_NEW_MEMBERS)
    assert "159845" in current and not ({"511110", "511260"} & current)
    item = next(row for row in config()["items"] if row["code"] == "159845")
    assert (item["name"], item["market"], item["asset_layer"], item["theme"]) == (
        "中证1000ETF华夏", "XSHE", "rotation", "中证1000")


def test_159845_requires_its_own_verified_qfq_evidence():
    with pytest.raises(ValueError) as exc:
        pool.require_price_evidence({"latest_trade_date": "2026-12-02", "all_rows": []}, "2026-12-04")
    assert "159845: verified qfq" in str(exc.value)


def test_production_policy_disallows_rewriting_published_dates(monkeypatch):
    monkeypatch.setattr(pool, "PRODUCTION_97_EFFECTIVE_DATE", "2026-12-01")
    with pytest.raises(ValueError, match="after the last published legacy date"):
        pool.expected_pool_size("2026-12-02")


def test_companion_bad_ohlc_does_not_mask_identity_bound_selected_member():
    selected = {"code": "159949", "market": "XSHE"}
    companion = {"code": "588200", "market": "XSHG"}
    items = [selected, companion]
    prices = {f"{field}_前复权[20261201]": value for field, value in (
        ("开盘价", 1), ("最高价", 1.2), ("最低价", 0.9), ("收盘价", 1.1),
    )}
    payload = {"query": importer.iwencai_history_query(items, 260), "success": True, "has_more": False,
               "datas": [{**prices, "基金代码": "159949.SZ"},
                         {**prices, "基金代码": "588200.SH", "最低价_前复权[20261201]": 2}]}
    rows = importer.parse_iwencai_qfq_batch(payload, items, 260, selected_code="159949")
    assert set(rows) == {"159949"}
    assert rows["159949"][0]["close"] == 1.1
    with pytest.raises(ValueError, match="valid explicit bars"):
        importer.parse_iwencai_qfq_batch(payload, items, 260, selected_code="588200")
    payload["datas"][1]["基金代码"] = "588999.SH"
    with pytest.raises(ValueError, match="identities differ"):
        importer.parse_iwencai_qfq_batch(payload, items, 260, selected_code="159949")
