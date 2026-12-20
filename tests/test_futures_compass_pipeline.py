import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("futures_maintenance", SCRIPTS / "run_futures_compass_maintenance.py")
assert SPEC and SPEC.loader
maintenance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(maintenance)
data = sys.modules["futures_compass_data"]
PUBLISH_SPEC = importlib.util.spec_from_file_location("futures_publisher", SCRIPTS / "publish_futures_compass.py")
assert PUBLISH_SPEC and PUBLISH_SPEC.loader
publisher = importlib.util.module_from_spec(PUBLISH_SPEC)
PUBLISH_SPEC.loader.exec_module(publisher)


def valid_item(code):
    return {
        "code": code, "continuous": f"{code}0", "name": code, "exchange": "测试所",
        "contract_code": f"{code}2609", "contract_name": f"{code}2609", "price": 100.0,
        "open": 99.0, "high": 101.0, "low": 98.0, "prev_close": 99.0,
        "volume": 1000.0, "open_interest": 2000.0, "quote_time": "08:20:00",
        "trade_date": "2026-07-28", "source": "fixture", "ma5": 99.0, "ma10": 98.0,
        "ma20": 97.0, "atr14": 2.0, "support": 95.0, "resistance": 105.0,
        "invalidation": 93.0, "trend_state": "多头排列", "structure": "区间震荡",
        "fvg": {"direction": "向上FVG", "lower": 98.0, "upper": 99.0, "status": "未回补"},
        "warehouse_receipt": {"status": "unknown", "trade_date": None, "receipt": None, "change": None},
        "capital_state": "增仓上涨", "signal_label": "趋势跟随",
    }


def test_each_maintenance_slot_refreshes_public_snapshot(monkeypatch):
    writes = []
    monkeypatch.setattr(maintenance, "refresh_briefing", lambda: {"status": "ok"})
    monkeypatch.setattr(maintenance, "run_iwencai_review", lambda slot: {"status": "ok", "slot": slot})
    monkeypatch.setattr(maintenance, "fetch_daily_bars", lambda: {"rows": 6})
    monkeypatch.setattr(maintenance, "fetch_warehouse_receipts", lambda: {"rows": 3})
    monkeypatch.setattr(maintenance, "fetch_realtime", lambda: {"generated_at": "2026-07-28T08:30:00+08:00", "count": 9})
    monkeypatch.setattr(maintenance, "validate_public_snapshot", lambda payload: [])
    monkeypatch.setattr(maintenance, "atomic_json", lambda path, payload: writes.append((path, payload)))

    for slot in ("preopen", "day-close", "night"):
        result = maintenance.run_slot(slot)
        assert result["snapshot"]["count"] == 9

    assert len(writes) == 3
    assert all(path == maintenance.PUBLIC_SNAPSHOT for path, _ in writes)


def test_maintenance_exit_fails_when_any_required_stage_errors(monkeypatch, capsys):
    monkeypatch.setattr(maintenance, "slot_calendar_gate", lambda slot: {"status": "run"})
    monkeypatch.setattr(maintenance, "run_slot", lambda slot: {
        "review": {"status": "ok"},
        "briefing": {"status": "error", "detail": "generator failed"},
        "snapshot": {"ok": True, "count": 1, "expected_count": 1, "items": [{"code": "A"}]},
    })
    monkeypatch.setattr(sys, "argv", ["run_futures_compass_maintenance.py", "--slot", "preopen"])

    assert maintenance.main() == 1
    assert json.loads(capsys.readouterr().out)["briefing"]["status"] == "error"


def test_day_close_requires_daily_and_warehouse_stages(monkeypatch):
    result = {
        "review": {"status": "ok"}, "briefing": {"status": "ok"},
        "daily": {"status": "ok"}, "warehouse": {"status": "error"},
        "snapshot": {"ok": True, "count": 1, "expected_count": 1, "items": [{"code": "A"}]},
    }
    monkeypatch.setattr(maintenance, "validate_public_snapshot", lambda payload: [])
    assert maintenance.required_stage_errors("day-close", result) == ["warehouse"]


def test_required_stage_errors_rejects_empty_or_short_snapshot():
    base = {"review": {"status": "ok"}, "briefing": {"status": "ok"}}
    assert maintenance.required_stage_errors("preopen", {
        **base, "snapshot": {"ok": True, "count": 0, "expected_count": 11, "items": []},
    }) == ["snapshot"]
    assert maintenance.required_stage_errors("preopen", {
        **base, "snapshot": {"ok": True, "count": 10, "expected_count": 11, "items": [{"code": "A"}]},
    }) == ["snapshot"]


def test_required_stage_errors_rejects_snapshot_items_count_mismatch():
    result = {
        "review": {"status": "ok"}, "briefing": {"status": "ok"},
        "snapshot": {"ok": True, "count": 2, "expected_count": 2, "items": [{"code": "A"}]},
    }
    assert maintenance.required_stage_errors("preopen", result) == ["snapshot"]


