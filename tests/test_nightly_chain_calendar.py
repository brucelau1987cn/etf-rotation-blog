"""Tests for the nightly chain calendar gate and its bounded second attempt.

The chain must never lose a whole night to a transient calendar outage
(2026-10-08), while still failing closed when the calendar genuinely cannot be
resolved. A definite "closed" verdict is final and must not be retried.
"""
from __future__ import annotations

import contextlib
import io
import json
from datetime import date, datetime
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import check_nightly_chain_calendar as chain_gate  # noqa: E402

PROCEED = chain_gate.PROCEED
NOW = datetime(2026, 10, 8, 21, 20)


def _run_main(monkeypatch, lookup, attempts=2):
    """Drive main() with a scripted calendar lookup and capture its output."""
    monkeypatch.setattr(sys, "argv", ["prog", "--attempts", str(attempts), "--retry-delay", "0"])
    # Patch the module-level lookup main() resolves, not evaluate() itself.
    monkeypatch.setattr(chain_gate, "is_trading_day", lookup)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = chain_gate.main()
    return code, buffer.getvalue()


def test_open_day_proceeds():
    code, receipt = chain_gate.evaluate(NOW, lookup=lambda day: (True, "d1_exchange_calendar"))
    assert code == PROCEED
    assert receipt["status"] == "open"
    assert receipt["date"] == "2026-10-08"


def test_closed_day_is_idempotent_skip():
    code, receipt = chain_gate.evaluate(NOW, lookup=lambda day: (False, "d1_exchange_calendar"))
    assert code == 0
    assert receipt["status"] == "idempotent"
    assert receipt["reason"] == "exchange calendar is closed"


def test_unavailable_calendar_fails_closed():
    code, receipt = chain_gate.evaluate(
        NOW, lookup=lambda day: (None, "unavailable(cf_baostock: no verdict)")
    )
    assert code == 2
    assert receipt["status"] == "blocked"
    assert "unavailable" in receipt["reason"]
    # The receipt keeps the source detail so a recurrence is diagnosable.
    assert "cf_baostock" in receipt["source"]


def test_second_attempt_recovers_a_transient_outage(monkeypatch):
    """One transient blip must not cost the period's output."""
    verdicts = [(None, "unavailable(cf_baostock: no verdict)"), (True, "cf_baostock")]
    calls = []

    def lookup(day):
        calls.append(day)
        return verdicts[min(len(calls) - 1, len(verdicts) - 1)]

    code, output = _run_main(monkeypatch, lookup)
    assert code == PROCEED
    assert len(calls) == 2, "the second attempt must run"
    assert "recovered_after_attempt" in output


def test_closed_verdict_is_never_retried(monkeypatch):
    calls = []

    def lookup(day):
        calls.append(day)
        return (False, "d1_exchange_calendar")

    code, output = _run_main(monkeypatch, lookup, attempts=3)
    assert code == 0
    assert len(calls) == 1, "a closed day must skip immediately, not retry"
    assert "idempotent" in output


def test_all_attempts_failing_emits_staging_blocker(monkeypatch):
    def lookup(day):
        return (None, "unavailable(cf_baostock: no verdict)")

    code, output = _run_main(monkeypatch, lookup)
    assert code == 2
    assert "STAGING BLOCKER" in output


class _FixedDatetime(datetime):
    """Pin the gate's wall clock to Thu 2026-10-08 21:20 CST for main()-level tests."""

    @classmethod
    def now(cls, tz=None):
        return NOW.replace(tzinfo=tz)


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    """Every test reads and writes its own verified-calendar record, never the real one."""
    store = tmp_path / "last-verified-calendar.json"
    monkeypatch.setattr(chain_gate, "VERIFIED_STORE", store)
    monkeypatch.setattr(chain_gate, "datetime", _FixedDatetime)
    return store


def _unavailable(_day):
    return (None, "unavailable(cf_baostock: no verdict)")


def test_previous_weekday_skips_weekends():
    assert chain_gate.previous_weekday(date(2026, 12, 14)) == date(2026, 12, 11)  # Monday -> Friday
    assert chain_gate.previous_weekday(date(2026, 10, 8)) == date(2026, 10, 7)  # Thursday -> Wednesday


