"""一年内/三年内最低价（不复权）契约测试。

覆盖：窗口边界、no-lookahead、最低价取 low 而非 close、覆盖不完整标记、
数据源降级、fail-closed、页面/D1/sync 字段成套接线。
全程不联网：fetch_* 全部 monkeypatch。
"""
from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import attach_low_chip_price_range as mod  # noqa: E402

PAGE = ROOT / "src/pages/rolling/low-chip.astro"
WORKER = ROOT / "functions/api/public/v1/low-chip-metrics.js"
SYNC = ROOT / "scripts/sync_low_chip_to_d1.py"


def bars(*rows):
    """rows: (date, low, close)"""
    return [{"trade_date": d, "low": low, "close": close} for d, low, close in rows]


def test_min_uses_daily_low_not_close():
    series = bars(
        ("2024-01-02", 5.0, 9.0),
        ("2025-06-10", 4.2, 8.8),
        ("2026-10-30", 6.6, 6.9),
    )
    m = mod.price_range_metrics(series, "2026-11-06", 10.0)
    assert m["status"] == "ok"
    # low 取每日最低价，不取收盘：2024-01-02 收盘 9.0 但最低 5.0
    assert m["low_3y"] == 4.2 and m["low_3y_date"] == "2025-06-10"
    # 1 年窗口（>= 2025-11-06）只剩 2026-10-30 一根
    assert m["low_1y"] == 6.6 and m["low_1y_date"] == "2026-10-30"


def test_one_year_window_is_365_days_and_three_year_is_calendar_year():
    series = bars(
        ("2023-11-10", 3.0, 3.1),   # 3 年内、1 年外
        ("2025-11-10", 4.0, 4.1),   # 1 年内
        ("2026-11-05", 7.0, 7.1),
    )
    m = mod.price_range_metrics(series, "2026-11-06", 8.0)
    assert m["window_1y_start"] == "2025-11-06"
    assert m["window_3y_start"] == "2023-11-06"
    assert m["low_1y"] == 4.0 and m["low_1y_date"] == "2025-11-10"
    assert m["low_3y"] == 3.0 and m["low_3y_date"] == "2023-11-10"

    # 早于 as_of-3 年的行不参与三年窗口
    older = bars(("2022-11-01", 1.0, 1.1), *[("2023-11-10", 3.0, 3.1), ("2026-11-05", 7.0, 7.1)])
    assert mod.price_range_metrics(older, "2026-11-06", 8.0)["low_3y"] == 3.0


def test_distance_percent_uses_snapshot_price():
    series = bars(("2026-01-05", 10.0, 10.5), ("2026-11-05", 12.0, 12.5))
    m = mod.price_range_metrics(series, "2026-11-06", 15.0)
    # 1 年 / 3 年窗口内最低价都是 10.0（2026-01-05）
    assert m["from_low_3y_pct"] == 50.0
    assert m["from_low_1y_pct"] == 50.0
    assert m["price"] == 15.0


def test_metrics_itself_drops_future_bars():
    """历史快照回填会传入覆盖到今天的长序列，函数自身必须按 as_of 截断。"""
    raw = bars(("2026-08-20", 9.0, 9.1), ("2026-10-30", 1.0, 1.0))
    m = mod.price_range_metrics(raw, "2026-09-03", 10.0)
    assert m["status"] == "ok"
    assert m["low_3y"] == 9.0 and m["low_3y_date"] == "2026-08-20"
    assert all(str(m[k]) <= "2026-09-03" for k in ("low_1y_date", "low_3y_date"))


def test_no_lookahead_rows_after_as_of_are_dropped():
    raw = bars(("2026-11-05", 9.0, 9.1), ("2026-11-09", 1.0, 1.0))
    normalized = mod._normalize(raw, "2026-11-06")
    assert [row["trade_date"] for row in normalized] == ["2026-11-05"]
    m = mod.price_range_metrics(normalized, "2026-11-06", 10.0)
    assert m["low_3y"] == 9.0


