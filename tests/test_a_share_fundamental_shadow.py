from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.a_share_fundamental_shadow import (
    build_coverage, build_shadow_metric, compute_incremental_returns,
    attach_share_timeline, validate_baostock_workers, normalize_baostock_row,
    load_universe, partition_items, should_relogin, finalize_trade_batch,
    observation_sessions, retry_incomplete_or_stale_results,
    symbol_fetch_requires_child_process,
    fetch_partitions_parallel,
)


def test_coverage_contract_fails_closed_when_any_symbol_failed():
    coverage = build_coverage(expected=5, succeeded=3, empty=1, failed_symbols=["600000"])
    assert coverage == {
        "expected": 5,
        "succeeded": 3,
        "empty": 1,
        "failed": 1,
        "coverage": 0.8,
        "publishable": False,
        "failed_symbols": ["600000"],
    }


def test_coverage_contract_rejects_inconsistent_counts():
    with pytest.raises(ValueError, match="partition"):
        build_coverage(expected=5, succeeded=5, empty=1, failed_symbols=[])


def test_coverage_contract_treats_empty_as_staging_blocker():
    coverage = build_coverage(expected=2, succeeded=1, empty=1, failed_symbols=[])
    assert coverage["coverage"] == 1.0
    assert coverage["publishable"] is False


def test_shadow_metric_is_observation_only_for_first_twenty_sessions():
    row = build_shadow_metric(
        trade_date="2026-08-13", stock_code="600021", name="上海电力",
        close=14.53, pe_ttm=12.5, pb=1.2, ps_ttm=0.8, pcf_ttm=9.1,
        total_share=1_000_000_000, observation_sessions=10,
    )
    assert row["total_mv"] == 14_530_000_000
    assert row["trade_date"] == "20260813"
    assert row["fundamental_shadow"] == {
        "mode": "shadow_research_only",
        "observation_sessions": 10,
        "minimum_observation_sessions": 10,
        "maturity_sessions": 20,
        "status": "ACCUMULATING",
        "production_weights_changed": False,
        "formal_signal_logic_changed": False,
        "production_role": "audit_only",
    }


def test_shadow_metric_becomes_observed_after_twenty_sessions_without_changing_actions():
    row = build_shadow_metric(
        trade_date="2026-08-13", stock_code="600021", name="上海电力",
        close=14.53, pe_ttm=12.5, pb=1.2, ps_ttm=0.8, pcf_ttm=9.1,
        total_share=1_000_000_000, observation_sessions=20,
    )
    assert row["fundamental_shadow"]["status"] == "OBSERVED"
    assert row["fundamental_shadow"]["production_role"] == "audit_only"


def test_incremental_returns_use_preceding_trading_bar_then_emit_only_new_rows():
    rows = [
        {"date": "2026-08-10", "close": 10.0},
        {"date": "2026-08-11", "close": 11.0},
        {"date": "2026-08-12", "close": 12.1},
    ]
    result = compute_incremental_returns(rows, last_stored_date="2026-08-10")
    assert result == [
        {"date": "2026-08-11", "close": 11.0, "pct_change": 10.0},
        {"date": "2026-08-12", "close": 12.1, "pct_change": 10.0},
    ]


def test_incremental_returns_require_a_preceding_bar():
    with pytest.raises(ValueError, match="preceding trading bar"):
        compute_incremental_returns(
            [{"date": "2026-08-11", "close": 11.0}],
            last_stored_date="2026-08-10",
        )


def test_share_timeline_keeps_dates_before_first_reliable_observation_unavailable():
    prices = [
        {"date": "2021-01-01", "close": 10},
        {"date": "2021-06-01", "close": 11},
        {"date": "2022-01-01", "close": 12},
    ]
    shares = [{"date": "2021-06-01", "total_share": 1_000_000_000}]
    rows = attach_share_timeline(prices, shares)
    assert rows[0]["total_share"] is None
    assert rows[0]["total_mv"] is None
    assert rows[1]["total_share"] == 1_000_000_000
    assert rows[2]["total_mv"] == 12_000_000_000


def test_baostock_worker_limit_caps_independent_processes_at_four():
    assert validate_baostock_workers(1) == 1
    assert validate_baostock_workers(4) == 4
    with pytest.raises(ValueError, match="at most 4 independent processes"):
        validate_baostock_workers(5)
    with pytest.raises(ValueError, match="at least 1"):
        validate_baostock_workers(0)


