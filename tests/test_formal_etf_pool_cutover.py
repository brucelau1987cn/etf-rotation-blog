"""Offline acceptance of the formal-pool cutover at consumer boundaries."""
import copy
import json
import subprocess
import sys
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from etf_pool_test_policy import etf_pool_rehearsal

from scripts import attach_low_chip_industry_etfs as low_chip
from scripts import audit_a_share_harvest as harvest
from scripts import check_a_share_cron_gate as gate
from scripts import select_a_share_candidates as selector
from scripts import validate_dashboard_batches as dashboard

ROOT = Path(__file__).resolve().parents[1]
OLD = "2026-11-27"
NEW = "2026-11-30"
NEW_CODES = {"588200", "159949"}
ADDED_CODES = {"159663", "159723", "515170", "563230"}
SECOND = "2026-12-01"
CODES_BY_COUNT = {91: set(), 93: NEW_CODES, 97: NEW_CODES | ADDED_CODES, 98: NEW_CODES | ADDED_CODES | {"159845"}}


pytestmark = pytest.mark.usefixtures("etf_pool_rehearsal")

def pool_snapshot(day, count):
    universe = json.loads((ROOT / "data/etf-universe.json").read_text())
    active = CODES_BY_COUNT[count]
    rows = [dict(item, date=OLD, universe_tier="formal", price=1.0, daily_close=1.0) for item in universe["items"]
            if item["tier"] == "formal" and (item["code"] in active or item["code"] not in CODES_BY_COUNT[98])]
    if active:
        for row in rows:
            if row["code"] in active:
                row.update({"source_market": row["market"], "stock_code": ("SH" if row["market"] == "XSHG" else "SZ") + row["code"],
                            "return_basis": "qfq", "price": 1.0, "daily_close": 1.0, "bars_count": 26,
                            "kline_source": "tencent-qfqday-cache", "status": "watch"})
    return {"evaluation_date": day, "latest_trade_date": OLD, "all_rows": rows,
            "summary": {"universe_count": count, "valid_count": count}}


def check_gate(pool, day, stage, tmp_path, monkeypatch, capsys, *, member_dates=None):
    path = tmp_path / "pool.json"
    path.write_text(json.dumps(pool))
    monkeypatch.setattr(gate, "POOL", path)
    monkeypatch.setattr(gate, "qfq_state", lambda target=None: (target or OLD, 91))
    monkeypatch.setattr(gate, "quote_timestamp", lambda: (OLD if stage == "08:30" else day).replace("-", "") + "113000")
    monkeypatch.setattr(gate, "read_article_stage", lambda _: None)
    monkeypatch.setattr(gate, "is_trading_day", lambda d: (date.fromisoformat(d).weekday() < 5, "offline"))
    monkeypatch.setattr(gate, "qfq_member_state", lambda target: dict(member_dates) if member_dates is not None else dict.fromkeys(CODES_BY_COUNT[98], target))
    monkeypatch.setattr(gate, "pending_public_changes", lambda _: False)
    monkeypatch.setattr(gate, "nightly_precheck_ready", lambda _: True)
    monkeypatch.setattr(sys, "argv", ["gate", "--stage", stage, "--now", f"{day}T{stage}:00+08:00"])
    rc = gate.main()
    result = json.loads(capsys.readouterr().out)
    assert rc == (2 if result["decision"] == "blocked" else 0)
    return result