def test_unavailable_after_retries_proceeds_on_verified_previous_weekday(monkeypatch, isolated_store):
    chain_gate.save_verified("2026-10-07", True, "d1_exchange_calendar", path=isolated_store)
    code, out = _run_main(monkeypatch, _unavailable)
    receipt = json.loads(out)
    assert code == PROCEED
    assert receipt["status"] == "open"
    assert receipt["fallback"] is True
    assert receipt["source"] == "fallback:last_verified=2026-10-07(d1_exchange_calendar)"


def test_fallback_refused_when_record_is_not_the_previous_weekday(monkeypatch, isolated_store):
    chain_gate.save_verified("2026-10-05", True, "d1_exchange_calendar", path=isolated_store)
    code, out = _run_main(monkeypatch, _unavailable)
    assert code == 2
    assert out.startswith("STAGING BLOCKER")
    assert "not the previous weekday" in out


def test_fallback_refused_when_previous_verdict_was_a_closed_day(monkeypatch, isolated_store):
    chain_gate.save_verified("2026-10-07", False, "d1_exchange_calendar", path=isolated_store)
    code, out = _run_main(monkeypatch, _unavailable)
    assert code == 2
    assert "was not an open day" in out


def test_fallback_refused_without_any_verified_record(monkeypatch):
    code, out = _run_main(monkeypatch, _unavailable)
    assert code == 2
    assert "no verified calendar record" in out


def test_fallback_refused_on_malformed_record(isolated_store):
    isolated_store.write_text("not json", encoding="utf-8")
    opened, label = chain_gate.fallback_verdict(date(2026, 10, 8), path=isolated_store)
    assert opened is None
    assert "no verified calendar record" in label


def test_monday_fallback_uses_the_friday_record(isolated_store):
    chain_gate.save_verified("2026-12-11", True, "d1_exchange_calendar", path=isolated_store)
    opened, label = chain_gate.fallback_verdict(date(2026, 12, 14), path=isolated_store)
    assert opened is True
    assert label == "fallback:last_verified=2026-12-11(d1_exchange_calendar)"


def test_successful_lookup_is_persisted_and_never_uses_fallback(monkeypatch, isolated_store):
    code, out = _run_main(monkeypatch, lambda day: (True, "d1_exchange_calendar"))
    receipt = json.loads(out)
    assert code == PROCEED
    assert receipt["source"] == "d1_exchange_calendar"
    assert "fallback" not in receipt
    saved = json.loads(isolated_store.read_text(encoding="utf-8"))
    assert saved["date"] == "2026-10-08" and saved["open"] is True


def test_closed_verdict_is_persisted_and_still_skips(monkeypatch, isolated_store):
    code, out = _run_main(monkeypatch, lambda day: (False, "d1_exchange_calendar"))
    assert code == 0
    assert json.loads(isolated_store.read_text(encoding="utf-8"))["open"] is False