def test_baostock_row_maps_valuation_fields_and_requires_a_reliable_share_date():
    row = normalize_baostock_row(
        ["2026-08-13", "sh.600021", "14.53", "12.5", "1.2", "0.8", "9.1"],
        total_share=1_000_000_000, share_observed_date="2026-08-01", name="上海电力",
        observation_sessions=10,
    )
    assert row["pe_ttm"] == 12.5
    assert row["total_mv"] == 14_530_000_000
    assert row["share_observed_date"] == "2026-08-01"
    with pytest.raises(ValueError, match="reliable share observation"):
        normalize_baostock_row(
            ["2026-08-13", "sh.600021", "14.53", "12.5", "1.2", "0.8", "9.1"],
            total_share=1_000_000_000, share_observed_date=None, name="上海电力",
            observation_sessions=10,
        )


def test_low_chip_universe_deduplicates_periods_and_excludes_bse(tmp_path):
    path = tmp_path / "pool.json"
    path.write_text('{"periods":{"week":[{"symbol":"600021.SH","name":"上海电力"}],"month":[{"symbol":"600021.SH","name":"上海电力"},{"symbol":"000001.SZ","name":"平安银行"},{"symbol":"920086.BJ","name":"科马材料"}]}}')
    assert load_universe(path) == [
        {"code": "000001", "name": "平安银行", "market": "SZ"},
        {"code": "600021", "name": "上海电力", "market": "SH"},
    ]


def test_shadow_universe_prefers_published_intersection_over_period_union(tmp_path):
    path = tmp_path / "pool.json"
    path.write_text(
        '{"periods":{"week":[{"symbol":"600021.SH","name":"上海电力"},{"symbol":"000001.SZ","name":"平安银行"}],'
        '"month":[{"symbol":"300257.SZ","name":"开山股份"}]},'
        '"intersection":["000001.SZ","600021.SH","920086.BJ","bad-symbol"]}'
    )
    assert load_universe(path) == [
        {"code": "000001", "name": "平安银行", "market": "SZ"},
        {"code": "600021", "name": "上海电力", "market": "SH"},
    ]


def test_shadow_universe_keeps_intersection_symbols_without_period_names(tmp_path):
    path = tmp_path / "pool.json"
    path.write_text('{"periods":{"week":[]},"intersection":["002713.SZ"]}')
    assert load_universe(path) == [{"code": "002713", "name": "", "market": "SZ"}]


def test_shadow_universe_uses_published_snapshot_intersection():
    snapshot = Path(__file__).resolve().parent.parent / "public/data/a-low-chip-stocks.json"
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    universe = load_universe(snapshot)
    assert [item["code"] for item in universe] == sorted(
        str(symbol).split(".")[0].upper()
        for symbol in payload["intersection"]
        if str(symbol).split(".")[-1].upper() in {"SH", "SZ"}
    )
    assert universe, "published intersection must not be empty"


def test_baostock_work_is_partitioned_into_at_most_four_persistent_sessions():
    chunks = partition_items(list(range(10)), workers=4)
    assert chunks == [[0, 1, 2], [3, 4, 5], [6, 7], [8, 9]]
    with pytest.raises(ValueError, match="at most 4 independent processes"):
        partition_items(list(range(10)), workers=5)


def test_daemonic_pool_worker_fetches_in_process_without_nested_child():
    assert symbol_fetch_requires_child_process(True) is False
    assert symbol_fetch_requires_child_process(False) is True


def test_parallel_partitions_keep_order_and_allow_symbol_timeout_children(monkeypatch):
    calls = []

    from concurrent.futures import Future

    class Executor:
        def __init__(self, max_workers, mp_context):
            assert max_workers == 2
            assert mp_context.get_start_method() == 'fork'

        def shutdown(self, wait=True, cancel_futures=False):
            assert wait is True

        def submit(self, function, items, sessions):
            future = Future()
            future.set_result(function(items, sessions))
            return future

    def fake_fetch(items, sessions):
        calls.append((items, sessions))
        return [(item, "succeeded", {"code": item}, None) for item in items]

    monkeypatch.setattr("scripts.a_share_fundamental_shadow._fetch_partition", fake_fetch)
    monkeypatch.setattr("scripts.a_share_fundamental_shadow.ProcessPoolExecutor", Executor)
    result = fetch_partitions_parallel([["A", "B"], ["C"]], 0, workers=2)
    assert [row[0] for partition in result for row in partition] == ["A", "B", "C"]
    assert calls == [(["A", "B"], 0), (["C"], 0)]


