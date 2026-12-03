import hashlib
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from etf_pool_test_policy import etf_pool_rehearsal

import scripts.prepare_a_share_nightly as prepare
import scripts.publish_a_share_nightly as publish
from scripts.check_a_share_nightly_publish_gate import check_publish_gate
from scripts.path_shadow_public_schema import project_public_payload

CN = ZoneInfo("Asia/Shanghai")


def kronos_fixture(trade_date="2026-07-14", count=89, *, symbols=None):
    day = date.fromisoformat(trade_date)
    candidates = [day + timedelta(days=i) for i in range(1, 10)]
    future = [session.isoformat() for session in candidates if session.weekday() < 5][:5]
    universe = Path(__file__).resolve().parents[1] / "data/etf-universe.json"
    symbols = symbols if symbols is not None else [item["code"] for item in json.loads(universe.read_text())["items"]
               if item["tier"] == "formal" and item["asset_layer"] == "rotation"
               and item["code"] not in {"159663", "159723", "515170", "563230"}
               and (trade_date >= "2026-11-30" or item["code"] not in {"159949", "588200"})]
    return project_public_payload({
        "mode": "shadow_research_only", "production_weights_changed": False,
        "formal_signal_logic_changed": False, "production_role": "display_and_audit_only",
        "latest_trade_date": trade_date,
        "data_basis": {"adjustment": "qfq", "is_final": True, "universe": "formal_rotation", "expected_symbols": count},
        "forecast_definition": {"horizon_sessions": 5, "future_sessions": future},
        "coverage": {"expected_symbols": count, "predicted_symbols": count, "minimum_history_bars": 256},
        "items": [{
            "symbol": symbol, "as_of": trade_date, "history_bars": 256,
            "steps": [{"session": i, "date": day, "open": 4.0, "high": 4.1, "low": 3.9, "close": 4.02}
                      for i, day in enumerate(future, 1)],
        } for symbol in symbols[:count]],
    })


def research_audit_fixture(trade_date="2026-07-14", pool_rows=0):
    return {
        "schema_version": "research_audit_v1", "mode": "shadow_research_only",
        "production_rules_changed": False,
        "dataset": {"as_of": trade_date, "pool_row_count": pool_rows},
    }


def macro_fixture(trade_date="2026-07-14"):
    keys = [
        "monetary_liquidity", "credit_impulse", "growth_cycle",
        "inflation_margin", "external_fx", "market_liquidity",
    ]
    return {
        "version": 2, "generated_at": f"{trade_date} 22:06:38 CST",
        "framework": [{
            "key": key,
            "observations": [{
                "key": f"{key}-{index}", "value": 1.0, "as_of": trade_date,
                "source": "fixture", "detail": "fixture observation",
            } for index in range(3)],
        } for key in keys],
        "constraint": {"headwind_level": 1},
        "factors": [{"status": "ok"}, {"status": "ok"}, {"status": "ok"}],
    }


def write_macro_fixture(root: Path, trade_date="2026-07-14"):
    path = root / "public/data/a-share-mid-macro.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(macro_fixture(trade_date)))


