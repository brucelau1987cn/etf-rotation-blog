import importlib.util
import os
import socket
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_low_chip_tracking_retry import load_module, Response, valid_payload


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail('live I/O forbidden')
    for owner, name in ((socket, 'getaddrinfo'), (socket.socket, 'connect'),
                        (subprocess, 'run'), (subprocess, 'Popen')):
        monkeypatch.setattr(owner, name, forbidden)
    monkeypatch.delenv('LOW_CHIP_TRACKING_TENCENT_PROXY', raising=False)


def test_proxy_selected(monkeypatch):
    mod = load_module()
    monkeypatch.setenv('LOW_CHIP_TRACKING_TENCENT_PROXY', 'http://127.0.0.1:8899')
    proxy = Mock(open=Mock(return_value=Response(valid_payload())))
    build = Mock(return_value=proxy)
    monkeypatch.setattr(mod.urllib.request, 'build_opener', build)
    monkeypatch.setattr(mod.urllib.request, 'urlopen', Mock(side_effect=AssertionError('direct')))
    assert mod.tencent_daily('000012.SZ', '2026-08-19', '2026-08-20')[-1]['close'] == 3.75
    assert build.call_args.args[0].proxies == {'https': 'http://127.0.0.1:8899'}
    assert 'param=sz000012,day,2026-08-19,,640,qfq' in proxy.open.call_args.args[0].full_url


@pytest.mark.parametrize('value', ['', 'http://localhost:8899', 'http://127.0.0.1:8899/', 'https://127.0.0.1:8899', 'http://evil:8899'])
def test_invalid_proxy_rejected(monkeypatch, value):
    mod = load_module()
    monkeypatch.setenv('LOW_CHIP_TRACKING_TENCENT_PROXY', value)
    monkeypatch.setattr(mod.urllib.request, 'urlopen', Mock(side_effect=AssertionError('direct')))
    with pytest.raises(ValueError, match='LOW_CHIP_TRACKING_TENCENT_PROXY'):
        mod.tencent_daily('000012.SZ', '2026-08-19', '2026-08-20')


def test_injected_opener_priority(monkeypatch):
    mod = load_module()
    monkeypatch.setenv('LOW_CHIP_TRACKING_TENCENT_PROXY', 'invalid')
    assert mod.tencent_daily('000012.SZ', '2026-08-19', '2026-08-20',
                            opener=lambda *a, **k: Response(valid_payload()))


def test_default_stays_direct(monkeypatch):
    mod = load_module()
    direct = Mock(return_value=Response(valid_payload()))
    monkeypatch.setattr(mod.urllib.request, 'urlopen', direct)
    assert mod.tencent_daily('000012.SZ', '2026-08-19', '2026-08-20')
    assert direct.call_count == 1


def test_proxy_failure_has_no_direct_fallback(monkeypatch):
    mod = load_module()
    monkeypatch.setenv('LOW_CHIP_TRACKING_TENCENT_PROXY', 'http://127.0.0.1:8899')
    proxy = Mock(open=Mock(side_effect=TimeoutError('proxy down')))
    monkeypatch.setattr(mod.urllib.request, 'build_opener', Mock(return_value=proxy))
    monkeypatch.setattr(mod.urllib.request, 'urlopen', Mock(side_effect=AssertionError('direct')))
    with pytest.raises(RuntimeError, match='proxy down'):
        mod.tencent_daily('000012.SZ', '2026-08-19', '2026-08-20', sleeper=lambda _: None)
    assert proxy.open.call_count == 8


def test_proxy_retains_strict_qfq_conflict(monkeypatch):
    mod = load_module()
    monkeypatch.setenv('LOW_CHIP_TRACKING_TENCENT_PROXY', 'http://127.0.0.1:8899')
    proxy = Mock(open=Mock(return_value=Response(valid_payload())))
    monkeypatch.setattr(mod.urllib.request, 'build_opener', Mock(return_value=proxy))
    with pytest.raises(RuntimeError, match=r'incompatible with stored bars \((uniform|mixed|no overlapping)') as exc:
        mod.tencent_daily('000012.SZ', '2026-08-19', '2026-08-20', stored=[{'date': '2026-08-19', 'close': 99}])
    # The rejection must say how the two series differ, so triage needs no rerun.
    assert 'overlapping day' in str(exc.value)