def test_required_stage_errors_uses_complete_snapshot_validator(monkeypatch):
    snapshot = {"ok": True, "count": 1, "expected_count": 1, "items": [{"code": "A"}]}
    calls = []
    monkeypatch.setattr(maintenance, "validate_public_snapshot", lambda payload: calls.append(payload) or ["malformed item"])
    result = {
        "review": {"status": "ok"}, "briefing": {"status": "ok"}, "snapshot": snapshot,
    }

    assert maintenance.required_stage_errors("preopen", result) == ["snapshot"]
    assert calls == [snapshot]


class FakeReviewDB:
    def execute(self, *args): pass
    def commit(self): pass
    def __enter__(self): return self
    def __exit__(self, *args): pass


def test_iwencai_review_queries_delimited_product_names_for_main_contracts(monkeypatch):
    watchlist = [
        {"name": "碳酸锂", "code": "LC"}, {"name": "多晶硅", "code": "PS"},
        {"name": "纯碱", "code": "SA"},
    ]
    monkeypatch.setattr(data, "refresh_watchlist", lambda: watchlist)
    monkeypatch.setattr(data, "connect", FakeReviewDB)
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)

    def provider(command, **kwargs):
        query = command[command.index("--query") + 1]
        if query == "碳酸锂、多晶硅、纯碱 期货主力合约 最新价 涨跌幅 成交量 持仓量":
            payload = {"code_count": 3, "datas": [{"品种代码": code} for code in ("SA", "LC", "PS")]}
        else:
            # The ambiguous space-joined query can return many contracts for one product.
            payload = {"code_count": 124, "datas": [{"品种代码": "PS"}] * 20}
        return data.subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(data.subprocess, "run", provider)

    result = data.run_iwencai_review("preopen")

    assert result["status"] == "ok", result["error"]
    assert result["covered_codes"] == ["LC", "PS", "SA"]
    assert result["missing_codes"] == []


def test_iwencai_review_reads_main_contracts_out_of_the_full_curve(monkeypatch):
    """整条合约曲线里前 20 行可能只有一个品种，主力标志才是覆盖口径。"""
    watchlist = [{"name": "沪铜", "code": "CU"}, {"name": "白银", "code": "AG"}, {"name": "纯碱", "code": "SA"}]
    monkeypatch.setattr(data, "refresh_watchlist", lambda: watchlist)
    monkeypatch.setattr(data, "connect", FakeReviewDB)
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)

    def provider(command, **kwargs):
        assert command[command.index("--limit") + 1] == "200"
        datas = [{"品种代码": "CU", "合约代码": f"CU{n:04d}"} for n in range(2027, 2047)]
        datas += [{"品种代码": code, "合约代码": code + "2701", "是否主力合约": True} for code in ("AG", "SA")]
        return data.subprocess.CompletedProcess(command, 0, stdout=json.dumps({"code_count": 130, "datas": datas}), stderr="")

    monkeypatch.setattr(data.subprocess, "run", provider)
    result = data.run_iwencai_review("preopen")
    assert result["status"] == "ok", result["error"]
    assert result["covered_codes"] == ["CU", "AG", "SA"]


def test_iwencai_review_rejects_a_curve_without_main_contracts(monkeypatch):
    monkeypatch.setattr(data, "refresh_watchlist", lambda: [{"name": "沪铜", "code": "CU"}])
    monkeypatch.setattr(data, "connect", FakeReviewDB)
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)
    rows = [{"品种代码": "CU", "合约代码": f"CU{n}", "是否主力合约": False} for n in range(20)]
    monkeypatch.setattr(data.subprocess, "run", lambda *a, **kw: data.subprocess.CompletedProcess(
        a, 0, stdout=json.dumps({"code_count": 130, "datas": rows}), stderr=""))
    result = data.run_iwencai_review("preopen")
    assert result["status"] == "error" and "coverage" in result["error"]


def test_iwencai_review_fails_on_legal_empty_result(monkeypatch):
    monkeypatch.setattr(data, "refresh_watchlist", lambda: [{"name": "螺纹钢", "code": "RB"}])
    monkeypatch.setattr(data.subprocess, "run", lambda *args, **kwargs: data.subprocess.CompletedProcess(
        args, 0, stdout=json.dumps({"code_count": 0, "returned_count": 0, "datas": []}), stderr=""
    ))
    class FakeDB:
        def execute(self, *args): pass
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
    monkeypatch.setattr(data, "connect", lambda: FakeDB())
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)

    result = data.run_iwencai_review("preopen")

    assert result["status"] == "error"
    assert "empty" in result["error"]


