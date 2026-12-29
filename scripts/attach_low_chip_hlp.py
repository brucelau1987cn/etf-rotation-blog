#!/usr/bin/env python3
"""Attach HLP metrics, preferring official THS chip curves."""
from __future__ import annotations

import contextlib
import fcntl
import io
from collections import Counter
import json
import math
import multiprocessing
import os
import random
import signal
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / 'reference' / 'a-stock-data'))
from chip_distribution import chip_distribution
try:
    from cf_baostock_client import CFBaoStockClient
except ModuleNotFoundError:
    from scripts.cf_baostock_client import CFBaoStockClient
try:
    from baostock_socket_guard import install_baostock_socket_guard
except ModuleNotFoundError:
    from scripts.baostock_socket_guard import install_baostock_socket_guard
install_baostock_socket_guard()

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'public/data/a-low-chip-stocks.json'
LOOKBACK_DAYS = 240
THS_LOOKBACK_DAYS = 365
CF_BATCH_SIZE = 5
# 2026-11-18：池子涨到 680 只，且同花顺 chip-list 单次只回最近 40 个交易日
# （拿不到 calc_profit_series 要求的 100 会话），HLP 只能靠本地 BaoStock 逐只
# 单会话兜底（实测 4.23s 取数 + 1.03s 计算 ≈ 5.3s/只 → 680 只约 3600s）。
# 原 2100s 预算在 build 成功之后把整轮发布打挂。这里按 680 只的实测口径放大，
# 父进程超时同步给到 6000s（cron 上限 14400s 仍有余量）。
TOTAL_BUDGET_SECONDS = 5400
LOCAL_BUDGET_SECONDS = 4200
# 同花顺阶段只是"能算就省事"的快路径：一旦超时就直接转本地兜底，避免
# 680 只 × 1.35s ≈ 920s 全部花在注定被 100 会话门槛拒绝的请求上。
THS_STAGE_BUDGET_SECONDS = 300
LOCAL_MAX_RECONNECTS = 5
LOCAL_LOCK = Path('/root/.hermes/state/baostock-local.lock')
SERIES_CACHE = Path('/root/.hermes/state/low-chip-hlp-series.json')
THS_CHIP_URL = 'https://dq.10jqka.com.cn/fuyao/chip_shape_stock_selection/stock/v1/chip_list'
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
_ACTIVE_STAGE = 'idle'


class StageTimeout(RuntimeError):
    """A named HLP stage exhausted its time budget."""


class OverallBudgetTimeout(StageTimeout):
    """The whole HLP run exhausted its hard deadline."""


def _local_worker(connection, worker, symbols, start, end) -> None:
    try:
        connection.send(('ok', worker(symbols, start, end)))
    except BaseException as exc:
        connection.send(('error', f'{type(exc).__name__}: {exc}'))
    finally:
        connection.close()


def run_local_batch_interruptible(symbols: list[str], start: str, end: str, *,
                                  timeout: float, worker=None):
    """Run local BaoStock out of process so socket/lock hangs are killable."""
    worker = worker or fetch_local_batch
    parent = child = process = None
    startup_mask = None
    if threading.current_thread() is threading.main_thread():
        startup_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    try:
        try:
            context = multiprocessing.get_context('fork')
            parent, child = context.Pipe(duplex=False)
            process = context.Process(
                target=_local_worker, args=(child, worker, symbols, start, end)
            )
            process.start()
            child.close()
        finally:
            if startup_mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, startup_mask)

        if not parent.poll(timeout):
            raise StageTimeout(f'local-baostock timed out after {timeout:g}s')
        status, result = parent.recv()
    finally:
        cleanup_mask = None
        if threading.current_thread() is threading.main_thread():
            cleanup_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        try:
            if parent is not None:
                parent.close()
            if child is not None:
                child.close()
            if process is not None and process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(5)
                if process.is_alive():
                    process.kill()
                    process.join(5)
                process.close()
        finally:
            if cleanup_mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, cleanup_mask)
    if status == 'error':
        raise RuntimeError(result)
    return result