def test_prepare_writes_manifest_for_valid_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "ROOT", tmp_path)
    monkeypatch.setattr(prepare, "generate_research_audit", lambda *_: (research_audit_fixture(), None))
    monkeypatch.setattr(prepare, "validate_research_audit", lambda errors, audit, backtest, pool: audit.get("dataset", {}))
    monkeypatch.setattr(prepare, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(prepare, "generate_macro_snapshot", lambda: {"status": "ok", "headwind_level": 1, "label": "偏逆风", "failures": {}})
    (tmp_path / "public/data/model-lab").mkdir(parents=True)
    (tmp_path / "public/data/etf-garden-pool.json").write_text(json.dumps({
        "latest_trade_date": "2026-07-14", "summary": {"valid_count": 91}
    }))
    (tmp_path / "public/data/etf-garden-backtest.json").write_text(json.dumps({"records": []}))
    (tmp_path / "public/data/model-lab/a-share-shadow.json").write_text(json.dumps({
        "mode": "shadow_research_only", "production_weights_changed": False, "rotation_universe_count": 89,
        "signal_enhancement": {"formal_signal_logic_changed": False, "production_role": "shadow_filter_and_audit_only", "coverage": {"symbols_at_least_260": 89}},
        "pattern_research": {"mode": "shadow_research_only", "production_change_allowed": False, "production_weights_changed": False, "formal_signal_logic_changed": False, "coverage": {"requested": 89, "evaluated": 89, "rps_evaluated": 89, "unavailable": 0}, "items": [{} for _ in range(89)]}
    }))
    (tmp_path / "public/data/model-lab/a-share-path-shadow.json").write_text(json.dumps(kronos_fixture()))
    write_macro_fixture(tmp_path)
    monkeypatch.setattr(prepare, "run_json", lambda command: {
        "decision": "run", "qfq_date": "2026-07-14", "qfq_coverage": 91
    })
    state = tmp_path / "state.json"
    result = prepare.prepare(now=datetime(2026, 7, 14, 21, 50, tzinfo=CN), state_path=state)
    assert result["status"] == "prepared"
    assert result["trade_date"] == "2026-07-14"
    assert json.loads(state.read_text())["expected_stage"] == "22:00夜间最终版"
    assert "public/data/model-lab/a-share-path-shadow.json" in result["snapshot_files"]
    assert "public/data/model-lab/a-share-research-audit.json" in result["snapshot_files"]
    assert "public/data/etf-garden-backtest.json" in result["snapshot_files"]
    assert set(result["snapshot_hashes"]) == set(result["snapshot_files"])
    assert result["base_commit"] == "a" * 40
    assert result["macro_refresh"]["status"] == "ok"
    assert result["kronos_status"] == "ok"
    assert "public/data/etf-garden-backtest.json" in publish.ALLOWED_STATIC
    assert "public/data/a-compass-dashboard.json" in publish.ALLOWED_STATIC
    assert "public/data/catalog.json" in publish.ALLOWED_STATIC
    assert "public/schemas/data-catalog.schema.json" in publish.PUBLIC_VERIFY_FILES
    assert "public/data/us-etf-pool.json" in publish.CATALOG_INPUT_FILES


def test_prepare_preflight_fast_forwards_when_remote_is_ahead(monkeypatch):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command[1:])
        args = command[1:]
        if args == ["branch", "--show-current"]:
            return subprocess.CompletedProcess(command, 0, stdout="main\n", stderr="")
        if args == ["diff", "--cached", "--quiet"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if args == ["fetch", "origin", "main"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if args == ["rev-parse", "HEAD"]:
            value = "b" if ["merge", "--ff-only", "origin/main"] in commands else "a"
            return subprocess.CompletedProcess(command, 0, stdout=value * 40 + "\n", stderr="")
        if args == ["rev-parse", "origin/main"]:
            return subprocess.CompletedProcess(command, 0, stdout="b" * 40 + "\n", stderr="")
        if args == ["merge-base", "--is-ancestor", "HEAD", "origin/main"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if args == ["merge", "--ff-only", "origin/main"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(command)

    monkeypatch.setattr(prepare.subprocess, "run", fake_run)
    assert prepare.ensure_current_main() == "b" * 40
    assert ["merge", "--ff-only", "origin/main"] in commands


def test_prepare_preflight_rejects_non_fast_forward_remote(monkeypatch):
    def fake_run(command, **kwargs):
        args = command[1:]
        outputs = {
            ("branch", "--show-current"): "main\n",
            ("fetch", "origin", "main"): "",
            ("rev-parse", "HEAD"): "a" * 40 + "\n",
            ("rev-parse", "origin/main"): "b" * 40 + "\n",
        }
        if args == ["diff", "--cached", "--quiet"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if args == ["merge-base", "--is-ancestor", "HEAD", "origin/main"]:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="")
        if tuple(args) in outputs:
            return subprocess.CompletedProcess(command, 0, stdout=outputs[tuple(args)], stderr="")
        raise AssertionError(command)

    monkeypatch.setattr(prepare.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="cannot safely fast-forward"):
        prepare.ensure_current_main()


def test_prepare_blocks_when_research_audit_generation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "ROOT", tmp_path)
    monkeypatch.setattr(prepare, "generate_research_audit", lambda *_: ({}, "generator boom"))
    monkeypatch.setattr(prepare, "generate_macro_snapshot", lambda: {"status": "ok", "headwind_level": 1, "label": "偏逆风", "failures": {}})
    (tmp_path / "public/data/model-lab").mkdir(parents=True)
    (tmp_path / "public/data/etf-garden-pool.json").write_text(json.dumps({
        "latest_trade_date": "2026-07-14", "summary": {"valid_count": 91}
    }))
    (tmp_path / "public/data/etf-garden-backtest.json").write_text(json.dumps({"records": []}))
    (tmp_path / "public/data/model-lab/a-share-shadow.json").write_text(json.dumps({
        "mode": "shadow_research_only", "production_weights_changed": False, "rotation_universe_count": 89,
        "signal_enhancement": {"formal_signal_logic_changed": False, "production_role": "shadow_filter_and_audit_only", "coverage": {"symbols_at_least_260": 89}},
        "pattern_research": {"mode": "shadow_research_only", "production_change_allowed": False, "production_weights_changed": False, "formal_signal_logic_changed": False, "coverage": {"requested": 89, "evaluated": 89, "rps_evaluated": 89, "unavailable": 0}, "items": [{} for _ in range(89)]}
    }))
    (tmp_path / "public/data/model-lab/a-share-path-shadow.json").write_text(json.dumps(kronos_fixture()))
    write_macro_fixture(tmp_path)
    monkeypatch.setattr(prepare, "run_json", lambda command: {
        "decision": "run", "qfq_date": "2026-07-14", "qfq_coverage": 91
    })
    result = prepare.prepare(
        now=datetime(2026, 7, 14, 21, 50, tzinfo=CN), state_path=tmp_path / "state.json",
    )
    assert result["status"] == "blocked"
    assert any("research audit generation failed" in error for error in result["errors"])


def test_prepare_blocks_invalid_shadow_and_overwrites_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "ROOT", tmp_path)
    monkeypatch.setattr(prepare, "generate_research_audit", lambda *_: (research_audit_fixture(), None))
    (tmp_path / "public/data/model-lab").mkdir(parents=True)
    (tmp_path / "public/data/etf-garden-pool.json").write_text(json.dumps({
        "latest_trade_date": "2026-07-14", "summary": {"valid_count": 91}
    }))
    (tmp_path / "public/data/etf-garden-backtest.json").write_text(json.dumps({"records": []}))
    (tmp_path / "public/data/model-lab/a-share-shadow.json").write_text(json.dumps({
        "mode": "production", "production_weights_changed": True, "rotation_universe_count": 10
    }))
    (tmp_path / "public/data/model-lab/a-share-path-shadow.json").write_text(json.dumps(kronos_fixture()))
    audit_path = tmp_path / "public/data/model-lab/a-share-research-audit.json"
    audit_path.write_text('{"sentinel": true}')
    monkeypatch.setattr(prepare, "run_json", lambda command: {"decision": "run", "qfq_date": "2026-07-14"})
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"status": "prepared", "trade_date": "2026-07-13"}))
    result = prepare.prepare(now=datetime(2026, 7, 14, 21, 50, tzinfo=CN), state_path=state)
    assert result["status"] == "blocked"
    assert len(result["errors"]) == 5
    assert json.loads(state.read_text())["status"] == "blocked"
    assert json.loads(audit_path.read_text()) == {"sentinel": True}


def test_prepare_idempotent_preserves_same_day_v2_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "run_json", lambda command: {
        "decision": "idempotent", "qfq_date": "2026-07-14",
    })
    state = tmp_path / "state.json"
    existing = prepared_state()
    state.write_text(json.dumps(existing))

    result = prepare.prepare(
        now=datetime(2026, 7, 14, 22, 5, tzinfo=CN), state_path=state,
    )

    assert result == existing
    assert json.loads(state.read_text()) == existing


def test_prepare_nontrading_day_preserves_any_valid_v2_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "run_json", lambda command: {
        "decision": "idempotent", "qfq_date": "2026-07-15",
    })
    state = tmp_path / "state.json"
    existing = prepared_state()
    state.write_text(json.dumps(existing))

    result = prepare.prepare(
        now=datetime(2026, 7, 15, 22, 5, tzinfo=CN), state_path=state,
    )

    assert result == existing
    assert json.loads(state.read_text()) == existing


