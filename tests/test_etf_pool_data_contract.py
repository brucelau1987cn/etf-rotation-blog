from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from etf_pool_test_policy import etf_pool_rehearsal

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from etf_bar_cache import connect, upsert_bars  # noqa: E402
from formal_etf_pool import REHEARSAL_93_DATE, NEW_MEMBERS  # noqa: E402


pytestmark = pytest.mark.usefixtures("etf_pool_rehearsal")

def load_importer():
    path = SCRIPTS / "update_a_share_bar_cache.py"
    spec = importlib.util.spec_from_file_location("etf_pool_data_importer_contract", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_generator():
    path = SCRIPTS / "generate_garden_pool.py"
    spec = importlib.util.spec_from_file_location("etf_pool_data_generator_contract", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tencent_day_payload_cannot_be_labelled_qfq(monkeypatch):
    importer = load_importer()
    payload = {"code": 0, "data": {"sz159949": {"day": [["2026-11-27", "1", "1", "1", "1", "100"]]}}}

    class Response:
        def __init__(self, url):
            self.url = url

        def geturl(self):
            return self.url

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps(payload).encode()

    monkeypatch.setattr(importer.urllib.request, "urlopen", lambda request, timeout: Response(request.full_url))

    with pytest.raises(RuntimeError, match="qfqday"):
        importer.fetch_tencent_history({"code": "159949", "market": "XSHE"}, 5)


def test_baostock_adjustflag_three_cannot_be_labelled_qfq(monkeypatch):
    importer = load_importer()

    class Result:
        error_code = "0"
        error_msg = ""

        def __init__(self):
            self.rows = iter([["2026-11-27", "sz.159949", "1", "1.1", "0.9", "1", "100", "100", "3"]])

        def next(self):
            try:
                self.row = next(self.rows)
                return True
            except StopIteration:
                return False

        def get_row_data(self):
            return self.row

    fake = type(
        "FakeBaoStock",
        (),
        {
            "login": staticmethod(lambda: type("Login", (), {"error_code": "0", "error_msg": ""})()),
            "logout": staticmethod(lambda: None),
            "query_history_k_data_plus": staticmethod(lambda *args, **kwargs: Result()),
        },
    )
    monkeypatch.setitem(sys.modules, "baostock", fake)

    with pytest.raises(RuntimeError, match="adjustflag"):
        importer.fetch_baostock_history({"code": "159949", "market": "XSHE"}, 5)


def test_expanded_pool_requires_qfq_evidence_for_each_new_member():
    from formal_etf_pool import require_price_evidence
    pool = evidence_pool()
    require_price_evidence(pool, REHEARSAL_93_DATE)

    for code in NEW_MEMBERS:
        damaged = evidence_pool()
        row = next(row for row in damaged["all_rows"] if row["code"] == code)
        row["return_basis"] = "none"
        with pytest.raises(ValueError, match=code):
            require_price_evidence(damaged, REHEARSAL_93_DATE)


def test_expanded_pool_rejects_stale_or_short_new_member_evidence():
    from formal_etf_pool import require_price_evidence
    universe = json.loads((ROOT / "data/etf-universe.json").read_text(encoding="utf-8"))
    for code, mutation in (("588200", {"date": "2026-11-26"}), ("159949", {"bars_count": 25})):
        damaged = evidence_pool()
        next(row for row in damaged["all_rows"] if row["code"] == code).update(mutation)
        with pytest.raises(ValueError, match=code):
            require_price_evidence(damaged, REHEARSAL_93_DATE)


def evidence_pool():
    universe = json.loads((ROOT / "data/etf-universe.json").read_text(encoding="utf-8"))
    rows = [dict(item, date="2026-11-27", return_basis="qfq", price=1.0, daily_close=1.0,
                 status="watch", bars_count=26, kline_source="tencent-qfqday-cache")
            for item in universe["items"] if item["tier"] == "formal"]
    return {"latest_trade_date": "2026-11-27", "all_rows": rows, "summary": {"valid_count": 91}}


def test_cache_history_is_bounded_by_replay_evaluation_date(tmp_path):
    generator = load_generator()
    item = {"code": "159949", "market": "XSHE", "name": "创业板50ETF"}
    base = {"market": "XSHE", "symbol": "159949", "open": 1.0, "high": 1.1, "low": 0.9,
            "volume": 100, "adjustment": "qfq", "source": "eastmoney-qfq", "is_final": True}
    with connect(tmp_path / "bars.db") as db:
        upsert_bars(db, [
            {**base, "trade_date": "2026-11-27", "close": 1.0},
            {**base, "trade_date": "2026-11-30", "close": 1.1},
        ])
        rows = generator.cached_klines(db, item, 90, as_of="2026-11-27")
    assert [row["date"] for row in rows] == ["2026-11-27"]


def test_replay_calc_uses_last_valid_close_and_ignores_current_quote():
    generator = load_generator()
    bars = [
        {"date": f"2026-11-{day:02d}", "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 100,
         "adjustment": "qfq", "source": "eastmoney"}
        for day in range(1, 28)
    ]
    bars.append({"date": "2026-12-01", "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.2, "volume": 100,
                 "adjustment": "qfq", "source": "eastmoney"})
    row = generator.calc_row(
        {"code": "159949", "market": "XSHE", "name": "创业板50ETF"},
        bars,
        {"now": 9.0, "yesterday": 8.0, "percent": 0.1, "high": 9.0, "low": 8.0},
        evaluation_date="2026-11-27",
        use_live_quote=False,
    )
    assert row["date"] == "2026-11-27"
    assert row["price"] == 1.0
    assert row["daily_close"] == 1.0


def test_premarket_quote_is_not_used_but_intraday_quote_remains_available(monkeypatch):
    generator = load_generator()
    monkeypatch.setattr(generator, "now_cn", lambda: datetime(2026, 11, 30, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai")))
    assert generator.should_use_live_quote("2026-11-30") is False
    monkeypatch.setattr(generator, "now_cn", lambda: datetime(2026, 11, 30, 11, 30, tzinfo=ZoneInfo("Asia/Shanghai")))
    assert generator.should_use_live_quote("2026-11-30") is True
