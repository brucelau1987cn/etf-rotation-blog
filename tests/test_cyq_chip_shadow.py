import importlib.util
import pytest
import json
import sys
import types
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "cyq_chip_shadow.py"


def load_module():
    spec = importlib.util.spec_from_file_location("cyq_chip_shadow_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_data_as_of_gate_writes_stale_status_and_returns_shadow_exit(tmp_path):
    mod = load_module()
    output = tmp_path / "cyq.json"
    result = mod.write_stale_input(
        output,
        actual="2026-09-11",
        expected="2026-09-14",
        generated_at="2026-09-14T16:45:00+08:00",
    )
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result == 2
    assert payload["status"] == "stale_input"
    assert payload["data_as_of"] == "2026-09-11"
    assert payload["expected_data_as_of"] == "2026-09-14"
    assert payload["production_effect"] == "none"


def test_calendar_gate_skips_closed_day_before_freshness_check():
    mod = load_module()
    assert mod.shadow_calendar_gate("2026-09-13", lookup=lambda day: (False, "fixture")) == {
        "status": "skip", "trade_date": "2026-09-13", "calendar_source": "fixture",
    }
    assert mod.shadow_calendar_gate("2026-09-14", lookup=lambda day: (True, "fixture"))["status"] == "run"


def test_cf_fetch_isolates_each_symbol_request_and_maps_ohlc_turn():
    mod = load_module()

    class Client:
        def __init__(self):
            self.calls = []

        def klines(self, symbols, start, end, *, fields):
            self.calls.append((symbols, start, end, fields))
            return {
                symbol: [
                            {
                                "date": "2026-09-14",
                                "open": "10.0",
                                "high": "11.2",
                                "low": "9.8",
                                "close": "10.5",
                                "turn": "1.25",
                                "tradestatus": "1",
                            },
                            {
                                "date": "2026-09-15",
                                "high": "",
                                "low": "",
                                "close": "",
                                "turn": "",
                                "tradestatus": "0",
                            },
                        ]
                for symbol in symbols
            }

    client = Client()
    codes = [f"{code:06d}.SZ" for code in range(1, 8)]
    frames = mod.fetch_cf_batch(codes, "2026-01-01", "2026-09-15", client=client)

    assert [len(call[0]) for call in client.calls] == [1] * 7
    assert all(call[3] == mod.KLINE_FIELDS for call in client.calls)
    assert all(call[1] == "2026-01-01" and call[2] == "2026-09-15" for call in client.calls)
    assert list(frames) == codes
    assert list(frames[codes[0]].columns) == [
        "date", "open", "high", "low", "close", "turn", "tradestatus",
    ]
    assert len(frames[codes[0]]) == 1
    assert frames[codes[0]].iloc[0]["high"] == 11.2
    assert frames[codes[0]].iloc[0]["turn"] == 1.25


def test_fetch_batch_falls_back_locally_for_failed_cf_chunk_only():
    mod = load_module()
    codes = [f"{code:06d}.SZ" for code in range(1, 8)]

    class Client:
        def klines(self, symbols, start, end, *, fields):
            if symbols == [codes[5]]:
                raise RuntimeError("CF unavailable")
            return {symbol: [] for symbol in symbols}

    fallback_calls = []

    def local_fetch(symbols, start, end):
        fallback_calls.append((symbols, start, end))
        return {symbol: pd.DataFrame([{
            "date": "2026-09-15", "high": 10.0, "low": 9.0,
            "close": 9.5, "turn": 1.0, "tradestatus": "1",
        }]) for symbol in symbols}

    frames = mod.fetch_batch(
        codes, "2026-01-01", "2026-09-15", client=Client(), local_fetch=local_fetch,
    )

    assert fallback_calls == [([codes[5]], "2026-01-01", "2026-09-15")]
    assert frames[codes[0]].empty
    assert len(frames[codes[5]]) == 1


def test_fetch_batch_uses_local_fallback_when_cf_is_unconfigured(monkeypatch):
    mod = load_module()
    codes = ["000001.SZ", "600000.SH"]
    monkeypatch.setattr(
        mod.CFBaoStockClient,
        "from_env",
        classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("missing CF config"))),
    )
    calls = []

    def local_fetch(symbols, start, end):
        calls.append((symbols, start, end))
        return {symbol: pd.DataFrame() for symbol in symbols}

    frames = mod.fetch_batch(codes, "2026-01-01", "2026-09-15", local_fetch=local_fetch)

    assert calls == [(codes, "2026-01-01", "2026-09-15")]
    assert list(frames) == codes