@pytest.mark.parametrize("scenario,status,warning", [
    ("fresh", "ok", None),
    ("old-lkg", "soft_fail", "latest_trade_date"),
    ("short", "soft_fail", "91/91"),
    ("substituted", "soft_fail", "membership"),
    ("duplicate", "soft_fail", "duplicate symbols"),
    ("wrong-count-type", "soft_fail", "91/91"),
])
def test_prepare_kronos_cutover_is_a_soft_check(tmp_path, monkeypatch, scenario, status, warning, etf_pool_rehearsal):
    day = "2026-11-30"
    monkeypatch.setattr(prepare, "ROOT", tmp_path)
    monkeypatch.setattr(prepare, "generate_research_audit", lambda *_: (research_audit_fixture(day), None))
    monkeypatch.setattr(prepare, "validate_research_audit", lambda errors, audit, backtest, pool: audit.get("dataset", {}))
    monkeypatch.setattr(prepare, "generate_macro_snapshot", lambda: {"status": "ok"})
    monkeypatch.setattr(prepare, "git_head", lambda: "a" * 40)
    (tmp_path / "public/data/model-lab").mkdir(parents=True)
    (tmp_path / "public/data/etf-garden-pool.json").write_text(json.dumps({
        "latest_trade_date": day, "summary": {"valid_count": 93}
    }))
    (tmp_path / "public/data/etf-garden-backtest.json").write_text(json.dumps({"records": []}))
    (tmp_path / "public/data/model-lab/a-share-shadow.json").write_text(json.dumps({
        "mode": "shadow_research_only", "production_weights_changed": False, "rotation_universe_count": 89,
        "signal_enhancement": {"formal_signal_logic_changed": False, "production_role": "shadow_filter_and_audit_only", "coverage": {"symbols_at_least_260": 89}},
        "pattern_research": {"mode": "shadow_research_only", "production_change_allowed": False, "production_weights_changed": False, "formal_signal_logic_changed": False, "coverage": {"requested": 89, "evaluated": 89, "rps_evaluated": 89, "unavailable": 0}, "items": [{} for _ in range(89)]}
    }))
    snapshot = kronos_fixture(day, 89 if scenario == "short" else 91)
    if scenario == "old-lkg":
        snapshot = kronos_fixture("2026-11-27")
    elif scenario == "substituted":
        next(row for row in snapshot["items"] if row["symbol"] == "588200")["symbol"] = "588999"
    elif scenario == "duplicate":
        snapshot["items"][0]["symbol"] = snapshot["items"][1]["symbol"]
    elif scenario == "wrong-count-type":
        snapshot["coverage"]["expected_symbols"] = 91.0
    shadow_path = tmp_path / "public/data/model-lab/a-share-path-shadow.json"
    shadow_path.write_text(json.dumps(snapshot))
    before = shadow_path.read_bytes()
    write_macro_fixture(tmp_path, day)
    monkeypatch.setattr(prepare, "run_json", lambda command: {"decision": "run", "qfq_date": day})
    result = prepare.prepare(now=datetime(2026, 11, 30, 22, 0, tzinfo=CN), state_path=tmp_path / "state.json")
    assert result["status"] == "prepared"
    assert result["kronos_status"] == status
    assert shadow_path.read_bytes() == before
    assert publish.validate_manifest(result) == []
    if warning:
        assert any(warning in message for message in result["warnings"])
    else:
        assert result["warnings"] == []
        assert result["kronos_artifact"] == {"state": "current", "trade_date": day}
        monkeypatch.setattr(publish, "ROOT", tmp_path)
        publish.verify_snapshot_hashes(result)
        publish.verify_kronos_bytes(result, before)


@pytest.mark.parametrize("defect,raw,warning", [
    ("invalid", b"{", "invalid JSON"),
    ("invalid", b"\xff", "invalid JSON"),
    ("invalid", b'{"mode":NaN}', "invalid JSON"),
    ("missing", None, "missing"),
    ("lkg", None, "retained as LKG"),
], ids=["bad-json", "bad-utf8", "nonstandard-json", "missing", "old-lkg"])
def test_prepare_actual_entry_soft_fails_and_blocks_final_publish(tmp_path, monkeypatch, defect, raw, warning, etf_pool_rehearsal):
    monkeypatch.setattr(prepare, "ROOT", tmp_path)
    monkeypatch.setattr(prepare, "generate_research_audit", lambda *_: (research_audit_fixture("2026-11-30"), None))
    monkeypatch.setattr(prepare, "validate_research_audit", lambda *args: None)
    monkeypatch.setattr(prepare, "generate_macro_snapshot", lambda: {"status": "ok"})
    monkeypatch.setattr(prepare, "git_head", lambda: "a" * 40)
    (tmp_path / "public/data/model-lab").mkdir(parents=True)
    (tmp_path / "public/data/etf-garden-pool.json").write_text(json.dumps({
        "latest_trade_date": "2026-11-30", "summary": {"valid_count": 93}
    }))
    (tmp_path / "public/data/etf-garden-backtest.json").write_text(json.dumps({"records": []}))
    (tmp_path / "public/data/model-lab/a-share-shadow.json").write_text(json.dumps({
        "mode": "shadow_research_only", "production_weights_changed": False, "rotation_universe_count": 89,
        "signal_enhancement": {"formal_signal_logic_changed": False, "production_role": "shadow_filter_and_audit_only", "coverage": {"symbols_at_least_260": 89}},
        "pattern_research": {"mode": "shadow_research_only", "production_change_allowed": False, "production_weights_changed": False, "formal_signal_logic_changed": False, "coverage": {"requested": 89, "evaluated": 89, "rps_evaluated": 89, "unavailable": 0}, "items": [{} for _ in range(89)]}
    }))
    sidecar = tmp_path / "public/data/model-lab/a-share-path-shadow.json"
    if defect == "lkg":
        raw = json.dumps(kronos_fixture("2026-11-27")).encode()
    if raw is not None:
        sidecar.write_bytes(raw)
    write_macro_fixture(tmp_path, "2026-11-30")
    monkeypatch.setattr(prepare, "run_json", lambda command: {"decision": "run", "qfq_date": "2026-11-30"})

    state = tmp_path / "state.json"
    monkeypatch.setattr(prepare, "nightly_lock", nullcontext)
    monkeypatch.setattr(prepare, "site_publish_lock", nullcontext)
    monkeypatch.setattr(prepare, "ensure_current_main", lambda: None)
    monkeypatch.setattr(sys, "argv", ["prepare_a_share_nightly.py", "--state", str(state),
                                      "--now", "2026-11-30T22:00:00+08:00"])
    assert prepare.main() == 0
    result = json.loads(state.read_bytes())

    assert result["status"] == "prepared"
    assert result["kronos_status"] == "soft_fail"
    assert any("kronos soft-check" in message and warning in message for message in result["warnings"])
    assert (sidecar.read_bytes() if sidecar.exists() else None) == raw
    assert result["snapshot_hashes"][prepare.PATH_SHADOW_FILE] == (hashlib.sha256(raw).hexdigest() if raw is not None else None)
    assert result["kronos_artifact"] == {"state": defect, "trade_date": "2026-11-27" if defect == "lkg" else None}

    result.update(status="content_ready", phase="content_ready")
    state.write_text(json.dumps(result))
    frozen = state.read_bytes()
    assert publish.load_state(state) == result
    now = datetime(2026, 11, 30, 22, 30, tzinfo=CN)
    monkeypatch.setattr(publish, "sync_remote", lambda **_: pytest.fail("publish accessed remote"))
    with pytest.raises(RuntimeError, match=f"Kronos.*{defect}.*rerun prepare"):
        check_publish_gate(state, now)
    with pytest.raises(RuntimeError, match=f"Kronos.*{defect}.*rerun prepare"):
        publish.publish(state, now=now)
    assert state.read_bytes() == frozen
    assert (sidecar.read_bytes() if sidecar.exists() else None) == raw

    # Soft-fail cannot weaken the five other snapshot hash requirements.
    result["snapshot_hashes"][prepare.DEPLOYMENT_MARKER_FILE] = None
    assert any("SHA-256" in error for error in publish.validate_manifest(result))


