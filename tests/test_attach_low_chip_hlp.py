import json
import multiprocessing
import os
import signal
import time

import pandas as pd
import pytest

from scripts import attach_low_chip_hlp as module

REAL_FETCH_TENCENT_FRAMES = module.fetch_tencent_frames


@pytest.fixture(autouse=True)
def isolate_hlp_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "SERIES_CACHE", tmp_path / "hlp-series.json")
    monkeypatch.setattr(module, "LOCAL_LOCK", tmp_path / "baostock.lock")
    # 腾讯本地 CYQ 兜底默认返回空集，既有用例仍按 BaoStock 路径断言；
    # 需要验证腾讯兜底的用例自行覆盖本桩。
    monkeypatch.setattr(module, "fetch_tencent_frames", lambda *_args, **_kwargs: {})


class CFClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def klines(self, symbols, start, end, *, fields):
        self.calls.append((symbols, start, end, fields))
        return {symbols[0]: self.rows}


def test_cf_history_is_preferred_and_requests_hlp_fields(monkeypatch):
    client = CFClient([
            {'date': '2026-09-14', 'high': 11, 'low': 9, 'close': 10, 'turn': 1.2, 'tradestatus': '1'},
            {'date': '2026-09-15', 'high': 12, 'low': 10, 'close': 11, 'turn': 1.3, 'tradestatus': '0'},
    ])
    monkeypatch.setattr(module, 'fetch_local_baostock', lambda *_: pytest.fail('local BaoStock called'))

    frame = module.fetch('000001.SZ', '2026-09-01', '2026-09-15', client=client)

    assert frame.to_dict('records') == [
        {'date': '2026-09-14', 'high': 11, 'low': 9, 'close': 10, 'turn': 1.2, 'tradestatus': '1'},
    ]
    assert client.calls == [(
        ['000001.SZ'], '2026-09-01', '2026-09-15',
        ('date', 'high', 'low', 'close', 'turn', 'tradestatus'),
    )]


def test_cf_failure_falls_back_to_local_baostock(monkeypatch):
    class BrokenClient:
        def klines(self, *_args, **_kwargs):
            raise RuntimeError('gateway down')

    expected = pd.DataFrame([{
        'date': '2026-09-14', 'high': 11.0, 'low': 9.0, 'close': 10.0,
        'turn': 1.2, 'tradestatus': '1',
    }])
    monkeypatch.setattr(module, 'fetch_local_baostock', lambda *_: expected)

    result = module.fetch('000001.SZ', '2026-09-01', '2026-09-15', client=BrokenClient())
    pd.testing.assert_frame_equal(result, expected)


def test_cf_batch_fetches_up_to_five_symbols_once(monkeypatch):
    rows = [
        {'date': '2026-09-14', 'high': 11, 'low': 9, 'close': 10, 'turn': 1.2, 'tradestatus': '1'},
    ]
    client = CFClient(rows)
    client.klines = lambda symbols, start, end, *, fields: (
        client.calls.append((symbols, start, end, fields)) or {symbol: rows for symbol in symbols}
    )

    frames = module.fetch_cf_batch(
        ['000001.SZ', '000002.SZ'], '2026-09-01', '2026-09-15', client=client,
    )

    assert set(frames) == {'000001.SZ', '000002.SZ'}
    assert len(client.calls) == 1
    assert client.calls[0][0] == ['000001.SZ', '000002.SZ']


def test_build_batches_cf_requests_and_publishes_complete_coverage(tmp_path, monkeypatch):
    codes = [f'{index:06d}.SZ' for index in range(1, 8)]
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({
        'data_as_of': '2026-09-15', 'intersection': codes,
        'enrichments': {code: {} for code in codes},
    }), encoding='utf-8')
    rows = [
        {'date': f'2026-01-{(index % 28) + 1:02d}', 'high': 11, 'low': 9,
         'close': 10, 'turn': 1, 'tradestatus': '1'}
        for index in range(100)
    ]
    calls = []

    class Client:
        def klines(self, symbols, start, end, *, fields):
            calls.append(list(symbols))
            return {symbol: rows for symbol in symbols}

    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('THS unavailable')))
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_args, **_kwargs: ({}, {}))
    monkeypatch.setattr(module, 'calc', lambda _frame: {'hlp': 1, 'chip_signals': []})
    coverage = module.build_and_publish(target, client=Client())

    assert calls == [codes[:5], codes[5:]]
    assert coverage == {'requested': 7, 'computed': 7, 'failed': 0}


def test_ths_chip_list_builds_daily_profit_series(monkeypatch):
    payload = {
        'status_code': 0,
        'data': {'list': {
            '20260915': {
                'summary': {'close_price': 10, 'average_cost': 9.5},
                'curve_data': {'list': [
                    {'price': 9, 'jeton': 3},
                    {'price': 10, 'jeton': 2},
                    {'price': 11, 'jeton': 5},
                ]},
            },
            '20260916': {
                'summary': {'close_price': 9, 'average_cost': 9.8},
                'curve_data': {'list': [
                    {'price': 9, 'jeton': 1},
                    {'price': 10, 'jeton': 9},
                ]},
            },
        }},
    }

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self): return json.dumps(payload).encode()

    captured = {}
    def opener(request, timeout=20):
        captured['url'] = request.full_url
        captured['timeout'] = timeout
        return Response()

    result = module.fetch_ths_chip_profit_series(
        '600000.SH', '2026-01-01', '2026-09-16', opener=opener,
    )

    assert result == [
        {'date': '2026-09-15', 'profit_ratio': 50.0, 'close': 10.0, 'average_cost': 9.5},
        {'date': '2026-09-16', 'profit_ratio': 10.0, 'close': 9.0, 'average_cost': 9.8},
    ]
    assert 'stock_market=17' in captured['url']
    assert captured['timeout'] == 20