def test_fetch_batch_marks_failed_symbols_empty_when_local_fallback_fails():
    mod = load_module()
    codes = ["000001.SZ", "600000.SH"]

    class Client:
        def klines(self, symbols, start, end, *, fields):
            raise RuntimeError("CF unavailable")

    calls = []

    def local_fetch(symbols, start, end):
        calls.append(list(symbols))
        raise RuntimeError("local login blocked")

    frames = mod.fetch_batch(codes, "2026-01-01", "2026-09-15", client=Client(), local_fetch=local_fetch)
    assert calls == [codes]
    assert set(frames) == set(codes)
    assert all(frame.empty for frame in frames.values())


def test_local_fallback_keeps_adjustflag_two_and_ohlc_turn_semantics(monkeypatch):
    mod = load_module()
    captured = {}

    class Result:
        fields = ["date", "open", "high", "low", "close", "turn", "tradestatus"]

        def __init__(self):
            self.rows = iter([
                ["2026-09-14", "10", "11", "9", "10.5", "1.25", "1"],
                ["2026-09-15", "", "", "", "", "", "0"],
            ])

        def next(self):
            try:
                self.current = next(self.rows)
                return True
            except StopIteration:
                return False

        def get_row_data(self):
            return self.current

    def query(code, fields, **kwargs):
        captured.update({"code": code, "fields": fields, **kwargs})
        return Result()

    fake = types.SimpleNamespace(
        login=lambda: types.SimpleNamespace(error_code="0", error_msg=""),
        logout=lambda: None,
        query_history_k_data_plus=query,
    )
    monkeypatch.setitem(sys.modules, "baostock", fake)
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)

    frames = mod.fetch_local_batch(["600000.SH"], "2026-01-01", "2026-09-15")

    assert captured == {
        "code": "sh.600000",
        "fields": "date,open,high,low,close,turn,tradestatus",
        "start_date": "2026-01-01",
        "end_date": "2026-09-15",
        "frequency": "d",
        "adjustflag": "2",
    }
    assert len(frames["600000.SH"]) == 1
    assert frames["600000.SH"].iloc[0]["open"] == 10.0

def _quote_line(symbol, price, float_mv_yi):
    parts = [""] * 50
    parts[1], parts[3], parts[44] = "name", f"{price}", f"{float_mv_yi}"
    return f'v_{symbol}="' + "~".join(parts) + '";'


def _kline_payload(secode, rows):
    return json.dumps({"code": 0, "data": {secode: {"qfqday": rows}}}).encode("utf-8")


def _tencent_fake(quotes, klines, calls=None):
    """quotes: {secode: (price, float_mv_yi)}; klines: {secode: rows or Exception}."""
    def get(url):
        if calls is not None:
            calls.append(url)
        if "qt.gtimg.cn" in url:
            text = "".join(_quote_line(s, p, m) for s, (p, m) in quotes.items())
            return text.encode("gbk")
        for secode, value in klines.items():
            if f"param={secode}," in url:
                if isinstance(value, Exception):
                    raise value
                return _kline_payload(secode, value)
        raise AssertionError(f"unexpected url {url}")
    return get


def test_tencent_frame_maps_qfq_rows_and_turn_in_window():
    mod = load_module()
    # float 20亿 at price 10 => 2,000,000 hands; volume 100,000 hands => turn 5%
    rows = [
        ["2026-01-02", "9.0", "9.5", "9.8", "8.9", "100000", {}],
        ["2026-12-11", "6.49", "6.72", "6.74", "6.46", "100000"],
        ["2026-12-12", "6.72", "6.72", "6.72", "6.72", "100000"],
    ]
    get = _tencent_fake({"sh603101": (10.0, 20.0)}, {"sh603101": rows})
    frames = mod.fetch_tencent_batch(["603101.SH"], "2026-01-01", "2026-12-11", get=get, sleep=lambda s: None)
    frame = frames["603101.SH"]
    assert list(frame.columns) == list(mod.KLINE_FIELDS)
    assert frame["date"].tolist() == ["2026-01-02", "2026-12-11"]
    assert frame.loc[frame["date"] == "2026-12-11", "close"].item() == 6.72
    assert frame.loc[frame["date"] == "2026-12-11", "turn"].item() == pytest.approx(5.0)
    assert set(frame["tradestatus"]) == {"1"}


