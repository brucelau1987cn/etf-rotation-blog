#!/usr/bin/env python3
"""Calendar gate for the A-share nightly chain, with a bounded second attempt.

The chain must not lose a whole night to a transient calendar outage. The gate
itself retries each source and the fallback chain is multi-source; this adds a
delayed second attempt at the chain level, still comfortably inside the stage
window (21:20 -> 22:00 content), so one transient failure does not cost the
period's output.

Exit codes (contract consumed by run_a_share_nightly_chain.sh):
  0  = exchange closed            -> idempotent skip
  2  = calendar unavailable       -> STAGING BLOCKER
  10 = proceed with the chain

Only an ``unavailable`` verdict is retried. A definite ``closed`` verdict is
final and returns immediately: retrying it would delay the skip for no reason.

Fallback when the calendar stays unavailable after the bounded attempts: the
gate proceeds only if the most recent *verified* verdict (persisted by earlier
successful lookups) is for the immediately preceding weekday and says the
exchange was open. The receipt then carries ``fallback:last_verified=<date>``
as its source, so the run is visibly not a live calendar verdict. Holidays that
start today are not detectable from that record; the downstream data gate
(cache date must equal the trade date) still blocks any run without today's
quotes, so a misread holiday cannot publish stale data.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_a_share_cron_gate import is_trading_day  # noqa: E402

CN = ZoneInfo("Asia/Shanghai")
PROCEED = 10
VERIFIED_STORE = ROOT / "data/local/calendar/last-verified-calendar.json"
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def previous_weekday(day: date) -> date:
    """The closest weekday strictly before ``day``."""
    previous = day - timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= timedelta(days=1)
    return previous


def save_verified(day: str, opened: bool, source: str, path: Path | None = None) -> None:
    """Persist a weekday calendar verdict.

    Weekend verdicts carry no trading-pattern signal and would overwrite the Friday record
    that a Monday fallback depends on, so they are skipped. A storage failure never blocks
    the gate: the record is written to a unique temporary file, fsynced, then atomically
    replaced, and any OSError is swallowed.
    """
    if date.fromisoformat(day).weekday() >= 5:
        return
    target = Path(path) if path is not None else VERIFIED_STORE
    record = {"date": day, "open": bool(opened), "source": str(source),
              "verified_at": datetime.now(CN).isoformat(timespec="seconds")}
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".last-verified-", suffix=".tmp")
        try:
            handle = os.fdopen(descriptor, "w", encoding="utf-8")
        except OSError:
            os.close(descriptor)
            raise
        with handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except (OSError, ValueError):  # UnicodeEncodeError is a ValueError: a non-encodable source must not escape.
        if temporary is not None:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def fallback_verdict(today: date, path: Path | None = None) -> tuple[bool | None, str]:
    """Verdict from the last verified calendar record, only when it covers the previous weekday.

    Weekends never fall back: the chain is a weekday job and a weekend has no open-day verdict to carry.
    A missing, unreadable, non-UTF-8, deeply nested or wrongly shaped record fails closed.
    """
    if today.weekday() >= 5:
        return None, "unavailable(weekend: no calendar fallback)"
    target = Path(path) if path is not None else VERIFIED_STORE
    try:
        record = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None, "unavailable(no verified calendar record)"
    if not isinstance(record, dict):
        return None, "unavailable(verified calendar record malformed)"
    recorded = record.get("date")
    # Only a real calendar date may reach the messages below, so no stored text can split a receipt line.
    if not isinstance(recorded, str) or not _ISO_DAY.fullmatch(recorded):
        return None, "unavailable(verified calendar record malformed)"
    try:
        date.fromisoformat(recorded)
    except ValueError:
        return None, "unavailable(verified calendar record malformed)"
    if record.get("open") is not True:
        return None, f"unavailable(last verified {recorded} was not an open day)"
    expected = previous_weekday(today).isoformat()
    if recorded != expected:
        return None, f"unavailable(last verified {recorded} is not the previous weekday {expected})"
    # Replace every non-printable character (newlines, U+2028 and other line separators) so the receipt stays on one line.
    source = "".join(ch if ch.isprintable() else " " for ch in str(record.get("source") or "unknown"))
    return True, f"fallback:last_verified={recorded}({source})"


def evaluate(now: datetime, lookup=is_trading_day) -> tuple[int, dict[str, object]]:
    """Return the chain exit code plus the receipt for this attempt."""
    opened, source = lookup(now.date().isoformat())
    if opened is False:
        return 0, {
            "status": "idempotent",
            "reason": "exchange calendar is closed",
            "date": str(now.date()),
            "source": source,
        }
    if opened is None:
        return 2, {
            "status": "blocked",
            "reason": f"exchange calendar unavailable for {now.date()}",
            "date": str(now.date()),
            "source": source,
        }
    return PROCEED, {"status": "open", "date": str(now.date()), "source": source}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--attempts", type=int, default=2, help="calendar attempts before failing closed")
    parser.add_argument("--retry-delay", type=float, default=120.0, help="seconds between attempts")
    args = parser.parse_args()

    attempts = max(1, args.attempts)
    last: tuple[int, dict[str, object]] = (2, {})
    last_day: date | None = None
    for attempt in range(attempts):
        now = datetime.now(CN)
        last_day = now.date()
        # Resolve the lookup at call time so tests can substitute the calendar.
        code, receipt = evaluate(now, lookup=is_trading_day)
        if code != 2:
            save_verified(str(receipt["date"]), code == PROCEED, str(receipt["source"]))
            if attempt and receipt.get("status") == "open":
                receipt["recovered_after_attempt"] = attempt + 1
            print(json.dumps(receipt, ensure_ascii=False))
            return code
        last = (code, receipt)
        if attempt < attempts - 1:
            time.sleep(max(0.0, args.retry_delay))

    _, receipt = last
    # Use the day of the last attempt, not a fresh clock read: the retry delay may cross midnight.
    attempt_day = last_day or datetime.now(CN).date()
    opened, label = fallback_verdict(attempt_day)
    if opened is True:
        fallback_receipt = {
            "status": "open",
            "date": str(attempt_day),
            "source": label,
            "fallback": True,
            "reason": "exchange calendar unavailable after retries; proceeding on the last verified previous-weekday record",
        }
        print(json.dumps(fallback_receipt, ensure_ascii=False))
        return PROCEED
    print(f"STAGING BLOCKER: {receipt.get('reason', 'exchange calendar unavailable')} ({receipt.get('source', 'unknown')}); fallback: {label}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
