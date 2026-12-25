"""Fully mocked process-tree timeout regression tests; never launch the wrapper."""
import importlib.util
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def mod(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "low_chip_iwc_timeout_test", ROOT / "scripts/fetch_low_chip_enrichments.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Both APIs are blocked until a test explicitly supplies its fake.
    def blocked(*args, **kwargs):
        pytest.fail("unexpected subprocess launch")
    monkeypatch.setattr(module.subprocess, "run", blocked)
    monkeypatch.setattr(module.subprocess, "Popen", blocked)
    return module


@pytest.mark.parametrize("term_completes", [False, True])
def test_timeout_terminates_then_kills_entire_group_and_reaps(mod, monkeypatch, term_completes):
    events = []
    expired = subprocess.TimeoutExpired("iwencai-market-query", 25)

    class Process:
        pid = 12345
        returncode = None

        def communicate(self, timeout=None):
            events.append(("communicate", timeout))
            if len([event for event in events if event[0] == "communicate"]) == 1:
                raise expired
            if timeout is not None and not term_completes:
                raise subprocess.TimeoutExpired("iwencai-market-query", timeout)
            self.returncode = -signal.SIGKILL
            return "", ""

    def popen(command, **kwargs):
        assert kwargs["start_new_session"] is True
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.PIPE
        assert kwargs["text"] is True
        return Process()

    # The original implementation must fail safely without spawning anything.
    def old_run(*args, **kwargs):
        raise expired

    monkeypatch.setattr(mod.subprocess, "run", old_run)
    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    monkeypatch.setattr(mod.os, "killpg", lambda pid, sig: events.append(("killpg", pid, sig)))
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        mod.iwc("offline timeout test", timeout=20, attempts=1)
    assert caught.value is expired
    assert events == [
        ("communicate", 25),
        ("killpg", 12345, signal.SIGTERM),
        ("communicate", 1),
        ("killpg", 12345, signal.SIGKILL),
        ("communicate", None),
    ]


@pytest.mark.parametrize("quota", [False, True])
def test_completed_process_preserves_json_and_quota_behavior(mod, monkeypatch, quota):
    calls = []

    def popen(command, **kwargs):
        calls.append((command, kwargs))
        def communicate(timeout=None):
            assert timeout == 25
            return ("额度已用完", "") if quota else ('{"datas": []}', "")
        return SimpleNamespace(args=command, returncode=int(quota), communicate=communicate)

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    if quota:
        with pytest.raises(SystemExit, match="quota exhausted"):
            mod.iwc("offline query", timeout=20)
    else:
        assert mod.iwc("offline query", timeout=20) == {"datas": []}
    assert len(calls) == 1
    assert calls[0][1]["start_new_session"] is True


def test_timeout_tolerates_group_already_exited_and_still_reaps(mod, monkeypatch):
    deadlines = []
    signals = []
    expired = subprocess.TimeoutExpired("iwencai-market-query", 25)

    def communicate(timeout=None):
        deadlines.append(timeout)
        if len(deadlines) == 1:
            raise expired
        return "", ""

    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: SimpleNamespace(
        pid=12345, communicate=communicate
    ))

    def vanished(pid, sig):
        signals.append(sig)
        raise ProcessLookupError

    monkeypatch.setattr(mod.os, "killpg", vanished)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        mod.iwc("offline query", timeout=20, attempts=1)
    assert caught.value is expired
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert deadlines == [25, 1, None]


def test_transient_timeout_retries_and_recovers_on_later_attempt(mod, monkeypatch):
    events = []
    sleeps = []

    class Process:
        def __init__(self, pid, mode):
            self.pid = pid
            self.mode = mode
            self.returncode = None
            self.args = ["iwencai-market-query"]

        def communicate(self, timeout=None):
            events.append((self.pid, "communicate", timeout))
            if self.mode == "timeout" and timeout == 25:
                raise subprocess.TimeoutExpired("iwencai-market-query", 25)
            self.returncode = 0
            return '{"datas": [{"股票代码": "000001"}]}', ""

    procs = [Process(1001, "timeout"), Process(1002, "ok")]
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: procs.pop(0))
    monkeypatch.setattr(mod.os, "killpg", lambda pid, sig: events.append((pid, "killpg", sig)))
    monkeypatch.setattr(mod.time, "sleep", sleeps.append)

    result = mod.iwc("q", timeout=20, attempts=3)

    assert result == {"datas": [{"股票代码": "000001"}]}
    assert sleeps == [5]
    # First timed-out process group was terminated, killed and reaped before retry.
    assert events[:5] == [
        (1001, "communicate", 25),
        (1001, "killpg", signal.SIGTERM),
        (1001, "communicate", 1),
        (1001, "killpg", signal.SIGKILL),
        (1001, "communicate", None),
    ]
    assert (1002, "communicate", 25) in events


def test_repeated_timeouts_reraise_last_timeout_after_all_attempts(mod, monkeypatch):
    expired = [
        subprocess.TimeoutExpired("iwencai-market-query", 25),
        subprocess.TimeoutExpired("iwencai-market-query", 25),
        subprocess.TimeoutExpired("iwencai-market-query", 25),
    ]
    attempts_seen = [0]

    class Process:
        def __init__(self, pid):
            self.pid = pid
            self.returncode = None

        def communicate(self, timeout=None):
            if timeout == 25:
                idx = attempts_seen[0]
                attempts_seen[0] += 1
                raise expired[idx]
            return "", ""

    pids = iter([2001, 2002, 2003])
    sleeps = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: Process(next(pids)))
    monkeypatch.setattr(mod.os, "killpg", lambda *a: None)
    monkeypatch.setattr(mod.time, "sleep", sleeps.append)

    with pytest.raises(subprocess.TimeoutExpired) as caught:
        mod.iwc("q", timeout=20, attempts=3)

    assert caught.value is expired[-1]
    assert attempts_seen[0] == 3
    assert sleeps == [5, 10]