@pytest.mark.parametrize("state,model_day,digest,status", [
    ("lkg", "2026-07-14", "0" * 64, "soft_fail"),
    ("lkg", "2026-07-13", "0" * 64, "ok"),
    ("current", "2026-07-13", "0" * 64, "ok"),
    ("current", "2026-07-14", None, "ok"),
    ("missing", None, "0" * 64, "soft_fail"),
    ("invalid", "2026-07-14", "0" * 64, "soft_fail"),
])
def test_manifest_kronos_evidence_rejects_inconsistent_states(state, model_day, digest, status):
    manifest = prepared_state()
    manifest["kronos_status"] = status
    manifest["kronos_artifact"] = {"state": state, "trade_date": model_day}
    manifest["snapshot_hashes"][prepare.PATH_SHADOW_FILE] = digest
    assert any("Kronos" in error for error in publish.validate_manifest(manifest))


@pytest.mark.parametrize("raw", [None, b"{", b'{"latest_trade_date":"2026-11-27"}'])
def test_publish_rechecks_kronos_before_remote_access(tmp_path, monkeypatch, raw):
    manifest = prepared_state()
    manifest.update(status="content_ready", phase="content_ready", kronos_status="ok",
                    kronos_artifact={"state": "current", "trade_date": manifest["trade_date"]})
    sidecar = tmp_path / prepare.PATH_SHADOW_FILE
    if raw is not None:
        sidecar.parent.mkdir(parents=True)
        sidecar.write_bytes(raw)
        manifest["snapshot_hashes"][prepare.PATH_SHADOW_FILE] = hashlib.sha256(raw).hexdigest()
    state = tmp_path / "state.json"
    state.write_text(json.dumps(manifest))
    frozen = state.read_bytes()
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "sync_remote", lambda **_: pytest.fail("publish accessed remote"))
    with pytest.raises(RuntimeError, match="Kronos.*rerun prepare"):
        publish.publish(state, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))
    assert state.read_bytes() == frozen


def test_macro_snapshot_validation_requires_all_dimensions_and_finite_values():
    payload = macro_fixture()
    assert prepare.validate_macro_snapshot(payload, "2026-07-14") == []
    payload["framework"][0]["observations"][0]["value"] = float("nan")
    errors = prepare.validate_macro_snapshot(payload, "2026-07-14")
    assert any("non-finite" in error for error in errors)


def test_prepare_blocks_when_macro_generation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "ROOT", tmp_path)
    monkeypatch.setattr(prepare, "generate_research_audit", lambda *_: (research_audit_fixture(), None))
    monkeypatch.setattr(prepare, "generate_macro_snapshot", lambda: (_ for _ in ()).throw(RuntimeError("macro boom")))
    (tmp_path / "public/data/model-lab").mkdir(parents=True)
    (tmp_path / "public/data/etf-garden-pool.json").write_text(json.dumps({
        "latest_trade_date": "2026-07-14", "summary": {"valid_count": 91}
    }))
    (tmp_path / "public/data/etf-garden-backtest.json").write_text(json.dumps({"records": []}))
    (tmp_path / "public/data/model-lab/a-share-shadow.json").write_text(json.dumps({
        "mode": "shadow_research_only", "production_weights_changed": False, "rotation_universe_count": 89,
        "signal_enhancement": {"formal_signal_logic_changed": False, "production_role": "shadow_filter_and_audit_only", "coverage": {"symbols_at_least_260": 89}},
        "pattern_research": {"mode": "shadow_research_only", "production_change_allowed": False, "production_weights_changed": False, "formal_signal_logic_changed": False, "coverage": {"requested": 89, "evaluated": 89, "rps_evaluated": 89, "unavailable": 0}, "items": [{} for _ in range(89)]},
    }))
    (tmp_path / "public/data/model-lab/a-share-path-shadow.json").write_text(json.dumps(kronos_fixture()))
    monkeypatch.setattr(prepare, "run_json", lambda command: {
        "decision": "run", "qfq_date": "2026-07-14", "qfq_coverage": 91
    })
    result = prepare.prepare(
        now=datetime(2026, 7, 14, 21, 50, tzinfo=CN), state_path=tmp_path / "state.json",
    )
    assert result["status"] == "blocked"
    assert any("macro snapshot generation failed" in error for error in result["errors"])


def prepared_state():
    trade_date = "2026-07-14"
    return {
        "version": 2,
        "status": "prepared", "phase": "prepared",
        "generation_id": "a-share-2026-07-14-test",
        "trade_date": trade_date, "prepared_at": "2026-07-14T21:50:00+08:00",
        "base_commit": "a" * 40,
        "expected_stage": "22:00夜间最终版",
        "content_files": list(publish.nightly_content_files(trade_date)),
        "snapshot_files": list(publish.SNAPSHOT_FILES),
        "snapshot_hashes": {path: "0" * 64 for path in publish.SNAPSHOT_FILES},
    }


def test_content_ready_manifest_is_publishable():
    payload = prepared_state()
    payload["status"] = "content_ready"
    payload["phase"] = "content_ready"

    assert publish.validate_manifest(payload) == []