def test_hlp_metrics_can_be_calculated_from_official_ths_profit_series():
    series = [
        {'date': f'2026-01-{(index % 28) + 1:02d}', 'profit_ratio': float(index), 'close': 10, 'average_cost': 9}
        for index in range(1, 101)
    ]
    result = module.calc_profit_series(series)
    assert result['hlp'] == 100.0
    assert result['hlp15'] == 93.0
    assert result['hlp60'] == 70.5
    assert result['hlp100'] == 50.5
    assert result['average_cost'] == 9.0


def test_ths_cache_accumulates_until_100_sessions(tmp_path):
    cache_path = tmp_path / 'series.json'
    cached = [
        {'date': f'2025-{(index // 28) + 1:02d}-{(index % 28) + 1:02d}', 'profit_ratio': 2.0,
         'close': 10.0, 'average_cost': 9.0}
        for index in range(80)
    ]
    fresh = [
        {'date': f'2026-09-{index + 1:02d}', 'profit_ratio': 3.0, 'close': 11.0, 'average_cost': 10.0}
        for index in range(20)
    ]
    module.save_series_cache({'600000.SH': cached}, cache_path)
    loaded = module.load_series_cache(cache_path)
    merged = module.merge_profit_series(loaded['600000.SH'], fresh)
    assert len(merged) == 100
    assert module.calc_profit_series(merged)['hlp100'] == 2.2


def test_stale_ths_series_enters_fallback(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({'data_as_of': '2026-09-17', 'intersection': [code], 'enrichments': {code: {}}}))
    series = [
        {'date': f'2026-{(index // 28) + 1:02d}-{(index % 28) + 1:02d}', 'profit_ratio': 1.0,
         'close': 10.0, 'average_cost': 9.0}
        for index in range(100)
    ]
    series[-1]['date'] = '2026-09-16'
    frame = pd.DataFrame([
        {'date': f'2026-01-{(index % 28) + 1:02d}', 'high': 11, 'low': 9, 'close': 10, 'turn': 1, 'tradestatus': '1'}
        for index in range(100)
    ])
    frame.attrs['source'] = 'local-baostock'
    monkeypatch.setattr(module, 'SERIES_CACHE', tmp_path / 'cache.json')
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_args, **_kwargs: series)
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_args, **_kwargs: ({code: frame}, {}))
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})
    coverage = module.build_and_publish(target)
    assert coverage['computed'] == 1
    assert json.loads(target.read_text())['enrichments'][code]['hlp_metrics']['source'] == 'local-baostock'


def test_empty_ths_fresh_with_full_stale_cache_enters_fallback(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({'data_as_of': '2026-09-17', 'intersection': [code], 'enrichments': {code: {}}}))
    cached = [
        {'date': f'2025-{(index // 28) + 1:02d}-{(index % 28) + 1:02d}', 'profit_ratio': 1.0,
         'close': 10.0, 'average_cost': 9.0}
        for index in range(100)
    ]
    cached[-1]['date'] = '2026-09-16'
    cache_path = tmp_path / 'cache.json'
    module.save_series_cache({code: cached}, cache_path)
    frame = pd.DataFrame([
        {'date': f'2026-01-{(index % 28) + 1:02d}', 'high': 11, 'low': 9, 'close': 10, 'turn': 1, 'tradestatus': '1'}
        for index in range(100)
    ])
    frame.attrs['source'] = 'local-baostock'
    monkeypatch.setattr(module, 'SERIES_CACHE', cache_path)
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_args, **_kwargs: [])
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_args, **_kwargs: ({code: frame}, {}))
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})
    coverage = module.build_and_publish(target)
    assert coverage == {'requested': 1, 'computed': 1, 'failed': 0}
    assert json.loads(target.read_text())['enrichments'][code]['hlp_metrics']['source'] == 'local-baostock'


def test_local_partial_failure_preserves_success_and_cf_only_fetches_missing(monkeypatch):
    codes = ['600000.SH', '000001.SZ']
    good = pd.DataFrame([{'date': '2026-09-17'}])
    good.attrs['source'] = 'local-baostock'
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_args, **_kwargs: ({codes[0]: good}, {codes[1]: 'boom'}))
    calls = []
    class Client:
        def klines(self, symbols, *_args, **_kwargs):
            calls.append(list(symbols))
            return {codes[1]: [{'date': '2026-09-17', 'high': 2, 'low': 1, 'close': 1.5, 'turn': 1, 'tradestatus': '1'}]}
    frames, _errors = module._baostock_fallback(codes, '2026-01-01', '2026-09-17', client=Client())
    assert set(frames) == set(codes)
    assert calls == [[codes[1]]]
    assert frames[codes[0]].attrs['source'] == 'local-baostock'
    assert frames[codes[1]].attrs['source'] == 'cf-baostock'