@pytest.mark.parametrize("case,outcome,attempts", [
    ("recover", "ok", 2), ("empty", "error", 3), ("partial", "error", 2),
    ("late", "error", 2), ("no_budget", "error", 1), ("bad_envelope", "error", 1),
    ("provider_refusal", "error", 1),
])
def test_iwencai_retries_verified_empty_response_once_under_shared_budget(monkeypatch, case, outcome, attempts):
    monkeypatch.setattr(data, "refresh_watchlist", lambda: [{"name": "白银", "code": "AG"}])
    monkeypatch.setattr(data, "connect", FakeReviewDB)
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)
    tick = [100.0]
    monkeypatch.setattr(data.time, "monotonic", lambda: tick[0])
    calls = []

    def provider(cmd, **kwargs):
        calls.append((cmd, kwargs["timeout"]))
        tick[0] += 59 if case == "no_budget" else 49 if case == "late" and len(calls) == 2 else 12
        payload = {"success": True, "code_count": 0, "returned_count": 0, "has_more": False, "datas": []}
        if case == "bad_envelope":
            payload["code_count"] = False
        if case == "provider_refusal":
            payload["success"] = False
        if len(calls) == 2 and case in ("recover", "partial", "late"):
            payload.update(code_count=1, returned_count=1, datas=[{"品种代码": "RB" if case == "partial" else "AG"}])
        return data.subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    monkeypatch.setattr(data.subprocess, "run", provider)
    result = data.run_iwencai_review("day-close")
    assert result["status"] == outcome, result
    assert len(calls) == attempts
    assert calls[0][1] == 60
    if attempts == 2:
        assert calls[1][1] <= 48
        assert calls[1][0][-2:] == ["--call-type", "retry"]
        assert calls[0][0][3] == calls[1][0][3]
    if case == "recover":
        assert result["covered_codes"] == ["AG"]
    elif case == "partial":
        assert result["missing_codes"] == ["AG"]
    elif case == "late":
        assert "timed out" in result["error"]


@pytest.mark.parametrize("case", ["first_at_deadline", "first_late", "retry_timeout", "retry_bad_count", "retry_overflow"])
def test_iwencai_review_rejects_late_or_invalid_response_and_records_audit(monkeypatch, tmp_path, case):
    monkeypatch.setattr(data, "refresh_watchlist", lambda: [{"name": "白银", "code": "AG"}])
    connect = data.connect
    db_path = tmp_path / "futures.db"
    monkeypatch.setattr(data, "connect", lambda: connect(db_path))
    tick = [100.0]
    monkeypatch.setattr(data.time, "monotonic", lambda: tick[0])
    calls = []

    def provider(cmd, **kwargs):
        calls.append(cmd)
        payload = {"success": True, "code_count": 1, "returned_count": 1, "has_more": False,
                   "datas": [{"品种代码": "AG"}]}
        if case.startswith("first_"):
            tick[0] += 60 if case == "first_at_deadline" else 61
        elif len(calls) == 1:
            tick[0] += 12
            payload.update(code_count=0, returned_count=0, datas=[])
        elif case == "retry_timeout":
            raise data.subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        else:
            payload["code_count"] = [] if case == "retry_bad_count" else 2**63
        return data.subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    monkeypatch.setattr(data.subprocess, "run", provider)
    result = data.run_iwencai_review("day-close")
    assert result["status"] == "error"
    assert result["rows"] == 0 and result["missing_codes"] == ["AG"]
    assert len(calls) == (1 if case.startswith("first_") else 2)
    error = "iWenCai review timed out" if case.startswith("first_") or case == "retry_timeout" else "iWenCai returned an invalid review response"
    assert result["error"] == error
    with connect(db_path) as db:
        assert [tuple(row) for row in db.execute("SELECT status, error, row_count, code_count FROM iwencai_reviews")] == [("error", error, 0, None)]
        assert [tuple(row) for row in db.execute("SELECT status, error, row_count FROM source_audit")] == [("error", error, 0)]


def test_iwencai_review_fails_on_insufficient_coverage(monkeypatch):
    monkeypatch.setattr(data, "refresh_watchlist", lambda: [
        {"name": "螺纹钢", "code": "RB"}, {"name": "白银", "code": "AG"},
    ])
    monkeypatch.setattr(data.subprocess, "run", lambda *args, **kwargs: data.subprocess.CompletedProcess(
        args, 0, stdout=json.dumps({"code_count": 1, "returned_count": 1, "datas": [{"代码": "RB"}]}), stderr=""
    ))
    class FakeDB:
        def execute(self, *args): pass
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
    monkeypatch.setattr(data, "connect", lambda: FakeDB())
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)

    result = data.run_iwencai_review("preopen")

    assert result["status"] == "error"
    assert "coverage" in result["error"]


def run_review(monkeypatch, watchlist, payload):
    monkeypatch.setattr(data, "refresh_watchlist", lambda: watchlist)
    monkeypatch.setattr(data.subprocess, "run", lambda *args, **kwargs: data.subprocess.CompletedProcess(
        args, 0, stdout=json.dumps(payload), stderr=""
    ))
    monkeypatch.setattr(data, "connect", lambda: FakeReviewDB())
    monkeypatch.setattr(data, "audit", lambda *args, **kwargs: None)
    return data.run_iwencai_review("preopen")