def _frame(rows) -> pd.DataFrame:
    columns = ('date', 'high', 'low', 'close', 'turn', 'tradestatus')
    frame = pd.DataFrame(rows, columns=columns)
    if frame.empty:
        return frame
    for column in ('high', 'low', 'close', 'turn'):
        frame[column] = pd.to_numeric(frame[column], errors='coerce')
    return frame[frame.tradestatus.astype(str) == '1'].dropna().reset_index(drop=True)


def _timestamp_ms(day: str) -> int:
    return int(datetime.strptime(day, '%Y-%m-%d').replace(hour=0, minute=0).timestamp() * 1000)


def fetch_ths_chip_profit_series(symbol: str, start: str, end: str, *, opener=urllib.request.urlopen) -> list[dict]:
    code = symbol.split('.')[0]
    market = '17' if symbol.endswith('.SH') else '33'
    url = (
        f'{THS_CHIP_URL}?chip_type=all&stock_code={code}&stock_market={market}'
        f'&start_date={_timestamp_ms(start)}&end_date={_timestamp_ms(end)}'
    )
    request = urllib.request.Request(url, headers=UA)
    with opener(request, timeout=20) as response:
        payload = json.loads(response.read())
    if payload.get('status_code') != 0:
        raise RuntimeError(f'THS chip status={payload.get("status_code")}')
    entries = (payload.get('data') or {}).get('list') or {}
    result = []
    for compact_day in sorted(entries):
        item = entries.get(compact_day) or {}
        summary = item.get('summary') or {}
        curve = (item.get('curve_data') or {}).get('list') or []
        try:
            close = float(summary.get('close_price'))
            average_cost = float(summary.get('average_cost'))
        except (TypeError, ValueError):
            continue
        total = below = 0.0
        for row in curve:
            try:
                price = float(row.get('price'))
                weight = float(row.get('jeton'))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or not math.isfinite(weight) or weight < 0:
                continue
            total += weight
            if price <= close:
                below += weight
        if total <= 0 or not math.isfinite(close) or close <= 0:
            continue
        day = f'{compact_day[:4]}-{compact_day[4:6]}-{compact_day[6:8]}'
        if start <= day <= end:
            result.append({
                'date': day,
                'profit_ratio': round(below / total * 100, 6),
                'close': close,
                'average_cost': average_cost,
            })
    return result


def load_series_cache(path: Path | None = None) -> dict[str, list[dict]]:
    path = path or SERIES_CACHE
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}
    if payload.get('schema_version') != 'low-chip-hlp-series-v1':
        return {}
    return payload.get('symbols') if isinstance(payload.get('symbols'), dict) else {}


def merge_profit_series(cached: list[dict], fresh: list[dict], limit: int = 120) -> list[dict]:
    merged = {}
    for row in [*(cached or []), *(fresh or [])]:
        day = str(row.get('date') or '')
        try:
            profit = float(row.get('profit_ratio'))
            close = float(row.get('close'))
            average_cost = float(row.get('average_cost'))
        except (TypeError, ValueError):
            continue
        if len(day) == 10 and math.isfinite(profit) and 0 <= profit <= 100:
            merged[day] = {'date': day, 'profit_ratio': profit, 'close': close, 'average_cost': average_cost}
    return [merged[day] for day in sorted(merged)][-limit:]


