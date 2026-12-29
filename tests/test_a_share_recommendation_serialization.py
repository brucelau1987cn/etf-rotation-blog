"""JSON serialization must preserve full history within Pages asset limits."""
import json
import pytest
from scripts import select_a_share_candidates, generate_a_share_mid_macro, audit_a_share_harvest

@pytest.mark.parametrize("module", [select_a_share_candidates, generate_a_share_mid_macro, audit_a_share_harvest])
def test_recommendation_writers_compact_without_changing_objects(tmp_path, module):
    payload = {"historical_evidence": {"旧日期": {"watch": [{"note": "完整历史  保留\n原文", "return": None}], "windows": [1, False, "中文"]}}}
    target = tmp_path / "garden-recommendations.json"
    module.atomic_write(target, payload)
    raw = target.read_text(encoding="utf-8")
    assert json.loads(raw) == payload
    assert raw == json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"

@pytest.mark.parametrize("module", [select_a_share_candidates, generate_a_share_mid_macro, audit_a_share_harvest])
def test_compaction_preserves_original_when_replace_fails(tmp_path, monkeypatch, module):
    target = tmp_path / "garden-recommendations.json"
    target.write_text('{"original":true}\n', encoding="utf-8")
    original = target.read_bytes()
    def fail_replace(*args):
        raise OSError("injected replacement failure")
    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replacement failure"):
        module.atomic_write(target, {"historical_evidence": ["unchanged"]})
    assert target.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == [target.name]