def test_nightly_refresh_reselects_before_macro_and_validation(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    monkeypatch.setattr(publish, "run", fake_run)
    publish.refresh_nightly_recommendations({"PYTHONPATH": "."})

    assert calls == [
        [publish.PROJECT_PYTHON, "scripts/select_a_share_candidates.py"],
        [publish.PROJECT_PYTHON, "scripts/generate_a_share_mid_macro.py"],
        [publish.PROJECT_PYTHON, "scripts/audit_a_share_harvest.py"],
        [publish.PROJECT_PYTHON, "scripts/enrich_garden_recommendations.py", "--validate"],
    ]
    assert all("paper-trading.json" not in path for path in publish.nightly_content_files("2026-07-14"))
    assert all("paper-trading.json" not in path for path in publish.PUBLIC_VERIFY_FILES)


def test_project_subprocess_env_keeps_project_node_runtime_available(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/local/sbin:/usr/bin:/bin")
    monkeypatch.setenv("VIRTUAL_ENV", "/tmp/hermes-venv")

    env = publish.project_subprocess_env()

    assert env["PATH"].startswith("/root/.local/bin:/usr/bin:")
    assert "VIRTUAL_ENV" not in env


def test_sandbox_env_drops_libfaketime_but_keeps_real_preload(monkeypatch):
    """The candidate sandbox must not inherit libfaketime.

    2026-10-29/30: the after-midnight publisher replay runs under `faketime`
    so the manifest's own trade-date window is visible. libfaketime also
    fakes CLOCK_MONOTONIC (it returns the faked REALTIME instead of a real
    monotonic reading), and CPython derives the deadline of
    threading.Condition.wait(timeout) from CLOCK_MONOTONIC. The deadline
    therefore lands ~11443s in the past, the wait never returns, and the
    candidate-commit pytest gate hung until subprocess.TimeoutExpired
    (300s, then 600s).

    `FAKETIME_DONT_FAKE_MONOTONIC=1` is not a usable substitute: libfaketime
    0.9.10 then makes time.sleep() fail with EINVAL, which broke 30 tests.
    The sandbox drops libfaketime entirely instead.
    """
    monkeypatch.setenv("LD_PRELOAD", "/opt/real/lib.so:/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1")
    monkeypatch.setenv("FAKETIME", "-11443")
    monkeypatch.setenv("FAKETIME_SHARED", "/faketime_sem_1 /faketime_shm_1")

    env = publish.sandbox_env()

    assert env["LD_PRELOAD"] == "/opt/real/lib.so"
    assert "FAKETIME" not in env
    assert "FAKETIME_SHARED" not in env
    assert "FAKETIME_DONT_FAKE_MONOTONIC" not in env


def test_sandbox_env_keeps_project_node_runtime_available(monkeypatch):
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.delenv("FAKETIME", raising=False)

    env = publish.sandbox_env()

    assert env["PATH"].startswith(publish.PROJECT_NODE_BIN)
    assert "VIRTUAL_ENV" not in env
    assert "PYTHONPATH" not in env


@pytest.mark.skipif(
    not Path("/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1").exists(),
    reason="host integration test requires libfaketime",
)
def test_sandbox_env_lets_timed_waits_and_sleeps_expire():
    """End-to-end proof that the sandbox clock behaves normally.

    Under libfaketime a timed wait never returns and, with
    FAKETIME_DONT_FAKE_MONOTONIC=1, time.sleep() raises EINVAL. With the
    sandbox environment neither happens.
    """
    # The sandbox drops libfaketime, so this child runs on the real clock.
    child_env = publish.sandbox_env()
    result = subprocess.run(
        [
            publish.PROJECT_PYTHON,
            "-c",
            "import threading,time;e=threading.Event();t=time.monotonic();"
            "e.wait(0.2);time.sleep(0.05);print(round(time.monotonic()-t,1))",
        ],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert float(result.stdout.strip()) < 10


@pytest.mark.skipif(
    not Path("/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1").exists(),
    reason="host integration test requires libfaketime",
)
def test_libfaketime_preloaded_child_hangs_on_timed_wait():
    """Negative control: the hang this fix removes really is libfaketime's.

    With libfaketime preloaded, threading.Event.wait(0.2) never returns
    because CPython derives the deadline from the faked CLOCK_MONOTONIC.
    The sandbox drops the preload, so the same child completes instantly.
    """
    faked_env = dict(os.environ)
    faked_env["LD_PRELOAD"] = "/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1"
    faked_env["FAKETIME"] = "-11443"
    faked_env.pop("PYTHONPATH", None)
    faked_env.pop("VIRTUAL_ENV", None)

    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(
            [
                publish.PROJECT_PYTHON,
                "-c",
                "import threading;threading.Event().wait(0.2)",
            ],
            env=faked_env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    # The same child under the sandbox environment returns promptly.
    child_env = publish.sandbox_env()
    ok = subprocess.run(
        [
            publish.PROJECT_PYTHON,
            "-c",
            "import threading;threading.Event().wait(0.2);print('done')",
        ],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok.returncode == 0, ok.stderr
    assert "done" in ok.stdout


def test_candidate_validation_uses_system_python(tmp_path, monkeypatch):
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()
    commands = []

    def fake_run(command, **kwargs):
        commands.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publish.tempfile, "mkdtemp", lambda **kwargs: str(candidate_dir))
    monkeypatch.setattr(publish, "run", fake_run)
    publish.validate_candidate_commit("a" * 40)

    python_commands = [command for command, _ in commands if command and command[0] == publish.PROJECT_PYTHON]
    assert python_commands == [
        [publish.PROJECT_PYTHON, "-m", "pytest", "-q", "-m", "not network", "--deselect=tests/test_futures_compass_pipeline.py::test_each_maintenance_slot_refreshes_public_snapshot"],
        [publish.PROJECT_PYTHON, "scripts/validate_dashboard_batches.py"],
    ]
    for _, kwargs in commands:
        if "env" in kwargs:
            assert kwargs["env"]["PATH"].startswith("/root/.local/bin:/usr/bin:")
            assert "VIRTUAL_ENV" not in kwargs["env"]
            # The candidate sandbox must never inherit libfaketime: it fakes
            # CLOCK_MONOTONIC and every timed wait in the suite hangs.
            assert "FAKETIME" not in kwargs["env"]
            assert "libfaketime" not in kwargs["env"].get("LD_PRELOAD", "")


def test_candidate_validation_retries_one_transient_pytest_timeout(tmp_path, monkeypatch):
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()
    pytest_attempts = []

    def fake_run(command, **kwargs):
        if command[:3] == [publish.PROJECT_PYTHON, "-m", "pytest"]:
            pytest_attempts.append(kwargs.get("timeout"))
            if len(pytest_attempts) == 1:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publish.tempfile, "mkdtemp", lambda **kwargs: str(candidate_dir))
    monkeypatch.setattr(publish, "run", fake_run)

    publish.validate_candidate_commit("a" * 40)

    assert pytest_attempts == [300, 600]


def test_candidate_validation_stops_after_second_pytest_timeout(tmp_path, monkeypatch):
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()
    pytest_attempts = []

    def fake_run(command, **kwargs):
        if command[:3] == [publish.PROJECT_PYTHON, "-m", "pytest"]:
            pytest_attempts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publish.tempfile, "mkdtemp", lambda **kwargs: str(candidate_dir))
    monkeypatch.setattr(publish, "run", fake_run)

    with pytest.raises(subprocess.TimeoutExpired):
        publish.validate_candidate_commit("a" * 40)

    assert pytest_attempts == [300, 600]


def test_candidate_validation_does_not_retry_non_timeout_failure(tmp_path, monkeypatch):
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()
    pytest_attempts = []

    def fake_run(command, **kwargs):
        if command[:3] == [publish.PROJECT_PYTHON, "-m", "pytest"]:
            pytest_attempts.append(kwargs["timeout"])
            raise RuntimeError("pytest assertion failure")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publish.tempfile, "mkdtemp", lambda **kwargs: str(candidate_dir))
    monkeypatch.setattr(publish, "run", fake_run)

    with pytest.raises(RuntimeError, match="pytest assertion failure"):
        publish.validate_candidate_commit("a" * 40)

    assert pytest_attempts == [300]


def test_candidate_validation_rejects_rewritten_generated_artifacts(tmp_path, monkeypatch):
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()

    def fake_mkdtemp(prefix):
        return str(candidate_dir)

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "diff", "--exit-code"]:
            return subprocess.CompletedProcess(command, 1, stdout="diff", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(publish.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(publish, "run", fake_run)
    with pytest.raises(RuntimeError, match="rewrote managed public artifacts"):
        publish.validate_candidate_commit("a" * 40)


def test_catalog_foreign_dirty_input_is_detected():
    changed = {"public/data/us-etf-pool.json", "public/data/catalog.json"}
    allowed = {"public/data/catalog.json"}
    dirty = (changed & set(publish.CATALOG_INPUT_FILES)) - allowed
    assert dirty == {"public/data/us-etf-pool.json"}


def test_publish_rejects_wrong_stage(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(publish, "verify_snapshot_hashes", lambda state: None)
    (tmp_path / "src/content/blog").mkdir(parents=True)
    (tmp_path / "public/data").mkdir(parents=True)
    state = tmp_path / "state.json"
    state.write_text(json.dumps(prepared_state()))
    (tmp_path / "src/content/blog/2026-07-14.md").write_text("---\nstage: 14:30尾盘操作版\n---\n")
    (tmp_path / "public/data/garden-recommendations.json").write_text(json.dumps({"date": "2026-07-14", "stage": "14:30尾盘操作版"}))
    (tmp_path / "public/data/a-share-mid-macro.json").write_text("{}")
    try:
        publish.publish(state, dry_run=True, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))
    except RuntimeError as exc:
        assert "stage/date mismatch" in str(exc)
    else:
        raise AssertionError("expected stage mismatch")


@pytest.mark.parametrize("heading", ["### 22:00 夜间最终复盘", "### 22:00 夜间最终整理", "## 22:00夜间最终复盘"])
def test_publish_repairs_2200_section_heading_variants(tmp_path, monkeypatch, heading):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(publish, "verify_snapshot_hashes", lambda state: None)
    (tmp_path / "src/content/blog").mkdir(parents=True)
    (tmp_path / "public/data").mkdir(parents=True)
    state = tmp_path / "state.json"
    state.write_text(json.dumps(prepared_state()))
    article = tmp_path / "src/content/blog/2026-07-14.md"
    article.write_text(f"---\nstage: '22:00夜间最终版'\n---\n### 14:30 尾盘操作修正\n\n{heading}\n\n正文。\n")
    (tmp_path / "public/data/garden-recommendations.json").write_text(json.dumps({"date": "2026-07-14", "stage": "22:00夜间最终版"}))
    (tmp_path / "public/data/a-share-mid-macro.json").write_text("{}")
    monkeypatch.setattr(publish, "git_changes", lambda: {"unrelated.txt"})
    monkeypatch.setattr(publish, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout="{}", stderr=""))
    result = publish.publish(state, dry_run=True, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))
    assert result["status"] == "idempotent"
    # A dry run validates the normalized text without touching the file on disk.
    assert heading in article.read_text(encoding="utf-8")


