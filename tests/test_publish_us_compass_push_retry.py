"""Push retry for the weekly US Compass research publisher.

The report commits locally then pushes HEAD:main. Any other publisher landing a
commit in between makes that push non-fast-forward, which stalled 2026-W49 after
the commit was already made. These tests pin the retry contract: one rebase, only
on a clean tree, abort on conflict, and surface the original error otherwise.
"""
from __future__ import annotations

import subprocess

import pytest

from scripts import publish_us_compass_research as mod


class Recorder:
    def __init__(self, outcomes: dict[str, list[object]] | None = None, status_clean: bool = True):
        self.calls: list[list[str]] = []
        self.outcomes = outcomes or {}
        self.status_clean = status_clean

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        key = " ".join(cmd)
        queue = self.outcomes.get(key)
        outcome = queue.pop(0) if queue else None
        if isinstance(outcome, Exception):
            raise outcome
        if cmd[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(cmd, 0, "" if self.status_clean else " M public/data/x.json\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def push_error() -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(1, ["git", "push"])


def test_push_success_requires_no_rebase(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(mod, "run", rec)
    mod.push_main()
    assert rec.calls == [["git", "push", "origin", "HEAD:main"]]


def test_push_retries_after_rebase(monkeypatch):
    rec = Recorder(outcomes={"git push origin HEAD:main": [push_error()]})
    monkeypatch.setattr(mod, "run", rec)
    mod.push_main()
    assert rec.calls == [
        ["git", "push", "origin", "HEAD:main"],
        ["git", "status", "--porcelain", "--untracked-files=no"],
        ["git", "fetch", "origin", "main"],
        ["git", "rebase", "origin/main"],
        ["git", "push", "origin", "HEAD:main"],
    ]


def test_dirty_tree_surfaces_original_push_error(monkeypatch):
    rec = Recorder(outcomes={"git push origin HEAD:main": [push_error()]}, status_clean=False)
    monkeypatch.setattr(mod, "run", rec)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        mod.push_main()
    assert caught.value is not None
    assert rec.calls == [
        ["git", "push", "origin", "HEAD:main"],
        ["git", "status", "--porcelain", "--untracked-files=no"],
    ]


def test_conflicted_rebase_aborts_and_raises(monkeypatch):
    rec = Recorder(outcomes={
        "git push origin HEAD:main": [push_error()],
        "git rebase origin/main": [subprocess.CalledProcessError(1, ["git", "rebase"])],
    })
    aborted: list[list[str]] = []

    def fake_subprocess_run(cmd, **kwargs):
        aborted.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod, "run", rec)
    monkeypatch.setattr(mod.subprocess, "run", fake_subprocess_run)
    with pytest.raises(subprocess.CalledProcessError):
        mod.push_main()
    assert aborted == [["git", "rebase", "--abort"]]
    assert ["git", "push", "origin", "HEAD:main"] not in rec.calls[2:]