def test_iwencai_review_uses_unique_payload_codes_when_code_count_exceeds_datas(monkeypatch):
    result = run_review(monkeypatch, [
        {"name": "螺纹钢", "code": "RB"}, {"name": "白银", "code": "AG"},
    ], {"code_count": 2, "returned_count": 1, "datas": [{"品种代码": "RB"}]})

    assert result["status"] == "error"
    assert result["covered_codes"] == ["RB"]
    assert result["missing_codes"] == ["AG"]


def test_iwencai_review_deduplicates_rows_by_product_code(monkeypatch):
    result = run_review(monkeypatch, [
        {"name": "螺纹钢", "code": "RB"}, {"name": "白银", "code": "AG"},
    ], {"code_count": 2, "returned_count": 2, "datas": [
        {"品种代码": "RB", "合约代码": "RB2610.SHF"},
        {"品种代码": "RB", "合约代码": "RB2701.SHF"},
    ]})

    assert result["status"] == "error"
    assert result["covered_codes"] == ["RB"]
    assert result["missing_codes"] == ["AG"]


def test_iwencai_review_rejects_row_without_product_code(monkeypatch):
    result = run_review(
        monkeypatch,
        [{"name": "螺纹钢", "code": "RB"}],
        {"code_count": 1, "datas": [{"合约简称": "螺纹钢主力"}]},
    )

    assert result["status"] == "error"
    assert result["invalid_rows"] == 1
    assert result["missing_codes"] == ["RB"]


def test_run_slot_preserves_public_snapshot_when_new_snapshot_is_invalid(monkeypatch):
    writes = []
    malformed = {"ok": True, "count": 1, "expected_count": 1, "items": [{"code": "RB"}]}
    monkeypatch.setattr(maintenance, "run_iwencai_review", lambda slot: {"status": "ok"})
    monkeypatch.setattr(maintenance, "refresh_briefing", lambda: {"status": "ok"})
    monkeypatch.setattr(maintenance, "fetch_realtime", lambda: malformed)
    monkeypatch.setattr(maintenance, "validate_public_snapshot", lambda payload: ["malformed item"])
    monkeypatch.setattr(maintenance, "atomic_json", lambda path, payload: writes.append((path, payload)))

    result = maintenance.run_slot("preopen")

    assert writes == []
    assert result["snapshot_validation_errors"] == ["malformed item"]


def test_run_slot_preserves_public_snapshot_when_review_coverage_is_insufficient(monkeypatch):
    writes = []
    snapshot = {"ok": True, "count": 1, "expected_count": 1, "items": [{"code": "RB"}]}
    monkeypatch.setattr(maintenance, "run_iwencai_review", lambda slot: {
        "status": "error", "error": "iWenCai coverage insufficient: 0/1",
    })
    monkeypatch.setattr(maintenance, "refresh_briefing", lambda: {"status": "ok"})
    monkeypatch.setattr(maintenance, "fetch_realtime", lambda: snapshot)
    monkeypatch.setattr(maintenance, "validate_public_snapshot", lambda payload: [])
    monkeypatch.setattr(maintenance, "atomic_json", lambda path, payload: writes.append((path, payload)))

    result = maintenance.run_slot("preopen")

    assert writes == []
    assert result["snapshot_publication"]["status"] == "blocked"


def test_futures_calendar_gate_uses_current_day_for_day_slots(monkeypatch):
    calls = []
    monkeypatch.setattr(maintenance, "calendar_trading_day", lambda day: calls.append(day) or (True, "fixture"))
    now = datetime(2026, 9, 14, 8, 15, tzinfo=ZoneInfo("Asia/Shanghai"))

    assert maintenance.slot_calendar_gate("preopen", now=now)["status"] == "run"
    assert maintenance.slot_calendar_gate("day-close", now=now)["status"] == "run"
    assert calls == ["2026-09-14", "2026-09-14"]


def calendar_fixture(open_days):
    def lookup(day):
        return day in open_days, "fixture"
    return lookup


def test_futures_night_gate_uses_next_weekday_trading_day(monkeypatch):
    monkeypatch.setattr(
        maintenance,
        "calendar_trading_day",
        calendar_fixture({"2026-09-14", "2026-09-15"}),
    )
    now = datetime(2026, 9, 14, 23, 10, tzinfo=ZoneInfo("Asia/Shanghai"))

    gate = maintenance.slot_calendar_gate("night", now=now)

    assert gate["status"] == "run"
    assert gate["calendar_date"] == "2026-09-15"


def test_futures_friday_night_belongs_to_monday_trading_day(monkeypatch):
    monkeypatch.setattr(
        maintenance,
        "calendar_trading_day",
        calendar_fixture({"2026-09-18", "2026-09-21"}),
    )
    now = datetime(2026, 9, 18, 23, 10, tzinfo=ZoneInfo("Asia/Shanghai"))

    gate = maintenance.slot_calendar_gate("night", now=now)

    assert gate["status"] == "run"
    assert gate["calendar_date"] == "2026-09-21"