def test_build_prefers_ths_and_does_not_call_baostock(tmp_path, monkeypatch):
    codes = ['600000.SH', '000001.SZ']
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({
        'data_as_of': '2026-09-16', 'intersection': codes,
        'enrichments': {code: {} for code in codes},
    }), encoding='utf-8')
    series = [
        {'date': f'2026-{(index // 28) + 1:02d}-{(index % 28) + 1:02d}', 'profit_ratio': 1.0,
         'close': 10.0, 'average_cost': 9.0}
        for index in range(100)
    ]
    series[-1]['date'] = '2026-09-16'
    monkeypatch.setattr(module, 'SERIES_CACHE', tmp_path / 'series-cache.json')
    assert not module.SERIES_CACHE.exists()
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda symbol, *_args, **_kwargs: list(series))
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_args, **_kwargs: pytest.fail('local BaoStock called'))
    monkeypatch.setattr(module, 'fetch_cf_batch', lambda *_args, **_kwargs: pytest.fail('CF BaoStock called'))

    coverage = module.build_and_publish(target)
    saved = json.loads(target.read_text())
    assert module.SERIES_CACHE.exists()
    assert set(module.load_series_cache(module.SERIES_CACHE)) == set(codes)

    assert coverage == {'requested': 2, 'computed': 2, 'failed': 0}
    assert saved['hlp_contract']['source'].startswith('同花顺官方 chip-list')
    assert all(saved['enrichments'][code]['hlp_metrics']['hlp100'] == 1.0 for code in codes)


def test_incomplete_hlp_coverage_fails_closed_and_preserves_file(tmp_path):
    original = {
        'data_as_of': '2026-09-15',
        'intersection': ['000001.SZ', '000002.SZ'],
        'enrichments': {
            '000001.SZ': {'hlp_metrics': {'stale': True}},
            '000002.SZ': {'hlp_metrics': {'stale': True}},
        },
    }
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps(original), encoding='utf-8')
    good = pd.DataFrame([
        {'date': f'2026-01-{(index % 28) + 1:02d}', 'high': 11.0, 'low': 9.0,
         'close': 10.0, 'turn': 1.0, 'tradestatus': '1'}
        for index in range(100)
    ])

    with pytest.raises(RuntimeError, match='coverage incomplete'):
        module.build_and_publish(
            target,
            history_loader=lambda symbol, _start, _end: good if symbol == '000001.SZ' else pd.DataFrame(),
        )

    assert json.loads(target.read_text(encoding='utf-8')) == original


def test_short_ths_series_uses_one_local_batch_without_cf_duplicate(tmp_path, monkeypatch):
    codes = ['600000.SH', '000001.SZ']
    target = tmp_path / 'stocks.json'
    original = {'data_as_of': '2026-09-17', 'intersection': codes,
                'enrichments': {code: {} for code in codes}}
    target.write_text(json.dumps(original), encoding='utf-8')
    short = [
        {'date': f'2026-08-{index + 1:02d}', 'profit_ratio': 1.0,
         'close': 10.0, 'average_cost': 9.0}
        for index in range(40)
    ]
    short[-1]['date'] = '2026-09-17'
    frame = pd.DataFrame([{'date': str(index), 'high': 11, 'low': 9, 'close': 10,
                           'turn': 1, 'tradestatus': '1'} for index in range(100)])
    frame.attrs['source'] = 'local-baostock'
    local_calls = []

    monkeypatch.setattr(module, 'SERIES_CACHE', tmp_path / 'cache.json')
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_args, **_kwargs: list(short))
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})
    monkeypatch.setattr(module, 'fetch_cf_batch', lambda *_args, **_kwargs: pytest.fail('duplicate CF path'))

    def local_runner(symbols, _start, _end, *, timeout):
        local_calls.append((list(symbols), timeout))
        return {symbol: frame.copy() for symbol in symbols}, {}

    coverage = module.build_and_publish(target, local_batch_runner=local_runner,
                                        total_budget=30, local_budget=7)

    assert coverage == {'requested': 2, 'computed': 2, 'failed': 0}
    assert local_calls == [(codes, 7)]


def test_ths_stage_budget_cap_sends_remaining_symbols_to_fallback(tmp_path, monkeypatch):
    """同花顺快路径超时后，剩余标的必须直接转本地兜底，不再逐只发请求。

    2026-11-18：chip-list 单次只回最近 40 个交易日，凑不够 100 会话门槛；
    680 只 × 1.35s ≈ 920s 全花在注定失败的请求上，随后本地兜底预算不足，
    整轮发布挂在 build 成功之后。
    """
    codes = ['600000.SH', '000001.SZ', '600519.SH']
    target = tmp_path / 'stocks.json'
    original = {'data_as_of': '2026-09-17', 'intersection': codes,
                'enrichments': {code: {} for code in codes}}
    target.write_text(json.dumps(original), encoding='utf-8')
    short = [{'date': f'2026-08-{index + 1:02d}', 'profit_ratio': 1.0,
              'close': 10.0, 'average_cost': 9.0} for index in range(40)]
    short[-1]['date'] = '2026-09-17'
    frame = pd.DataFrame([{'date': str(index), 'high': 11, 'low': 9, 'close': 10,
                           'turn': 1, 'tradestatus': '1'} for index in range(100)])
    frame.attrs['source'] = 'local-baostock'
    ths_calls = []
    local_calls = []

    def fake_ths(symbol, *_args, **_kwargs):
        ths_calls.append(symbol)
        return list(short)

    # 每读一次时钟推进 10s；把同花顺阶段预算压到 30s，跑完 2 只左右就该停手。
    ticks = iter(range(0, 100000, 10))
    monkeypatch.setattr(module, 'SERIES_CACHE', tmp_path / 'cache.json')
    monkeypatch.setattr(module, 'THS_STAGE_BUDGET_SECONDS', 30)
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', fake_ths)
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})
    monkeypatch.setattr(module, 'fetch_cf_batch', lambda *_a, **_k: {})

    def local_runner(symbols, _start, _end, *, timeout):
        local_calls.append(list(symbols))
        return {symbol: frame.copy() for symbol in symbols}, {}

    coverage = module.build_and_publish(
        target, local_batch_runner=local_runner, total_budget=100000,
        local_budget=7, clock=lambda: next(ticks),
    )

    assert coverage == {'requested': 3, 'computed': 3, 'failed': 0}
    assert 0 < len(ths_calls) < len(codes), '超过阶段预算后不应再请求同花顺'
    assert local_calls and sorted(local_calls[0]) == sorted(codes), '剩余标的全部走本地兜底'


