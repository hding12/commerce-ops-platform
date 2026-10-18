from __future__ import annotations

from pathlib import Path


def test_ads_analytics_template_exposes_read_only_controls_and_separate_exports() -> None:
    root = Path(__file__).parents[1] / "src" / "commerce_ops" / "web"
    template = (root / "templates" / "ads.html").read_text(encoding="utf-8")
    script = (root / "static" / "js" / "ads.js").read_text(encoding="utf-8")

    assert 'data-ads-analytics-root' in template
    assert 'data-account' in template and 'data-range' in template
    assert 'data-revision-banner' in template and 'data-view-diff' in template
    assert 'data-legacy-json' in template and 'data-analytics-json' in template
    assert '/api/ads/analytics?' in script
    assert '/api/ads/analytics/refresh' in script
    assert '/api/ads/analytics/export?' in script
    assert 'X-CSRF-Token' in script
    assert 'scenario-select' not in template and 'DEMO-' not in script


def test_ads_analytics_client_pins_versions_and_does_not_substitute_units_for_conversions() -> None:
    root = Path(__file__).parents[1] / "src" / "commerce_ops" / "web" / "static" / "js"
    script = (root / "ads.js").read_text(encoding="utf-8")

    assert 'params.set("version", String(state.version))' in script
    assert 'state.version=state.latestVersion' in script
    assert 'sums.cvr=conversions.every' in script
    assert 'sums.cvr=sums.units' not in script
    assert 'AbortController' in script
    assert 'setTimeout(() => void loadAnalytics({keepOld:true}), 5000)' in script