def test_futures_night_gate_stops_before_long_holiday(monkeypatch):
    monkeypatch.setattr(
        maintenance,
        "calendar_trading_day",
        calendar_fixture({"2026-09-30", "2026-10-09"}),
    )
    now = datetime(2026, 9, 30, 23, 10, tzinfo=ZoneInfo("Asia/Shanghai"))

    gate = maintenance.slot_calendar_gate("night", now=now)

    assert gate["status"] == "skip"
    assert gate["calendar_date"] == "2026-10-09"


def test_futures_calendar_unavailable_fails_closed(monkeypatch):
    monkeypatch.setattr(maintenance, "calendar_trading_day", lambda day: (None, "unavailable"))
    now = datetime(2026, 9, 14, 15, 45, tzinfo=ZoneInfo("Asia/Shanghai"))

    assert maintenance.slot_calendar_gate("day-close", now=now)["status"] == "error"


def test_public_snapshot_validation_blocks_old_or_incomplete_payloads(monkeypatch):
    now = datetime(2026, 7, 28, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    codes = ("LC", "PS", "SI", "AU", "AG", "CU", "AL", "SC", "LH", "JM", "SA")
    monkeypatch.setattr(data, "load_watchlist", lambda: [{"code": code} for code in codes])
    fresh = {
        "ok": True,
        "source": "fixture",
        "generated_at": "2026-07-28T08:20:00+08:00",
        "count": 11,
        "expected_count": 11,
        "stale": False,
        "errors": [],
        "summary": {"ranking": list(codes)},
        "items": [valid_item(code) for code in codes],
    }
    assert data.validate_public_snapshot(fresh, now=now) == []

    old = {**fresh, "generated_at": "2026-07-22T00:00:00+08:00"}
    assert any("older than" in error for error in data.validate_public_snapshot(old, now=now))

    incomplete = {**fresh, "count": 5, "items": fresh["items"][:-1]}
    assert any("watchlist" in error for error in data.validate_public_snapshot(incomplete, now=now))

    shell = {
        "ok": True, "source": "fixture", "generated_at": fresh["generated_at"], "count": 11,
        "expected_count": 11, "stale": False, "errors": [], "summary": fresh["summary"],
        "items": [{"code": code} for code in codes],
    }
    assert any("missing core fields" in error for error in data.validate_public_snapshot(shell, now=now))


def test_build_runs_futures_snapshot_freshness_gate():
    """`npm run build` must still run the futures freshness validator.

    The long shell chain moved into `scripts/build_site.py`, so the assertion
    follows the contract: the package build delegates to the single entry point
    and that entry point's chain still contains the futures gate.
    """
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    assert "scripts/build_site.py" in package["scripts"]["build"]

    spec = importlib.util.spec_from_file_location("project_runtime_gate", SCRIPTS / "project_runtime.py")
    assert spec and spec.loader
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    assert "validate_futures_compass.py" in runtime.CONTRACT_CHAIN_SCRIPTS


def test_publisher_tracks_briefing_and_deploys_both_json_files():
    source = (SCRIPTS / "publish_futures_compass.py").read_text(encoding="utf-8")
    assert 'BRIEFING = "public/data/futures-compass-briefing.json"' in source
    assert '"https://etf.peekabo.cc/data/futures-compass-briefing.json"' in source
    assert 'with site_publish_lock(), publish_lock()' in source
    assert 'Path(BRIEFING)' in source


def closed_day_gate_stdout():
    return json.dumps({
        "calendar_gate": {
            "status": "skip", "reason": "exchange calendar is closed",
            "calendar_date": "2026-10-05", "calendar_source": "d1_exchange_calendar",
        },
    })


def test_publisher_calendar_gate_parser_reads_maintenance_receipt():
    assert publisher._calendar_gate(closed_day_gate_stdout())["status"] == "skip"
    assert publisher._calendar_gate("") is None
    assert publisher._calendar_gate("noise\nnot json") is None
    run_receipt = json.dumps({"review": {"status": "ok"}, "calendar_gate": {"status": "run"}})
    assert publisher._calendar_gate(run_receipt)["status"] == "run"


def test_publisher_skips_validation_and_release_on_closed_day(monkeypatch):
    """A closed exchange calendar must not fail the job on a stale-but-correct snapshot."""
    import contextlib

    commands = []

    def fake_run(command, check=True, **kwargs):
        commands.append(" ".join(command))
        return data.subprocess.CompletedProcess(command, 0, stdout=closed_day_gate_stdout(), stderr="")

    monkeypatch.setattr(publisher, "run", fake_run)
    monkeypatch.setattr(publisher, "preflight", lambda: None)
    monkeypatch.setattr(publisher, "site_publish_lock", contextlib.nullcontext)
    monkeypatch.setattr(publisher, "publish_lock", contextlib.nullcontext)

    result = publisher.publish("preopen")

    assert result["status"] == "idempotent"
    assert commands == [
        f"{publisher.FUTURES_PYTHON} scripts/run_futures_compass_maintenance.py --slot preopen",
    ], commands


def error_gate_stdout():
    return json.dumps({
        "calendar_gate": {
            "status": "error", "reason": "exchange calendar unavailable",
            "calendar_date": "2026-10-08",
            "calendar_source": "unavailable(d1_exchange_calendar: no verdict; cf_baostock: no verdict)",
        },
    })


def test_publisher_reaches_gate_parser_on_nonzero_maintenance(monkeypatch):
    """The maintenance call must not raise before the receipt is parsed.

    On 2026-10-08 maintenance exited 2 and the publisher's check=True call
    raised CalledProcessError immediately, so the gate guard added for the
    closed-day case was unreachable and the job died on a bare traceback.
    """
    import contextlib

    seen = {}

    def fake_run(command, check=True, **kwargs):
        joined = " ".join(command)
        if "run_futures_compass_maintenance.py" in joined:
            seen["check"] = check
            return data.subprocess.CompletedProcess(
                command, 2, stdout=error_gate_stdout(), stderr="",
            )
        return data.subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publisher, "run", fake_run)
    monkeypatch.setattr(publisher, "preflight", lambda: None)
    monkeypatch.setattr(publisher, "site_publish_lock", contextlib.nullcontext)
    monkeypatch.setattr(publisher, "publish_lock", contextlib.nullcontext)

    with pytest.raises(RuntimeError) as excinfo:
        publisher.publish("night")

    # The gate was reachable because the call no longer raises on exit 2.
    assert seen["check"] is False
    message = str(excinfo.value)
    assert "STAGING BLOCKER" in message
    assert "exchange calendar unavailable" in message
    # The reason must carry the source detail, not a bare "unavailable".
    assert "cf_baostock" in message