def check_consumer(consumer, pool, day, tmp_path, monkeypatch, capsys):
    rec = {"date": day, "plant": [], "harvest": [], "candidate_selection": {
        "rule_version": selector.RULE_VERSION, "evaluation_date": day, "selected_codes": [],
    }}
    if consumer == "selector":
        return selector.apply_selection(rec, pool)["candidate_selection"]["evaluated_count"]
    if consumer == "harvest":
        harvest.apply_harvest_audit(rec, pool)
        return len(pool["all_rows"])
    if consumer == "dashboard":
        errors = []
        dashboard.validate_candidate_selection(errors, [], rec, pool)
        if errors:
            raise ValueError("; ".join(errors))
        return len(pool["all_rows"])
    if consumer == "gate":
        stage = "22:00" if pool.get("latest_trade_date") == day else "11:30"
        result = check_gate(pool, day, stage, tmp_path, monkeypatch, capsys)
        if result["decision"] != "run":
            raise ValueError(result["reason"])
        return result["pool_count"]
    data = tmp_path / "low-chip.json"
    pool_path = tmp_path / "pool.json"
    data.write_text(json.dumps({"data_as_of": OLD, "intersection": ["603501.SH"], "enrichments": {
        "603501.SH": {"industry_standard": "SW2021", "industry_level2": {"name": "半导体"}},
    }}))
    pool_path.write_text(json.dumps(pool))
    before = data.read_bytes()
    try:
        count = low_chip.attach_industry_etfs(data, pool_path, skip_profit_query=True)["pool_count"]
    except ValueError:
        assert data.read_bytes() == before
        raise
    row = json.loads(data.read_text())["enrichments"]["603501.SH"]
    assert row["industry_etf_pool_count"] == count
    assert all(c["source_pool"] == f"etf-garden-formal-{count}" for c in row["industry_etfs"])
    assert "512480.SH" in {c["code"] for c in row["industry_etfs"]}
    assert "588200.SH" not in {c["code"] for c in row["industry_etfs"]}  # unchanged SW theme mapping
    return count


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
@pytest.mark.parametrize("day,count", [(OLD, 91), (NEW, 93), (OLD, 93), (NEW, 91)])
def test_consumers_bind_size_to_the_plan_date(consumer, day, count, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(day, count)
    args = (consumer, pool, day, tmp_path, monkeypatch, capsys)
    expected = 93 if day == NEW else 91
    if count == expected:
        assert check_consumer(*args) == expected
    else:
        with pytest.raises((ValueError, RuntimeError), match=str(expected)):
            check_consumer(*args)


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
@pytest.mark.parametrize("damage", ["missing-588200", "missing-159949", "duplicate", "wrong-market", "research"])
def test_new_version_requires_unique_formal_members(consumer, damage, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 93)
    rows = pool["all_rows"]
    code = damage.removeprefix("missing-") if damage.startswith("missing-") else "588200"
    index = next(i for i, row in enumerate(rows) if row["code"] == code)
    if damage.startswith("missing-"):
        rows[index]["code"] = "588999"
    elif damage == "duplicate":
        rows[0] = copy.deepcopy(rows[index])
    elif damage == "research":
        rows[index]["tier"] = "research"
    else:
        rows[index]["market"] = "XSHE"
    with pytest.raises((ValueError, RuntimeError), match="588200|159949|unique"):
        check_consumer(consumer, pool, NEW, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
def test_consumers_use_latest_trade_date_when_evaluation_date_is_absent(consumer, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 93)
    del pool["evaluation_date"]
    pool["latest_trade_date"] = NEW
    for row in pool["all_rows"]:
        row["date"] = NEW
    assert check_consumer(consumer, pool, NEW, tmp_path, monkeypatch, capsys) == 93


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
@pytest.mark.parametrize("malformed", ["", "2026-11-31", "20261130", False])
def test_malformed_plan_date_cannot_fall_back(consumer, malformed, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(malformed, 91)
    with pytest.raises((ValueError, RuntimeError), match="evaluation_date"):
        check_consumer(consumer, pool, OLD, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate"])
def test_undated_pool_cannot_pass_as_current(consumer, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 91)
    del pool["evaluation_date"], pool["latest_trade_date"]
    with pytest.raises((ValueError, RuntimeError), match="date"):
        check_consumer(consumer, pool, NEW, tmp_path, monkeypatch, capsys)


def test_undated_low_chip_input_can_only_use_legacy_pool(tmp_path, monkeypatch, capsys):
    for count in (91, 93):
        pool = pool_snapshot(OLD, count)
        del pool["evaluation_date"], pool["latest_trade_date"]
        args = ("low_chip", pool, OLD, tmp_path, monkeypatch, capsys)
        if count == 91:
            assert check_consumer(*args) == 91
        else:
            with pytest.raises(ValueError, match="91"):
                check_consumer(*args)


def test_first_premarket_gate_uses_old_snapshot_before_regeneration(tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(OLD, 91)
    assert check_gate(pool, NEW, "08:30", tmp_path, monkeypatch, capsys)["decision"] == "run"
    assert check_gate(pool, NEW, "11:30", tmp_path, monkeypatch, capsys)["decision"] == "blocked"


def test_next_premarket_gate_accepts_the_previous_expanded_snapshot(tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 93)
    pool["latest_trade_date"] = NEW
    for row in pool["all_rows"]:
        row["date"] = NEW
    assert check_gate(pool, "2026-12-01", "08:30", tmp_path, monkeypatch, capsys)["decision"] == "run"
    assert check_gate(pool_snapshot(OLD, 91), "2026-12-01", "08:30", tmp_path, monkeypatch, capsys)["decision"] == "blocked"


def test_first_98_premarket_requires_159845_previous_close(tmp_path, monkeypatch, capsys):
    from scripts import formal_etf_pool as formal
    from scripts.kronos_pool_contract import rotation_members

    day = "2026-12-04"
    pool = pool_snapshot(day, 98)
    pool["latest_trade_date"] = "2026-12-03"
    for row in pool["all_rows"]:
        row["date"] = "2026-12-03"
    assert len(rotation_members(day)) == 96
    monkeypatch.setattr(formal, "PRODUCTION_98_EFFECTIVE_DATE", day)
    observed: dict[str, str | None] = {code: "2026-12-03" for code in CODES_BY_COUNT[98]}
    result = check_gate(pool, day, "08:30", tmp_path, monkeypatch, capsys, member_dates=observed)
    assert result["decision"] == "run"
    observed["159845"] = None
    result = check_gate(pool, day, "08:30", tmp_path, monkeypatch, capsys, member_dates=observed)
    assert result["decision"] == "blocked"
    assert "159845" in result["reason"]


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
def test_expanded_pool_count_must_be_an_integer(consumer, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 93)
    pool["summary"]["universe_count"] = 93.5
    with pytest.raises((ValueError, RuntimeError), match="93"):
        check_consumer(consumer, pool, NEW, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("valid_count,decision", [(81, "blocked"), (82, "run")])
def test_gate_keeps_coverage_floor_on_new_pool(valid_count, decision, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 93)
    pool["summary"]["valid_count"] = valid_count + 2
    for row in [r for r in pool["all_rows"] if r["code"] not in NEW_CODES][valid_count:]:
        row.pop("price")
        row.pop("daily_close")
    assert check_gate(pool, NEW, "08:30", tmp_path, monkeypatch, capsys)["decision"] == decision


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
@pytest.mark.parametrize("code", sorted(NEW_CODES))
def test_91_valid_legacy_rows_cannot_cover_missing_new_member(consumer, code, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(NEW, 93)
    next(row for row in pool["all_rows"] if row["code"] == code)["kline_source"] = "tencent-cache"
    with pytest.raises((ValueError, RuntimeError), match=rf"{code}: verified qfq"):
        check_consumer(consumer, pool, NEW, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("consumer", ["selector", "harvest", "dashboard", "gate", "low_chip"])
@pytest.mark.parametrize("day,count", [(OLD, 91), (NEW, 93)])
def test_exact_membership_rejects_same_count_game_substitution(consumer, day, count, tmp_path, monkeypatch, capsys):
    pool = pool_snapshot(day, count)
    next(row for row in pool["all_rows"] if row["code"] == "159869")["code"] = "159999"
    with pytest.raises((ValueError, RuntimeError), match="membership.*159869"):
        check_consumer(consumer, pool, day, tmp_path, monkeypatch, capsys)


def test_generator_rejects_config_and_output_membership_drift(monkeypatch, capsys):
    from scripts import generate_garden_pool as generator

    items = copy.deepcopy(generator.GARDEN_POOL)
    next(row for row in items if row["code"] == "159852")["code"] = "159999"
    monkeypatch.setattr(generator, "GARDEN_POOL", items)
    monkeypatch.setattr(generator, "now_cn", lambda: datetime.fromisoformat("2026-11-30T08:30:00+08:00"))
    monkeypatch.setattr(gate, "is_trading_day", lambda _: (True, "fixture"))
    monkeypatch.setattr(generator, "cache_connect", lambda *args: pytest.fail("cache opened before membership validation"))
    assert generator.main() == 2
    assert "membership" in capsys.readouterr().err


@pytest.mark.parametrize("day,expected,research,phase,exhaust", [
    (OLD, 91, 122, "replay", None), (NEW, 93, 123, "replay", None),
    (NEW, 93, 123, "premarket", None), (NEW, 93, 123, "intraday", None),
    (SECOND, 97, 126, "replay", None), (SECOND, 97, 126, "replay", "159723"),
    (NEW, 93, 123, "replay", "159949"), (NEW, 93, 123, "replay", "588200"),
    ("2026-12-04", 98, 126, "replay", None),
    ("2026-12-04", 98, 126, "replay", "159845"),
    (OLD, 91, 122, "replay", "stale-legacy"),
])
def test_generator_stock_api_wire_format_flows_to_consumers(day, expected, research, phase, exhaust,
                                                            tmp_path, monkeypatch, capsys):
    from scripts import etf_bar_cache, generate_garden_pool as generator, update_a_share_bar_cache as importer
    from scripts.generate_public_dashboard_payloads import build_payload

    database = tmp_path / "etf-compass.db"
    out = tmp_path / "etf-garden-pool.json"
    if phase == "replay":
        monkeypatch.setenv("A_SHARE_EVALUATION_DATE", day)
        monkeypatch.setenv("A_SHARE_REPLAY_DIR", str(tmp_path))
        monkeypatch.setattr(generator, "SCRATCH_ROOT", tmp_path.parent)
        (tmp_path / "calendar.json").write_text(json.dumps({day: True}))
    else:
        monkeypatch.delenv("A_SHARE_EVALUATION_DATE", raising=False)
    clock = datetime.fromisoformat({"replay": "2026-12-04T22:00:00+08:00", "premarket": "2026-11-30T08:30:00+08:00",
                                    "intraday": "2026-11-30T11:30:00+08:00"}[phase])
    monkeypatch.setattr(generator, "now_cn", lambda: clock)
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)
    monkeypatch.setattr(importer, "datetime", FixedClock)
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    rolling = tmp_path / "public" / "data" / "etf-garden-pool.json" if phase == "replay" else out
    monkeypatch.setattr(generator, "OUT_JSON", rolling)
    monkeypatch.setattr(generator, "cache_connect", lambda: etf_bar_cache.connect(database))
    before = (ROOT / "public/data/etf-garden-pool.json").read_bytes()
    out.write_bytes(before)
    if phase == "replay":
        rolling.parent.mkdir(parents=True)
        rolling.write_bytes(before)
        monkeypatch.setattr(generator, "cache_connect", lambda *a: pytest.fail("replay opened writable cache"))
    monkeypatch.setattr(gate, "is_trading_day", lambda d: (date.fromisoformat(d).weekday() < 5, "offline"))

    # Exercise the real provider parsers, SQLite adapters and generation.
    last_day = date.fromisoformat(day)
    sessions = [last_day - timedelta(days=i) for i in range(95, -1, -1)
                if (last_day - timedelta(days=i)).weekday() < 5]
    bars = [{"date": session.isoformat(), "open": 1.0, "high": 1.02, "low": 0.98,
             "close": 1.0, "volume": 100} for session in sessions]
    close_day = day if phase == "replay" else OLD
    if phase == "replay":
        with etf_bar_cache.connect(database) as db:
            etf_bar_cache.upsert_bars(db, [
                {**b, "market": item["market"], "symbol": item["code"], "trade_date": b["date"],
                 "source": "tencent-qfqday" if item["code"] in CODES_BY_COUNT[expected] else "tencent", "adjustment": "qfq"}
                for item in generator.GARDEN_POOL
                if item["code"] != exhaust and (item["code"] in CODES_BY_COUNT[expected] or item["code"] not in CODES_BY_COUNT[98]) for b in bars
                if not (exhaust == "stale-legacy" and b["date"] == day)
            ])
        db_before = database.read_bytes()
    history_symbols = []
    quote_calls = []
    if day == NEW:
        from urllib.parse import parse_qs, urlsplit

        class Response:
            def __init__(self, url, payload): self.url, self.payload = url, payload
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def geturl(self): return self.url
            def read(self): return json.dumps(self.payload).encode()

        def http(request, timeout):
            assert phase != "replay"
            url = request.full_url
            if url.startswith("https://qt.gtimg.cn/q="):
                quote_calls.append(url)
                body = []
                for symbol in url.split("q=")[1].split(","):
                    fields = ["1", "fixture", symbol[2:], "1.01", "1"] + [""] * 25 + ["20261130113000", "0.01", "1", "1.02", "0.98"]
                    body.append(f'v_{symbol}="{"~".join(fields)}";')
                response = Response(url, None)
                response.read = lambda: "\n".join(body).encode("gbk")
                return response
            query = parse_qs(urlsplit(url).query)
            if "param" in query:
                symbol = query["param"][0].split(",")[0]
                assert symbol in {"sh588200", "sz159949"}
                key = "qfqday" if symbol == "sh588200" and exhaust != "588200" else "day"
                payload = {"code": 0, "data": {symbol: {key: [[b["date"], "1", "1", "1.02", "0.98", "100"] for b in bars]}}}
            else:
                assert query["secid"] == ["0.159949"] and query["fqt"] == ["1"]
                if exhaust == "159949":
                    raise urllib.error.URLError("offline exhaustion")
                end = query["end"][0]
                payload = {"rc": 0, "data": {"code": "159949", "market": 0, "klines": [
                    f"{b['date']},1,1,1.02,0.98,100" for b in bars if b["date"].replace("-", "") <= end]}}
            return Response(url, payload)

        monkeypatch.setattr(importer.urllib.request, "urlopen", http)
        monkeypatch.setattr(importer, "fetch_cf_baostock_history", lambda *args, **kwargs: [])
        monkeypatch.setattr(importer, "fetch_baostock_history", lambda *args, **kwargs: [])

    def stock_api(cmd, **kwargs):
        assert cmd[:3] == ["npx", "-y", "stock-api@2.7.3"]
        assert phase != "replay"
        assert cmd[3] == "get-klines"
        assert cmd[5:] == ["--period", "day", "--count", "90", "--adjust", "qfq", "--source", "auto"]
        history_symbols.append(cmd[4])
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(bars + [{**bars[-1], "date": "2026-12-01",
                                                                               "open": 9, "close": 9, "high": 9.1, "low": 8.9}]))

    monkeypatch.setattr(generator.subprocess, "run", stock_api)
    rc = generator.main()
    result = capsys.readouterr()
    if phase == "replay":
        assert database.read_bytes() == db_before
        assert rolling.read_bytes() == before
    if exhaust:
        reason = "legacy valid coverage 0" if exhaust == "stale-legacy" else exhaust
        assert rc == 2 and reason in result.err and "STAGING BLOCKER" in result.err
        assert out.read_bytes() == before
        return
    assert rc == 0, result.err
    pool = json.loads(out.read_text())
    assert (pool["evaluation_date"], pool["latest_trade_date"]) == (day, close_day)
    assert {row["date"] for row in pool["all_rows"]} == {close_day}
    assert {row["price"] for row in pool["all_rows"]} == {1.01 if phase == "intraday" else 1.0}
    assert bool(quote_calls) is (phase == "intraday")
    with etf_bar_cache.connect(database) as db:
        assert db.execute("SELECT max(trade_date) FROM daily_bars").fetchone()[0] == close_day
    summary = pool["summary"]
    assert (summary["universe_count"], summary["research_universe_count"]) == (expected, research)
    assert (summary["rotation_count"], summary["defense_count"]) == (expected - 2, 2)
    assert summary["qfq_count"] == summary["valid_count"] == expected
    assert len(set(history_symbols)) == (0 if phase == "replay" else 91)
    assert CODES_BY_COUNT[98].intersection(row["code"] for row in pool["all_rows"]) == CODES_BY_COUNT[expected]
    assert f"{expected}只正式池" in pool["pool_source"] and f"{research}只完整研究宇宙" in pool["pool_source"]
    assert summary["universe_source"] == f"ETF罗盘{expected}只正式池 / {research}只完整研究池"
    projected = build_payload(pool)
    assert projected["summary"]["universe_count"] == len(projected["all_rows"]) == expected
    for consumer in ("selector", "harvest", "dashboard", "gate", "low_chip"):
        assert check_consumer(consumer, pool, day, tmp_path, monkeypatch, capsys) == expected