def save_series_cache(cache: dict[str, list[dict]], path: Path | None = None) -> None:
    path = path or SERIES_CACHE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {'schema_version': 'low-chip-hlp-series-v1', 'symbols': cache}
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(',', ':'))
            handle.write('\n'); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def calc_profit_series(rows: list[dict]) -> dict:
    if len(rows) < 100:
        raise RuntimeError(f'only {len(rows)} THS chip sessions')
    values = pd.Series([float(row['profit_ratio']) for row in rows])
    h, h15, h60, h100 = map(float, (values.iloc[-1], values.tail(15).mean(), values.tail(60).mean(), values.tail(100).mean()))
    signals = []
    if h < .3: signals.append('低进')
    if h > 99: signals.append('高抛')
    if h < .3 and h15 < 1: signals.append('大底')
    if h60 < 5: signals.append('全仓底')
    if h100 < 5: signals.append('极品底')
    latest = rows[-1]
    return {
        'hlp': round(h, 4), 'hlp15': round(h15, 4), 'hlp60': round(h60, 4),
        'hlp100': round(h100, 4), 'chip_signals': signals,
        'average_cost': round(float(latest['average_cost']), 4),
        'close': round(float(latest['close']), 4),
        'source': 'ths-chip-list', 'coverage_sessions': len(rows),
    }


def fetch_cf_batch(symbols: list[str], start: str, end: str, *, client=None) -> dict[str, pd.DataFrame]:
    gateway = client or CFBaoStockClient.from_env()
    fields = ('date', 'high', 'low', 'close', 'turn', 'tradestatus')
    rows_by_symbol = gateway.klines(symbols, start, end, fields=fields)
    frames = {symbol: _frame(rows_by_symbol.get(symbol) or []) for symbol in symbols}
    for frame in frames.values():
        frame.attrs['source'] = 'cf-baostock'
    return frames


def fetch_cf_baostock(symbol: str, start: str, end: str, *, client=None) -> pd.DataFrame:
    return fetch_cf_batch([symbol], start, end, client=client)[symbol]


def fetch_local_baostock(symbol: str, start: str, end: str) -> pd.DataFrame:
    frames, _errors = fetch_local_batch([symbol], start, end)
    return frames.get(symbol, pd.DataFrame())


def _connection_lost(message: str) -> bool:
    lowered = message.lower()
    return (
        any(token in message for token in ('网络接收错误', '未登录', "you don't login", 'socket closed by peer'))
        or any(token in lowered for token in ('broken pipe', 'connection reset', 'socket closed'))
    )


def _is_connection_exc(exc: BaseException) -> bool:
    return isinstance(exc, ConnectionError) or _connection_lost(str(exc))


def fetch_local_batch(symbols: list[str], start: str, end: str, *, sleeper=time.sleep) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """One locked BaoStock session; preserve per-symbol successes."""
    import baostock as bs  # type: ignore[import-not-found]

    api_key = os.environ.get('BAOSTOCK_APIKEY', '').strip()
    if api_key:
        # baostock>=0.9.4: a `bs-` key routes the session to the VIP node
        # (vip-api.baostock.com), which is far less loaded than public-api.
        bs.set_API_key(api_key)

    LOCAL_LOCK.parent.mkdir(parents=True, exist_ok=True)
    results: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}

    def query(symbol: str) -> pd.DataFrame:
        code = symbol.split('.')[0]
        market = 'sh' if symbol.endswith('.SH') else 'sz'
        rs = bs.query_history_k_data_plus(
            f'{market}.{code}', 'date,high,low,close,turn,tradestatus',
            start_date=start, end_date=end, frequency='d', adjustflag='2',
        )
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        if rs.error_code != '0':
            raise RuntimeError(rs.error_msg)
        frame = _frame(rows)
        if frame.empty:
            raise RuntimeError('empty history')
        frame.attrs['source'] = 'local-baostock'
        return frame

    with LOCAL_LOCK.open('a+') as handle, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        fcntl.flock(handle, fcntl.LOCK_EX)
        login = bs.login()
        if login.error_code != '0':
            raise RuntimeError(login.error_msg)
        reconnects = 0
        try:
            for index, symbol in enumerate(symbols, 1):
                try:
                    results[symbol] = query(symbol)
                except Exception as exc:
                    err: Exception | None = exc
                    # One reconnect retry per symbol per drop, bounded by a
                    # shared batch-wide reconnect budget. This avoids both the
                    # single-reconnect starvation and a login storm on outage.
                    if _is_connection_exc(err) and reconnects < LOCAL_MAX_RECONNECTS:
                        reconnects += 1
                        with contextlib.suppress(Exception):
                            bs.logout()
                        try:
                            relogin = bs.login()
                        except Exception as login_exc:
                            err = login_exc
                        else:
                            if relogin.error_code != '0':
                                err = RuntimeError(relogin.error_msg)
                            else:
                                try:
                                    results[symbol] = query(symbol)
                                    err = None
                                except Exception as retry_exc:
                                    err = retry_exc
                    if err is not None:
                        results.pop(symbol, None)
                        errors[symbol] = f'{type(err).__name__}: {str(err)[:200]}'
                if index < len(symbols):
                    sleeper(random.uniform(0.35, 0.60))
        finally:
            bs.logout()
            fcntl.flock(handle, fcntl.LOCK_UN)
    return results, errors


