#!/usr/bin/env python3
"""Refresh final qfq and the A-share nightly pool and research sidecars."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__:
    from .a_share_nightly_contract import PATH_SHADOW_FILE
    from .etf_bar_cache import read_only
    from .formal_etf_pool import LEGACY_MEMBERS, MINIMUM_COVERAGE
    from .kronos_pool_contract import HORIZON, VALID_FINAL_QFQ, decode_kronos_json, expected_rotation_size, is_iso_date, validate_kronos_snapshot
    from .path_shadow_public_schema import validate_public_payload
else:
    sys.path.insert(0, str(ROOT))
    from scripts.a_share_nightly_contract import PATH_SHADOW_FILE
    from scripts.etf_bar_cache import read_only
    from scripts.formal_etf_pool import LEGACY_MEMBERS, MINIMUM_COVERAGE
    from scripts.kronos_pool_contract import HORIZON, VALID_FINAL_QFQ, decode_kronos_json, expected_rotation_size, is_iso_date, validate_kronos_snapshot
    from scripts.path_shadow_public_schema import validate_public_payload

PYTHON = "/usr/bin/python3"
# Kronos shadow: one bounded retry on timeout only (2 x 420s stays inside the old 900s window).
KRONOS_ATTEMPTS = 2
KRONOS_ATTEMPT_SECONDS = 420
KRONOS_PYTHONS = (
    Path("/root/.cache/etf-kronos/venv/bin/python"),
    Path("/root/.cache/etf-kronos/bin/python"),
    Path(sys.executable),
)


def resolve_kronos_python() -> str:
    for path in KRONOS_PYTHONS:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return PYTHON


def last_result(stdout: str) -> dict:
    lines = stdout.strip().splitlines()
    if not lines:
        raise ValueError("empty child output")
    return decode_kronos_json(lines[-1].encode("utf-8"))


def check_cache(db_path: Path, result: dict) -> str:
    trade_date = result.get("required_qfq_date")
    run_id = result.get("run_id")
    if (result.get("status") != "ok" or not is_iso_date(trade_date)
            or not isinstance(run_id, str) or not run_id
            or type(result.get("legacy_succeeded")) is not int
            or result["legacy_succeeded"] < MINIMUM_COVERAGE):
        raise RuntimeError("cache importer did not attest successful final qfq coverage")
    with read_only(db_path) as db:
        audit = db.execute(
            "SELECT requested,succeeded,failed,adjustment,status FROM source_audit "
            "WHERE run_id=? AND source='import:tencent'", (run_id,),
        ).fetchone()
        observed = db.execute(
            f"SELECT max(trade_date) FROM daily_bars WHERE {VALID_FINAL_QFQ}"
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT DISTINCT symbol,market FROM daily_bars WHERE {VALID_FINAL_QFQ} AND trade_date=?",
            (trade_date,),
        )
        legacy_coverage = sum(LEGACY_MEMBERS.get(code, (None,))[0] == market for code, market in rows)
    if (audit is None or tuple(audit) != (result.get("requested"), result.get("succeeded"),
                                         result.get("failed"), "qfq", "ok")
            or legacy_coverage < MINIMUM_COVERAGE or observed != trade_date):
        raise RuntimeError(f"cache validation failed for {run_id}: expected qfq {trade_date}, "
                           f"observed {observed}, legacy coverage {legacy_coverage}")
    return trade_date


def run_pipeline(*, root: Path, db_path: Path, kronos_python: str, runner=None) -> dict:
    if runner is None:
        runner = subprocess.run

    def run(script: str, timeout: int, *args: str, python: str = PYTHON) -> str:
        result = runner([python, str(root / "scripts" / script), *args], cwd=root,
                        text=True, capture_output=True, timeout=timeout)
        if result.returncode:
            detail = (result.stderr or result.stdout or "no child output")[-1500:]
            raise RuntimeError(f"{script} failed (rc={result.returncode}, python={python}): {detail}")
        return result.stdout

    imported = last_result(run(
        "update_a_share_bar_cache.py", 480, "--db", str(db_path), "--days", "5", "--batch-size", "8",
        "--backfill-days", "320", "--minimum-history", "260", "--backfill-workers", "4",
        "--source", "tencent", "--workers", "4", "--kronos-window", "--prewarm-next",
    ))
    trade_date = check_cache(db_path, imported)
    expected = expected_rotation_size(trade_date)
    run("generate_garden_pool.py", 240)
    lab = last_result(run("generate_model_lab.py", 120))
    if (lab.get("mode") != "shadow_research_only" or type(lab.get("universe")) is not int
            or lab["universe"] < MINIMUM_COVERAGE):
        raise RuntimeError("model-lab research mode or coverage failed")
    out = root / PATH_SHADOW_FILE
    history = root / "data/local/model-lab/a-share-kronos-shadow-history.jsonl"
    # A healthy run finishes in ~30s; a hang on 2026-12-10 burned the whole 900s budget with no output.
    # Retry only a timeout, with a per-attempt cap that keeps the total inside the old 900s window.
    # Writes are atomic, so a killed attempt leaves the previous shadow file intact.
    kronos_args = ("--db", str(db_path), "--out", str(out), "--history", str(history),
                   "--expected-qfq-date", trade_date, "--batch-size", "8")

    def kronos_receipt() -> dict:
        for attempt in range(KRONOS_ATTEMPTS):
            try:
                return last_result(run("generate_kronos_shadow.py", KRONOS_ATTEMPT_SECONDS, *kronos_args,
                                       python=kronos_python))
            except subprocess.TimeoutExpired:
                if attempt + 1 == KRONOS_ATTEMPTS:
                    raise
        raise RuntimeError("kronos attempts exhausted")

    receipt = kronos_receipt()
    if (receipt.get("status") != "ok" or receipt.get("mode") != "shadow_research_only"
            or receipt.get("trade_date") != trade_date or type(receipt.get("universe")) is not int
            or receipt["universe"] != expected or type(receipt.get("horizon_sessions")) is not int
            or receipt["horizon_sessions"] != HORIZON):
        raise RuntimeError(f"Kronos receipt mismatch: expected {expected} symbols on {trade_date}; got {receipt!r}")
    sidecar = decode_kronos_json(out.read_bytes())
    errors = validate_kronos_snapshot(sidecar, trade_date) + validate_public_payload(sidecar)
    if errors:
        raise RuntimeError("Kronos sidecar validation failed: " + "; ".join(errors[:5]))
    return {"trade_date": trade_date, "kronos_universe": expected}


def main() -> int:
    try:
        result = run_pipeline(root=ROOT, db_path=ROOT / "data/local/etf-compass.db", kronos_python=resolve_kronos_python())
    except (OSError, RuntimeError, ValueError, RecursionError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(f"STAGING BLOCKER: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
