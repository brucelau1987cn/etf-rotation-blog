"""Explicitly inject a rehearsal schedule into tests that exercise older fixtures."""
import sys

import pytest

from scripts import formal_etf_pool


@pytest.fixture
def etf_pool_rehearsal(monkeypatch):
    for name in ("scripts.formal_etf_pool", "formal_etf_pool"):
        module = sys.modules.get(name)
        if module is not None:
            monkeypatch.setattr(module, "active_new_members", formal_etf_pool.rehearsal_new_members)
    # Entry points import the helper by name; keep these on the same fixture policy.
    for name in ("scripts.check_a_share_cron_gate", "check_a_share_cron_gate",
                 "scripts.generate_garden_pool", "generate_garden_pool"):
        module = sys.modules.get(name)
        if module is not None:
            monkeypatch.setattr(module, "active_new_members", formal_etf_pool.rehearsal_new_members)
