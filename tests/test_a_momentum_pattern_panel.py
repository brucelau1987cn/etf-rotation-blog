from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_a_momentum_renders_isolated_pattern_research_panel():
    component = (ROOT / "src/components/AMomentumSideStack.astro").read_text(encoding="utf-8")
    page = (ROOT / "src/pages/a-momentum.astro").read_text(encoding="utf-8")
    assert "pattern_research" in component
    assert "形态研究影子层" in component
    assert "生产权重、仓位和交易动作保持不变" in component
    assert "<AMomentumSideStack />" in page


def test_pool_display_matches_the_visible_snapshot():
    about = (ROOT / "src/pages/about.astro").read_text(encoding="utf-8")
    page = (ROOT / "src/pages/a-momentum.astro").read_text(encoding="utf-8")
    app = (ROOT / "public/js/a-momentum-app.js").read_text(encoding="utf-8")
    assert "a-compass-dashboard.json" in about
    for count in ("universe_count", "rotation_count", "defense_count", "research_universe_count"):
        assert count in about
    assert "91池" not in page
    assert "91池" not in app
    assert "91 池" not in app
    assert "rawRows.length" in next(line for line in app.splitlines() if "ETF罗盘正式池" in line and "评估日期" in line)