def test_only_session_expiry_triggers_a_bounded_relogin():
    assert should_relogin("RuntimeError: 用户未登录") is True
    assert should_relogin("no reliable share observation") is False


def test_real_batch_uses_consistent_market_trade_date_and_preceding_bar_returns():
    raw = [{
        "stock_code": "600021", "stock_name": "上海电力",
        "valuation_rows": [
            ["2026-08-12", "sh.600021", "14.00", "12", "1", "0.8", "9"],
            ["2026-08-13", "sh.600021", "15.40", "13", "1.1", "0.9", "10"],
        ],
        "share_rows": [{"date": "2026-08-13", "total_share": 1_000_000_000}],
    }]
    metrics = finalize_trade_batch(raw, observation_sessions=1)
    assert metrics[0]["trade_date"] == "20260813"
    assert metrics[0]["pct_change"] == 10.0
    assert metrics[0]["total_share"] == 1_000_000_000


def test_real_batch_rejects_mixed_latest_trade_dates():
    raw = [
        {"stock_code": "A", "stock_name": "A", "valuation_rows": [["2026-08-13", "sh.600000", "10", "", "", "", ""]], "share_rows": [{"date": "2026-08-01", "total_share": 1}]},
        {"stock_code": "B", "stock_name": "B", "valuation_rows": [["2026-08-12", "sh.600001", "10", "", "", "", ""]], "share_rows": [{"date": "2026-08-01", "total_share": 1}]},
    ]
    with pytest.raises(ValueError, match="latest trade date"):
        finalize_trade_batch(raw, observation_sessions=1)


def test_retry_incomplete_or_stale_results_uses_fresh_single_session(monkeypatch):
    universe = [
        {"code": code, "name": code, "market": "SH"}
        for code in ("A", "B", "C", "D")
    ]

    def item(code, latest):
        return {
            "stock_code": code,
            "valuation_rows": [
                ["2026-08-14", f"sh.{code}", "10", "", "", "", ""],
                [latest, f"sh.{code}", "11", "", "", "", ""],
            ],
            "share_rows": [],
        }

    results = [
        ("A", "succeeded", item("A", "2026-08-17"), None),
        ("B", "succeeded", item("B", "2026-08-17"), None),
        ("C", "succeeded", item("C", "2023-02-02"), None),
        ("D", "failed", None, "transient query failure"),
    ]
    calls = []

    def retry(rows, sessions):
        calls.append(([row["code"] for row in rows], sessions))
        return [
            (row["code"], "succeeded", item(row["code"], "2026-08-17"), None)
            for row in rows
        ]

    monkeypatch.setattr("scripts.a_share_fundamental_shadow._fetch_partition", retry)
    repaired = retry_incomplete_or_stale_results(universe, results)
    assert calls == [(["C", "D"], 0)]
    assert all(status == "succeeded" for _, status, _, _ in repaired)
    assert {row["valuation_rows"][-1][0] for _, _, row, _ in repaired} == {"2026-08-17"}


def test_retry_incomplete_results_recovers_total_worker_session_failure(monkeypatch):
    universe = [{"code": "A", "name": "A", "market": "SH"}]
    results: list[tuple[str, str, dict | None, str | None]] = [("A", "failed", None, "login failed")]
    repaired_item = {
        "stock_code": "A",
        "valuation_rows": [
            ["2026-08-14", "sh.A", "10", "", "", "", ""],
            ["2026-08-17", "sh.A", "11", "", "", "", ""],
        ],
        "share_rows": [],
    }
    monkeypatch.setattr(
        "scripts.a_share_fundamental_shadow._fetch_partition",
        lambda rows, sessions: [("A", "succeeded", repaired_item, None)],
    )
    assert retry_incomplete_or_stale_results(universe, results) == [
        ("A", "succeeded", repaired_item, None),
    ]


def test_observation_sessions_are_idempotent_for_same_market_trade_date(tmp_path):
    state = tmp_path / "state.json"
    state.write_text('{"observation_dates":["2026-08-13"]}')
    assert observation_sessions(state, "2026-08-13") == 1
    assert observation_sessions(state, "2026-08-14") == 2


