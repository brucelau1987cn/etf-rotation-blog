from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import update_a_share_cache_nightly as updater
from scripts.formal_etf_pool import LEGACY_MEMBERS, ALL_NEW_MEMBERS
from scripts.kronos_pool_contract import rotation_members
from etf_pool_test_policy import etf_pool_rehearsal
from test_a_share_nightly_pipeline import kronos_fixture


def seed_cache(path: Path, trade_date: str, symbols: int = 97) -> None:
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE source_audit (
              run_id TEXT, started_at TEXT, requested INTEGER, succeeded INTEGER,
              failed INTEGER, adjustment TEXT, status TEXT, source TEXT
            );
            CREATE TABLE daily_bars (
              market TEXT, symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
              close REAL, adjustment TEXT, is_final INTEGER
            );
            """
        )
        db.execute(
            "INSERT INTO source_audit VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("run-1", "2026-12-01T16:00:00+08:00", symbols, symbols, 0, "qfq", "ok", "import:tencent"),
        )
        db.executemany(
            "INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (identity[0], code, trade_date, 1.0, 1.1, 0.9, 1.05, "qfq", 1)
                for code, identity in (LEGACY_MEMBERS | ALL_NEW_MEMBERS).items()
            ],
        )


def fake_runner_factory(kronos_universe: int):
    calls: list[list[str]] = []

    def run(command, **kwargs):
        calls.append(command)
        text = next(part for part in command if part.endswith(".py"))
        if text.endswith("update_a_share_bar_cache.py"):
            stdout = json.dumps({"status": "ok", "requested": 97, "succeeded": 97, "failed": 0,
                                 "legacy_succeeded": 91, "required_qfq_date": "2026-12-01", "run_id": "run-1"})
        elif text.endswith("generate_garden_pool.py"):
            stdout = "pool generated\n"
        elif text.endswith("generate_model_lab.py"):
            stdout = json.dumps({"mode": "shadow_research_only", "universe": 97})
        elif text.endswith("generate_kronos_shadow.py"):
            stdout = json.dumps({
                "status": "ok", "mode": "shadow_research_only",
                "trade_date": "2026-12-01", "universe": kronos_universe,
                "horizon_sessions": 5,
            })
            sidecar = Path(command[command.index("--out") + 1])
            sidecar.parent.mkdir(parents=True)
            sidecar.write_text(json.dumps(kronos_fixture("2026-12-01", 95, symbols=[
                row["symbol"] for row in rotation_members("2026-12-01")
            ])))
        else:
            raise AssertionError(command)
        return updater.subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    return run, calls


def test_repo_cache_entry_accepts_exact_95_rotation_members_on_final_qfq_date(tmp_path, etf_pool_rehearsal):
    db = tmp_path / "etf-compass.db"
    seed_cache(db, "2026-12-01")
    runner, calls = fake_runner_factory(95)

    result = updater.run_pipeline(
        root=tmp_path, db_path=db, kronos_python="/opt/kronos/bin/python", runner=runner,
    )

    assert result == {"trade_date": "2026-12-01", "kronos_universe": 95}
    assert calls[-1][-2:] == ["--batch-size", "8"]
    assert str(tmp_path / "scripts/update_a_share_bar_cache.py") in calls[0]
    assert "--prewarm-next" in calls[0]


def test_repo_cache_entry_rejects_legacy_89_rotation_count(tmp_path, etf_pool_rehearsal):
    db = tmp_path / "etf-compass.db"
    seed_cache(db, "2026-12-01")
    runner, _ = fake_runner_factory(89)

    with pytest.raises(RuntimeError, match="expected 95"):
        updater.run_pipeline(
            root=tmp_path, db_path=db, kronos_python="/opt/kronos/bin/python", runner=runner,
        )


def test_nightly_stage_points_cache_at_versioned_repo_entry():
    from scripts import run_a_share_nightly_stage as stage

    assert stage.STAGES["cache"] == [
        stage.BAOSTOCK_PYTHON,
        str(stage.ROOT / "scripts/update_a_share_cache_nightly.py"),
    ]


def test_kronos_defaults_keep_96_history_and_256_bar_lookback():
    from scripts import generate_kronos_shadow as kronos

    assert kronos.MINIMUM_HISTORY == 96
    assert kronos.LOOKBACK == 256


def _kronos_timeouts(inner, times: int):
    """Wrap a fake runner so the first `times` Kronos calls hit the subprocess timeout."""
    remaining = {"n": times}

    def run(command, **kwargs):
        if any(str(part).endswith("generate_kronos_shadow.py") for part in command) and remaining["n"] > 0:
            remaining["n"] -= 1
            raise updater.subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        return inner(command, **kwargs)

    return run


def test_kronos_timeout_is_retried_once_and_then_succeeds(tmp_path, etf_pool_rehearsal):
    db = tmp_path / "etf-compass.db"
    seed_cache(db, "2026-12-01")
    inner, calls = fake_runner_factory(95)
    runner = _kronos_timeouts(inner, times=1)

    result = updater.run_pipeline(
        root=tmp_path, db_path=db, kronos_python="/opt/kronos/bin/python", runner=runner,
    )

    assert result == {"trade_date": "2026-12-01", "kronos_universe": 95}
    kronos_calls = [c for c in calls if any(str(p).endswith("generate_kronos_shadow.py") for p in c)]
    assert len(kronos_calls) == 1  # only the successful attempt reaches the inner runner


def test_kronos_timeout_twice_still_blocks_the_pipeline(tmp_path, etf_pool_rehearsal):
    db = tmp_path / "etf-compass.db"
    seed_cache(db, "2026-12-01")
    inner, _ = fake_runner_factory(95)
    runner = _kronos_timeouts(inner, times=2)

    with pytest.raises(updater.subprocess.TimeoutExpired):
        updater.run_pipeline(
            root=tmp_path, db_path=db, kronos_python="/opt/kronos/bin/python", runner=runner,
        )


def test_kronos_attempt_budget_stays_inside_the_old_window():
    assert updater.KRONOS_ATTEMPTS * updater.KRONOS_ATTEMPT_SECONDS <= 900