def fetch(symbol: str, start: str, end: str, *, client=None) -> pd.DataFrame:
    try:
        frame = fetch_cf_baostock(symbol, start, end, client=client)
    except Exception:
        frame = pd.DataFrame()
    return frame if not frame.empty else fetch_local_baostock(symbol, start, end)


def calc(df: pd.DataFrame) -> dict:
    values = []
    for i in range(len(df)):
        result = chip_distribution(df.iloc[:i + 1], grid_size=300, decay=1.0)
        values.append(float(result['profit_ratio'] * 100))
    series = pd.Series(values)
    h, h15, h60, h100 = map(float, (series.iloc[-1], series.tail(15).mean(), series.tail(60).mean(), series.tail(100).mean()))
    signals = []
    if h < .3: signals.append('低进')
    if h > 99: signals.append('高抛')
    if h < .3 and h15 < 1: signals.append('大底')
    if h60 < 5: signals.append('全仓底')
    if h100 < 5: signals.append('极品底')
    return {'hlp': round(h, 4), 'hlp15': round(h15, 4), 'hlp60': round(h60, 4), 'hlp100': round(h100, 4), 'chip_signals': signals, 'source': str(df.attrs.get('source') or 'baostock-cyq')}


TENCENT_STAGE_BUDGET_SECONDS = 2400
MIN_HLP_SESSIONS = 100
# 腾讯前复权日线入口：主站两处 + proxy.finance.qq.com 镜像（前两处 501 时兜底）。
# 实测 0.5s 间隔约 290 只后主站整体返回 501（本机出口 WAF），镜像仍可用。
TENCENT_KLINE_ENDPOINTS = (
    'web.ifzq.gtimg.cn/appstock/app/fqkline/get',
    'ifzq.gtimg.cn/appstock/app/fqkline/get',
    'proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get',
)
TENCENT_KLINE_COUNT = 320


def _tencent_kline_rows(code: str, blocked: set[str], *, get=None, rate_limited=(), offset: int = 0) -> list:
    """按端点轮转取前复权日线；某端点 WAF 后记入 blocked 并不再尝试。

    轮转起点随标的序号变化，让 300 多只的请求摊到三个入口上，降低单个入口
    触发 WAF 的概率；被封的入口从后续轮转里剔除。
    """
    secode = f'sh{code}' if code[:1] == '6' else f'sz{code}'
    last_error = 'tencent kline unavailable'
    rotated = TENCENT_KLINE_ENDPOINTS[offset % len(TENCENT_KLINE_ENDPOINTS):] + TENCENT_KLINE_ENDPOINTS[:offset % len(TENCENT_KLINE_ENDPOINTS)]
    for endpoint in rotated:
        if endpoint in blocked:
            continue
        url = f'https://{endpoint}?param={secode},day,,,{TENCENT_KLINE_COUNT},qfq'
        try:
            payload = json.loads(get(url).decode('utf-8'))
        except Exception as exc:  # noqa: BLE001
            if rate_limited and isinstance(exc, rate_limited):
                blocked.add(endpoint)
                last_error = f'{endpoint}: {exc}'
                continue
            raise
        rows = (((payload or {}).get('data') or {}).get(secode) or {})
        rows = rows.get('qfqday') or rows.get('day') or []
        if rows:
            return rows
        last_error = f'{endpoint}: empty kline'
    raise RuntimeError(last_error)