def test_normalize_article_format_persists_only_known_repairs(tmp_path):
    article = tmp_path / "2026-07-14.md"
    original = "---\nstage: '22:00夜间最终版'\nappliesTo: 2026-07-14\n---\n### 14:30 尾盘操作修正\n\n### 22:00 夜间最终复盘\n\n正文。\n"
    article.write_text(original, encoding="utf-8")
    normalized = publish.normalize_article_format(article, write=True)
    text = article.read_text(encoding="utf-8")
    assert text == normalized
    assert "### 22:00 夜间最终版" in text
    assert "### 22:00 夜间最终复盘" not in text
    assert "### 14:30 尾盘操作修正" in text
    assert 'appliesTo: "2026-07-14"' in text
    # A canonical article round-trips byte-for-byte.
    assert publish.normalize_article_format(article, write=True) == text


def test_publish_rejects_unknown_2200_section_heading(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(publish, "verify_snapshot_hashes", lambda state: None)
    (tmp_path / "src/content/blog").mkdir(parents=True)
    (tmp_path / "public/data").mkdir(parents=True)
    state = tmp_path / "state.json"
    state.write_text(json.dumps(prepared_state()))
    (tmp_path / "src/content/blog/2026-07-14.md").write_text("---\nstage: '22:00夜间最终版'\n---\n### 22:00 收盘总结\n")
    (tmp_path / "public/data/garden-recommendations.json").write_text(json.dumps({"date": "2026-07-14", "stage": "22:00夜间最终版"}))
    (tmp_path / "public/data/a-share-mid-macro.json").write_text("{}")
    with pytest.raises(RuntimeError, match="missing the 22:00 final section"):
        publish.publish(state, dry_run=True, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))


def test_publish_idempotent_when_no_owned_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(publish, "verify_snapshot_hashes", lambda state: None)
    (tmp_path / "src/content/blog").mkdir(parents=True)
    (tmp_path / "public/data").mkdir(parents=True)
    state = tmp_path / "state.json"
    state.write_text(json.dumps(prepared_state()))
    (tmp_path / "src/content/blog/2026-07-14.md").write_text("---\nstage: '22:00夜间最终版'\n---\n### 22:00 夜间最终版\n")
    (tmp_path / "public/data/garden-recommendations.json").write_text(json.dumps({"date": "2026-07-14", "stage": "22:00夜间最终版"}))
    (tmp_path / "public/data/a-share-mid-macro.json").write_text("{}")
    monkeypatch.setattr(publish, "git_changes", lambda: {"unrelated.txt"})
    monkeypatch.setattr(publish, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout="{}", stderr=""))
    result = publish.publish(state, dry_run=True, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))
    assert result["status"] == "idempotent"
    assert result["changed"] == []