def test_local_stage_timeout_falls_back_to_cf_for_all_missing(monkeypatch):
    codes = ['600000.SH', '000001.SZ']
    rows = [{'date': '2026-09-17', 'high': 2, 'low': 1, 'close': 1.5,
             'turn': 1, 'tradestatus': '1'}]
    calls = []

    def timed_out_local(*_args, **_kwargs):
        raise module.StageTimeout('local-baostock timed out after 3s')

    class Client:
        def klines(self, symbols, *_args, **_kwargs):
            calls.append(list(symbols))
            return {symbol: rows for symbol in symbols}

    frames, errors = module._baostock_fallback(
        codes, '2026-01-01', '2026-09-17', client=Client(),
        local_batch_runner=timed_out_local, local_budget=3,
    )

    assert set(frames) == set(codes)
    assert calls == [codes]
    assert 'timed out after 3s' in errors['local-baostock']


def test_overall_budget_failure_names_stage_and_preserves_formal_data(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    original = {'data_as_of': '2026-09-17', 'intersection': [code],
                'enrichments': {code: {'hlp_metrics': {'stale': True}}}}
    target.write_text(json.dumps(original), encoding='utf-8')
    ticks = iter([0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 1.2])

    monkeypatch.setattr(module, 'SERIES_CACHE', tmp_path / 'cache.json')
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_args, **_kwargs: [])
    fallback = pd.DataFrame([{'date': str(index)} for index in range(100)])

    # 2026-12-29：THS 之后新增腾讯本地 CYQ 兜底阶段，预算首先在它这里耗尽，stage 名应指向该阶段。
    with pytest.raises(module.StageTimeout, match=r'overall budget .* stage=tencent-qfq-cyq'):
        module.build_and_publish(
            target, total_budget=1, local_budget=1,
            clock=lambda: next(ticks),
            local_batch_runner=lambda *_args, **_kwargs: ({code: fallback}, {}),
        )

    assert json.loads(target.read_text(encoding='utf-8')) == original


def test_interruptible_local_batch_terminates_hung_worker():
    started = time.monotonic()

    with pytest.raises(module.StageTimeout, match='local-baostock timed out'):
        module.run_local_batch_interruptible(
            ['600000.SH'], '2026-01-01', '2026-09-17', timeout=0.1,
            worker=lambda *_args: time.sleep(10),
        )

    assert time.monotonic() - started < 2


def test_overall_alarm_during_local_worker_cleans_up_process_and_pipe():
    before = {process.pid for process in multiprocessing.active_children()}
    open_fds_before = len(os.listdir('/proc/self/fd'))
    previous_handler = signal.getsignal(signal.SIGALRM)

    def alarm_handler(_signum, _frame):
        raise module.OverallBudgetTimeout('test overall alarm')

    signal.signal(signal.SIGALRM, alarm_handler)
    signal.setitimer(signal.ITIMER_REAL, 0.1)
    try:
        with pytest.raises(module.OverallBudgetTimeout, match='test overall alarm'):
            module.run_local_batch_interruptible(
                ['600000.SH'], '2026-01-01', '2026-09-17', timeout=10,
                worker=lambda *_args: time.sleep(10),
            )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)

    assert {process.pid for process in multiprocessing.active_children()} == before
    assert len(os.listdir('/proc/self/fd')) == open_fds_before