def fetch_tencent_frames(codes: list[str], start: str, end: str, *, errors: dict[str, str] | None = None,
                         stage_budget: float = TENCENT_STAGE_BUDGET_SECONDS,
                         sleep=time.sleep, get=None) -> dict[str, pd.DataFrame]:
    """腾讯前复权日线 + 流通股本换手率 → 本地 CYQ 帧（BaoStock 不可用时的兜底源）。

    逐只限速并检查阶段预算；不足 100 会话的帧不接收（交回 BaoStock 兜底），
    超时异常（StageTimeout）一律向上抛，不被单只失败吞掉。
    """
    try:
        from cyq_chip_shadow import (
            TENCENT_SLEEP, TencentRateLimited, _tencent_frame, _tencent_get, bare,
            fetch_tencent_float_shares,
        )
    except ModuleNotFoundError:
        from scripts.cyq_chip_shadow import (
            TENCENT_SLEEP, TencentRateLimited, _tencent_frame, _tencent_get, bare,
            fetch_tencent_float_shares,
        )
    errors = errors if errors is not None else {}
    get = get or _tencent_get
    out: dict[str, pd.DataFrame] = {}
    started = time.monotonic()
    try:
        shares = fetch_tencent_float_shares(list(codes))
    except StageTimeout:
        raise
    except Exception as exc:  # noqa: BLE001
        errors['tencent-qfq-cyq'] = f'quote unavailable: {type(exc).__name__}: {exc}'
        return out
    blocked: set[str] = set()
    for index, symbol in enumerate(codes):
        if time.monotonic() - started > stage_budget:
            errors['tencent-qfq-cyq'] = f'stage budget {stage_budget:g}s exhausted'
            break
        if index:
            sleep(TENCENT_SLEEP)
        code = bare(symbol)
        float_shares = shares.get(code)
        if not float_shares:
            errors[symbol] = 'tencent: float shares unavailable'
            continue
        try:
            rows = _tencent_kline_rows(code, blocked, get=get, rate_limited=TencentRateLimited, offset=index)
            frame = _tencent_frame(rows, float_shares, start, end)
        except StageTimeout:
            raise
        except TencentRateLimited as exc:
            errors['tencent-qfq-cyq'] = f'rate limited: {exc}'
            break
        except Exception as exc:  # noqa: BLE001
            errors[symbol] = f'tencent: {type(exc).__name__}: {exc}'
            if len(blocked) == len(TENCENT_KLINE_ENDPOINTS):
                errors['tencent-qfq-cyq'] = f'all endpoints blocked: {exc}'
                break
            continue
        if frame is None or frame.empty:
            errors[symbol] = 'tencent: empty kline'
            continue
        if len(frame) < MIN_HLP_SESSIONS:
            errors[symbol] = f'tencent: only {len(frame)} bars'
            continue
        frame = frame.copy()
        frame.attrs['source'] = 'tencent-qfq-cyq'
        out[symbol] = frame
    return out