def test_tencent_batch_throttles_between_kline_requests_only():
    mod = load_module()
    codes = ["600000.SH", "000001.SZ", "300750.SZ"]
    quotes = {"sh600000": (10.0, 20.0), "sz000001": (10.0, 20.0), "sz300750": (10.0, 20.0)}
    rows = [["2026-12-11", "1", "1", "1", "1", "1000"]]
    klines = {s: rows for s in quotes}
    sleeps = []
    frames = mod.fetch_tencent_batch(codes, "2026-01-01", "2026-12-11",
                                     get=_tencent_fake(quotes, klines), sleep=sleeps.append)
    assert sleeps == [mod.TENCENT_SLEEP, mod.TENCENT_SLEEP]
    assert all(not frames[c].empty for c in codes)


def test_tencent_symbol_failure_is_isolated_to_that_symbol():
    mod = load_module()
    quotes = {"sh600000": (10.0, 20.0), "sz000001": (10.0, 20.0)}
    rows = [["2026-12-11", "1", "1", "1", "1", "1000"]]
    klines = {"sh600000": RuntimeError("tencent HTTP 500"), "sz000001": rows}
    frames = mod.fetch_tencent_batch(["600000.SH", "000001.SZ"], "2026-01-01", "2026-12-11",
                                     get=_tencent_fake(quotes, klines), sleep=lambda s: None)
    assert frames["600000.SH"].empty
    assert not frames["000001.SZ"].empty


def test_tencent_kline_falls_back_to_second_host():
    mod = load_module()
    calls = []
    rows = [["2026-12-11", "1", "1", "1", "1", "1000"]]
    base = _tencent_fake({"sh600000": (10.0, 20.0)}, {"sh600000": rows}, calls)

    def get(url):
        if "web.ifzq.gtimg.cn" in url:
            raise RuntimeError("tencent WAF HTTP 403")
        return base(url)

    frames = mod.fetch_tencent_batch(["600000.SH"], "2026-01-01", "2026-12-11", get=get, sleep=lambda s: None)
    assert not frames["600000.SH"].empty
    assert any("ifzq.gtimg.cn/appstock" in u and "web." not in u for u in calls)


def test_tencent_skips_unsupported_exchange_without_kline_request():
    mod = load_module()
    calls = []
    frames = mod.fetch_tencent_batch(["830001.BJ"], "2026-01-01", "2026-12-11",
                                     get=_tencent_fake({}, {}, calls), sleep=lambda s: None)
    assert frames["830001.BJ"].empty
    assert all("fqkline" not in u for u in calls)


def test_tencent_quote_failure_marks_all_symbols_empty():
    mod = load_module()

    def get(url):
        raise RuntimeError("tencent WAF HTTP 403")

    frames = mod.fetch_tencent_batch(["600000.SH", "000001.SZ"], "2026-01-01", "2026-12-11",
                                     get=get, sleep=lambda s: None)
    assert set(frames) == {"600000.SH", "000001.SZ"}
    assert all(frame.empty for frame in frames.values())


def test_tencent_rate_limit_stops_further_requests_and_marks_rest_empty():
    mod = load_module()
    codes = ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]
    quotes = {f"sh{c.split('.')[0]}": (10.0, 20.0) for c in codes}
    rows = [["2026-12-11", "1", "1", "1", "1", "1000"]]
    klines = {
        "sh600000": rows,
        "sh600001": mod.TencentRateLimited("tencent WAF HTTP 501"),
        "sh600002": rows,
        "sh600003": rows,
    }
    calls = []
    frames = mod.fetch_tencent_batch(codes, "2026-01-01", "2026-12-11",
                                     get=_tencent_fake(quotes, klines, calls), sleep=lambda s: None)
    assert not frames["600000.SH"].empty
    assert frames["600001.SH"].empty
    assert frames["600002.SH"].empty
    assert frames["600003.SH"].empty
    requested = [u for u in calls if "fqkline" in u]
    assert not any("sh600002" in u or "sh600003" in u for u in requested)
    assert sum(1 for u in requested if "web.ifzq" in u or "ifzq.gtimg" in u) == 2


def test_tencent_rate_limit_on_quote_does_not_try_kline():
    mod = load_module()
    calls = []

    def get(url):
        calls.append(url)
        raise mod.TencentRateLimited("tencent WAF HTTP 403")

    frames = mod.fetch_tencent_batch(["600000.SH", "600001.SH"], "2026-01-01", "2026-12-11",
                                     get=get, sleep=lambda s: None)
    assert all(frame.empty for frame in frames.values())
    assert len(calls) == 1


