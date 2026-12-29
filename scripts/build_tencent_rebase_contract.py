#!/usr/bin/env python3
"""Build low-chip-qfq-rebase-v1 contracts from Tencent fqkline evidence.

Tencent fqkline rows carry a per-day corporate-action record (``fh_sh``/``djr``/
``cqr``/``FHcontent``) on the ex-date row, which replaces the BaoStock
``query_adjust_factor`` envelope when the BaoStock account is unavailable.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_low_chip_tracking as U  # noqa: E402

HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"}
CASH_RE = re.compile(r"10派([0-9]+(?:\.[0-9]+)?)元")


def _kline_rows(symbol: str, start: str, adjust: str) -> list[list]:
    code = symbol.split(".")[0]
    ex = "sh" if symbol.endswith(".SH") else "sz"
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
           f"param={ex}{code},day,{start},,640,{adjust}")
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read())
    data = (payload.get("data") or {}).get(f"{ex}{code}") or {}
    rows = data.get("qfqday") if adjust == "qfq" else data.get("day")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"tencent fqkline unavailable for {symbol} ({adjust})")
    return rows


def _per_share_dividend(text: str) -> float:
    match = CASH_RE.search(text or "")
    if not match:
        raise ValueError(f"unsupported corporate action text: {text!r}")
    value = float(match.group(1)) / 10.0
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"invalid dividend: {text!r}")
    return value


def _raw_close_on(symbol: str, day: str) -> float:
    for row in _kline_rows(symbol, day, ""):
        if row[0] == day:
            return float(row[2])
    raise RuntimeError(f"tencent raw close missing for {symbol} on {day}")


def corporate_actions(symbol: str, previous: str, basis: str) -> dict:
    rows = []
    for row in _kline_rows(symbol, previous, "qfq"):
        if len(row) < 7 or not isinstance(row[6], dict):
            continue
        meta = row[6]
        ex_date = str(meta.get("cqr") or "")
        if not ex_date or not (previous <= ex_date <= basis):
            continue
        prev_raw = _raw_close_on(symbol, str(meta.get("djr") or ex_date))
        per_share = _per_share_dividend(str(meta.get("FHcontent") or ""))
        factor = prev_raw / (prev_raw - per_share)
        rows.append({
            "code": ("sh." if symbol.endswith(".SH") else "sz.") + symbol.split(".")[0],
            "dividOperateDate": ex_date,
            "foreAdjustFactor": "1.000000",
            "backAdjustFactor": f"{factor:.6f}",
            "adjustFactor": f"{factor:.6f}",
            "dividend_per_share": f"{per_share:.6f}",
            "prev_close": f"{prev_raw:.3f}",
            "text": str(meta.get("FHcontent") or ""),
        })
    if not rows:
        raise RuntimeError(f"no corporate action found for {symbol} in {previous}..{basis}")
    return {"source": "tencent_dividend", "symbol": symbol, "start": previous,
            "end": basis, "complete": True, "rows": rows}


def build(symbol: str, target_day: str) -> dict:
    existing = U.load_existing()
    rec = (existing.get("stocks") or {}).get(symbol)
    if not rec:
        raise RuntimeError(f"{symbol} not in tracking file")
    stored = rec["daily"]
    first_seen = rec["first_seen"]
    previous = max(row["date"] for row in stored)
    bars = U.tencent_daily(symbol, first_seen, target_day, stored=None)
    incoming = [row for row in U.normalize_daily(bars, first_seen) if row["date"] <= target_day]
    return {
        "schema": "low-chip-qfq-rebase-v1",
        "symbol": symbol,
        "adjustment": "qfq",
        "provider": "Tencent",
        "previous_basis_as_of": previous,
        "basis_as_of": target_day,
        "stored_sha256": U._qfq_digest(stored),
        "prices_sha256": U._qfq_digest(incoming),
        "required_dates": [row["date"] for row in incoming],
        "corporate_actions": corporate_actions(symbol, previous, target_day),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", action="append", required=True)
    parser.add_argument("--target-day", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    payload = {symbol: build(symbol, args.target_day) for symbol in args.symbol}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({k: v["corporate_actions"]["rows"] for k, v in payload.items()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