def host():
    candidate = os.environ.get('LOW_CHIP_RELEASE_TEST_SCRIPT')
    if candidate is None:
        pytest.skip('host candidate test requires LOW_CHIP_RELEASE_TEST_SCRIPT')
    path = Path(candidate)
    spec = importlib.util.spec_from_file_location('host_transport_candidate', path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize('inherited', ['http://127.0.0.1:8899', 'invalid'])
def test_host_env_scope_with_inherited_value(tmp_path, monkeypatch, inherited):
    mod = host()
    mod.ROOT = tmp_path / 'env-run'
    mod.ROOT.mkdir()
    mod.RELEASE_RUNS = tmp_path / 'runs'
    monkeypatch.setenv('LOW_CHIP_TRACKING_TENCENT_PROXY', inherited)
    monkeypatch.setenv('HTTPS_PROXY', 'existing')
    call = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
    monkeypatch.setattr(mod.subprocess, 'run', call)
    for args in (['python', 'scripts/other.py'], ['echo', 'scripts/update_low_chip_tracking.py']):
        mod.run(args)
        env = call.call_args.kwargs['env']
        assert 'LOW_CHIP_TRACKING_TENCENT_PROXY' not in env
        assert env['HTTPS_PROXY'] == 'existing'
    mod.run([mod.COLLECT_PYTHON, 'scripts/update_low_chip_tracking.py'])
    assert call.call_args.kwargs['env']['LOW_CHIP_TRACKING_TENCENT_PROXY'] == 'http://127.0.0.1:8899'
    assert os.environ['LOW_CHIP_TRACKING_TENCENT_PROXY'] == inherited


def test_host_producer_env_and_full_logs(tmp_path, monkeypatch):
    mod = host()
    mod.ROOT = tmp_path / 'run-example'
    mod.ROOT.mkdir()
    mod.RELEASE_RUNS = tmp_path / 'runs'
    monkeypatch.setenv('HTTPS_PROXY', 'existing')
    output = 'START\n' + 'x' * 12000 + '\ncoverage missing FINAL'
    stderr = 'ERRBEGIN\n' + 'y' * 12000 + '\nFINALERR'
    call = Mock(return_value=subprocess.CompletedProcess([], 1, output, stderr))
    monkeypatch.setattr(mod.subprocess, 'run', call)
    with pytest.raises(RuntimeError) as error:
        mod.run([mod.COLLECT_PYTHON, 'scripts/update_low_chip_tracking.py'])
    env = call.call_args.kwargs['env']
    assert env['LOW_CHIP_TRACKING_TENCENT_PROXY'] == 'http://127.0.0.1:8899'
    assert env['HTTPS_PROXY'] == 'existing'
    logs = list(mod.RELEASE_RUNS.rglob('*.log'))
    assert len(logs) == 2
    assert {p.read_text() for p in logs} == {output, stderr}
    for path in logs:
        assert path.stat().st_mode & 0o777 == 0o600
        assert str(path.resolve()) in str(error.value)
        assert mod.ROOT not in path.parents
    assert 'coverage missing FINAL' in str(error.value)
    assert 'FINALERR' in str(error.value)
    assert not list(mod.ROOT.iterdir())
    monkeypatch.delenv('LOW_CHIP_TRACKING_TENCENT_PROXY', raising=False)
    call.return_value = subprocess.CompletedProcess([], 0, '', '')
    mod.run(['python', 'scripts/other.py'])
    assert 'LOW_CHIP_TRACKING_TENCENT_PROXY' not in call.call_args.kwargs['env']
    assert len(list(mod.RELEASE_RUNS.rglob('*.log'))) == 2


def test_host_timeout_preserves_partial_logs(tmp_path, monkeypatch):
    mod = host()
    mod.ROOT = tmp_path / 'timeout-run'
    mod.ROOT.mkdir()
    mod.RELEASE_RUNS = tmp_path / 'runs'
    call = Mock(side_effect=subprocess.TimeoutExpired('producer', 10,
                output=b'BEGIN' + b'x' * 6000 + b'coverage TIMEOUT', stderr=b'ERR'))
    monkeypatch.setattr(mod.subprocess, 'run', call)
    with pytest.raises(RuntimeError, match='coverage TIMEOUT') as error:
        mod.run([mod.COLLECT_PYTHON, 'scripts/update_low_chip_tracking.py'])
    logs = list(mod.RELEASE_RUNS.rglob('*.log'))
    assert len(logs) == 2
    assert {p.read_bytes() for p in logs} == {call.side_effect.output, b'ERR'}
    assert all(str(p.resolve()) in str(error.value) for p in logs)


def test_host_success_binary_logs_and_exact_scope(tmp_path, monkeypatch):
    mod = host()
    mod.ROOT = tmp_path / 'success-run'
    mod.ROOT.mkdir()
    mod.RELEASE_RUNS = tmp_path / 'runs'
    call = Mock(return_value=subprocess.CompletedProcess([], 0, b'full\xffstdout', b'stderr'))
    monkeypatch.setattr(mod.subprocess, 'run', call)
    result = mod.run([mod.COLLECT_PYTHON, 'scripts/update_low_chip_tracking.py'], binary=True)
    assert result.stdout == b'full\xffstdout'
    logs = list(mod.RELEASE_RUNS.rglob('*.log'))
    assert {p.read_bytes() for p in logs} == {b'full\xffstdout', b'stderr'}
    for args in (['echo', 'scripts/update_low_chip_tracking.py'],
                 [mod.COLLECT_PYTHON, 'scripts/other.py'],
                 ['git', 'show', 'scripts/update_low_chip_tracking.py']):
        mod.run(args)
        assert 'LOW_CHIP_TRACKING_TENCENT_PROXY' not in call.call_args.kwargs['env']
    assert len(list(mod.RELEASE_RUNS.rglob('*.log'))) == 2
