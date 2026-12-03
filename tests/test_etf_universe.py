import json
from pathlib import Path

from scripts import generate_garden_pool as generator

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_etf_universe_tiers_and_uniqueness():
    payload = json.loads((ROOT / "data/etf-universe.json").read_text(encoding="utf-8"))
    items = payload["items"]
    assert payload["counts"] == {"total": 126, "formal": 98, "research": 28, "rotation": 96, "defense": 2}
    assert len(items) == 126
    assert len({x["code"] for x in items}) == 126
    assert sum(x["tier"] == "formal" for x in items) == 98
    assert sum(x["tier"] == "research" for x in items) == 28
    assert sum(x["asset_layer"] == "defense" for x in items) == 2
    assert {x["code"] for x in items if x["asset_layer"] == "defense"} == {"511260", "511110"}
    selected = {x["code"]: x for x in items if x["code"] in {"588200", "159949", "159869", "159852"}}
    assert set(selected) == {"588200", "159949", "159869", "159852"}
    assert all(x["tier"] == "formal" and x["asset_layer"] == "rotation" for x in selected.values())


def test_generator_uses_formal_pool_only():
    assert len(generator.GARDEN_POOL) == 98
    assert len(generator.RESEARCH_POOL) == 126
    assert all(x["tier"] == "formal" for x in generator.GARDEN_POOL)
    assert {x["code"] for x in generator.GARDEN_POOL}.issubset({x["code"] for x in generator.RESEARCH_POOL})