def _iwencai_payload(codes, dates=("20261210", "20261211"), drop_turn_for=None):
    rows = []
    for code in codes:
        row = {"股票代码": code, "股票简称": "x"}
        for index, day in enumerate(dates):
            row[f"开盘价[{day}]"] = 10.0 + index
            row[f"最高价[{day}]"] = 11.0 + index
            row[f"最低价[{day}]"] = 9.0 + index
            row[f"收盘价[{day}]"] = 10.5 + index
            if code != drop_turn_for:
                row[f"换手率[{day}]"] = 1.5 + index
        rows.append(row)
    return {"success": True, "code_count": len(codes), "datas": rows}


def test_iwencai_query_uses_verified_phrasing_with_suffixed_codes():
    mod = load_module()
    query = mod.iwencai_query(["600104.SH", "000090.SZ"], "2026-11-18", "2026-12-11")
    assert query == ("600104.SH 000090.SZ 2026年11月18日至2026年12月11日 每日 前复权 "
                     "开盘价 最高价 最低价 收盘价 换手率")


def test_iwencai_frames_parse_daily_ohlc_turn_and_drop_incomplete_days():
    mod = load_module()
    payload = _iwencai_payload(["600104.SH"], dates=("20261210", "20261211"), drop_turn_for=None)
    # add one incomplete day (no turnover) which must be dropped
    payload["datas"][0]["开盘价[20261209]"] = 9.0
    payload["datas"][0]["最高价[20261209]"] = 9.0
    payload["datas"][0]["最低价[20261209]"] = 9.0
    payload["datas"][0]["收盘价[20261209]"] = 9.0
    frames = mod.fetch_iwencai_frames(["600104.SH"], "2026-12-10", "2026-12-11",
                                      run=lambda query, limit: payload)
    frame = frames["600104.SH"]
    assert frame["date"].tolist() == ["2026-12-10", "2026-12-11"]
    assert frame.loc[frame["date"] == "2026-12-11", ["open", "high", "low", "close", "turn"]].values.tolist() == [
        [11.0, 12.0, 10.0, 11.5, 2.5]]
    assert set(frame["tradestatus"]) == {"1"}


def test_iwencai_frames_reject_batches_over_limit():
    mod = load_module()
    over = mod.IWENCAI_BATCH + 1
    codes = [f"6000{i:02d}.SH" for i in range(over)]
    try:
        mod.fetch_iwencai_frames(codes, "2026-11-18", "2026-12-11", run=lambda q, l: {"datas": []})
    except ValueError as exc:
        assert f"1..{mod.IWENCAI_BATCH}" in str(exc)
    else:
        raise AssertionError(f"expected ValueError for {over} codes")


def test_hybrid_routes_observation_codes_to_iwencai_and_rest_to_tencent():
    mod = load_module()
    observe = frozenset({"600104.SH", "000090.SZ"})
    codes = ["600104.SH", "000090.SZ", "600000.SH"]
    iw_calls = []

    def run(query, limit):
        iw_calls.append((query, limit))
        return _iwencai_payload(["600104.SH", "000090.SZ"])

    tencent_urls = []
    quotes = {"sh600000": (10.0, 20.0)}
    rows = [["2026-12-11", "1", "1", "1", "1", "1000"]]
    frames = mod.fetch_hybrid_batch(codes, "2026-12-10", "2026-12-11", observe=observe, iwencai_run=run,
                                    get=_tencent_fake(quotes, {"sh600000": rows}, tencent_urls),
                                    sleep=lambda s: None)
    assert len(iw_calls) == 1 and iw_calls[0][1] == 2
    assert all("600104" not in u and "000090" not in u for u in tencent_urls)
    assert not frames["600104.SH"].empty and not frames["000090.SZ"].empty
    assert not frames["600000.SH"].empty