def _non_empty_frames(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    return {k: v for k, v in frames.items() if v is not None and not v.empty}


def _baostock_fallback(codes: list[str], start: str, end: str, *, client=None,
                       local_batch_runner=run_local_batch_interruptible,
                       local_budget: float = LOCAL_BUDGET_SECONDS) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    frames: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    try:
        local_frames, local_errors = local_batch_runner(codes, start, end, timeout=local_budget)
        frames.update(_non_empty_frames(local_frames or {}))
        errors.update(local_errors or {})
    except OverallBudgetTimeout:
        raise
    except Exception as exc:
        errors['local-baostock'] = f'{type(exc).__name__}: {exc}'
    missing = [symbol for symbol in codes if symbol not in frames]
    if missing:
        gateway = client or CFBaoStockClient.from_env()
        for offset in range(0, len(missing), CF_BATCH_SIZE):
            batch = missing[offset:offset + CF_BATCH_SIZE]
            try:
                cf_frames = fetch_cf_batch(batch, start, end, client=gateway)
                # Empty CF placeholder frames must not mask real upstream errors
                # or inflate the local fallback's ready count.
                frames.update(_non_empty_frames(cf_frames))
            except OverallBudgetTimeout:
                raise
            except Exception as exc:
                for symbol in batch:
                    errors[symbol] = f'{type(exc).__name__}: {exc}'
    return frames, errors


def _build_and_publish(path=DATA, history_loader=None, *, client=None,
                       total_budget: float = TOTAL_BUDGET_SECONDS,
                       local_budget: float = LOCAL_BUDGET_SECONDS,
                       local_batch_runner=run_local_batch_interruptible,
                       clock=time.monotonic) -> dict:
    global _ACTIVE_STAGE
    started = clock()
    stage = 'initialize'
    _ACTIVE_STAGE = stage

    def finish_stage(name: str, stage_started: float, detail: str = '') -> None:
        elapsed = clock() - stage_started
        suffix = f' {detail}' if detail else ''
        print(f'[hlp-stage] {name} done elapsed={elapsed:.1f}s total={clock() - started:.1f}s{suffix}', flush=True)

    def require_budget(name: str) -> float:
        elapsed = clock() - started
        remaining = total_budget - elapsed
        if remaining <= 0:
            raise OverallBudgetTimeout(
                f'HLP overall budget {total_budget:g}s exhausted at stage={name} elapsed={elapsed:.1f}s'
            )
        return remaining

    print(f'[hlp] start total_budget={total_budget:g}s local_budget={local_budget:g}s', flush=True)
    original = json.loads(Path(path).read_text(encoding='utf-8'))
    payload = json.loads(json.dumps(original))
    end = payload['data_as_of']
    ths_start = (pd.Timestamp(end) - timedelta(days=THS_LOOKBACK_DAYS)).strftime('%Y-%m-%d')
    bs_start = (pd.Timestamp(end) - timedelta(days=LOOKBACK_DAYS)).strftime('%Y-%m-%d')
    codes = list(payload.get('intersection') or [])
    errors: dict[str, str] = {}
    computed = 0
    enrichments = payload.setdefault('enrichments', {})
    for symbol in codes:
        enrichments.setdefault(symbol, {}).pop('hlp_metrics', None)

    pending: list[str] = []
    ths_series: dict[str, list[dict]] = {}
    series_cache = load_series_cache()
    cache_changed = False
    if history_loader is None:
        stage = 'ths-chip'
        _ACTIVE_STAGE = stage
        stage_started = clock()
        for index, symbol in enumerate(codes, 1):
            require_budget(stage)
            if clock() - stage_started >= THS_STAGE_BUDGET_SECONDS:
                # 同花顺快路径只在"能凑够 100 会话"时才有意义；超时后剩余标的
                # 直接转本地 BaoStock 兜底，别把整轮预算烧在注定失败的请求上。
                errors[symbol] = 'THS stage budget exhausted'
                pending.append(symbol)
                continue
            try:
                fresh = fetch_ths_chip_profit_series(symbol, ths_start, end)
                if not fresh:
                    raise RuntimeError('empty THS chip series')
                if fresh[-1].get('date') != end:
                    raise RuntimeError(f'stale THS chip series: last={fresh[-1].get("date")} expected={end}')
                rows = merge_profit_series(series_cache.get(symbol, []), fresh)
                if rows != series_cache.get(symbol, []):
                    series_cache[symbol] = rows
                    cache_changed = True
                if len(rows) < 100:
                    raise RuntimeError(f'only {len(rows)} THS chip sessions')
                ths_series[symbol] = rows
            except OverallBudgetTimeout:
                raise
            except Exception as exc:
                errors[symbol] = f'THS {type(exc).__name__}: {exc}'
                pending.append(symbol)
            if index % 5 == 0 or index == len(codes):
                print(f'[ths-chip] {index}/{len(codes)} ready={len(ths_series)} fallback={len(pending)}', flush=True)
            if index < len(codes):
                time.sleep(0.12)
        finish_stage(stage, stage_started, f'ready={len(ths_series)} fallback={len(pending)}')
    else:
        pending = list(codes)

    if cache_changed:
        save_series_cache(series_cache)

    fallback_frames: dict[str, pd.DataFrame] = {}
    if pending and history_loader is None:
        # 2026-12-29：BaoStock 双通道（本机黑名单 / CF 网关 502）整体不可用时，
        # 本地 CYQ 兜底改走腾讯前复权日线 + 流通股本换手率；BaoStock 只补腾讯缺口。
        stage = 'tencent-qfq-cyq'
        _ACTIVE_STAGE = stage
        stage_started = clock()
        require_budget(stage)
        try:
            tencent_frames = fetch_tencent_frames(pending, bs_start, end, errors=errors)
        except OverallBudgetTimeout:
            raise
        except Exception as exc:
            tencent_frames = {}
            errors['tencent-qfq-cyq'] = f'{type(exc).__name__}: {exc}'
        fallback_frames.update(tencent_frames)
        pending = [symbol for symbol in pending if symbol not in fallback_frames]
        finish_stage(stage, stage_started, f'ready={len(fallback_frames)}/{len(codes)}')

    if pending:
        stage = 'history-loader' if history_loader is not None else 'local-baostock'
        _ACTIVE_STAGE = stage
        stage_started = clock()
        remaining = require_budget(stage)
        if history_loader is not None:
            for symbol in pending:
                try:
                    fallback_frames[symbol] = history_loader(symbol, bs_start, end)
                except OverallBudgetTimeout:
                    raise
                except Exception as exc:
                    errors[symbol] = f'{type(exc).__name__}: {exc}'
        else:
            fallback_frames, fallback_errors = _baostock_fallback(
                pending, bs_start, end, client=client,
                local_batch_runner=local_batch_runner,
                local_budget=min(local_budget, remaining),
            )
            errors.update(fallback_errors)
        require_budget(stage)
        finish_stage(stage, stage_started, f'ready={len(fallback_frames)}/{len(pending)}')

    stage = 'calculate'
    _ACTIVE_STAGE = stage
    stage_started = clock()
    for symbol in codes:
        require_budget(stage)
        try:
            if symbol in ths_series:
                metrics = calc_profit_series(ths_series[symbol])
            else:
                frame = fallback_frames.get(symbol, pd.DataFrame())
                if len(frame) < 100:
                    prior = errors.get(symbol, '')
                    detail = f'; upstream={prior[:120]}' if prior else ''
                    raise RuntimeError(f'only {len(frame)} fallback bars{detail}')
                metrics = calc(frame)
            enrichments[symbol]['hlp_metrics'] = metrics
            computed += 1
            errors.pop(symbol, None)
        except OverallBudgetTimeout:
            raise
        except Exception as exc:
            errors[symbol] = f'{type(exc).__name__}: {exc}'
    finish_stage(stage, stage_started, f'computed={computed}/{len(codes)}')

    coverage = {'requested': len(codes), 'computed': computed, 'failed': len([key for key in errors if key in codes])}
    payload['hlp_contract'] = {
        'formula': 'HLP=THS closing_profit（同花顺源）/ 本地CYQ收盘获利比例（本地源）; HLP15/60/100=MA(HLP,N)',
        'source': '同花顺官方 chip-list → 腾讯前复权日线本地CYQ → 本地BaoStock单会话 → CF BaoStock补缺',
        'sources': {
            'ths-chip-list': '同花顺官方 chip_list 曲线复算收盘获利（官方口径）',
            'tencent-qfq-cyq': '腾讯前复权日线 + 换手率本地 CYQ 推演（估算口径）',
            'local-baostock': 'BaoStock 前复权日线 + 真实换手率本地 CYQ 推演（估算口径）',
            'cf-baostock': 'CF 边缘 BaoStock 前复权日线本地 CYQ 推演（估算口径）',
        },
        'turn_proxy': 'tencent-qfq-cyq 的换手率 = 成交量 / 当前流通股本 × 100（按最新流通股本折算，非历史时点真实换手率）',
        'window_days': THS_LOOKBACK_DAYS, 'errors': errors, 'coverage': coverage,
    }
    if coverage['failed'] or computed != len(codes):
        code_errors = {k: v for k, v in errors.items() if k in codes}
        non_code_items = sorted((k, v) for k, v in errors.items() if k not in codes)
        buckets = Counter(v.split(';', 1)[0][:60] for v in code_errors.values())
        sample_keys = sorted(code_errors)[:3]
        sample = {k: code_errors[k][:120] for k in sample_keys}
        source_summary = {k[:30]: str(v)[:120] for k, v in non_code_items[:2]}
        raise RuntimeError(
            f'hlp coverage incomplete at stage={stage}: {coverage}; '
            f'failed_codes={len(code_errors)}; '
            f'top_errors={dict(buckets.most_common(3))}; '
            f'sample_errors={sample}; source_errors={source_summary}'
        )
    stage = 'publish'
    _ACTIVE_STAGE = stage
    stage_started = clock()
    require_budget(stage)
    target = Path(path)
    fd, name = tempfile.mkstemp(prefix=f'.{target.name}.', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(',', ':'))
            handle.write('\n'); handle.flush(); os.fsync(handle.fileno())
        if threading.current_thread() is threading.main_thread():
            # Publishing is the final operation. Once entered, commit the fully
            # fsynced candidate and report that committed state as success.
            previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
            try:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, signal.SIG_IGN)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    finish_stage(stage, stage_started, f'coverage={coverage}')
    return coverage