def test_publish_rejects_stale_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(publish, "verify_snapshot_hashes", lambda state: None)
    state = tmp_path / "state.json"
    payload = prepared_state()
    payload.update({
        "trade_date": "2026-07-13",
        "prepared_at": "2026-07-13T21:50:00+08:00",
        "content_files": list(publish.nightly_content_files("2026-07-13")),
    })
    state.write_text(json.dumps(payload))
    try:
        publish.publish(state, dry_run=True, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))
    except RuntimeError as exc:
        assert "stale nightly manifest" in str(exc)
    else:
        raise AssertionError("expected stale manifest rejection")


def test_snapshot_hash_change_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    for relative in publish.SNAPSHOT_FILES:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    state = {"snapshot_hashes": publish.file_hashes(tmp_path, publish.SNAPSHOT_FILES)}
    (tmp_path / publish.SNAPSHOT_FILES[0]).write_text("tampered")
    with pytest.raises(RuntimeError, match="snapshot changed"):
        publish.verify_snapshot_hashes(state)


def test_snapshot_hash_contract_is_fail_closed():
    with pytest.raises(RuntimeError, match="missing or incomplete"):
        publish.verify_snapshot_hashes({"snapshot_files": ["definitely-missing.json"]})


def test_committed_retry_marks_manifest_published(tmp_path, monkeypatch):
    target = "b" * 40
    state_path = tmp_path / "state.json"
    payload = prepared_state()
    payload.update({
        "status": "committed", "phase": "committed", "commit": target,
        "candidate_tree": "d" * 40,
        "dataset_fingerprint": "c" * 64,
        "public_hashes": {path: "e" * 64 for path in publish.PUBLIC_VERIFY_FILES},
        "changed": ["public/data/garden-recommendations.json"],
    })
    state_path.write_text(json.dumps(payload))
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "sync_remote", lambda expected_local_commit=None: None)
    monkeypatch.setattr(publish, "git_head", lambda: target)
    monkeypatch.setattr(publish, "verify_candidate_identity", lambda state: None)

    def fake_run(command, check=True, **kwargs):
        stdout = target + "\n" if command[:3] == ["git", "rev-parse", "origin/main"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    verified = []
    monkeypatch.setattr(publish, "run", fake_run)
    monkeypatch.setattr(
        publish, "verify_production",
        lambda day, fingerprint, *hashes: verified.append((day, fingerprint)),
    )
    result = publish.publish(
        state_path, dry_run=False, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN),
    )
    saved = json.loads(state_path.read_text())
    assert result["status"] == "published"
    assert saved["status"] == "published"
    assert saved["phase"] == "published"
    assert verified == [("2026-07-14", "c" * 64)]


def test_candidate_recovery_resets_index_when_ref_is_already_attached(tmp_path, monkeypatch):
    target = "b" * 40
    payload = prepared_state()
    payload.update({
        "status": "candidate_validated", "phase": "candidate_validated",
        "commit": target, "candidate_tree": "d" * 40,
        "dataset_fingerprint": "c" * 64,
        "public_hashes": {path: "e" * 64 for path in publish.PUBLIC_VERIFY_FILES},
    })
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(payload))
    calls = []

    def fake_run(command, check=True, **kwargs):
        calls.append(command)
        stdout = target + "\n" if command[:3] == ["git", "rev-parse", "origin/main"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "sync_remote", lambda expected_local_commit=None: None)
    monkeypatch.setattr(publish, "verify_candidate_identity", lambda state: None)
    monkeypatch.setattr(publish, "git_head", lambda: target)
    monkeypatch.setattr(publish, "run", fake_run)
    monkeypatch.setattr(publish, "verify_production", lambda *args: None)
    result = publish.publish(
        state_path, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN),
    )
    assert result["status"] == "published"
    assert ["git", "reset", "--mixed", target] in calls


def test_sync_remote_rejects_undeclared_local_commit(monkeypatch):
    local = "d" * 40

    def fake_run(command, check=True, **kwargs):
        if command == ["git", "branch", "--show-current"]:
            stdout = "main\n"
        elif command[:3] == ["git", "rev-list", "--count"]:
            stdout = "1\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(publish, "run", fake_run)
    monkeypatch.setattr(publish, "is_ancestor", lambda left, right: True)
    monkeypatch.setattr(publish, "git_head", lambda: local)
    with pytest.raises(RuntimeError, match="undeclared unpushed commit"):
        publish.sync_remote(expected_local_commit=None)
    publish.sync_remote(expected_local_commit=local)


@pytest.mark.parametrize("status", ["candidate_validated", "committed", "deploy_failed"])
def test_recovery_dry_run_has_no_side_effects(tmp_path, monkeypatch, status):
    target = "b" * 40
    payload = prepared_state()
    payload.update({
        "status": status, "phase": status, "commit": target,
        "candidate_tree": "d" * 40,
        "dataset_fingerprint": "c" * 64,
        "public_hashes": {path: "e" * 64 for path in publish.PUBLIC_VERIFY_FILES},
    })
    state_path = tmp_path / "state.json"
    original = json.dumps(payload)
    state_path.write_text(original)
    monkeypatch.setattr(publish, "verify_candidate_identity", lambda state: None)
    monkeypatch.setattr(publish, "git_head", lambda: payload["base_commit"] if status == "candidate_validated" else target)

    def fake_run(command, check=True, **kwargs):
        stdout = payload["base_commit"] + "\n" if command[:3] == ["git", "rev-parse", "origin/main"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(publish, "run", fake_run)
    monkeypatch.setattr(publish, "sync_remote", lambda **kwargs: (_ for _ in ()).throw(AssertionError("sync in dry-run")))
    monkeypatch.setattr(publish, "atomic_write_state", lambda *args: (_ for _ in ()).throw(AssertionError("state write in dry-run")))
    monkeypatch.setattr(publish, "verify_production", lambda *args: (_ for _ in ()).throw(AssertionError("deployment probe in dry-run")))
    result = publish.publish(
        state_path, dry_run=True, now=datetime(2026, 7, 14, 22, 30, tzinfo=CN),
    )
    assert result["status"] == "validated_recovery"
    assert state_path.read_text() == original


def test_manifest_cannot_expand_owned_paths(tmp_path):
    payload = prepared_state()
    payload["content_files"].append("foreign.txt")
    state = tmp_path / "state.json"
    state.write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="fixed nightly contract"):
        publish.load_state(state)