def test_failed_coverage_keeps_the_previous_persisted_shadow(tmp_path, monkeypatch):
    import scripts.a_share_fundamental_shadow as shadow

    pool = tmp_path / "pool.json"
    pool.write_text('{"intersection":["600021.SH","000001.SZ"]}')
    output = tmp_path / "shadow-latest.json"
    previous = {"trade_date": "2026-10-16", "coverage": {"publishable": True}, "metrics": []}
    output.write_text(json.dumps(previous), encoding="utf-8")

    good = {
        "stock_code": "600021", "stock_name": "上海电力",
        "valuation_rows": [
            ["2026-08-12", "sh.600021", "14.00", "12", "1", "0.8", "9"],
            ["2026-08-13", "sh.600021", "15.40", "13", "1.1", "0.9", "10"],
        ],
        "share_rows": [{"date": "2026-08-13", "total_share": 1_000_000_000}],
    }

    def fetch(items, sessions):
        return [
            (item["code"], "succeeded", dict(good, stock_code=item["code"]), None)
            if item["code"] == "600021"
            else (item["code"], "failed", None, "no reliable share observation")
            for item in items
        ]

    monkeypatch.setattr(shadow, "_fetch_partition", fetch)
    with pytest.raises(RuntimeError, match="STAGING BLOCKER fundamental coverage"):
        shadow.run(
            pool_path=pool, state_path=tmp_path / "state.json", output_path=output,
            workers=1, write_d1=False, source="baostock",
        )
    assert json.loads(output.read_text(encoding="utf-8")) == previous


def test_post_metrics_chunks_at_the_server_limit(monkeypatch):
    """The endpoint rejects more than MAX_METRICS (198) rows per request. This
    module chunked at 250, so once the low-chip pool passed 198 rows every push
    failed with HTTP 400 — on 2026-10-22 that broke the fundamental-shadow stage
    and blocked the whole nightly chain plus the 22:30 publish."""
    from scripts import a_share_fundamental_shadow as mod

    assert mod.D1_MAX_METRICS == 198
    sent = []

    class _Resp:
        def __init__(self, body):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return json.dumps(self._body).encode()

    def fake_urlopen(request, timeout=120):
        body = json.loads(request.data.decode())
        sent.append(len(body["metrics"]))
        assert len(body["metrics"]) <= 198, "chunk exceeds the endpoint limit"
        assert body["preserve_existing"] is True
        return _Resp({"ok": True, "inserted": len(body["metrics"])})

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)

    metrics = [{"stock_code": f"{i:06d}", "trade_date": "20261022"} for i in range(291)]
    assert mod.post_metrics("https://example.test/api", "tok", metrics) == 291
    assert sent == [198, 93]


def test_post_metrics_still_fails_closed_on_a_short_write(monkeypatch):
    from scripts import a_share_fundamental_shadow as mod

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return json.dumps({"ok": True, "inserted": 1}).encode()

    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda request, timeout=120: _Resp())
    with pytest.raises(RuntimeError, match="D1 metric write incomplete"):
        mod.post_metrics("https://example.test/api", "tok", [{"stock_code": "000001"}] * 5)


def _retry_item(code: str, latest: str = "2026-08-17") -> dict:
    return {
        "stock_code": code,
        "valuation_rows": [
            ["2026-08-14", f"sh.{code}", "10", "", "", "", ""],
            [latest, f"sh.{code}", "11", "", "", "", ""],
        ],
        "share_rows": [],
    }


def test_transport_failure_gets_one_more_round_after_the_first_retry(monkeypatch):
    """2026-10-30: two codes failed in the batch AND in the retry round.

    BaoStock's "接收数据异常" is a transport verdict, so the still-failing subset
    earns one more serial round instead of throwing the night away at 673/675.
    """
    import scripts.a_share_fundamental_shadow as shadow

    universe = [{"code": "A", "name": "A", "market": "SH"}]
    calls: list[list[str]] = []

    def fetch(rows, sessions):
        codes = [row["code"] for row in rows]
        calls.append(codes)
        if len(calls) == 1:
            return [("A", "failed", None, "接收数据异常")]
        return [("A", "succeeded", _retry_item("A"), None)]

    monkeypatch.setattr(shadow, "_fetch_partition", fetch)
    monkeypatch.setattr(shadow.time, "sleep", lambda seconds: None)

    repaired = shadow.retry_incomplete_or_stale_results(
        universe, [("A", "failed", None, "接收数据异常")],
    )

    assert calls == [["A"], ["A"]]
    assert repaired == [("A", "succeeded", _retry_item("A"), None)]