def test_publisher_reports_generic_maintenance_failure_with_detail(monkeypatch):
    """A non-calendar failure must still surface its own cause, not be skipped."""
    import contextlib

    def fake_run(command, check=True, **kwargs):
        joined = " ".join(command)
        if "run_futures_compass_maintenance.py" in joined:
            return data.subprocess.CompletedProcess(
                command, 1,
                stdout=json.dumps({"calendar_gate": {"status": "run"}, "required_stage_errors": ["snapshot"]}),
                stderr="snapshot fetch failed",
            )
        return data.subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publisher, "run", fake_run)
    monkeypatch.setattr(publisher, "preflight", lambda: None)
    monkeypatch.setattr(publisher, "site_publish_lock", contextlib.nullcontext)
    monkeypatch.setattr(publisher, "publish_lock", contextlib.nullcontext)

    with pytest.raises(RuntimeError) as excinfo:
        publisher.publish("night")

    message = str(excinfo.value)
    assert "STAGING BLOCKER" not in message, "a stage failure is not a calendar block"
    assert "exit 1" in message
    assert "snapshot fetch failed" in message


def test_publisher_still_validates_when_calendar_is_open(monkeypatch):
    import contextlib

    receipt = json.dumps({"review": {"status": "ok"}, "calendar_gate": {"status": "run"}})
    commands = []

    def fake_run(command, check=True, **kwargs):
        joined = " ".join(command)
        commands.append(joined)
        return data.subprocess.CompletedProcess(command, 0, stdout=receipt, stderr="")

    monkeypatch.setattr(publisher, "run", fake_run)
    monkeypatch.setattr(publisher, "preflight", lambda: None)
    monkeypatch.setattr(publisher, "site_publish_lock", contextlib.nullcontext)
    monkeypatch.setattr(publisher, "publish_lock", contextlib.nullcontext)

    result = publisher.publish("preopen")

    assert result["status"] == "unchanged"
    assert any("validate_futures_compass" in command for command in commands), commands


def test_futures_page_contains_event_briefing_sections():
    page = (ROOT / "src/pages/futures-compass/index.astro").read_text(encoding="utf-8")
    briefing = json.loads((ROOT / "public/data/futures-compass-briefing.json").read_text(encoding="utf-8"))
    assert "股指期货交割提示" in page
    assert "供需与政策动态" in page
    assert "美联储关键信息" in page
    assert "查看金十财经日历" in page
    assert briefing["index_delivery"]["symbols"] == ["IF", "IH", "IC", "IM"]
    assert len(briefing["industry_policy"]) >= 3
    fed_latest = briefing["fed_watch"]["latest"]
    assert fed_latest
    assert all({"time", "event", "result", "impact"} <= item.keys() for item in fed_latest)
    assert 'class="command-grid"' not in page
    assert '<section class="terminal"' in page and '<div class="briefing-grid"' in page
    assert "距交割 <span class=\"delivery-days\">{deliveryDays}</span> 天" in page
    assert "briefing-panel+.briefing-panel{border-left:1px" in page
    assert "background:linear-gradient(145deg,#fbfcfe 0%,#fff 58%,#f7f3ed 100%)" in page
    assert "background:#17243a" in page