def test_alarm_during_process_start_defers_delivery_and_cleans_startup_resources(monkeypatch):
    events = []
    initial_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    previous_handler = signal.getsignal(signal.SIGALRM)

    class Connection:
        def __init__(self, name):
            self.name = name
            self.closed = False

        def close(self):
            self.closed = True
            events.append(f'close-{self.name}')

    parent = Connection('parent')
    child = Connection('child')

    class Process:
        pid = None
        alive = False
        closed = False

        def start(self):
            self.pid = 12345
            self.alive = True
            events.append('start')
            signal.raise_signal(signal.SIGALRM)
            events.append('start-returned')

        def is_alive(self):
            return self.alive

        def terminate(self):
            events.append('terminate')
            self.alive = False

        def join(self, _timeout):
            events.append('join')

        def kill(self):
            pytest.fail('terminated fake worker should not need kill')

        def close(self):
            self.closed = True
            events.append('close-process')

    process = Process()

    class Context:
        def Pipe(self, *, duplex):
            assert duplex is False
            return parent, child

        def Process(self, **_kwargs):
            return process

    def alarm_handler(_signum, _frame):
        events.append('alarm')
        raise module.OverallBudgetTimeout('alarm during process.start')

    monkeypatch.setattr(module.multiprocessing, 'get_context', lambda method: Context())
    signal.signal(signal.SIGALRM, alarm_handler)
    try:
        with pytest.raises(module.OverallBudgetTimeout, match='alarm during process.start'):
            module.run_local_batch_interruptible(
                ['600000.SH'], '2026-01-01', '2026-09-17', timeout=10,
            )
    finally:
        signal.signal(signal.SIGALRM, previous_handler)

    assert events[:3] == ['start', 'start-returned', 'close-child']
    assert events[3:] == ['alarm', 'close-parent', 'close-child',
                          'terminate', 'join', 'close-process']
    assert parent.closed and child.closed and process.closed
    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == initial_mask


def test_alarm_after_atomic_replace_reports_publish_success(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({
        'data_as_of': '2026-09-17', 'intersection': [code],
        'enrichments': {code: {'hlp_metrics': {'stale': True}}},
    }), encoding='utf-8')
    frame = pd.DataFrame([{'date': str(index)} for index in range(100)])
    real_replace = os.replace

    def replace_then_alarm(source, destination):
        real_replace(source, destination)
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(module.os, 'replace', replace_then_alarm)
    monkeypatch.setattr(module, 'calc', lambda _frame: {'hlp': 1, 'chip_signals': []})

    coverage = module.build_and_publish(
        target, history_loader=lambda *_args: frame, total_budget=30,
    )

    assert coverage == {'requested': 1, 'computed': 1, 'failed': 0}
    assert json.loads(target.read_text(encoding='utf-8'))['enrichments'][code]['hlp_metrics']['hlp'] == 1


def test_overall_hard_budget_interrupts_hung_ths_and_preserves_file(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    original = {'data_as_of': '2026-09-17', 'intersection': [code],
                'enrichments': {code: {'hlp_metrics': {'stale': True}}}}
    target.write_text(json.dumps(original), encoding='utf-8')
    monkeypatch.setattr(module, 'SERIES_CACHE', tmp_path / 'cache.json')
    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series',
                        lambda *_args, **_kwargs: time.sleep(10))
    started = time.monotonic()

    with pytest.raises(module.StageTimeout, match=r'overall budget .* stage=ths-chip'):
        module.build_and_publish(target, total_budget=0.1)

    assert time.monotonic() - started < 2
    assert json.loads(target.read_text(encoding='utf-8')) == original


def test_local_batch_relogins_once_after_connection_error(monkeypatch):
    import types

    class Result:
        def __init__(self, rows, error_code='0', error_msg=''):
            self._rows = rows
            self._index = 0
            self.error_code = error_code
            self.error_msg = error_msg

        def next(self):
            return self._index < len(self._rows)

        def get_row_data(self):
            row = self._rows[self._index]
            self._index += 1
            return row

    rows = [['2026-12-21', '11', '9', '10', '1.0', '1']] * 3
    calls = {'login': 0, 'logout': 0, 'queries': []}
    state = {'fail_first': True}

    class FakeBs(types.SimpleNamespace):
        @staticmethod
        def set_API_key(_key):
            pass

        @staticmethod
        def login():
            calls['login'] += 1
            return types.SimpleNamespace(error_code='0', error_msg='success')

        @staticmethod
        def logout():
            calls['logout'] += 1

        @staticmethod
        def query_history_k_data_plus(code, fields, **kwargs):
            calls['queries'].append(code)
            if state['fail_first']:
                state['fail_first'] = False
                return Result([], error_code='10002007', error_msg='网络接收错误。')
            return Result(rows)

    monkeypatch.setitem(__import__('sys').modules, 'baostock', FakeBs)

    results, errors = module.fetch_local_batch(
        ['600000.SH', '000001.SZ'], '2026-01-01', '2026-12-21', sleeper=lambda _s: None,
    )

    assert errors == {}
    assert set(results) == {'600000.SH', '000001.SZ'}
    assert calls['login'] == 2
    assert calls['queries'].count('sh.600000') == 2
    assert results['600000.SH'].attrs['source'] == 'local-baostock'


def _fake_baostock_with_failures(monkeypatch, should_fail):
    import sys
    import types

    class Result:
        def __init__(self, rows, error_code='0', error_msg=''):
            self._rows = rows
            self._index = 0
            self.error_code = error_code
            self.error_msg = error_msg

        def next(self):
            return self._index < len(self._rows)

        def get_row_data(self):
            row = self._rows[self._index]
            self._index += 1
            return row

    rows = [['2026-12-21', '11', '9', '10', '1.0', '1']] * 120
    calls = {'login': 0, 'logout': 0, 'queries': []}
    state = {'index': 0}

    class FakeBs(types.SimpleNamespace):
        @staticmethod
        def set_API_key(_key):
            pass

        @staticmethod
        def login():
            calls['login'] += 1
            return types.SimpleNamespace(error_code='0', error_msg='success')

        @staticmethod
        def logout():
            calls['logout'] += 1

        @staticmethod
        def query_history_k_data_plus(code, fields, **kwargs):
            calls['queries'].append(code)
            idx = state['index']
            state['index'] += 1
            if should_fail(idx, code, len(calls['queries'])):
                return Result([], error_code='10002007', error_msg='网络接收错误。')
            return Result(rows)

    monkeypatch.setitem(sys.modules, 'baostock', FakeBs)
    return calls