def test_new_listing_marks_incomplete_coverage_but_still_reports():
    series = bars(("2025-12-01", 20.0, 20.5), ("2026-11-05", 25.0, 25.5))
    m = mod.price_range_metrics(series, "2026-11-06", 26.0)
    assert m["status"] == "ok"
    assert m["coverage_3y_complete"] is False
    assert m["coverage_1y_complete"] is False
    assert m["low_3y"] == 20.0


def test_empty_series_is_unavailable_not_zero():
    m = mod.price_range_metrics([], "2026-11-06", 10.0)
    assert m["status"] == "UNAVAILABLE"
    assert "reason" in m
    assert "low_3y" not in m


def test_missing_price_leaves_distance_null():
    series = bars(("2026-01-05", 10.0, 10.5))
    m = mod.price_range_metrics(series, "2026-11-06", None)
    assert m["from_low_3y_pct"] is None and m["price"] is None


def test_load_bars_falls_back_to_ths(monkeypatch):
    def boom(item, as_of):
        raise RuntimeError("tencent down")

    def ths(item, as_of):
        return bars(("2026-01-05", 10.0, 10.5)), "ths-00-unadjusted"

    monkeypatch.setattr(mod, "fetch_tencent_raw", boom)
    monkeypatch.setattr(mod, "fetch_ths_raw", ths)
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    series, source = mod.load_bars("600000.SH", "2026-11-06")
    assert source == "ths-00-unadjusted" and len(series) == 1


def test_load_bars_raises_when_every_source_is_empty(monkeypatch):
    monkeypatch.setattr(mod, "fetch_tencent_raw", lambda item, as_of: ([], "tencent"))
    monkeypatch.setattr(mod, "fetch_ths_raw", lambda item, as_of: ([], "ths"))
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    with pytest.raises(RuntimeError):
        mod.load_bars("600000.SH", "2026-11-06")


def test_tencent_waf_block_disables_host_for_the_rest_of_the_run(monkeypatch):
    """WAF 501/403 必须一次判定就关掉腾讯源，否则每只股票白烧 ~5.5s。

    2026-11-18：腾讯 fqkline 整站返回 501 + HTML 跳转页，680 只池子逐只重试
    把 wrapper 的 900s 预算耗尽，整轮低筹码发布失败。
    """
    monkeypatch.setattr(mod, "_TENCENT_BLOCKED", False)
    monkeypatch.delenv("EM_TENCENT_PROXY", raising=False)
    monkeypatch.delenv("LOW_CHIP_TRACKING_TENCENT_PROXY", raising=False)
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    calls = []

    def waf(url, timeout=None):
        calls.append(url)
        raise mod.urllib.error.HTTPError(url, 501, "Not Implemented", None, None)

    monkeypatch.setattr(mod.urllib.request, "urlopen", waf)
    with pytest.raises(mod.urllib.error.HTTPError):
        mod.fetch_tencent_raw({"code": "600000", "market": "XSHG"}, "2026-11-06")
    assert len(calls) == 1, "WAF 拒绝后不应再重试其它 host"
    assert mod._TENCENT_BLOCKED is True

    # 后续股票不再发起任何腾讯请求，直接交给同花顺兜底。
    with pytest.raises(RuntimeError):
        mod.fetch_tencent_raw({"code": "000001", "market": "XSHE"}, "2026-11-06")
    assert len(calls) == 1
    monkeypatch.setattr(mod, "fetch_ths_raw",
                        lambda item, as_of: (bars(("2026-01-05", 10.0, 10.5)), "ths-00-unadjusted"))
    series, source = mod.load_bars("600000.SH", "2026-11-06")
    assert source == "ths-00-unadjusted" and len(series) == 1
    monkeypatch.setattr(mod, "_TENCENT_BLOCKED", False)