def test_hybrid_splits_observation_pool_into_batches_of_iwencai_limit():
    mod = load_module()
    observe = frozenset(f"6000{i:02d}.SH" for i in range(25))
    sizes = []

    def run(query, limit):
        sizes.append(limit)
        return _iwencai_payload(query.split(" 2026年")[0].split(" "))

    frames = mod.fetch_hybrid_batch(sorted(observe), "2026-12-10", "2026-12-11", observe=observe,
                                    iwencai_run=run, get=_tencent_fake({}, {}), sleep=lambda s: None)
    batch = mod.IWENCAI_BATCH
    expected = [batch] * (25 // batch) + ([25 % batch] if 25 % batch else [])
    assert sizes == expected
    assert len(frames) == 25


def test_hybrid_falls_back_to_tencent_when_iwencai_batch_fails():
    mod = load_module()
    observe = frozenset({"600104.SH"})
    tencent_urls = []
    quotes = {"sh600104": (10.0, 20.0)}
    rows = [["2026-12-10", "1", "1", "1", "1", "1000"], ["2026-12-11", "1", "1", "1", "1", "1000"]]

    def run(query, limit):
        raise RuntimeError("iwencai quota exhausted")

    frames = mod.fetch_hybrid_batch(["600104.SH"], "2026-12-10", "2026-12-11", observe=observe,
                                    iwencai_run=run,
                                    get=_tencent_fake(quotes, {"sh600104": rows}, tencent_urls),
                                    sleep=lambda s: None)
    assert not frames["600104.SH"].empty
    assert any("sh600104" in u for u in tencent_urls)


def test_hybrid_falls_back_when_iwencai_returns_no_rows_for_a_code():
    mod = load_module()
    observe = frozenset({"600104.SH", "000090.SZ"})
    tencent_urls = []
    quotes = {"sh600104": (10.0, 20.0), "sz000090": (10.0, 20.0)}
    rows = [["2026-12-10", "1", "1", "1", "1", "1000"]]
    # iWenCai answers only for 000090.SZ; 600104.SH must come back through Tencent
    frames = mod.fetch_hybrid_batch(["600104.SH", "000090.SZ"], "2026-12-10", "2026-12-11", observe=observe,
                                    iwencai_run=lambda q, l: _iwencai_payload(["000090.SZ"]),
                                    get=_tencent_fake(quotes, {"sh600104": rows, "sz000090": rows}, tencent_urls),
                                    sleep=lambda s: None)
    assert not frames["000090.SZ"].empty and not frames["600104.SH"].empty
    assert any("sh600104" in u for u in tencent_urls)
    assert not any("sz000090" in u for u in tencent_urls)


def test_observation_codes_reads_intersection(tmp_path, monkeypatch):
    mod = load_module()
    source = tmp_path / "a-low-chip-stocks.json"
    source.write_text(json.dumps({"intersection": ["600104.SH", "000090.SZ"]}), encoding="utf-8")
    monkeypatch.setattr(mod, "OBSERVE", source)
    assert mod._observation_codes() == frozenset({"600104.SH", "000090.SZ"})


def test_iwencai_empty_datas_raises_instead_of_silent_empty_frames():
    mod = load_module()
    try:
        mod.fetch_iwencai_frames(["600104.SH"], "2026-11-18", "2026-12-11",
                                 run=lambda q, l: {"success": True, "datas": []})
    except RuntimeError as exc:
        assert "no rows" in str(exc)
    else:
        raise AssertionError("expected RuntimeError for empty datas")


def test_hybrid_falls_back_to_tencent_when_iwencai_returns_empty_datas(tmp_path):
    mod = load_module()
    observe = frozenset({"600104.SH"})
    tencent_urls = []
    quotes = {"sh600104": (10.0, 20.0)}
    rows = [["2026-12-10", "1", "1", "1", "1", "1000"]]
    frames = mod.fetch_hybrid_batch(["600104.SH"], "2026-12-10", "2026-12-11", observe=observe,
                                    iwencai_run=lambda q, l: {"success": True, "datas": []},
                                    get=_tencent_fake(quotes, {"sh600104": rows}, tencent_urls),
                                    sleep=lambda s: None)
    assert not frames["600104.SH"].empty
    assert any("sh600104" in u for u in tencent_urls)


def test_hybrid_rejects_partial_iwencai_rows_and_falls_back_to_tencent():
    mod = load_module()
    observe = frozenset({"600104.SH", "000090.SZ"})
    tencent_urls = []
    quotes = {"sh600104": (10.0, 20.0), "sz000090": (10.0, 20.0)}
    rows = [["2026-12-10", "1", "1", "1", "1", "1000"], ["2026-12-11", "1", "1", "1", "1", "1000"]]
    full = _iwencai_payload(["600104.SH"], dates=("20261210", "20261211"))
    partial = _iwencai_payload(["000090.SZ"], dates=("20261211",))
    payload = {"success": True, "datas": full["datas"] + partial["datas"]}
    frames = mod.fetch_hybrid_batch(["600104.SH", "000090.SZ"], "2026-12-10", "2026-12-11", observe=observe,
                                    iwencai_run=lambda q, l: payload,
                                    get=_tencent_fake(quotes, {"sh600104": rows, "sz000090": rows}, tencent_urls),
                                    sleep=lambda s: None)
    assert len(frames["600104.SH"]) == 2
    assert any("sz000090" in u for u in tencent_urls)
    assert not any("sh600104" in u for u in tencent_urls)
    assert len(frames["000090.SZ"]) == 2


def test_main_daily_scope_is_observation_pool_only(tmp_path, monkeypatch):
    mod = load_module()
    tracking = tmp_path / "low-chip-tracking.json"
    observe = tmp_path / "a-low-chip-stocks.json"
    out = tmp_path / "cyq-chip-shadow.json"
    tracking.write_text(json.dumps({"stocks": {
        "600104.SH": {"name": "a", "daily": [{"date": "2026-12-11", "profit_ratio": 50.0}]},
        "600000.SH": {"name": "b", "daily": [{"date": "2026-12-11", "profit_ratio": 40.0}]},
    }}), encoding="utf-8")
    observe.write_text(json.dumps({"data_as_of": "2026-12-11", "intersection": ["600104.SH"]}), encoding="utf-8")
    monkeypatch.setattr(mod, "TRACKING", tracking)
    monkeypatch.setattr(mod, "OBSERVE", observe)
    monkeypatch.setattr(mod, "OUT", out)
    monkeypatch.setattr(mod, "shadow_calendar_gate", lambda day, lookup=None: {"status": "run", "trade_date": day})
    monkeypatch.setenv("LOW_CHIP_TRADE_DATE", "2026-12-11")
    seen = {}

    def fake_hybrid(codes, start, end, *, observe=frozenset(), **kwargs):
        seen["codes"] = list(codes)
        return {code: pd.DataFrame() for code in codes}

    monkeypatch.setattr(mod, "fetch_hybrid_batch", fake_hybrid)
    assert mod.main() == 0
    assert seen["codes"] == ["600104.SH"]
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["summary"]["total_symbols"] == 1


def _ths_body(day="20261211"):
    return {"data": {"list": {day: {
        "summary": {"close_price": "10", "average_cost": "9.5"},
        "curve_data": {"list": [{"price": "9", "jeton": "30"}, {"price": "10", "jeton": "20"},
                                {"price": "11", "jeton": "50"}]},
    }}}}


def test_fetch_ths_chip_recomputes_profit_with_less_or_equal_close_bucket():
    mod = load_module()
    seen = []

    def get(url):
        seen.append(url)
        return json.dumps(_ths_body()).encode("utf-8")

    out = mod.fetch_ths_chip("600104.SH", "2026-12-11", get=get)
    assert out["profit_ratio_pct"] == 50.0  # (30 + 20) / 100, close bucket included
    assert out["avg_cost"] == 9.5 and out["close"] == 10.0
    assert "stock_code=600104" in seen[0] and "stock_market=17" in seen[0]
    assert "chip_type=all" in seen[0]


def test_fetch_ths_chip_uses_shenzhen_market_code():
    mod = load_module()
    seen = []
    mod.fetch_ths_chip("000090.SZ", "2026-12-11",
                       get=lambda url: (seen.append(url), json.dumps(_ths_body()).encode())[1])
    assert "stock_market=33" in seen[0]


def test_fetch_ths_chip_missing_day_raises():
    mod = load_module()
    try:
        mod.fetch_ths_chip("600104.SH", "2026-12-11",
                           get=lambda url: json.dumps(_ths_body("20261210")).encode())
    except RuntimeError as exc:
        assert "无 2026-12-11" in str(exc)
    else:
        raise AssertionError("expected RuntimeError when the requested day is absent")


def test_hybrid_splits_failing_iwencai_batch_instead_of_falling_back():
    mod = load_module()
    observe = frozenset({"600000.SH", "600001.SH", "600002.SH", "600003.SH"})
    sizes = []

    def run(query, limit):
        sizes.append(limit)
        if limit > 2:
            return {"success": True, "datas": []}
        return _iwencai_payload(query.split(" 2026年")[0].split(" "))

    frames = mod.fetch_hybrid_batch(sorted(observe), "2026-12-10", "2026-12-11", observe=observe,
                                    iwencai_run=run, get=_tencent_fake({}, {}), sleep=lambda s: None)
    assert len(frames) == 4
    assert sizes == [4, 2, 2]