def test_data_level_failure_is_not_retried_again(monkeypatch):
    """A missing series will not appear on a retry, and the gate stays closed."""
    import scripts.a_share_fundamental_shadow as shadow

    universe = [{"code": "A", "name": "A", "market": "SH"}]
    calls: list[list[str]] = []

    def fetch(rows, sessions):
        calls.append([row["code"] for row in rows])
        return [("A", "failed", None, "no reliable share observation")]

    monkeypatch.setattr(shadow, "_fetch_partition", fetch)
    monkeypatch.setattr(
        shadow.time, "sleep",
        lambda seconds: pytest.fail("data-level failures must not sleep/retry"),
    )

    repaired = shadow.retry_incomplete_or_stale_results(
        universe, [("A", "failed", None, "no reliable share observation")],
    )

    assert calls == [["A"]]
    assert repaired == [("A", "failed", None, "no reliable share observation")]


def test_iwencai_values_parse_dated_valuation_fields():
    from scripts import a_share_fundamental_shadow as shadow

    row = {
        "股票代码": "600278.SH",
        "市盈率(pe,ttm)[20261229]": "23.857",
        "市净率[20261229]": "0.582",
        "市销率ttm[20261229]": 0.147374,
        "市现率ttm[20261229]": -7.498273,
        "总股本[20261229]": 860518657.0,
        "收盘价[20261229]": "5.41",
        "市盈率(pe,ttm)[20261228]": 99.0,
    }
    values = shadow._iwencai_values(row, "2026-12-29")
    assert values == {
        "pe_ttm": 23.857, "pb": 0.582, "ps_ttm": 0.147374,
        "pcf_ttm": -7.498273, "total_share": 860518657.0, "close": 5.41,
    }


def test_finalize_iwencai_batch_builds_shadow_metric():
    from scripts import a_share_fundamental_shadow as shadow

    metrics = shadow.finalize_iwencai_batch([{
        "stock_code": "600278", "stock_name": "东方创业", "trade_date": "2026-12-29",
        "close": 5.41, "pe_ttm": 23.857, "pb": 0.582, "ps_ttm": 0.147374,
        "pcf_ttm": -7.498273, "total_share": 860518657.0, "pct_change": -0.18,
    }], observation_sessions=12)
    metric = metrics[0]
    assert metric["trade_date"] == "20261229"
    assert metric["stock_code"] == "600278"
    assert metric["pe_ttm"] == 23.857
    assert metric["total_mv"] == pytest.approx(5.41 * 860518657.0)
    assert metric["pct_change"] == -0.18
    assert metric["fundamental_shadow_status"] == "ACCUMULATING"
    assert metric["fundamental_shadow_sessions"] == 12


def test_collect_iwencai_retries_single_code_when_batch_row_loses_share(monkeypatch):
    """批量查询偶发丢总股本字段时，单只回查一次补齐，不能整批崩掉夜间流水线。"""
    from scripts import a_share_fundamental_shadow as shadow

    calls = []

    def fake_rows(codes, trade_date, depth=0, fields=None, attempts=3):
        calls.append((list(codes), tuple(fields) if fields else None))
        if len(codes) > 1:
            return {
                "000001": {"股票代码": "000001.SZ", "收盘价[20261229]": 12.14,
                           "总股本[20261229]": 1e9, "市盈率(pe,ttm)[20261229]": 5.0},
                "002809": {"股票代码": "002809.SZ", "收盘价[20261229]": 6.06},
            }
        return {"002809": {"股票代码": "002809.SZ", "收盘价[20261229]": 6.06,
                           "总股本[20261229]": 240260213.0, "市盈率(pe,ttm)[20261229]": 20.0}}

    monkeypatch.setattr(shadow, "_iwencai_rows", fake_rows)
    universe = [{"code": "000001", "name": "平安银行"}, {"code": "002809", "name": "红墙股份"}]

    items, failures = shadow.collect_iwencai(universe, "2026-12-29")

    assert failures == {}
    assert calls == [(["000001", "002809"], None), (["002809"], shadow.IWENCAI_CORE_FIELDS)]
    shares = {item["stock_code"]: item["total_share"] for item in items}
    assert shares == {"000001": 1e9, "002809": 240260213.0}