def test_local_batch_recovers_from_multiple_session_drops(monkeypatch):
    # Drop the session on queries 0, 2 and 4; each symbol retries after a fresh login.
    calls = _fake_baostock_with_failures(monkeypatch, lambda idx, *_: idx in {0, 2, 4})

    sleeps = []
    results, errors = module.fetch_local_batch(
        ['600001.SH', '600002.SH', '600003.SH', '600004.SH'],
        '2026-01-01', '2026-12-21', sleeper=sleeps.append,
    )

    assert errors == {}
    assert len(sleeps) == 3  # rate-limit pacing runs after successful symbols too
    assert set(results) == {'600001.SH', '600002.SH', '600003.SH', '600004.SH'}
    assert calls['login'] == 4  # initial login + 3 reconnects


def test_local_batch_reconnect_attempts_stay_bounded_on_outage(monkeypatch):
    calls = _fake_baostock_with_failures(monkeypatch, lambda *_: True)

    symbols = [f'600{i:03d}.SH' for i in range(30)]
    results, errors = module.fetch_local_batch(
        symbols, '2026-01-01', '2026-12-21', sleeper=lambda _s: None,
    )

    assert results == {}
    assert len(errors) == len(symbols)
    # Login storms are forbidden: total logins must stay well below symbol count.
    assert calls['login'] <= 8


def test_cf_fallback_omits_empty_frames_and_keeps_local_error():
    code = '600500.SH'
    other = '600501.SH'

    def local_runner(symbols, start, end, timeout):
        return ({}, {code: 'RuntimeError: 网络接收错误。', other: 'RuntimeError: 网络接收错误。'})

    class EmptyCFClient:
        def klines(self, symbols, start, end, *, fields):
            return {symbol: [] for symbol in symbols}

    frames, errors = module._baostock_fallback(
        [code, other], '2026-01-01', '2026-12-24',
        client=EmptyCFClient(), local_batch_runner=local_runner,
    )

    assert frames == {}
    assert '网络接收错误' in errors[code]
    assert '网络接收错误' in errors[other]


def test_incomplete_fallback_error_keeps_root_cause_and_bounded_size(tmp_path, monkeypatch):
    codes = [f'600{i:03d}.SH' for i in range(120)]
    target = tmp_path / 'payload.json'
    original = {
        'data_as_of': '2026-12-24',
        'intersection': codes,
        'enrichments': {code: {} for code in codes},
    }
    target.write_text(json.dumps(original), encoding='utf-8')
    original_bytes = target.read_bytes()

    monkeypatch.setattr(
        module, 'fetch_ths_chip_profit_series',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('THS down')),
    )
    monkeypatch.setattr(module.time, 'sleep', lambda _s: None)

    def local_runner(symbols, start, end, timeout):
        return ({}, {s: 'RuntimeError: 网络接收错误。' for s in symbols})

    class EmptyCFClient:
        def klines(self, symbols, start, end, *, fields):
            return {symbol: [] for symbol in symbols}

    monkeypatch.setattr(
        module.CFBaoStockClient, 'from_env',
        classmethod(lambda cls: EmptyCFClient()),
        raising=False,
    )

    with pytest.raises(RuntimeError) as excinfo:
        module._build_and_publish(
            target, local_batch_runner=local_runner, total_budget=600,
        )

    msg = str(excinfo.value)
    assert '网络接收错误' in msg
    assert 'only 0 fallback bars' in msg
    assert '120' in msg  # failed count visible
    assert len(msg) < 1800
    assert target.read_bytes() == original_bytes


def test_local_batch_shared_reconnect_budget_across_symbols(monkeypatch):
    seen = set()

    def fail_first_query_of_each_symbol(_idx, code, _qcount):
        first = code not in seen
        seen.add(code)
        return first

    calls = _fake_baostock_with_failures(monkeypatch, fail_first_query_of_each_symbol)
    symbols = [f'600{i:03d}.SH' for i in range(10)]

    results, errors = module.fetch_local_batch(
        symbols, '2026-01-01', '2026-12-21', sleeper=lambda _s: None,
    )

    # Only the first LOCAL_MAX_RECONNECTS symbols get a fresh-login retry;
    # the remaining symbols record their error without burning extra logins.
    assert len(results) == 5
    assert len(errors) == 5
    assert calls['login'] == 1 + module.LOCAL_MAX_RECONNECTS