def _payload():
    return {
        "data_as_of": "2026-11-06",
        "intersection": ["600000.SH", "000001.SZ"],
        "periods": {
            "week": [{"symbol": "600000.SH", "price": 12.0}, {"symbol": "000001.SZ", "price": 9.0}],
            "month": [],
            "quarter": [],
        },
        "enrichments": {"600000.SH": {}, "000001.SZ": {}},
    }


def test_attach_records_failure_without_fabricating(monkeypatch, tmp_path):
    payload = _payload()

    def fake_load(symbol, as_of):
        if symbol == "600000.SH":
            return bars(("2026-01-05", 6.0, 6.5)), "tencent-day-unadjusted"
        raise RuntimeError("upstream 502")

    monkeypatch.setattr(mod, "load_bars", fake_load)
    monkeypatch.setattr(mod, "DATA", tmp_path / "a-low-chip-stocks.json")
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    contract = mod.attach(payload, dry_run=True)

    ok = payload["enrichments"]["600000.SH"]["price_range"]
    bad = payload["enrichments"]["000001.SZ"]["price_range"]
    assert ok["status"] == "ok" and ok["low_3y"] == 6.0 and ok["adjustment"] == "none"
    assert bad["status"] == "UNAVAILABLE" and "upstream 502" in bad["reason"]
    assert contract["status"] == "degraded"
    assert contract["covered"] == 1 and contract["failed"] == ["000001.SZ"]
    assert contract["requested"] == 2


def test_attach_is_blocked_when_nothing_covers(monkeypatch, tmp_path):
    payload = _payload()

    def fake_load(symbol, as_of):
        raise RuntimeError("all dead")

    monkeypatch.setattr(mod, "load_bars", fake_load)
    monkeypatch.setattr(mod, "DATA", tmp_path / "a-low-chip-stocks.json")
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    contract = mod.attach(payload, dry_run=True)
    assert contract["status"] == "blocked" and contract["covered"] == 0


def test_dry_run_does_not_write(monkeypatch, tmp_path):
    target = tmp_path / "a-low-chip-stocks.json"
    original = json.dumps(_payload(), ensure_ascii=False)
    target.write_text(original, encoding="utf-8")
    monkeypatch.setattr(mod, "DATA", target)
    monkeypatch.setattr(mod, "load_bars", lambda symbol, as_of: (bars(("2026-01-05", 5.0, 5.5)), "tencent-day-unadjusted"))
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    mod.attach(_payload(), dry_run=True)
    assert target.read_text(encoding="utf-8") == original


def test_page_renders_three_price_range_metrics():
    page = PAGE.read_text(encoding="utf-8")
    for marker in ("1年最低", "3年最低", "距3年低", "priceRange: enr.price_range || null",
                   "priceRangeHtml(row.priceRange)", "parseJsonSafe(row.price_range)"):
        assert marker in page, marker
    assert "不复权" in page


def test_price_range_only_channel_updates_single_column():
    """历史回写只动 price_range 一列，不能重写 shadow 等其它列。"""
    worker = WORKER.read_text(encoding="utf-8")
    sync = SYNC.read_text(encoding="utf-8")
    assert "const priceRangeOnly = preserveExisting && body?.price_range_only === true;" in worker
    assert "priceRangeOnly ? ['price_range']" in worker
    assert 'parser.add_argument("--price-range-only"' in sync
    assert 'body["price_range_only"] = True' in sync
    assert "price_range_only=price_range_only" in sync


