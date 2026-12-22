#!/usr/bin/env python3
"""CYQ 筹码分布影子快照 — 本地三角分布推演，与 iWenCai 收盘获利交叉对照。

影子性质：仅写 public/data/cyq-chip-shadow.json，观察本地 CYQ 获利比例与
iWenCai 收盘获利（现有生产追踪页口径）的一致性。不接生产筛选/展示、不改动作/仓位。

数据源：
  - 标的：public/data/low-chip-tracking.json（追踪池，含当前观察池 intersection 超集）
  - OHLC+换手率：观察池交集走 iWenCai 批量查询（每批 ≤20 只，一次查询）；其余及 iWenCai 失败的
    股票走腾讯前复权日线（fqkline qfq），流通股本取自腾讯 quote，逐只限速 0.5 秒，命中 WAF 即停止
  - 对照值：同花顺 chip_list 单日曲线复算收盘获利（sum(jeton<=close)/sum(jeton)），
    与同花顺 App 同源底层（2026-08-13 对 605016 与 App 精确一致）；iWenCai 收盘获利仅作参考列

算法：scripts/reference/a-stock-data/chip_distribution.py 的 chip_distribution()
（三角分布峰值在均价 (high+low+close)/3，换手率衰减 decay=1.0，初始播种为首日全部流通盘）。

运行时：Python 3（numpy/pandas；本地 fallback 还需 baostock）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

try:
    from cf_baostock_client import CFBaoStockClient, MAX_KLINE_SYMBOLS
except ModuleNotFoundError:
    from scripts.cf_baostock_client import CFBaoStockClient, MAX_KLINE_SYMBOLS
try:
    from baostock_socket_guard import install_baostock_socket_guard
except ModuleNotFoundError:
    from scripts.baostock_socket_guard import install_baostock_socket_guard
install_baostock_socket_guard()

sys.path.insert(0, str(ROOT / "scripts" / "reference" / "a-stock-data"))
from chip_distribution import chip_distribution, _bs_code  # noqa: E402

OUT = ROOT / "public" / "data" / "cyq-chip-shadow.json"
TRACKING = ROOT / "public" / "data" / "low-chip-tracking.json"
OBSERVE = ROOT / "public" / "data" / "a-low-chip-stocks.json"
CN_TZ = timezone(timedelta(hours=8))

WINDOW_DAYS = 240          # 回溯自然日，约 115~120 个交易日
DECAY = 1.0                # 换手衰减系数（1.0=真实换手率，标准 CYQ 口径）
SLEEP = 0.3                # 本地 baostock fallback 逐只串行限速
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
TENCENT_KLINE_HOSTS = ("web.ifzq.gtimg.cn", "ifzq.gtimg.cn")
TENCENT_WAF_STATUSES = frozenset({403, 429, 501})
TENCENT_SLEEP = 0.5        # 腾讯前复权日线逐只请求间隔（限流；0.2s 实测触发 WAF）
TENCENT_QUOTE_BATCH = 40   # 单次 quote 请求覆盖的股票数（流通股本）
TENCENT_KLINE_COUNT = 320  # 与线上 chip 接口一致的日线条数
THS_CHIP_URL = "https://dq.10jqka.com.cn/fuyao/chip_shape_stock_selection/stock/v1/chip_list"
THS_MARKET = {"SH": 17, "SZ": 33}
THS_SLEEP = 0.5           # 同花顺 chip_list 为单标的接口，逐只限速
IWENCAI_WRAPPER = Path("/root/.hermes/scripts/iwencai-market-query")
IWENCAI_BATCH = 6          # 单次查询上限：2026-12-22 实测 6 只返回完整日线、8 只起 datas 为空（更早 20 只可行，上限已被上游收紧）
IWENCAI_FIELDS = "开盘价 最高价 最低价 收盘价 换手率"
IWENCAI_DAILY_KEYS = re.compile(r"^(开盘价|最高价|最低价|收盘价|换手率)\[(\d{8})\]$")


class TencentRateLimited(RuntimeError):
    """腾讯 WAF 限流（403/429/501）。命中后立即停止本轮请求，不再尝试其他 host 或股票。"""
KLINE_FIELDS = ("date", "open", "high", "low", "close", "turn", "tradestatus")


def shadow_calendar_gate(trade_date: str, lookup=None) -> dict[str, str]:
    if lookup is None:
        try:
            from check_a_share_cron_gate import is_trading_day
        except ModuleNotFoundError:
            from scripts.check_a_share_cron_gate import is_trading_day
        lookup = is_trading_day
    trading_day, source = lookup(trade_date)
    status = "run" if trading_day is True else "skip" if trading_day is False else "error"
    return {"status": status, "trade_date": trade_date, "calendar_source": source}


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_stale_input(path: Path, *, actual: str, expected: str, generated_at: str) -> int:
    atomic_write_json(path, {
        "version": 1,
        "generated_at": generated_at,
        "status": "stale_input",
        "data_as_of": actual,
        "expected_data_as_of": expected,
        "production_effect": "none",
        "errors": {"data_as_of": f"expected {expected}, got {actual or 'missing'}"},
        "disclaimer": "影子失败已隔离；未接入生产筛选、展示、仓位或交易动作。",
    })
    print(f"CYQ影子 stale_input｜data_as_of={actual or 'missing'} expected={expected}")
    return 2


def load_symbols() -> tuple[dict[str, str], dict[str, float | None], str]:
    """返回 (code→name, code→iWenCai最新收盘获利, data_as_of)。"""
    track = json.loads(TRACKING.read_text(encoding="utf-8")) or {}
    obs = json.loads(OBSERVE.read_text(encoding="utf-8")) or {}
    data_as_of = obs.get("data_as_of") or ""
    stocks = track.get("stocks", {}) or {}

    names: dict[str, str] = {}
    iwencai: dict[str, float | None] = {}
    for code, v in stocks.items():
        names[code] = v.get("name", "")
        daily = v.get("daily") or []
        pr = None
        if daily:
            pr = daily[-1].get("profit_ratio")
        iwencai[code] = float(pr) if pr is not None else None

    # 观察池 intersection 兜底纳入（理论上已在追踪池，防御性补全）
    for code in obs.get("intersection", []) or []:
        names.setdefault(code, code)
        iwencai.setdefault(code, None)

    return names, iwencai, data_as_of


def fetch_local_batch(codes: list[str], start_date: str, end_date: str) -> dict[str, pd.DataFrame]:
    """本地 BaoStock fallback：一次登录，逐只取前复权 OHLC+换手率。"""
    import baostock as bs
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"baostock 登录失败: {lg.error_code} {lg.error_msg}")
    out: dict[str, pd.DataFrame] = {}
    try:
        for code in codes:
            try:
                bscode = _bs_code(bare(code))
                rs = bs.query_history_k_data_plus(
                    bscode, "date,open,high,low,close,turn,tradestatus",
                    start_date=start_date, end_date=end_date,
                    frequency="d", adjustflag="2")  # 2=前复权
                rows = []
                while rs.next():
                    rows.append(rs.get_row_data())
                if not rows:
                    out[code] = pd.DataFrame()
                else:
                    k = pd.DataFrame(rows, columns=rs.fields)
                    for c in ("open", "high", "low", "close", "turn"):
                        k[c] = pd.to_numeric(k[c], errors="coerce")
                    k = k[k["tradestatus"] == "1"]
                    out[code] = k
            except ValueError:
                # _bs_code 拒绝北交所等不支持号段 → 记为空，由主循环标记 skipped
                out[code] = pd.DataFrame()
            time.sleep(SLEEP)
    finally:
        bs.logout()
    return out


def _rows_to_frame(rows: list[dict]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=KLINE_FIELDS)
    if frame.empty:
        return frame
    for column in ("open", "high", "low", "close", "turn"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame[frame["tradestatus"].astype(str) == "1"].reset_index(drop=True)


def _response_frames(payload: dict, codes: list[str]) -> dict[str, pd.DataFrame]:
    if payload.get("adjust") != "qfq" or not isinstance(payload.get("results"), list):
        raise RuntimeError("CF BaoStock qfq response contract is invalid")
    aliases = {code.lower(): code for code in codes}
    aliases.update({
        f"{code.rsplit('.', 1)[1].lower()}.{code.split('.', 1)[0]}": code
        for code in codes if "." in code
    })
    frames: dict[str, pd.DataFrame] = {}
    for item in payload["results"]:
        if not isinstance(item, dict):
            raise RuntimeError("CF BaoStock qfq result is invalid")
        target = aliases.get(str(item.get("symbol") or "").lower())
        rows = item.get("records")
        if target is None or target in frames or not isinstance(rows, list):
            raise RuntimeError("CF BaoStock qfq symbol set is invalid")
        if any(not isinstance(row, dict) for row in rows):
            raise RuntimeError(f"CF BaoStock qfq rows are invalid for {target}")
        frames[target] = _rows_to_frame(rows)
    if set(frames) != set(codes):
        raise RuntimeError("CF BaoStock qfq response is partial")
    return frames


def fetch_cf_batch(
    codes: list[str], start_date: str, end_date: str, *, client: CFBaoStockClient | None = None,
) -> dict[str, pd.DataFrame]:
    """按 CF 单批五只限制读取前复权 OHLC+换手率。"""
    gateway = client or CFBaoStockClient.from_env()
    out: dict[str, pd.DataFrame] = {}
    # BaoStock currently rate-limits repeated TCP logins aggressively. Use one
    # symbol per HTTP request so one transient failure does not discard a
    # successful prefix of a five-symbol batch.
    for offset in range(0, len(codes), 1):
        chunk = codes[offset:offset + 1]
        rows_by_symbol = gateway.klines(chunk, start_date, end_date, fields=KLINE_FIELDS)
        out.update({symbol: _rows_to_frame(rows_by_symbol[symbol]) for symbol in chunk})
    return out


def _tencent_symbol(bare_code: str) -> str:
    if bare_code[:1] == "6":
        return f"sh{bare_code}"
    if bare_code[:1] in ("0", "3"):
        return f"sz{bare_code}"
    raise ValueError(f"tencent does not serve exchange for {bare_code}")


def _tencent_get(url: str, *, timeout: float = 20.0) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in TENCENT_WAF_STATUSES:
            raise TencentRateLimited(f"tencent WAF HTTP {exc.code}") from exc
        raise RuntimeError(f"tencent HTTP {exc.code}") from exc


def fetch_tencent_float_shares(codes: list[str], *, get=_tencent_get) -> dict[str, float]:
    """bare code -> 流通股本（手）。quote 字段 44 为流通市值（亿），按 40 只一批请求。"""
    supported = [bare(code) for code in codes if bare(code)[:1] in ("0", "3", "6")]
    shares: dict[str, float] = {}
    for start in range(0, len(supported), TENCENT_QUOTE_BATCH):
        chunk = supported[start:start + TENCENT_QUOTE_BATCH]
        text = get(TENCENT_QUOTE_URL + ",".join(_tencent_symbol(c) for c in chunk)).decode("gbk", errors="replace")
        for line in text.split(";"):
            key, sep, value = line.partition('="')
            if not sep:
                continue
            parts = value.strip().strip('"').split("~")
            if len(parts) <= 44:
                continue
            try:
                price = float(parts[3])
                float_mv_yi = float(parts[44])
            except ValueError:
                continue
            if price > 0 and float_mv_yi > 0:
                shares[key.strip()[len("v_"):][2:]] = float_mv_yi * 1e8 / price / 100
    return shares


def _tencent_kline_rows(bare_code: str, *, get=_tencent_get) -> list:
    secode = _tencent_symbol(bare_code)
    last_error = "tencent kline empty"
    for host in TENCENT_KLINE_HOSTS:
        url = (f"https://{host}/appstock/app/fqkline/get"
               f"?param={secode},day,,,{TENCENT_KLINE_COUNT},qfq")
        try:
            payload = json.loads(get(url).decode("utf-8"))
        except TencentRateLimited:
            raise
        except (RuntimeError, ValueError) as exc:
            last_error = f"{host}: {type(exc).__name__}: {exc}"
            continue
        rows = (((payload or {}).get("data") or {}).get(secode) or {}).get("qfqday") or []
        if rows:
            return rows
        last_error = f"tencent kline empty on {host}"
    raise RuntimeError(last_error)


def _tencent_frame(rows: list, float_shares: float, start_date: str, end_date: str) -> pd.DataFrame:
    """腾讯日线 [date, open, close, high, low, volume(手)] → KLINE_FIELDS；turn 为 volume/流通股本(%)。"""
    records = []
    for row in rows:
        date_text = str(row[0])
        if not (start_date <= date_text <= end_date):
            continue
        volume = float(row[5])
        records.append({
            "date": date_text,
            "open": float(row[1]),
            "high": float(row[3]),
            "low": float(row[4]),
            "close": float(row[2]),
            "turn": min(100.0, volume / float_shares * 100.0),
            "tradestatus": "1",
        })
    return pd.DataFrame(records, columns=KLINE_FIELDS)


def fetch_tencent_batch(
    codes: list[str],
    start_date: str,
    end_date: str,
    *,
    get=_tencent_get,
    sleep=time.sleep,
) -> dict[str, pd.DataFrame]:
    """腾讯前复权日线 + quote 流通股本；逐只限速，单只失败只标记该只为空。"""
    try:
        shares_by_bare = fetch_tencent_float_shares(codes, get=get)
    except Exception as exc:  # noqa: BLE001
        print(
            f"tencent quote unavailable ({type(exc).__name__}: {exc}); marking {len(codes)} symbols empty",
            file=sys.stderr, flush=True,
        )
        return {code: pd.DataFrame() for code in codes}
    out: dict[str, pd.DataFrame] = {}
    for index, code in enumerate(codes):
        if index:
            sleep(TENCENT_SLEEP)
        key = bare(code)
        try:
            float_shares = shares_by_bare.get(key)
            if not float_shares:
                raise RuntimeError("float shares unavailable")
            rows = _tencent_kline_rows(key, get=get)
            out[code] = _tencent_frame(rows, float_shares, start_date, end_date)
        except TencentRateLimited as exc:
            print(
                f"tencent rate limited at {code} ({exc}); stopping and marking "
                f"remaining {len(codes) - index} symbols empty",
                file=sys.stderr, flush=True,
            )
            out.update({rest: pd.DataFrame() for rest in codes[index:]})
            break
        except Exception as exc:  # noqa: BLE001
            print(
                f"tencent kline unavailable for {code} ({type(exc).__name__}: {exc})",
                file=sys.stderr, flush=True,
            )
            out[code] = pd.DataFrame()
    return out


def _cn_date(iso: str) -> str:
    year, month, day = iso.split("-")
    return f"{int(year)}年{int(month)}月{int(day)}日"


def iwencai_query(codes: list[str], start_date: str, end_date: str) -> str:
    return f"{' '.join(codes)} {_cn_date(start_date)}至{_cn_date(end_date)} 每日 前复权 {IWENCAI_FIELDS}"


def _run_iwencai(query: str, limit: int) -> dict:
    """通过 hub 包装器查询（包装器内部轮换 key）。配额耗尽时返回空 datas，由调用方回退。"""
    proc = subprocess.run(
        [str(IWENCAI_WRAPPER), "-q", query, "--limit", str(limit), "--timeout", "200"],
        capture_output=True, text=True, check=False, timeout=260,
    )
    text = proc.stdout
    start = text.find("{")
    if start < 0:
        raise RuntimeError(f"iwencai returned no JSON (rc={proc.returncode})")
    payload = json.loads(text[start:])
    if not isinstance(payload, dict) or not payload.get("success"):
        raise RuntimeError("iwencai query unsuccessful")
    return payload


def fetch_iwencai_frames(codes: list[str], start_date: str, end_date: str, *, run=_run_iwencai) -> dict[str, pd.DataFrame]:
    """一次查询取一批（≤20 只）前复权逐日 OHLC+换手率。缺失日期的记录直接丢弃。"""
    if not 0 < len(codes) <= IWENCAI_BATCH:
        raise ValueError(f"iwencai batch size must be 1..{IWENCAI_BATCH}, got {len(codes)}")
    payload = run(iwencai_query(codes, start_date, end_date), len(codes))
    if not payload.get("datas"):
        # success=true with no rows is a quota/transport symptom, not "no data": fail loudly
        raise RuntimeError(f"iwencai returned no rows for a {len(codes)}-symbol batch")
    out: dict[str, pd.DataFrame] = {}
    wanted = set(codes)
    for row in payload.get("datas") or []:
        code = str(row.get("股票代码") or "").strip()
        if code not in wanted or code in out:
            continue
        per_date: dict[str, dict[str, float]] = {}
        for key, value in row.items():
            match = IWENCAI_DAILY_KEYS.match(str(key))
            if not match or value is None:
                continue
            iso = f"{match.group(2)[:4]}-{match.group(2)[4:6]}-{match.group(2)[6:]}"
            per_date.setdefault(iso, {})[match.group(1)] = float(value)
        records = []
        for iso in sorted(per_date):
            fields = per_date[iso]
            if iso < start_date or iso > end_date or len(fields) != 5:
                continue
            records.append({
                "date": iso, "open": fields["开盘价"], "high": fields["最高价"],
                "low": fields["最低价"], "close": fields["收盘价"], "turn": fields["换手率"],
                "tradestatus": "1",
            })
        out[code] = pd.DataFrame(records, columns=KLINE_FIELDS)
    return out


def _observation_codes() -> frozenset[str]:
    """观察池交集（a-low-chip-stocks）：这些股票走 iWenCai 批量取数，其余走腾讯限流。"""
    try:
        payload = json.loads(OBSERVE.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return frozenset()
    return frozenset(str(code) for code in payload.get("intersection") or [])


def fetch_hybrid_batch(
    codes: list[str],
    start_date: str,
    end_date: str,
    *,
    observe: frozenset[str] = frozenset(),
    iwencai_run=_run_iwencai,
    get=_tencent_get,
    sleep=time.sleep,
) -> dict[str, pd.DataFrame]:
    """观察池走 iWenCai（每批 ≤20 只，一批一次查询）；其余及 iWenCai 失败的股票走腾讯。"""
    obs = [code for code in codes if code in observe]
    rest = [code for code in codes if code not in observe]
    out: dict[str, pd.DataFrame] = {}

    def fetch_chunk(chunk: list[str]) -> None:
        try:
            frames = fetch_iwencai_frames(chunk, start_date, end_date, run=iwencai_run)
        except Exception as exc:  # noqa: BLE001
            if len(chunk) > 1:
                # iWenCai answers success=true with zero rows for some wide batches
                # (6 symbols with full history returned empty while 3+3 worked), so
                # split the batch before giving up on the provider.
                mid = len(chunk) // 2
                print(
                    f"iwencai batch unavailable ({type(exc).__name__}: {exc}); "
                    f"splitting {len(chunk)} symbols into {mid}+{len(chunk) - mid}",
                    file=sys.stderr, flush=True,
                )
                fetch_chunk(chunk[:mid])
                fetch_chunk(chunk[mid:])
                return
            print(
                f"iwencai batch unavailable ({type(exc).__name__}: {exc}); "
                f"falling back to tencent for {len(chunk)} symbols",
                file=sys.stderr, flush=True,
            )
            rest.extend(chunk)
            return
        # A batch row can carry only part of the window (observed 1, 13, 17 of 18 days);
        # accept only frames that match the batch's full day count, else fall back to Tencent.
        expected_days = max((len(f) for f in frames.values()), default=0)
        for code in chunk:
            frame = frames.get(code)
            if frame is not None and not frame.empty and len(frame) == expected_days:
                out[code] = frame
            else:
                rest.append(code)

    for offset in range(0, len(obs), IWENCAI_BATCH):
        fetch_chunk(obs[offset:offset + IWENCAI_BATCH])
    if rest:
        out.update(fetch_tencent_batch(rest, start_date, end_date, get=get, sleep=sleep))
    return out


def fetch_batch(
    codes: list[str],
    start_date: str,
    end_date: str,
    *,
    client: CFBaoStockClient | None = None,
    local_fetch=fetch_local_batch,
) -> dict[str, pd.DataFrame]:
    """优先读取 CF，按失败批次回退本地 BaoStock。"""
    gateway = client
    gateway_error: Exception | None = None
    if gateway is None:
        try:
            gateway = CFBaoStockClient.from_env()
        except Exception as exc:  # noqa: BLE001
            gateway_error = exc
    out: dict[str, pd.DataFrame] = {}
    failed: list[str] = []
    for offset in range(0, len(codes), 1):
        chunk = codes[offset:offset + 1]
        try:
            if gateway_error is not None:
                raise gateway_error
            if gateway is None:
                raise RuntimeError("CF BaoStock client unavailable")
            out.update(fetch_cf_batch(chunk, start_date, end_date, client=gateway))
        except Exception as exc:  # noqa: BLE001
            print(
                f"CF BaoStock symbol unavailable ({type(exc).__name__}: {exc}); "
                f"deferring local fallback for {chunk[0]}",
                file=sys.stderr,
                flush=True,
            )
            failed.extend(chunk)
    if failed:
        try:
            # One local login for all unresolved symbols; avoid login storms.
            out.update(local_fetch(failed, start_date, end_date))
        except Exception as exc:  # noqa: BLE001
            print(
                f"local BaoStock fallback unavailable ({type(exc).__name__}: {exc}); "
                f"marking {len(failed)} symbols empty",
                file=sys.stderr,
                flush=True,
            )
            out.update({code: pd.DataFrame() for code in failed})
    return out


def _ths_get(url: str, *, timeout: float = 20.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_ths_chip(code: str, trade_date: str, *, get=_ths_get) -> dict:
    """同花顺 chip_list 单日曲线：收盘获利按 sum(jeton<=close)/sum(jeton) 复算。"""
    bare_code, suffix = code.split(".")
    market = THS_MARKET[suffix]
    day = datetime.strptime(trade_date, "%Y-%m-%d").replace(tzinfo=CN_TZ)
    start = int(day.replace(hour=9, minute=30).timestamp() * 1000)
    end = int(day.replace(hour=15, minute=0).timestamp() * 1000)
    url = (f"{THS_CHIP_URL}?chip_type=all&stock_code={bare_code}&stock_market={market}"
           f"&start_date={start}&end_date={end}")
    payload = json.loads(get(url).decode("utf-8"))
    day_data = ((payload.get("data") or {}).get("list") or {}).get(trade_date.replace("-", ""))
    if not day_data:
        raise RuntimeError(f"chip_list 无 {trade_date} 数据")
    summary = day_data["summary"]
    close = float(summary["close_price"])
    curve = day_data["curve_data"]["list"]
    total = sum(float(x["jeton"]) for x in curve)
    if total <= 0:
        raise RuntimeError("chip_list 筹码总量为 0")
    profit = sum(float(x["jeton"]) for x in curve if float(x["price"]) <= close) / total * 100.0
    return {
        "profit_ratio_pct": round(profit, 4),
        "avg_cost": float(summary["average_cost"]),
        "close": close,
        "bins": len(curve),
    }


def bare(code: str) -> str:
    return code.split(".")[0].zfill(6)


def main() -> int:
    names, iwencai, data_as_of = load_symbols()
    now = datetime.now(CN_TZ)
    expected = os.environ.get("LOW_CHIP_TRADE_DATE") or now.date().isoformat()
    calendar_gate = shadow_calendar_gate(expected)
    if calendar_gate["status"] != "run":
        status = "skipped_closed" if calendar_gate["status"] == "skip" else "error"
        atomic_write_json(OUT, {
            "version": 1, "generated_at": now.isoformat(timespec="seconds"),
            "status": status, "data_as_of": data_as_of,
            "expected_data_as_of": expected, "calendar_gate": calendar_gate,
            "production_effect": "none",
        })
        print(json.dumps({"status": status, "calendar_gate": calendar_gate}, ensure_ascii=False))
        return 0 if calendar_gate["status"] == "skip" else 2
    if data_as_of != expected:
        return write_stale_input(
            OUT, actual=data_as_of, expected=expected,
            generated_at=now.isoformat(timespec="seconds"),
        )
    end_date = data_as_of or now.strftime("%Y-%m-%d")
    try:
        start_date = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
    except ValueError:
        start_date = (now - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
        end_date = now.strftime("%Y-%m-%d")

    # Daily scope is the observation intersection only (one iWenCai query per day).
    # The full tracking universe is not refreshed daily: iWenCai batches are unreliable
    # beyond the observation pool, and Tencent is WAF-limited for the rest.
    observe = _observation_codes()
    codes = sorted((code for code in names if code in observe), key=lambda c: bare(c))
    frames = fetch_hybrid_batch(codes, start_date, end_date, observe=observe)

    stocks, errors = [], {}
    computed = matched = ths_unavailable = 0
    for code in codes:
        df = frames.get(code)
        if df is None or df.empty:
            errors[code] = "无前复权 K 线（可能为北交所/上市过短/停牌）"
            continue
        try:
            r = chip_distribution(df, decay=DECAY)
        except Exception as exc:  # noqa: BLE001
            errors[code] = f"{type(exc).__name__}: {exc}"
            continue
        computed += 1
        cyq_pct = round(r["profit_ratio"] * 100.0, 4)
        ths, ths_error = None, None
        try:
            ths = fetch_ths_chip(code, end_date)
        except Exception as exc:  # noqa: BLE001
            ths_error = f"{type(exc).__name__}: {exc}"
            ths_unavailable += 1
        time.sleep(THS_SLEEP)
        diff = None
        if ths is not None:
            diff = round(cyq_pct - ths["profit_ratio_pct"], 4)
            matched += 1
        iwc = iwencai.get(code)
        stocks.append({
            "code": code,
            "name": names.get(code, ""),
            "cyq_profit_ratio_pct": cyq_pct,
            "cyq_avg_cost": round(r["avg_cost"], 4),
            "cyq_cost_90": [round(x, 4) for x in r["cost_90"]],
            "cyq_cost_70": [round(x, 4) for x in r["cost_70"]],
            "cyq_concentration_90_pct": (round(r["concentration_90"] * 100.0, 4)
                                         if r["concentration_90"] is not None else None),
            "cyq_concentration_70_pct": (round(r["concentration_70"] * 100.0, 4)
                                         if r["concentration_70"] is not None else None),
            "cyq_peak_price": round(r["peak_price"], 4),
            "ths_profit_ratio_pct": ths["profit_ratio_pct"] if ths else None,
            "ths_avg_cost": ths["avg_cost"] if ths else None,
            "ths_close": ths["close"] if ths else None,
            "ths_error": ths_error,
            "iwencai_profit_ratio_pct": iwc,
            "diff_pct_points": diff,
            "window_bars": int(len(df)),
        })

    diffs = [s["diff_pct_points"] for s in stocks if s["diff_pct_points"] is not None]
    summary = {
        "total_symbols": len(codes),
        "computed": computed,
        "failed": len(errors),
        "matched_with_ths": matched,
        "ths_unavailable": ths_unavailable,
    }
    if diffs:
        diffs_sorted = sorted(diffs)
        import statistics
        summary.update({
            "diff_mean_points": round(statistics.mean(diffs), 4),
            "diff_median_points": round(statistics.median(diffs), 4),
            "diff_abs_max_points": round(max(abs(x) for x in diffs), 4),
            "diff_within_5pts": sum(1 for x in diffs if abs(x) <= 5),
            "diff_within_10pts": sum(1 for x in diffs if abs(x) <= 10),
        })

    status = "ok"
    if errors:
        status = "degraded"
    if computed == 0:
        status = "error"

    payload = {
        "version": 1,
        "generated_at": now.isoformat(timespec="seconds"),
        "window": {"start": start_date, "end": end_date, "decay": DECAY},
        "status": status,
        "summary": summary,
        "stocks": stocks,
        "errors": errors,
        "disclaimer": "影子快照：本地 CYQ 三角分布推演，与同花顺 chip_list 收盘获利对照，未接入生产筛选/展示。",
    }

    payload["data_as_of"] = data_as_of
    payload["expected_data_as_of"] = expected
    payload["production_effect"] = "none"
    atomic_write_json(OUT, payload)

    s = payload["summary"]
    line = f"CYQ影子 {status}｜标的{s['total_symbols']} 计算{s['computed']} 失败{s['failed']} 对照同花顺{s['matched_with_ths']}"
    if diffs:
        line += (f"｜差值均值{s['diff_mean_points']} 中位{s['diff_median_points']} "
                 f"≤5pt {s['diff_within_5pts']}/{len(diffs)} ≤10pt {s['diff_within_10pts']}/{len(diffs)}")
    print(line + (f"｜异常 {list(errors)[:5]}" if errors else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