def test_failure_summary_bounded_with_long_batch_and_cf_errors(tmp_path, monkeypatch):
    codes = ['600500.SH', '600501.SH']
    target = tmp_path / 'payload.json'
    original = {
        'data_as_of': '2026-12-24',
        'intersection': codes,
        'enrichments': {code: {} for code in codes},
    }
    target.write_text(json.dumps(original), encoding='utf-8')
    original_bytes = target.read_bytes()

    monkeypatch.setattr(
        module, 'fetch_ths_chip_profit_series',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('THS down')),
    )
    monkeypatch.setattr(module.time, 'sleep', lambda _s: None)

    def exploding_local(*_args, **_kwargs):
        raise RuntimeError('E' * 3000)

    class ExplodingCFClient:
        def klines(self, symbols, start, end, *, fields):
            raise RuntimeError('C' * 2500)

    monkeypatch.setattr(
        module.CFBaoStockClient, 'from_env',
        classmethod(lambda cls: ExplodingCFClient()),
        raising=False,
    )

    with pytest.raises(RuntimeError) as excinfo:
        module._build_and_publish(
            target, local_batch_runner=exploding_local, total_budget=600,
        )

    msg = str(excinfo.value)
    assert len(msg) < 1500
    assert 'local-baostock' in msg
    assert '2' in msg
    assert target.read_bytes() == original_bytes


def test_tencent_cyq_fallback_replaces_baostock_when_ths_series_short(tmp_path, monkeypatch):
    """同花顺 chip-list 只回 40 个交易日时，腾讯本地 CYQ 兜底先于 BaoStock。"""
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({
        'data_as_of': '2026-12-29', 'intersection': [code], 'enrichments': {code: {}},
    }), encoding='utf-8')
    short = [
        {'date': f'2026-11-{(index % 28) + 1:02d}', 'profit_ratio': 1.0,
         'close': 10.0, 'average_cost': 9.0}
        for index in range(40)
    ]
    short[-1]['date'] = '2026-12-29'
    frame = pd.DataFrame([
        {'date': f'2026-{index // 28 + 1:02d}-{index % 28 + 1:02d}', 'high': 11.0, 'low': 9.0,
         'close': 10.0, 'turn': 1.0, 'tradestatus': '1'}
        for index in range(100)
    ])
    frame.attrs['source'] = 'tencent-qfq-cyq'
    calls = []

    def fake_tencent(codes, start, end, **kwargs):
        calls.append((list(codes), start, end))
        return {symbol: frame.copy() for symbol in codes}

    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_a, **_k: list(short))
    monkeypatch.setattr(module, 'fetch_tencent_frames', fake_tencent)
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_a, **_k: pytest.fail('BaoStock called'))
    monkeypatch.setattr(module, 'fetch_cf_batch', lambda *_a, **_k: pytest.fail('CF BaoStock called'))

    coverage = module.build_and_publish(target)

    assert coverage == {'requested': 1, 'computed': 1, 'failed': 0}
    assert calls and calls[0][0] == [code]
    payload = json.loads(target.read_text(encoding='utf-8'))
    assert payload['enrichments'][code]['hlp_metrics']['source'] == 'tencent-qfq-cyq'
    assert '腾讯前复权日线本地CYQ' in payload['hlp_contract']['source']


def test_tencent_stage_failure_falls_through_to_baostock(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({
        'data_as_of': '2026-12-29', 'intersection': [code], 'enrichments': {code: {}},
    }), encoding='utf-8')
    frame = pd.DataFrame([
        {'date': f'2026-{index // 28 + 1:02d}-{index % 28 + 1:02d}', 'high': 11.0, 'low': 9.0,
         'close': 10.0, 'turn': 1.0, 'tradestatus': '1'}
        for index in range(100)
    ])
    frame.attrs['source'] = 'local-baostock'

    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_a, **_k: [])
    monkeypatch.setattr(module, 'fetch_tencent_frames',
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError('tencent WAF 501')))
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_a, **_k: ({code: frame}, {}))
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})

    coverage = module.build_and_publish(target)

    assert coverage == {'requested': 1, 'computed': 1, 'failed': 0}
    payload = json.loads(target.read_text(encoding='utf-8'))
    assert payload['enrichments'][code]['hlp_metrics']['source'] == 'local-baostock'
    assert 'tencent WAF 501' in payload['hlp_contract']['errors']['tencent-qfq-cyq']


def _fake_cyq_module(kline_rows, float_shares, *, rate_limited_at=None, timeout_at=None):
    import types
    from scripts import attach_low_chip_hlp as hlp_module

    class TencentRateLimited(RuntimeError):
        pass

    calls = []

    def fake_kline(code, blocked=None, get=None, rate_limited=(), offset=0):
        calls.append(code)
        if timeout_at is not None and len(calls) >= timeout_at:
            raise hlp_module.OverallBudgetTimeout('alarm')
        if rate_limited_at is not None and len(calls) >= rate_limited_at:
            raise TencentRateLimited('tencent WAF HTTP 501')
        return kline_rows.get(code, [])

    def fake_frame(rows, shares, start, end):
        records = [{'date': r[0], 'open': r[1], 'high': r[3], 'low': r[4], 'close': r[2],
                    'turn': min(100.0, r[5] / shares * 100.0), 'tradestatus': '1'} for r in rows]
        return pd.DataFrame(records, columns=('date', 'open', 'high', 'low', 'close', 'turn', 'tradestatus'))

    return types.SimpleNamespace(
        TENCENT_SLEEP=0.0,
        TencentRateLimited=TencentRateLimited,
        bare=lambda code: code.split('.')[0],
        fetch_tencent_float_shares=lambda codes: {c.split('.')[0]: float_shares for c in codes},
        _tencent_kline_rows=fake_kline,
        _tencent_frame=fake_frame,
        _tencent_get=lambda url: b'{}',
    ), calls