def test_published_manifest_returns_idempotent_without_remote_work(monkeypatch):
    state = prepared_state()
    state.update({
        "status": "published",
        "phase": "published",
        "commit": "b" * 40,
        "candidate_tree": "c" * 40,
        "dataset_fingerprint": "d" * 64,
        "public_hashes": {path: "e" * 64 for path in publish.PUBLIC_VERIFY_FILES},
    })
    monkeypatch.setattr(publish, "load_state", lambda _: state)
    monkeypatch.setattr(publish, "sync_remote", lambda **_: (_ for _ in ()).throw(AssertionError("sync after publish")))
    monkeypatch.setattr(publish, "verify_production", lambda *args: (_ for _ in ()).throw(AssertionError("probe after publish")))
    result = publish.publish(now=datetime(2026, 7, 14, 22, 30, tzinfo=CN))
    assert result == {"status": "idempotent", "trade_date": "2026-07-14", "changed": []}


def test_production_verification_binds_full_public_hash_set(monkeypatch):
    bodies = {path: b"{}" for path in publish.PUBLIC_VERIFY_FILES}
    audit_path = "public/data/model-lab/a-share-research-audit.json"
    reco_path = "public/data/garden-recommendations.json"
    marker_path = "public/data/a-share-nightly-deployment.json"
    bodies[audit_path] = json.dumps({"dataset": {"value": "c" * 64}}).encode()
    bodies[reco_path] = json.dumps({"date": "2026-07-14", "stage": "22:00夜间最终版"}).encode()
    bodies[marker_path] = json.dumps({"generation_id": "generation-test", "trade_date": "2026-07-14"}).encode()

    class Headers:
        def __init__(self, content_type):
            self.content_type = content_type
            self.values = {
                "Content-Security-Policy": "default-src 'self'; object-src 'none'",
                "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            }

        def get_content_type(self):
            return self.content_type

        def get(self, name, default=None):
            return self.values.get(name, default)

    class Response:
        def __init__(self, body, content_type):
            self.body = body
            self.headers = Headers(content_type)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self.body

    def fake_urlopen(request, timeout=20):
        path = request.full_url.split("?", 1)[0].split("example.invalid/", 1)[1]
        if path == "research-framework/":
            return Response("投资研究框架".encode(), "text/html")
        return Response(bodies["public/" + path], "application/json")

    monkeypatch.setenv("ETF_PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setattr(publish.urllib.request, "urlopen", fake_urlopen)
    expected = {path: hashlib.sha256(body).hexdigest() for path, body in bodies.items()}
    publish.verify_production("2026-07-14", "c" * 64, "generation-test", expected, attempts=1)
    bad = dict(expected)
    bad[audit_path] = "0" * 64
    with pytest.raises(RuntimeError, match="deployment verification failed"):
        publish.verify_production("2026-07-14", "c" * 64, "generation-test", bad, attempts=1)


def test_candidate_identity_rejects_tree_and_public_hash_tampering(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    for relative in publish.PUBLIC_VERIFY_FILES:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{relative}:base\n")
    sidecar = tmp_path / prepare.PATH_SHADOW_FILE
    sidecar.write_text(json.dumps(kronos_fixture()))
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True,
        capture_output=True, check=True,
    ).stdout.strip()
    changed = publish.PUBLIC_VERIFY_FILES[0]
    (tmp_path / changed).write_text("candidate\n")
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    candidate, tree = publish.create_candidate_commit([changed], "candidate")
    state = {
        "commit": candidate,
        "candidate_tree": tree,
        "base_commit": base,
        "public_hashes": publish.candidate_file_hashes(candidate),
        "trade_date": "2026-07-14",
        "kronos_artifact": {"state": "current", "trade_date": "2026-07-14"},
        "snapshot_hashes": {prepare.PATH_SHADOW_FILE: hashlib.sha256(sidecar.read_bytes()).hexdigest()},
    }
    # Recovery verifies the candidate's frozen blob even if the worktree moved on.
    sidecar.write_bytes(b"{")
    publish.verify_candidate_identity(state)
    legacy_state = {key: value for key, value in state.items() if key != "kronos_artifact"}
    publish.verify_candidate_identity(legacy_state)
    with pytest.raises(RuntimeError, match="Kronos sidecar changed after prepare"):
        publish.verify_candidate_identity({**legacy_state, "snapshot_hashes": {prepare.PATH_SHADOW_FILE: "0" * 64}})
    with pytest.raises(RuntimeError, match="identity differs"):
        publish.verify_candidate_identity({**state, "candidate_tree": "f" * 40})
    bad_hashes = dict(state["public_hashes"])
    bad_hashes[changed] = "0" * 64
    with pytest.raises(RuntimeError, match="public file hashes differ"):
        publish.verify_candidate_identity({**state, "public_hashes": bad_hashes})


def test_candidate_commit_excludes_foreign_worktree_changes(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    owned = tmp_path / "owned.txt"
    foreign = tmp_path / "foreign.txt"
    owned.write_text("old-owned\n")
    foreign.write_text("old-foreign\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)
    owned.write_text("new-owned\n")
    foreign.write_text("new-foreign\n")
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    monkeypatch.setattr(publish, "git_head", lambda: "a" * 40)
    monkeypatch.setattr(publish, "verify_snapshot_hashes", lambda state: None)
    candidate, _ = publish.create_candidate_commit(["owned.txt"], "candidate")
    candidate_owned = subprocess.run(
        ["git", "show", f"{candidate}:owned.txt"], cwd=tmp_path,
        check=True, text=True, capture_output=True,
    ).stdout
    candidate_foreign = subprocess.run(
        ["git", "show", f"{candidate}:foreign.txt"], cwd=tmp_path,
        check=True, text=True, capture_output=True,
    ).stdout
    assert candidate_owned == "new-owned\n"
    assert candidate_foreign == "old-foreign\n"


def test_candidate_gate_excludes_live_network_probes():
    """The publication gate must never depend on a live upstream being healthy.

    2026-10-19: test_live_probe_news_returns_owned_rows() failed against a live
    Eastmoney endpoint inside the 22:30 candidate suite, and the entire night's
    A-share publication was skipped. Transient upstream trouble is not a reason
    to withhold already-computed data.
    """
    source = Path(publish.__file__).read_text(encoding="utf-8")
    gate = source[source.index("pytest_command = ["):source.index("--deselect=")]
    assert '"-m", "not network"' in gate


def test_network_marker_is_declared_and_actually_used():
    """If the marker stops being registered, `-m 'not network'` silently no-ops."""
    root = Path(publish.__file__).resolve().parents[1]
    ini = (root / "pytest.ini").read_text(encoding="utf-8")
    assert "network:" in ini
    marked = [
        path for path in (root / "tests").glob("test_*.py")
        if "pytest.mark.network" in path.read_text(encoding="utf-8")
    ]
    assert marked, "no test carries @pytest.mark.network, so the gate exclusion is dead weight"
