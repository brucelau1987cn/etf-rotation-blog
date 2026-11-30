import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_low_chip_transport import host, offline


@pytest.mark.parametrize('outcome', ['nonzero', 'timeout', 'success'])
@pytest.mark.parametrize('fault', ['mkdir', 'mkstemp', 'fdopen', 'write'])
def test_host_log_io_failure_preserves_producer(tmp_path, monkeypatch, outcome, fault):
    mod = host()
    mod.ROOT = tmp_path / 'io-run'
    mod.ROOT.mkdir()
    mod.RELEASE_RUNS = tmp_path / 'runs'
    stdout = b'BEGIN' + b'x' * 6000 + b'coverage FINAL'
    stderr = b'ERRBEGIN' + b'y' * 6000 + b'ERRFINAL'
    timeout = subprocess.TimeoutExpired('producer', 7, output=stdout, stderr=stderr)
    call = Mock(side_effect=timeout) if outcome == 'timeout' else Mock(
        return_value=subprocess.CompletedProcess([], 9 if outcome == 'nonzero' else 0, stdout, stderr))
    monkeypatch.setattr(mod.subprocess, 'run', call)
    created_fds = []
    real_mkstemp, real_fdopen = mod.tempfile.mkstemp, mod.os.fdopen
    real_mkdir = Path.mkdir

    def mkdir(path, *a, **kw):
        if path.name.endswith('-evidence'):
            raise OSError('injected mkdir')
        return real_mkdir(path, *a, **kw)

    def mkstemp(*a, **kw):
        if fault == 'mkstemp' and kw.get('prefix') == 'stderr-':
            raise OSError('injected mkstemp')
        fd, name = real_mkstemp(*a, **kw)
        created_fds.append(fd)
        return fd, name

    def fdopen(fd, *a, **kw):
        if fault == 'fdopen' and len(created_fds) == 2:
            raise OSError('injected fdopen')
        handle = real_fdopen(fd, *a, **kw)
        if fault == 'write' and len(created_fds) == 2:
            class BrokenWrite:
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    handle.close()
                def write(self, data):
                    handle.write(data[:3])
                    handle.flush()
                    raise OSError('injected write')
            return BrokenWrite()
        return handle

    if fault == 'mkdir':
        monkeypatch.setattr(Path, 'mkdir', mkdir)
    monkeypatch.setattr(mod.tempfile, 'mkstemp', mkstemp)
    monkeypatch.setattr(mod.os, 'fdopen', fdopen)
    with pytest.raises(RuntimeError) as error:
        mod.run([mod.COLLECT_PYTHON, 'scripts/update_low_chip_tracking.py'], timeout=7, binary=True)
    detail = str(error.value)
    assert 'coverage FINAL' in detail and 'ERRFINAL' in detail
    assert 'log persistence failed' in detail and 'injected ' + fault in detail
    if outcome == 'nonzero':
        assert 'failed (9)' in detail
    elif outcome == 'timeout':
        assert 'timed out after 7s' in detail
        assert error.value.__cause__ is timeout
    else:
        assert 'producer succeeded' in detail
    logs = list(mod.RELEASE_RUNS.rglob('*.log'))
    if fault != 'mkdir':
        assert any(p.read_bytes() == stdout for p in logs)
        assert all(str(p.resolve()) in detail for p in logs)
    if fault == 'write':
        assert any(p.read_bytes() == stderr[:3] for p in logs)
    for fd in created_fds:
        with pytest.raises(OSError):
            os.fstat(fd)