def test_fetch_tencent_raw_uses_bridge_proxy_when_configured(monkeypatch):
    monkeypatch.setenv("EM_TENCENT_PROXY", "http://127.0.0.1:8899")
    monkeypatch.setattr(mod, "_TENCENT_BLOCKED", False)

    fake_calls = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"data": {"sh600500": {"day": [["2026-12-25", "10.0", "10.2", "10.3", "9.9"]]}}}).encode()

    class FakeOpener:
        def open(self, req, timeout=None):
            fake_calls.append((req.full_url if hasattr(req, "full_url") else str(req), timeout))
            return FakeResp()

    handlers_seen = []
    def fake_build_opener(handlers):
        handlers_seen.append(handlers)
        return FakeOpener()

    monkeypatch.setattr(mod.urllib.request, "build_opener", fake_build_opener)
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: pytest.fail("direct urlopen used while proxy configured"))

    out, source = mod.fetch_tencent_raw({"code": "600500", "market": "XSHG"}, "2026-12-25")

    assert source == "tencent-day-unadjusted" and out[0]["low"] == 9.9
    assert len(fake_calls) == 1 and fake_calls[0][1] == 20
    assert len(handlers_seen) == 1


def test_invalid_tencent_proxy_value_is_rejected(monkeypatch):
    monkeypatch.setenv("EM_TENCENT_PROXY", "http://10.0.0.9:8080")
    with pytest.raises(ValueError, match="bridge proxy"):
        mod._tencent_open("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh600500,day,,,900,")


def test_proxy_mode_tries_second_host_before_waf_circuit_break(monkeypatch):
    monkeypatch.setenv("EM_TENCENT_PROXY", "http://127.0.0.1:8899")
    monkeypatch.setattr(mod, "_TENCENT_BLOCKED", False)
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
    seen_hosts = []

    class FakeOpener:
        def open(self, req, timeout=None):
            host = urllib.parse.urlsplit(req.full_url).hostname
            seen_hosts.append(host)
            if host == "web.ifzq.gtimg.cn":
                raise mod.urllib.error.HTTPError(req.full_url, 501, "Not Implemented", None, None)

            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self):
                    return json.dumps({"data": {"sh600500": {"day": [["2026-12-25", "10", "10.2", "10.3", "9.8"]]}}}).encode()
            return Resp()

    monkeypatch.setattr(mod.urllib.request, "build_opener", lambda h: FakeOpener())
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: pytest.fail("direct urlopen used with proxy"))

    out, source = mod.fetch_tencent_raw({"code": "600500", "market": "XSHG"}, "2026-12-25")

    assert source == "tencent-day-unadjusted" and out[0]["low"] == 9.8
    assert seen_hosts == ["web.ifzq.gtimg.cn", "ifzq.gtimg.cn"]
    assert mod._TENCENT_BLOCKED is False


def test_attach_stage_budget_marks_remaining_unavailable_without_rollback(monkeypatch):
    payload = _payload()
    payload["intersection"] = ["600000.SH", "000001.SZ", "600001.SH"]
    payload["enrichments"]["600001.SH"] = {}
    calls = []
    ticks = iter([0.0, 10.0, 2000.0, 2100.0])

    monkeypatch.setattr(mod, "load_bars", lambda s, d: (calls.append(s) or (bars(("2026-01-05", 5.0, 5.5)), "tencent-day-unadjusted")))
    monkeypatch.setattr(mod.time, "sleep", lambda *_: None)

    contract = mod.attach(payload, dry_run=True, budget_s=1500.0, clock=lambda: next(ticks, 9999.0))

    assert calls == ["600000.SH"]
    assert contract["status"] == "degraded" and contract["covered"] == 1
    assert set(contract["failed"]) == {"000001.SZ", "600001.SH"}
    for sym in ("000001.SZ", "600001.SH"):
        m = payload["enrichments"][sym]["price_range"]
        assert m["status"] == "UNAVAILABLE" and "budget" in m["reason"]
    assert contract["requested"] == 3


def test_d1_worker_and_sync_carry_price_range():
    worker = WORKER.read_text(encoding="utf-8")
    sync = SYNC.read_text(encoding="utf-8")
    assert "'price_range'" in worker
    assert "ADD COLUMN price_range TEXT" in worker
    assert "metric.price_range = parseJsonField(metric.price_range, null)" in worker
    assert "'price_range': enr.get('price_range')," in sync