"""CI must collect repository tests without importing host-only cron files."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_test_support import local_script_available, require_local_script, requires_local_script

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("ci", ["true", "TRUE", "false", ""])
def test_local_script_boundary_uses_ci_and_file_readability(monkeypatch, tmp_path, ci):
    path = tmp_path / "wrapper.py"
    path.write_text("# fixture\n", encoding="utf-8")
    monkeypatch.setenv("CI", ci)
    expected = ci.lower() != "true"
    assert local_script_available(path) is expected
    marker = requires_local_script(path)
    assert marker.name == "skipif"
    assert marker.args == (not expected,)
    if expected:
        require_local_script(path)
    else:
        with pytest.raises(pytest.skip.Exception):
            require_local_script(path)


def test_missing_host_script_is_explicitly_skipped(monkeypatch, tmp_path):
    monkeypatch.delenv("CI", raising=False)
    path = tmp_path / "missing.py"
    assert local_script_available(path) is False
    assert requires_local_script(path).args == (True,)
    with pytest.raises(pytest.skip.Exception, match="readable local script"):
        require_local_script(path)


def test_unreadable_host_script_is_explicitly_skipped(monkeypatch, tmp_path):
    monkeypatch.delenv("CI", raising=False)
    path = tmp_path / "unreadable.py"
    path.write_text("# fixture\n", encoding="utf-8")
    monkeypatch.setattr(os, "access", lambda candidate, mode: False)
    assert local_script_available(path) is False
    assert requires_local_script(path).args == (True,)
    with pytest.raises(pytest.skip.Exception):
        require_local_script(path)


def test_low_chip_ci_collection_keeps_repository_contracts(tmp_path):
    # Hosted runners cannot stat /root; root-run local CI needs the same boundary.
    (tmp_path / "deny_host_stats.py").write_text(
        "from pathlib import Path\n"
        "original = Path.exists\n"
        "def exists(path):\n"
        "    if str(path).startswith(('/root/.hermes/scripts/', '/root/.hermes/skills/')):\n"
        "        raise PermissionError(str(path))\n"
        "    return original(path)\n"
        "Path.exists = exists\n",
        encoding="utf-8",
    )
    env = {**os.environ, "CI": "true", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(
        [str(Path(sys.executable).absolute()), "-m", "pytest", "--collect-only", "-q",
         "-p", "deny_host_stats", "tests/test_low_chip_release_isolation.py",
         "tests/test_low_chip_resume_release.py",
         "tests/test_low_chip_tracking_release_isolation.py",
         "tests/test_low_chip_suspension_schema.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_target_snapshot_contract_blocks_missing_wrong_day_or_fake_full_coverage" not in result.stdout
    assert "tests/test_low_chip_suspension_schema.py::" in result.stdout


def test_ci_collects_without_host_cron_scripts():
    env = {**os.environ, "CI": "true", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "tests/test_precious_release_pipeline.py",
         "tests/test_a_share_nightly_precheck.py",
         "tests/test_shadow_dirty_files.py",
         "tests/test_hermes_scripts_executable.py",
         "tests/test_a_share_nightly_publish_gate.py",
         "tests/test_a_share_nightly_stage_shadow.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_builds_candidate_worktree_before_push" not in result.stdout
    assert "test_precheck_accepts_partial_qfq" not in result.stdout
    assert "test_shadow_dirty_files_is_canonical_set" in result.stdout
    assert "test_guard_detects_a_missing_execute_bit" in result.stdout


def test_mixed_host_modules_keep_repository_tests_offline(tmp_path):
    (tmp_path / "deny_host_io.py").write_text(
        "import os, sys\n"
        "def deny(event, args):\n"
        "    if event == 'open' and isinstance(args[0], (str, bytes)):\n"
        "        path = os.fsdecode(args[0])\n"
        "        if path.startswith(('/root/.hermes/scripts/', '/root/.hermes/skills/')) or path == '/root/.hermes/cache/scratch/dragon-test.json':\n"
        "            raise AssertionError('host file I/O: ' + path)\n"
        "sys.addaudithook(deny)\n",
        encoding="utf-8",
    )
    env = {**os.environ, "CI": "true", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(
        [str(Path(sys.executable).absolute()), "-m", "pytest", "-q", "-W", "ignore",
         "-p", "deny_host_io", "tests/test_low_chip_core_only.py",
         "tests/test_low_chip_tracking_retry.py", "tests/test_research_dragon_parameters.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert " failed" not in result.stdout
    counted = re.search(r"(\d+) passed", result.stdout)
    assert counted, result.stdout
    # Collection runs offline: every test that exists must still run here, so the
    # floor guards against silent deselection while allowing new cases to land.
    assert int(counted.group(1)) >= 114 and "34 skipped" in result.stdout
