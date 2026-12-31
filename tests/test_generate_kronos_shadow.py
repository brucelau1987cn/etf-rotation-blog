import json
import sqlite3
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from etf_pool_test_policy import etf_pool_rehearsal

from scripts import generate_kronos_shadow as kronos


class FakeRuntime:
    torch_version = "fake"

    def __init__(self):
        self.calls = 0

    def predict(self, frames, future_sessions):
        self.calls += 1
        result = {}
        for symbol, frame in frames.items():
            close = float(frame["close"].iloc[-1])
            rows = []
            for step in range(1, 6):
                predicted = close * (1 + 0.002 * step)
                rows.append({
                    "open": predicted * 0.999,
                    "high": predicted * 1.004,
                    "low": predicted * 0.996,
                    "close": predicted,
                    "volume": 0.0,
                    "amount": 0.0,
                })
            result[symbol] = pd.DataFrame(rows, index=future_sessions)
        return result


class BombRuntime:
    torch_version = "bomb"

    def predict(self, frames, future_sessions):
        raise AssertionError("cache miss")


def seed_db(path: Path, symbols=("510001", "510002"), bars=100, end=None):
    from scripts.formal_etf_pool import ALL_NEW_MEMBERS

    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE daily_bars (
              market TEXT, symbol TEXT, trade_date TEXT, open REAL, high REAL,
              low REAL, close REAL, volume REAL, amount REAL, adjustment TEXT,
              source TEXT, is_final INTEGER, fetched_at TEXT
            );
            """
        )
        dates = pd.bdate_range(end=end, periods=bars) if end else pd.bdate_range("2026-02-27", periods=bars)
        for offset, symbol in enumerate(symbols):
            for index, trade_date in enumerate(dates):
                close = 1.0 + offset + index * 0.001
                identity = ALL_NEW_MEMBERS.get(symbol)
                if symbol == "588200" and trade_date.date().isoformat() in {"2026-07-20", "2026-07-21"}:
                    close = 1.180 if trade_date.day == 20 else 1.349
                if symbol == "159663" and trade_date.date().isoformat() in {"2026-07-06", "2026-07-07"}:
                    close = 1.272 if trade_date.day == 6 else 1.252
                db.execute(
                    "INSERT INTO daily_bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        identity[0] if identity else "A", symbol, trade_date.date().isoformat(), close * 0.999,
                        close * 1.005, close * 0.995, close, 1000, 1000 * close,
                        "qfq", "tencent-qfqday" if identity else "iwencai", 1, "2026-07-16T16:00:00+08:00",
                    ),
                )


NEW_CODES = {"588200", "159949"}
ADDITIONS = {"159663", "159723", "515170", "563230"}
THIRD = {"159845"}


def canonical_codes():
    universe_path = Path(__file__).resolve().parents[1] / "data/etf-universe.json"
    return {
        row["code"] for row in json.loads(universe_path.read_text())["items"]
        if row["tier"] == "formal" and row["asset_layer"] == "rotation"
    }


@pytest.mark.parametrize("day,count", [("2026-11-27", 89), ("2026-11-30", 91), ("2026-12-01", 95), ("2026-12-04", 96)])
def test_generate_uses_actual_qfq_date_for_exact_rotation_members(tmp_path, monkeypatch, day, count, etf_pool_rehearsal):
    db = tmp_path / "bars.db"
    out = tmp_path / "shadow.json"
    history = tmp_path / "history.jsonl"
    expanded = canonical_codes()
    expected = expanded - ({89: NEW_CODES | ADDITIONS | THIRD, 91: ADDITIONS | THIRD, 95: THIRD, 96: set()}[count])
    assert len(expected) == count
    # The full candidate universe already has historical bars. The plan/clock
    # can be on the new version even while actual finalized qfq is pre-cutover.
    seed_db(db, sorted(expanded), end=day, bars=270)
    monkeypatch.setenv("A_SHARE_EVALUATION_DATE", "2026-11-30")
    with sqlite3.connect(db) as connection:
        connection.execute("""INSERT INTO daily_bars
            (market,symbol,trade_date,open,high,low,close,adjustment,source,is_final,fetched_at)
            VALUES ('A','588200','2026-12-03',1,1,1,1,'qfq','tencent',0,'fixture'),
                   ('A','159949','2026-12-03',1,1,1,1,'raw','tencent',1,'fixture')""")
    args = (db, out, history)
    sessions = list(pd.bdate_range(start=pd.Timestamp(day) + pd.Timedelta(days=1), periods=5))
    payload = kronos.generate(*args, runtime=FakeRuntime(), future_sessions=sessions)
    assert payload["latest_trade_date"] == day
    assert payload["data_basis"]["expected_symbols"] == count
    assert payload["coverage"]["expected_symbols"] == count
    assert payload["coverage"]["predicted_symbols"] == count
    assert {row["symbol"] for row in payload["items"]} == expected
    assert {row["history_bars"] for row in payload["items"]} == {256}
    assert kronos.validate_payload(payload) == []
    assert kronos.generate(*args, runtime=BombRuntime(), future_sessions=sessions) == payload


def test_incomplete_cutover_preserves_legacy_snapshot_and_history(tmp_path, etf_pool_rehearsal):
    db, out, history = (tmp_path / name for name in ("bars.db", "shadow.json", "history.jsonl"))
    seed_db(db, sorted(canonical_codes()), end="2026-11-27")
    sessions = list(pd.bdate_range("2026-11-30", periods=5))
    old = kronos.generate(db, out, history, runtime=FakeRuntime(), future_sessions=sessions)
    assert old["coverage"]["predicted_symbols"] == 89
    before = (out.read_bytes(), history.read_bytes())
    # A finalized cutover bar can arrive before the rotation histories. Never
    # infer an earlier as-of date from the subset eligible for prediction.
    with sqlite3.connect(db) as connection:
        connection.execute("""INSERT INTO daily_bars
            (market,symbol,trade_date,open,high,low,close,adjustment,source,is_final,fetched_at)
            VALUES ('A','511260','2026-11-30',1,1,1,1,'qfq','tencent',1,'fixture')""")
    with pytest.raises(RuntimeError, match="insufficient or invalid history.*159949.*588200"):
        kronos.generate(db, out, history, runtime=BombRuntime(), future_sessions=sessions)
    assert (out.read_bytes(), history.read_bytes()) == before
    assert kronos.validate_payload(old) == []

    with sqlite3.connect(db) as connection:
        connection.execute("""INSERT INTO daily_bars
            SELECT market,symbol,'2026-11-30',open,high,low,close,volume,amount,adjustment,source,is_final,fetched_at
            FROM daily_bars WHERE trade_date='2026-11-27'""")
    new = kronos.generate(db, out, history, runtime=FakeRuntime(), future_sessions=sessions[1:] + [pd.Timestamp("2026-12-07")])
    assert new["coverage"]["predicted_symbols"] == 91
    assert {item["symbol"] for item in new["items"]} == canonical_codes() - ADDITIONS - THIRD
    assert json.loads(out.read_bytes()) == new
    assert [json.loads(line) for line in history.read_bytes().splitlines()] == [old, new]


@pytest.mark.parametrize("day", ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-04"])
def test_validator_and_cache_reject_same_size_member_substitution(tmp_path, day, etf_pool_rehearsal):
    db, out, history = (tmp_path / name for name in ("bars.db", "shadow.json", "history.jsonl"))
    seed_db(db, sorted(canonical_codes()), end=day)
    sessions = list(pd.bdate_range(start=pd.Timestamp(day) + pd.Timedelta(days=1), periods=5))
    runtime = FakeRuntime()
    original = kronos.generate(db, out, history, runtime=runtime, future_sessions=sessions)
    forged = json.loads(out.read_text())
    removed = forged["items"][-1]["symbol"]
    forged["items"][-1]["symbol"] = "588999"
    errors = kronos.validate_payload(forged)
    assert any("membership mismatch" in error and removed in error and "588999" in error for error in errors)
    out.write_text(json.dumps(forged))
    repaired = kronos.generate(db, out, history, runtime=runtime, future_sessions=sessions)
    assert runtime.calls == 2
    assert repaired["items"] == original["items"]


@pytest.mark.parametrize("defect", [
    "impossible", "compact", "week-date", "timestamp", "not-future", "duplicate", "out-of-order",
    "float-horizon", "step-impossible", "step-swapped", "session-bool", "session-float", "session-wrong",
    "calendar-mismatch", "bad-json", "duplicate-key", "non-object",
])
def test_invalid_cached_forecast_is_recomputed(tmp_path, defect):
    db, out, history = (tmp_path / name for name in ("bars.db", "shadow.json", "history.jsonl"))
    seed_db(db, end="2026-11-30")
    universe = [{"symbol": code, "name": code} for code in ("510001", "510002")]
    sessions = list(pd.bdate_range("2026-12-01", periods=5))
    runtime = FakeRuntime()
    original = kronos.generate(db, out, history, runtime=runtime, universe=universe, future_sessions=sessions)
    forged = json.loads(out.read_bytes())
    definition = forged["forecast_definition"]
    future = definition["future_sessions"]
    # Corrupt the last item or a middle session to catch first-row/endpoint-only checks.
    steps = forged["items"][-1]["steps"]
    replacements = {
        "impossible": "2026-11-31", "compact": "20261202", "week-date": "2026-W49-3",
        "timestamp": "2026-12-02T00:00:00", "not-future": "2026-11-30", "duplicate": future[1],
    }
    if defect in replacements:
        index = 0 if defect == "not-future" else 2
        future[index] = replacements[defect]
        for item in forged["items"]:
            item["steps"][index]["date"] = future[index]
    elif defect in ("out-of-order", "calendar-mismatch"):
        if defect == "out-of-order":
            future[1], future[2] = future[2], future[1]
        else:
            future[-1] = "2026-12-08"
        for item in forged["items"]:
            for step, day in zip(item["steps"], future):
                step["date"] = day
    elif defect == "float-horizon":
        definition["horizon_sessions"] = 5.0
    elif defect == "step-impossible":
        steps[2]["date"] = "2026-11-31"
    elif defect == "step-swapped":
        steps[2]["date"], steps[3]["date"] = steps[3]["date"], steps[2]["date"]
    elif defect.startswith("session-"):
        steps[0]["session"] = {"session-bool": True, "session-float": 1.0, "session-wrong": 2}[defect]
    raw = json.dumps(forged)
    if defect == "duplicate-key":
        raw = raw.replace('"horizon_sessions": 5', '"horizon_sessions": 4, "horizon_sessions": 5', 1)
    out.write_text({"bad-json": "{", "non-object": "[]"}.get(defect, raw))

    repaired = kronos.generate(db, out, history, runtime=runtime, universe=universe, future_sessions=sessions)
    assert runtime.calls == 2
    assert repaired["forecast_definition"] == original["forecast_definition"]
    assert repaired["items"] == original["items"]
    assert json.loads(out.read_bytes()) == repaired


def test_invalid_calendar_sequence_stops_before_inference_and_writes(tmp_path, monkeypatch):
    db, out, history = (tmp_path / name for name in ("bars.db", "shadow.json", "history.jsonl"))
    seed_db(db, symbols=("510001",), end="2026-11-30")
    universe = [{"symbol": "510001", "name": "fixture"}]
    previous = kronos.generate(db, out, history, runtime=FakeRuntime(), universe=universe,
                               future_sessions=list(pd.bdate_range("2026-12-01", periods=5)))
    frozen = (out.read_bytes(), history.read_bytes())
    monkeypatch.setattr(kronos, "next_cn_sessions", lambda *_: [pd.Timestamp("2026-12-01")] * 5)
    with pytest.raises(RuntimeError, match="future_sessions.*strictly increasing"):
        kronos.generate(db, out, history, runtime=BombRuntime(), universe=universe)
    assert (out.read_bytes(), history.read_bytes()) == frozen
    assert json.loads(frozen[0]) == previous


def test_next_cn_sessions_prefers_cf_calendar(monkeypatch):
    class Client:
        def calendar(self, start, end):
            assert start == "2026-09-16"
            assert end == "2026-10-10"
            return [
                {"trade_date": "2026-09-16", "is_open": True},
                {"trade_date": "2026-09-17", "is_open": True},
                {"trade_date": "2026-09-18", "is_open": True},
                {"trade_date": "2026-09-19", "is_open": False},
                {"trade_date": "2026-09-20", "is_open": False},
                {"trade_date": "2026-09-21", "is_open": True},
                {"trade_date": "2026-09-22", "is_open": True},
            ]

    monkeypatch.setenv("CF_BAOSTOCK_BASE_URL", "https://example.test")
    monkeypatch.setenv("CF_BAOSTOCK_TOKEN", "token")
    monkeypatch.setattr(kronos.CFBaoStockClient, "from_env", lambda: Client())
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: (_ for _ in ()).throw(AssertionError("local fallback used")))

    sessions = kronos.next_cn_sessions(pd.Timestamp("2026-09-15").date())
    assert [item.date().isoformat() for item in sessions] == [
        "2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21", "2026-09-22",
    ]


def test_next_cn_sessions_falls_back_to_local_after_cf_error(monkeypatch):
    monkeypatch.setenv("CF_BAOSTOCK_BASE_URL", "https://example.test")
    monkeypatch.setenv("CF_BAOSTOCK_TOKEN", "token")
    monkeypatch.setattr(kronos, "_calendar_from_cf", lambda *args: (_ for _ in ()).throw(RuntimeError("edge down")))
    local = list(pd.bdate_range("2026-09-16", periods=5))
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: local)
    assert kronos.next_cn_sessions(pd.Timestamp("2026-09-15").date()) == local


def test_next_cn_sessions_falls_back_to_public_calendar_when_baostock_fails(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: (_ for _ in ()).throw(RuntimeError("blacklist")))
    public = [pd.Timestamp("2026-12-29"), pd.Timestamp("2026-12-30"), pd.Timestamp("2026-12-31"),
              pd.Timestamp("2027-01-04"), pd.Timestamp("2027-01-05")]
    calls = []

    def fake_public(start, end):
        calls.append((start, end))
        return public

    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", fake_public)

    sessions = kronos.next_cn_sessions(date(2026, 12, 28), 5)

    assert [item.date().isoformat() for item in sessions] == [item.date().isoformat() for item in public]
    assert calls == [(date(2026, 12, 29), date(2027, 1, 22))]


def test_next_cn_sessions_public_calendar_year_end_then_notice_bridge(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: (_ for _ in ()).throw(RuntimeError("blacklist")))
    # The D1 calendar stops at 2026-12-31; the SSE 2027 notice bridge adds the January sessions.
    monkeypatch.setattr(
        kronos, "_calendar_from_public_market_calendar",
        lambda *args: [pd.Timestamp("2026-12-29"), pd.Timestamp("2026-12-30"), pd.Timestamp("2026-12-31")],
    )

    sessions = kronos.next_cn_sessions(date(2026, 12, 28), 5)

    assert [item.date().isoformat() for item in sessions] == [
        "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04", "2027-01-05",
    ]


def test_next_cn_sessions_bridges_year_end_with_official_sse_notice(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    local = list(pd.bdate_range("2026-12-28", periods=4))  # through 2026-12-31 only
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: local)
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    sessions = kronos.next_cn_sessions(date(2026, 12, 25), 5)

    assert [s.date().isoformat() for s in sessions] == [
        "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04",
    ]


def test_next_cn_sessions_bridge_skips_spring_festival(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: [pd.Timestamp("2027-02-04")])
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    sessions = kronos.next_cn_sessions(date(2027, 2, 3), 5)

    assert [s.date().isoformat() for s in sessions] == [
        "2027-02-04", "2027-02-15", "2027-02-16", "2027-02-17", "2027-02-18",
    ]


def test_next_cn_sessions_bridge_refuses_without_primary_coverage(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: [])
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    with pytest.raises(RuntimeError, match="official SSE"):
        kronos.next_cn_sessions(date(2026, 12, 25), 5)


def test_next_cn_sessions_bridge_refuses_beyond_notice_year(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(
        kronos, "_calendar_from_local_baostock",
        lambda *args: [pd.Timestamp("2027-12-30"), pd.Timestamp("2027-12-31")],
    )
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    with pytest.raises(RuntimeError, match="official SSE"):
        kronos.next_cn_sessions(date(2027, 12, 29), 5)


def test_next_cn_sessions_bridge_detects_closed_range_conflict(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    # Upstream returns 2026-12-28..31 plus a bogus open day on 2027-01-01 (official holiday).
    monkeypatch.setattr(
        kronos, "_calendar_from_local_baostock",
        lambda *args: list(pd.bdate_range("2026-12-28", periods=4)) + [pd.Timestamp("2027-01-01")],
    )

    with pytest.raises(RuntimeError, match="official SSE"):
        kronos.next_cn_sessions(date(2026, 12, 25), 5)


def test_next_cn_sessions_bridge_conflict_also_checked_on_partial_primary(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    # Fewer than count sessions so bridge path runs; contains official holiday 2027-01-01.
    monkeypatch.setattr(
        kronos, "_calendar_from_local_baostock",
        lambda *args: [pd.Timestamp("2026-12-31"), pd.Timestamp("2027-01-01")],
    )
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    with pytest.raises(RuntimeError, match="official SSE"):
        kronos.next_cn_sessions(date(2026, 12, 25), 3)


def test_generate_shadow_payload_and_reuse_cache(tmp_path):
    db = tmp_path / "bars.db"
    out = tmp_path / "shadow.json"
    history = tmp_path / "history.jsonl"
    seed_db(db)
    universe = [
        {"symbol": "510001", "name": "测试一"},
        {"symbol": "510002", "name": "测试二"},
    ]
    sessions = list(pd.bdate_range("2026-07-20", periods=5))
    runtime = FakeRuntime()
    payload = kronos.generate(
        db_path=db, out_path=out, history_path=history, runtime=runtime,
        expected_symbols=2, universe=universe, future_sessions=sessions,
        minimum_history=96, lookback=100,
    )
    assert runtime.calls == 1
    assert payload["mode"] == "shadow_research_only"
    assert payload["production_weights_changed"] is False
    assert payload["model_family"] == "sequence_path_model"
    assert set(payload["model"]) == {"parameters"}
    assert "checkpoint" not in json.dumps(payload)
    assert "NeoQuasar" not in json.dumps(payload)
    assert payload["formal_signal_logic_changed"] is False
    assert payload["production_role"] == "display_and_audit_only"
    assert payload["coverage"]["predicted_symbols"] == 2
    assert len(payload["items"]) == 2
    assert all(len(item["steps"]) == 5 for item in payload["items"])
    assert all(item["five_day"]["predicted_return_pct"] == 1.0 for item in payload["items"])
    assert not kronos.validate_payload(payload, expected_codes={item["symbol"] for item in universe})
    polluted = json.loads(out.read_text())
    polluted["model"]["checkpoint"] = "private/model"
    polluted["model"]["api_key"] = "secret"
    out.write_text(json.dumps(polluted))
    cached = kronos.generate(
        db_path=db, out_path=out, history_path=history, runtime=BombRuntime(),
        expected_symbols=2, universe=universe, future_sessions=sessions,
        minimum_history=96, lookback=100,
    )
    assert cached == payload
    assert "runtime" not in cached
    assert len(history.read_text().splitlines()) == 1


def test_main_reports_public_payload_without_runtime(monkeypatch, capsys):
    payload = {
        "mode": "shadow_research_only",
        "latest_trade_date": "2026-07-20",
        "coverage": {"predicted_symbols": 89},
        "forecast_definition": {"horizon_sessions": 5},
    }
    monkeypatch.setattr(kronos, "generate", lambda **kwargs: payload)
    monkeypatch.setattr(kronos.sys, "argv", ["generate_kronos_shadow.py"])

    assert kronos.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "status": "ok",
        "mode": "shadow_research_only",
        "trade_date": "2026-07-20",
        "universe": 89,
        "horizon_sessions": 5,
    }


def test_history_failure_preserves_previous_public_snapshot(tmp_path, monkeypatch):
    db = tmp_path / "bars.db"
    out = tmp_path / "shadow.json"
    history = tmp_path / "history.jsonl"
    seed_db(db)
    out.write_text('{"previous":true}\n')
    universe = [
        {"symbol": "510001", "name": "测试一"},
        {"symbol": "510002", "name": "测试二"},
    ]
    monkeypatch.setattr(kronos, "append_history", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        kronos.generate(
            db_path=db, out_path=out, history_path=history, runtime=FakeRuntime(),
            expected_symbols=2, universe=universe,
            future_sessions=list(pd.bdate_range("2026-07-20", periods=5)),
            minimum_history=96, lookback=100, reuse_cache=False,
        )
    assert json.loads(out.read_text()) == {"previous": True}


def test_raw_ohlc_validation_reports_model_violation():
    prediction = pd.DataFrame([
        {"open": 10.0, "high": 9.0, "low": 11.0, "close": 10.0}
        for _ in range(5)
    ])
    valid, errors = kronos.validate_raw_prediction(prediction)
    assert valid is False
    assert "OHLC envelope violation" in errors


@pytest.mark.parametrize("count,ok", [(26, False), (95, False), (96, True)])
def test_kronos_95_requires_model_window_for_each_addition(tmp_path, etf_pool_rehearsal, count, ok):
    db, out, history = (tmp_path / name for name in ("bars.db", "shadow.json", "history.jsonl"))
    day = "2026-12-01"
    seed_db(db, sorted(canonical_codes()), end=day, bars=260)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM daily_bars WHERE symbol='159663' AND trade_date NOT IN "
                           "(SELECT trade_date FROM daily_bars WHERE symbol='159663' ORDER BY trade_date DESC LIMIT ?)", (count,))
    out.write_bytes(b"previous snapshot")
    history.write_bytes(b"")
    runtime = FakeRuntime()
    sessions = list(pd.bdate_range("2026-12-02", periods=5))
    if not ok:
        with pytest.raises(RuntimeError, match="insufficient or invalid history.*159663"):
            kronos.generate(db, out, history, runtime=runtime, future_sessions=sessions)
        assert runtime.calls == 0
        assert (out.read_bytes(), history.read_bytes()) == (b"previous snapshot", b"")
    else:
        payload = kronos.generate(db, out, history, runtime=runtime, future_sessions=sessions)
        assert payload["coverage"]["predicted_symbols"] == 95
        assert payload["coverage"]["minimum_history_bars"] == 96


def test_next_cn_sessions_bridges_when_primary_calendar_is_empty(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: (_ for _ in ()).throw(RuntimeError("blacklist")))
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    sessions = kronos.next_cn_sessions(date(2026, 12, 31), 5)

    assert [s.date().isoformat() for s in sessions] == [
        "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08",
    ]


def test_next_cn_sessions_refuses_empty_primary_outside_notice_boundary(monkeypatch):
    monkeypatch.delenv("CF_BAOSTOCK_BASE_URL", raising=False)
    monkeypatch.delenv("CF_BAOSTOCK_TOKEN", raising=False)
    monkeypatch.setattr(kronos, "_calendar_from_local_baostock", lambda *args: (_ for _ in ()).throw(RuntimeError("blacklist")))
    monkeypatch.setattr(kronos, "_calendar_from_public_market_calendar", lambda *args: [])

    with pytest.raises(RuntimeError, match="primary calendar returned no sessions"):
        kronos.next_cn_sessions(date(2026, 6, 30), 5)