def _kline_rows(count, last='2026-12-29'):
    rows = []
    for index in range(count):
        day = f'2026-{(index // 28) + 1:02d}-{(index % 28) + 1:02d}'
        rows.append([day, 10.0, 10.0, 11.0, 9.0, 1000.0])
    rows[-1][0] = last
    return rows


def test_fetch_tencent_frames_tags_source_and_rejects_short_series(monkeypatch):
    import sys

    fake, calls = _fake_cyq_module({'600000': _kline_rows(120), '000001': _kline_rows(40)}, 1e6)
    monkeypatch.setitem(sys.modules, 'cyq_chip_shadow', fake)
    monkeypatch.setattr(module, 'fetch_tencent_frames', REAL_FETCH_TENCENT_FRAMES)
    monkeypatch.setattr(module, '_tencent_kline_rows', fake._tencent_kline_rows)
    errors = {}

    frames = module.fetch_tencent_frames(['600000.SH', '000001.SZ'], '2026-01-01', '2026-12-29', errors=errors)

    assert set(frames) == {'600000.SH'}
    assert frames['600000.SH'].attrs['source'] == 'tencent-qfq-cyq'
    assert errors['000001.SZ'] == 'tencent: only 40 bars'
    assert calls == ['600000', '000001']


def test_fetch_tencent_frames_records_batch_errors(monkeypatch):
    import sys

    fake, _calls = _fake_cyq_module({'600000': _kline_rows(120), '000001': _kline_rows(120)}, 1e6, rate_limited_at=2)
    monkeypatch.setitem(sys.modules, 'cyq_chip_shadow', fake)
    monkeypatch.setattr(module, 'fetch_tencent_frames', REAL_FETCH_TENCENT_FRAMES)
    monkeypatch.setattr(module, '_tencent_kline_rows', fake._tencent_kline_rows)
    errors = {}

    frames = module.fetch_tencent_frames(['600000.SH', '000001.SZ'], '2026-01-01', '2026-12-29', errors=errors)

    assert set(frames) == {'600000.SH'}
    assert 'rate limited' in errors['tencent-qfq-cyq']


def test_fetch_tencent_frames_propagates_budget_timeout(monkeypatch):
    import sys

    fake, _calls = _fake_cyq_module({'600000': _kline_rows(120)}, 1e6, timeout_at=1)
    monkeypatch.setitem(sys.modules, 'cyq_chip_shadow', fake)
    monkeypatch.setattr(module, 'fetch_tencent_frames', REAL_FETCH_TENCENT_FRAMES)
    monkeypatch.setattr(module, '_tencent_kline_rows', fake._tencent_kline_rows)

    with pytest.raises(module.OverallBudgetTimeout):
        module.fetch_tencent_frames(['600000.SH'], '2026-01-01', '2026-12-29')


def test_short_tencent_frame_falls_back_to_baostock(tmp_path, monkeypatch):
    code = '600000.SH'
    target = tmp_path / 'stocks.json'
    target.write_text(json.dumps({
        'data_as_of': '2026-12-29', 'intersection': [code], 'enrichments': {code: {}},
    }), encoding='utf-8')
    frame = pd.DataFrame([
        {'date': f'2026-{index // 28 + 1:02d}-{index % 28 + 1:02d}', 'high': 11.0, 'low': 9.0,
         'close': 10.0, 'turn': 1.0, 'tradestatus': '1'}
        for index in range(100)
    ])
    frame.attrs['source'] = 'local-baostock'
    seen = []

    def short_tencent(codes, start, end, **kwargs):
        seen.append(list(codes))
        return {}

    monkeypatch.setattr(module, 'fetch_ths_chip_profit_series', lambda *_a, **_k: [])
    monkeypatch.setattr(module, 'fetch_tencent_frames', short_tencent)
    monkeypatch.setattr(module, 'fetch_local_batch', lambda *_a, **_k: ({code: frame}, {}))
    monkeypatch.setattr(module, 'calc', lambda df: {'hlp': 1, 'source': df.attrs['source'], 'chip_signals': []})

    coverage = module.build_and_publish(target)

    assert seen == [[code]]
    assert coverage == {'requested': 1, 'computed': 1, 'failed': 0}
    assert json.loads(target.read_text(encoding='utf-8'))['enrichments'][code]['hlp_metrics']['source'] == 'local-baostock'


def test_tencent_kline_fails_over_to_mirror_endpoint(monkeypatch):
    """主站返回 501 时自动切到 proxy.finance.qq.com 镜像，并记住被封端点。"""
    class TencentRateLimited(RuntimeError):
        pass

    calls = []

    def fake_get(url):
        calls.append(url)
        if 'proxy.finance.qq.com' not in url:
            raise TencentRateLimited('tencent WAF HTTP 501')
        return json.dumps({'data': {'sh600000': {'qfqday': [['2026-12-29', '10', '11', '11.5', '9.8', '100']]}}}).encode()

    blocked = set()
    rows = module._tencent_kline_rows('600000', blocked, get=fake_get, rate_limited=TencentRateLimited)

    assert rows and rows[0][0] == '2026-12-29'
    assert blocked == {module.TENCENT_KLINE_ENDPOINTS[0], module.TENCENT_KLINE_ENDPOINTS[1]}
    assert 'proxy.finance.qq.com' in calls[-1]