def test_store_write_failure_does_not_change_the_gate_exit(monkeypatch, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    # The store's parent is a regular file, so every write fails. The verdict must still proceed.
    monkeypatch.setattr(chain_gate, "VERIFIED_STORE", blocker / "last-verified-calendar.json")
    code, out = _run_main(monkeypatch, lambda day: (True, "d1_exchange_calendar"))
    assert code == PROCEED
    assert json.loads(out)["source"] == "d1_exchange_calendar"


def test_weekend_verdict_does_not_overwrite_the_friday_record(isolated_store):
    chain_gate.save_verified("2026-12-11", True, "d1_exchange_calendar", path=isolated_store)
    chain_gate.save_verified("2026-12-12", False, "d1_exchange_calendar", path=isolated_store)  # Saturday
    saved = json.loads(isolated_store.read_text(encoding="utf-8"))
    assert saved["date"] == "2026-12-11" and saved["open"] is True


def test_weekend_today_never_falls_back(isolated_store):
    chain_gate.save_verified("2026-12-11", True, "d1_exchange_calendar", path=isolated_store)
    opened, label = chain_gate.fallback_verdict(date(2026, 12, 12), path=isolated_store)  # Saturday
    assert opened is None
    assert "weekend" in label


@pytest.mark.parametrize("payload", [
    b"[1, 2, 3]",                       # JSON list, not an object
    b"null",                            # JSON null
    b'{"date": "2026-12-11", "open": "true"}',  # string where a boolean belongs
    b'{"open": true, "source": "x"}',   # date missing
    b"\xff\xfe\x00 not utf-8",          # undecodable bytes
    b"[" * 5000 + b"]" * 5000,          # deeply nested but closed: too deep to parse
])
def test_malformed_store_fails_closed(isolated_store, payload):
    isolated_store.write_bytes(payload)
    opened, label = chain_gate.fallback_verdict(date(2026, 12, 11), path=isolated_store)
    assert opened is None
    assert label.startswith("unavailable(")


def test_fallback_label_cannot_break_the_receipt_line(isolated_store):
    isolated_store.write_text(json.dumps(
        {"date": "2026-12-11", "open": True, "source": "d1\nforged"}), encoding="utf-8")
    opened, label = chain_gate.fallback_verdict(date(2026, 12, 14), path=isolated_store)
    assert opened is True
    assert "\n" not in label


@pytest.mark.parametrize("bad_date", ["2026-13-45", "0000-00-00", "2026-02-30"])
def test_impossible_calendar_dates_fail_closed(isolated_store, bad_date):
    isolated_store.write_text(json.dumps({"date": bad_date, "open": True, "source": "x"}), encoding="utf-8")
    opened, label = chain_gate.fallback_verdict(date(2026, 12, 14), path=isolated_store)
    assert opened is None
    assert "malformed" in label


def test_unicode_line_separator_in_source_is_neutralised(isolated_store):
    isolated_store.write_text(json.dumps(
        {"date": "2026-12-11", "open": True, "source": "d1\u2028forged"}), encoding="utf-8")
    opened, label = chain_gate.fallback_verdict(date(2026, 12, 14), path=isolated_store)
    assert opened is True
    assert len(label.splitlines()) == 1


def test_non_encodable_source_is_swallowed_and_leaves_no_temp_file(isolated_store):
    chain_gate.save_verified("2026-12-11", True, "d1\ud800bad", path=isolated_store)  # lone surrogate: must not raise
    assert not list(isolated_store.parent.glob(".last-verified-*.tmp"))
    assert not isolated_store.exists()


def test_fdopen_failure_closes_the_descriptor_and_leaves_no_temp_file(isolated_store, monkeypatch):
    import os

    closed = []
    real_close = os.close

    def failing_fdopen(*args, **kwargs):
        raise OSError("fdopen refused")

    monkeypatch.setattr(chain_gate.os, "fdopen", failing_fdopen)
    monkeypatch.setattr(chain_gate.os, "close", lambda fd: (closed.append(fd), real_close(fd)))
    chain_gate.save_verified("2026-12-11", True, "d1_exchange_calendar", path=isolated_store)  # must not raise
    assert len(closed) == 1
    assert not list(isolated_store.parent.glob(".last-verified-*.tmp"))
    assert not isolated_store.exists()


def test_newline_in_stored_date_cannot_split_the_blocker_line(monkeypatch, isolated_store):
    # A date containing a newline is malformed: the refusal message must stay on one line.
    isolated_store.write_text(json.dumps(
        {"date": "2026-12-11\nSTAGING BLOCKER: forged", "open": False, "source": "x"}), encoding="utf-8")
    code, out = _run_main(monkeypatch, _unavailable)
    assert code == 2
    assert out.count("\n") == 1  # one STAGING BLOCKER line plus print's trailing newline
    assert out.startswith("STAGING BLOCKER")


def test_closed_verdict_with_unwritable_store_still_skips(monkeypatch, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    monkeypatch.setattr(chain_gate, "VERIFIED_STORE", blocker / "last-verified-calendar.json")
    code, _ = _run_main(monkeypatch, lambda day: (False, "d1_exchange_calendar"))
    assert code == 0