def test_briefing_generator_preserves_last_good_policy_when_upstream_down(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("briefing_gen", SCRIPTS / "generate_futures_compass_briefing.py")
    assert spec and spec.loader
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)

    out = tmp_path / "futures-compass-briefing.json"
    out.write_text(json.dumps({
        "generated_at": "2026-08-25T15:45:00+08:00",
        "index_delivery": {"date": "2026-09-18", "weekday": "周五", "days_note": "", "symbols": ["IF", "IH", "IC", "IM"]},
        "industry_policy": [
            {"title": "某油田宣布检修减产", "scope": "原油", "as_of": "2026-08-25", "source": "金十数据", "url": "/"},
            {"title": "发改委规划多晶硅产能", "scope": "多晶硅", "as_of": "2026-08-25", "source": "金十数据", "url": "/"},
            {"title": "工信部碳酸锂收储政策", "scope": "碳酸锂", "as_of": "2026-08-25", "source": "金十数据", "url": "/"},
        ],
        "fed_watch": {
            "latest": [{"time": "2026-08-26 20:30 北京时间", "event": "美国初请失业金人数", "result": "等待数据公布", "impact": "金十方向：影响待确认"}],
            "next_focus": "重点跟踪高星级美国通胀、就业、增长数据及美联储决议与官员讲话。",
            "source": "金十数据 API",
            "calendar_url": "https://rili.jin10.com/",
        },
        "data_quality": {"failed": 0, "failures": {}},
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(gen, "fetch_calendar_rows", lambda: (_ for _ in ()).throw(RuntimeError("upstream down")))
    monkeypatch.setattr(gen, "fetch_policy_news", lambda: [])
    monkeypatch.setattr(sys, "argv", ["generate_futures_compass_briefing.py", "--output", str(out), "--date", "2026-08-26"])
    assert gen.main() == 0

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert len(payload["industry_policy"]) == 3, "last-good industry_policy must be preserved when upstream returns empty"
    assert payload["industry_policy"][0]["title"].startswith("某油田")
    assert payload["fed_watch"]["latest"], "last-good fed_watch must be preserved when calendar is down"
    assert payload["data_quality"]["failed"] == 1
    assert "calendar" in payload["data_quality"]["failures"]


def test_each_maintenance_slot_refreshes_event_briefing(monkeypatch):
    calls = []
    monkeypatch.setattr(maintenance, "refresh_briefing", lambda: calls.append("briefing") or {"status": "ok"})
    monkeypatch.setattr(maintenance, "run_iwencai_review", lambda slot: {"status": "ok", "slot": slot})
    monkeypatch.setattr(maintenance, "fetch_daily_bars", lambda: {"rows": 6})
    monkeypatch.setattr(maintenance, "fetch_warehouse_receipts", lambda: {"rows": 3})
    monkeypatch.setattr(maintenance, "fetch_realtime", lambda: {"generated_at": "2026-07-28T08:30:00+08:00", "count": 9})
    monkeypatch.setattr(maintenance, "atomic_json", lambda path, payload: None)

    for slot in ("preopen", "day-close", "night"):
        maintenance.run_slot(slot)

    assert calls == ["briefing", "briefing", "briefing"]


def test_warehouse_fetch_passes_explicit_trade_date_to_exchange_clients(monkeypatch, tmp_path):
    calls = []
    gfex = {
        "LC": {"today": 12.0, "previous": 10.0, "change": 2.0},
        "PS": {"today": 21.0, "previous": 20.0, "change": 1.0},
        "SI": {"today": 29.0, "previous": 30.0, "change": -1.0},
    }

    def fake_gfex(day):
        calls.append(("gfex", day))
        return gfex

    class FakeAk:
        @staticmethod
        def futures_shfe_warehouse_receipt(date):
            calls.append(("shfe", date))
            return {}

    monkeypatch.setattr(data, "fetch_gfex_warehouse_receipt", fake_gfex)
    monkeypatch.setitem(__import__("sys").modules, "akshare", FakeAk)
    monkeypatch.setattr(data, "DB_PATH", tmp_path / "futures.db")
    result = data.fetch_warehouse_receipts("20260730")
    assert calls == [("gfex", "20260730"), ("shfe", "20260730")]
    assert result["rows"] == 3
    with data.connect(tmp_path / "futures.db") as db:
        rows = {
            row["code"]: (row["trade_date"], row["receipt"], row["change_value"])
            for row in db.execute(
                "SELECT code,trade_date,receipt,change_value FROM warehouse_receipts "
                "WHERE source='gfex-official' AND trade_date='2026-07-30'"
            )
        }
    assert rows["LC"] == ("2026-07-30", 12.0, 2.0)
    assert rows["SI"] == ("2026-07-30", 29.0, -1.0)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def _gfex_rows():
    return [
        {"varietyOrder": "", "variety": "总计", "whAbbr": "", "lastWbillQty": 100, "wbillQty": 90, "diff": -10},
        {"varietyOrder": "lc", "variety": "碳酸锂", "whAbbr": "仓库A", "lastWbillQty": 10, "wbillQty": 12, "diff": 2},
        {"varietyOrder": "lc", "variety": "碳酸锂", "whAbbr": "仓库B", "lastWbillQty": 5, "wbillQty": 4, "diff": -1},
        {"varietyOrder": "lc", "variety": "碳酸锂小计", "whAbbr": "", "lastWbillQty": 15, "wbillQty": 16, "diff": 1},
        {"varietyOrder": "ps", "variety": "多晶硅", "whAbbr": "仓库C", "lastWbillQty": 20, "wbillQty": 20, "diff": 0},
        {"varietyOrder": "ps", "variety": "多晶硅小计", "whAbbr": "", "lastWbillQty": 20, "wbillQty": 20, "diff": 0},
        {"varietyOrder": "si", "variety": "工业硅", "whAbbr": "仓库D", "lastWbillQty": 30, "wbillQty": 29, "diff": -1},
        {"varietyOrder": "si", "variety": "工业硅小计", "whAbbr": "", "lastWbillQty": 30, "wbillQty": 29, "diff": -1},
    ]


def test_gfex_receipt_parser_sums_warehouse_rows_and_checks_subtotal(monkeypatch):
    payload = {"code": "0", "data": _gfex_rows()}
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["body"] = request.data.decode("utf-8")
        return _FakeResponse(payload)

    monkeypatch.setattr(data.urllib.request, "urlopen", fake_urlopen)
    result = data.fetch_gfex_warehouse_receipt("20261218")
    assert "gen_date=20261218" in captured["body"]
    assert result["LC"] == {"today": 16.0, "previous": 15.0, "change": 1.0}
    assert result["PS"] == {"today": 20.0, "previous": 20.0, "change": 0.0}
    assert result["SI"] == {"today": 29.0, "previous": 30.0, "change": -1.0}

    payload["data"][3]["wbillQty"] = 99
    with pytest.raises(RuntimeError, match="subtotal mismatch"):
        data.fetch_gfex_warehouse_receipt("20261218")

    payload["data"] = _gfex_rows()
    payload["data"][3]["lastWbillQty"] = 99
    with pytest.raises(RuntimeError, match="subtotal mismatch"):
        data.fetch_gfex_warehouse_receipt("20261218")

    payload["data"] = [row for row in _gfex_rows() if row["variety"] != "多晶硅小计"]
    with pytest.raises(RuntimeError, match="subtotal row is missing"):
        data.fetch_gfex_warehouse_receipt("20261218")

    payload["data"] = [row for row in _gfex_rows() if row["varietyOrder"] != "si"]
    with pytest.raises(RuntimeError, match="no warehouse rows for SI"):
        data.fetch_gfex_warehouse_receipt("20261218")

    payload["data"] = _gfex_rows()
    payload["data"][1]["wbillQty"] = ""
    with pytest.raises(RuntimeError, match="non-numeric"):
        data.fetch_gfex_warehouse_receipt("20261218")


def test_gfex_store_drops_legacy_rows_and_isolates_per_variety_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "DB_PATH", tmp_path / "futures.db")
    with data.connect(tmp_path / "futures.db") as db:
        db.execute(
            "INSERT INTO warehouse_receipts(code,trade_date,receipt,change_value,source,fetched_at) VALUES(?,?,?,?,?,?)",
            ("LC", "2026-07-30", 12.0, 2.0, "gfex-akshare", "2026-07-30T16:00:00+08:00"),
        )
        errors = []
        gfex = {
            "LC": {"today": 16.0, "previous": 15.0, "change": 1.0},
            "PS": {"today": 21.0},  # malformed entry: missing previous/change
            "SI": {"today": 29.0, "previous": 30.0, "change": -1.0},
        }
        stored = data.store_gfex_receipts(db, gfex, __import__("datetime").date(2026, 12, 18), errors)
        db.commit()
        assert stored == 2
        assert errors and "PS" in errors[0]
        legacy = db.execute("SELECT count(*) FROM warehouse_receipts WHERE source='gfex-akshare'").fetchone()[0]
        assert legacy == 0
        latest = {
            row["code"]: (row["trade_date"], row["receipt"], row["change_value"])
            for row in db.execute("SELECT code,trade_date,receipt,change_value FROM warehouse_receipts WHERE trade_date='2026-12-18'")
        }
        assert latest == {"LC": ("2026-12-18", 16.0, 1.0), "SI": ("2026-12-18", 29.0, -1.0)}
        prev = db.execute(
            "SELECT trade_date,receipt,change_value FROM warehouse_receipts WHERE code='LC' AND trade_date='2026-12-17'"
        ).fetchone()
        assert tuple(prev) == ("2026-12-17", 15.0, None)


def test_warehouse_fetch_records_gfex_failure_and_keeps_shfe_path(monkeypatch, tmp_path):
    def failing_gfex(day):
        raise RuntimeError("gfex down")

    class FakeAk:
        @staticmethod
        def futures_shfe_warehouse_receipt(date):
            return {}

    monkeypatch.setattr(data, "fetch_gfex_warehouse_receipt", failing_gfex)
    monkeypatch.setitem(__import__("sys").modules, "akshare", FakeAk)
    monkeypatch.setattr(data, "DB_PATH", tmp_path / "futures.db")
    result = data.fetch_warehouse_receipts("20260730")
    assert result["rows"] == 0
    assert any("gfex down" in message for message in result["errors"])