def build_and_publish(path=DATA, history_loader=None, *, client=None,
                      total_budget: float = TOTAL_BUDGET_SECONDS,
                      local_budget: float = LOCAL_BUDGET_SECONDS,
                      local_batch_runner=run_local_batch_interruptible,
                      clock=time.monotonic) -> dict:
    """Build under a process-level deadline that can interrupt blocked I/O."""
    if threading.current_thread() is not threading.main_thread():
        return _build_and_publish(
            path, history_loader, client=client, total_budget=total_budget,
            local_budget=local_budget, local_batch_runner=local_batch_runner, clock=clock,
        )

    previous_handler = signal.getsignal(signal.SIGALRM)

    def deadline_handler(_signum, _frame):
        raise OverallBudgetTimeout(
            f'HLP overall budget {total_budget:g}s exhausted at stage={_ACTIVE_STAGE}'
        )

    signal.signal(signal.SIGALRM, deadline_handler)
    signal.setitimer(signal.ITIMER_REAL, total_budget)
    try:
        return _build_and_publish(
            path, history_loader, client=client, total_budget=total_budget,
            local_budget=local_budget, local_batch_runner=local_batch_runner, clock=clock,
        )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def main() -> int:
    coverage = build_and_publish()
    print(json.dumps({'status': 'ok', **coverage}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
