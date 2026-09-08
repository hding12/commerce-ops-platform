"""Offline tests for the pure schema v2 ads fact mapper (core/ads_facts.py).

All payloads are synthetic.  No fixtures, no filesystem state, no network,
no clock reads.
"""
from __future__ import annotations

import ast
import copy
from pathlib import Path

import pytest

from mercado_ops.core import ads_facts
from mercado_ops.core.ads_facts import (
    ERROR_AMBIGUOUS_IDENTITY,
    ERROR_DUPLICATE_OBSERVATION,
    ERROR_INCOMPLETE_PAGINATION,
    ERROR_MALFORMED_ROW,
    ERROR_MISSING_IDENTITY,
    ERROR_MISSING_METRIC_DATE,
    ERROR_RESERVED_FIELD_CONFLICT,
    ERROR_UNEXPECTED_ANALYTICAL_FIELD,
    FORBIDDEN_ANALYTICAL_TOKENS,
    KIND_AD_GROUP_DAILY_METRIC,
    KIND_AD_GROUP_STATE,
    KIND_AD_DAILY_METRIC,
    KIND_AD_STATE,
    KIND_ADVERTISER_STATE,
    KIND_CAMPAIGN_DAILY_METRIC,
    KIND_CAMPAIGN_STATE,
    MappingResult,
    ObservationContext,
    map_ad_daily_metric_observations,
    map_ad_group_daily_metric_observations,
    map_ad_group_state_observations,
    map_ad_state_observations,
    map_advertiser_state_observations,
    map_campaign_daily_metric_observations,
    map_campaign_state_observations,
)

MODULE_PATH = Path(__file__).resolve().parent.parent / "src" / "mercado_ops" / "core" / "ads_facts.py"


def ctx(**overrides):
    base = {
        "request_id": "req-2026-08-26-01",
        "observed_at_utc": "2026-08-27T04:00:00Z",
        "observed_at_site_timezone": "2026-08-27T00:00:00-04:00",
        "site_id": "MLC",
        "site_timezone": "America/Santiago",
    }
    base.update(overrides)
    return ObservationContext(**base)


def error_types(result):
    return [error["error_type"] for error in result.errors]


def walk_keys(value):
    """Yield every dict key at any depth (top-level included)."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_keys(item)


def _parts_contain(parts, needle):
    """True when ``needle`` appears as a contiguous run inside ``parts``."""
    return any(parts[i : i + len(needle)] == needle for i in range(len(parts) - len(needle) + 1))


def _is_day_window_part(part):
    """Mirror of core `_is_day_window_part`: restricted ``<digits>d`` token."""
    return len(part) >= 2 and part[-1] == "d" and part[:-1].isascii() and part[:-1].isdigit()


def assert_no_analytical_keys(observations):
    """Acceptance gate: no output field carries collector-analytical semantics.

    Literal tokens are matched as contiguous underscore-separated phrases (so
    combined phrases like ``change_event``/``transition_timeline`` are caught,
    not single words), and numeric ``<digits>d`` day-window parts are caught too.
    """
    for observation in observations:
        for key in walk_keys(observation):
            parts = key.lower().split("_")
            for token in FORBIDDEN_ANALYTICAL_TOKENS:
                assert not _parts_contain(parts, token.lower().split("_")), f"forbidden analytical field {key!r} emitted in {observation!r}"
            assert not any(_is_day_window_part(p) for p in parts), f"forbidden day-window field {key!r} emitted in {observation!r}"


def ctx_keys_present(observation, context):
    for key in ("site_id", "site_timezone", "observed_at_utc", "observed_at_site_timezone", "request_id"):
        assert observation[key] == getattr(context, key), key


# ---------------------------------------------------------------------------
# ObservationContext validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["request_id", "observed_at_utc", "observed_at_site_timezone", "site_id", "site_timezone"])
def test_context_requires_nonempty_strings(field):
    with pytest.raises(ValueError):
        ctx(**{field: ""})
    with pytest.raises(ValueError):
        ctx(**{field: None})


def test_context_rejects_bad_metric_date_and_pagination_flag():
    with pytest.raises(ValueError):
        ctx(metric_date="")
    assert ctx(metric_date=None).metric_date is None  # None is allowed
    with pytest.raises(ValueError):
        ctx(pagination_complete=1)
    assert ctx(metric_date="2026-08-26").metric_date == "2026-08-26"


# ---------------------------------------------------------------------------
# State observations
# ---------------------------------------------------------------------------


def test_advertiser_state_observation_carries_identity_context_and_raw_values():
    context = ctx(request_id="req-discovery")
    result = map_advertiser_state_observations(
        [{"advertiser_id": 3267878, "site_id": "MLC", "name": "Jingjing", "status": "ACTIVE"}],
        context,
    )
    assert result.errors == ()
    assert len(result.observations) == 1
    observation = result.observations[0]
    assert observation["advertiser_id"] == 3267878
    ctx_keys_present(observation, context)
    # raw API values preserved verbatim, including the row's own site_id
    # (equal to the context -> not duplicated, no error).
    assert observation["name"] == "Jingjing"
    assert observation["status"] == "ACTIVE"
    assert "site_id" in observation
    assert sorted(observation) == sorted(
        ["advertiser_id", "name", "status", "site_id", "site_timezone", "observed_at_utc", "observed_at_site_timezone", "request_id"]
    )


def test_advertiser_state_accepts_id_alias_and_uses_context_site():
    observation = map_advertiser_state_observations([{"id": "998877", "status": "active"}], ctx()).observations[0]
    assert observation["advertiser_id"] == "998877"
    assert observation["site_id"] == "MLC"
    assert observation["status"] == "active"
    assert "id" not in observation


def test_campaign_state_observation_with_id_alias_and_advertiser_provenance():
    context = ctx(advertiser_id=3267878)
    result = map_campaign_state_observations(
        [{"id": "200", "name": "Camp 200", "status": "paused", "budget": {"type": "daily", "amount": 5000, "currency": "CLP"}, "roas_target": 5}],
        context,
    )
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["campaign_id"] == "200"
    assert observation["advertiser_id"] == 3267878
    ctx_keys_present(observation, context)
    assert observation["name"] == "Camp 200"
    assert observation["status"] == "paused"
    assert observation["budget"] == {"type": "daily", "amount": 5000, "currency": "CLP"}
    assert observation["roas_target"] == 5
    assert "id" not in observation


def test_campaign_state_without_advertiser_provenance_omits_the_key():
    observation = map_campaign_state_observations([{"campaign_id": "200", "status": "active"}], ctx()).observations[0]
    assert "advertiser_id" not in observation


def test_campaign_state_keeps_salesforce_event_id_and_full_budget_config():
    """salesforce_event_id is an API objective field: it must survive mapping.

    Previously its ``event`` part matched a forbidden analytical token and the
    whole campaign_state_observation was dropped together with its budget
    configuration.  The full row must map to exactly one state observation
    with values preserved verbatim.
    """
    context = ctx(advertiser_id=3267878)
    result = map_campaign_state_observations(
        [
            {
                "id": "200",
                "salesforce_event_id": "sf-ev-1000",
                "budget": {"type": "daily", "amount": 5000, "currency": "CLP"},
                "daily_budget": 5000,
                "automatic_budget": True,
                "strategy": "salesforce",
                "acos_target": 0.3,
            }
        ],
        context,
    )
    assert result.errors == ()
    assert len(result.observations) == 1
    observation = result.observations[0]
    assert observation["campaign_id"] == "200"
    assert observation["salesforce_event_id"] == "sf-ev-1000"
    assert observation["budget"] == {"type": "daily", "amount": 5000, "currency": "CLP"}
    assert observation["daily_budget"] == 5000
    assert observation["automatic_budget"] is True
    assert observation["strategy"] == "salesforce"
    assert observation["acos_target"] == 0.3
    assert "id" not in observation
    assert_no_analytical_keys(result.observations)


def test_ad_group_state_observation_keeps_type_status_and_campaign_attribution():
    context = ctx(advertiser_id=3267878)
    result = map_ad_group_state_observations(
        [{"id": "g-fam-1", "campaign_id": "200", "type": "FAMILY", "status": "ACTIVE", "item_ids": ["MLC1", "MLC2"]}],
        context,
    )
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["ad_group_id"] == "g-fam-1"
    assert observation["campaign_id"] == "200"  # row membership, no request campaign context
    assert observation["advertiser_id"] == 3267878
    assert observation["type"] == "FAMILY"
    assert observation["status"] == "ACTIVE"
    assert observation["item_ids"] == ["MLC1", "MLC2"]


def test_ad_state_observation_uses_item_id_identity_and_request_provenance():
    context = ctx(advertiser_id=3267878, campaign_id="200", ad_group_id="g-item-1")
    # official Ad Group Ads shape: rows carry item_id and no reliable ad_id
    result = map_ad_state_observations([{"item_id": "MLC123", "status": "ACTIVE"}], context)
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["item_id"] == "MLC123"
    assert observation["status"] == "ACTIVE"
    assert observation["ad_group_id"] == "g-item-1"
    assert observation["campaign_id"] == "200"
    assert observation["advertiser_id"] == 3267878
    assert "ad_id" not in observation
    # a raw `id` field, when present, is preserved as an ordinary row field
    with_id = map_ad_state_observations(
        [{"item_id": "MLC456", "id": "ad-internal-9", "status": "ACTIVE"}], context
    ).observations[0]
    assert with_id["item_id"] == "MLC456"
    assert with_id["id"] == "ad-internal-9"


def test_all_state_kinds_reject_missing_identity_without_observations():
    cases = [
        (map_advertiser_state_observations, [{"name": "x"}], ctx()),
        (map_campaign_state_observations, [{"name": "x"}], ctx(advertiser_id=1)),
        (map_ad_group_state_observations, [{"type": "ITEM"}], ctx(advertiser_id=1, campaign_id="2")),
        (map_ad_state_observations, [{"status": "ACTIVE"}], ctx(advertiser_id=1, campaign_id="2", ad_group_id="3")),
    ]
    for mapper, rows, context in cases:
        result = mapper(rows, context)
        assert result.observations == ()
        assert error_types(result) == [ERROR_MISSING_IDENTITY]
        assert result.errors[0]["request_id"] == context.request_id
        assert result.errors[0]["kind"]


def test_ambiguous_identity_is_a_stable_error():
    result = map_campaign_state_observations([{"campaign_id": "1", "id": "2"}], ctx())
    assert result.observations == ()
    assert error_types(result) == [ERROR_AMBIGUOUS_IDENTITY]


def test_equal_canonical_and_alias_are_not_ambiguous():
    result = map_campaign_state_observations([{"campaign_id": "1", "id": "1", "status": "active"}], ctx())
    assert result.errors == ()
    assert result.observations[0]["campaign_id"] == "1"


def test_malformed_rows_are_collection_errors():
    result = map_campaign_state_observations(["not-a-dict", None], ctx())
    assert result.observations == ()
    assert error_types(result) == [ERROR_MALFORMED_ROW, ERROR_MALFORMED_ROW]


def test_reserved_context_metadata_conflict_is_a_stable_error():
    result = map_advertiser_state_observations(
        [{"advertiser_id": 1, "site_id": "MLX", "request_id": "req-other"}],
        ctx(request_id="req-discovery"),
    )
    assert result.observations == ()
    assert error_types(result) == [ERROR_RESERVED_FIELD_CONFLICT]
    assert "site_id" in result.errors[0]["message"]


# ---------------------------------------------------------------------------
# Campaign share/benchmark fields keep raw values under `_api_raw`
# ---------------------------------------------------------------------------


def test_campaign_share_and_benchmark_fields_are_suffixed_api_raw_without_rescaling():
    row = {
        "date": "2026-08-26",
        "prints": 1200,
        "clicks": 87,
        "ctr": 0.0725,
        "impression_share": 0.42,
        "top_impression_share": 0.18,
        "lost_impression_share_by_budget": 0.05,
        "lost_impression_share_by_ad_rank": 0.03,
        "acos_benchmark": 0.31,
        "metrics": {"impression_share": 0.55, "acos_benchmark": 0.28},
    }
    context = ctx(campaign_id="200", advertiser_id=3267878)
    result = map_campaign_daily_metric_observations([row], context)
    assert result.errors == ()
    observation = result.observations[0]
    # raw values are kept byte-for-byte: no scaling to percentages, no recompute
    assert observation["impression_share_api_raw"] == 0.42
    assert observation["top_impression_share_api_raw"] == 0.18
    assert observation["lost_impression_share_by_budget_api_raw"] == 0.05
    assert observation["lost_impression_share_by_ad_rank_api_raw"] == 0.03
    assert observation["acos_benchmark_api_raw"] == 0.31
    assert observation["ctr"] == 0.0725
    assert observation["clicks"] == 87
    assert observation["prints"] == 1200
    # renaming also applies at nested depth; originals never emitted
    assert observation["metrics"] == {"impression_share_api_raw": 0.55, "acos_benchmark_api_raw": 0.28}
    for key in walk_keys(observation):
        assert not key.startswith("impression_share") or "_api_raw" in key
        assert "acos_benchmark" not in key or "_api_raw" in key


# ---------------------------------------------------------------------------
# Daily metric observations
# ---------------------------------------------------------------------------


def test_campaign_daily_rows_use_row_date_and_request_campaign():
    context = ctx(campaign_id="200", advertiser_id=3267878, metric_date="2026-08-25")
    result = map_campaign_daily_metric_observations(
        [
            {"date": "2026-08-26", "prints": 1200, "clicks": 87, "cost": 3210.5, "direct_units_quantity": 3, "roas": 4.2},
            {"date": "2026-08-25", "prints": 900, "clicks": 60},
        ],
        context,
    )
    assert result.errors == ()
    assert len(result.observations) == 2
    day26, day25 = result.observations[0], result.observations[1]
    assert day26["campaign_id"] == "200"
    assert day26["metric_date"] == "2026-08-26"  # row date wins over context fallback
    assert day26["prints"] == 1200
    assert day26["direct_units_quantity"] == 3
    assert day26["roas"] == 4.2
    assert day25["metric_date"] == "2026-08-25"
    assert day25["prints"] == 900
    ctx_keys_present(day26, context)


def test_campaign_daily_rows_without_own_date_fall_back_to_request_metric_date():
    context = ctx(campaign_id="200", metric_date="2026-08-26")
    result = map_campaign_daily_metric_observations([{"prints": 10, "clicks": 1}], context)
    assert result.errors == ()
    assert result.observations[0]["metric_date"] == "2026-08-26"


def test_campaign_daily_row_missing_date_and_context_date_is_an_error():
    result = map_campaign_daily_metric_observations([{"prints": 10}], ctx(campaign_id="200"))
    assert result.observations == ()
    assert error_types(result) == [ERROR_MISSING_METRIC_DATE]


def test_campaign_daily_row_naming_another_campaign_fails():
    result = map_campaign_daily_metric_observations(
        [{"campaign_id": "999", "date": "2026-08-26", "prints": 1}],
        ctx(campaign_id="200"),
    )
    assert result.observations == ()
    assert error_types(result) == [ERROR_MISSING_IDENTITY]
    assert "999" in result.errors[0]["message"]
    # alias `id` is compared the same way
    result2 = map_campaign_daily_metric_observations(
        [{"id": "999", "date": "2026-08-26", "prints": 1}],
        ctx(campaign_id="200"),
    )
    assert result2.observations == ()


def test_campaign_daily_identity_comes_from_context_when_rows_are_anonymous():
    result = map_campaign_daily_metric_observations([{"date": "2026-08-26", "prints": 5}], ctx(campaign_id="200"))
    assert result.errors == ()
    assert result.observations[0]["campaign_id"] == "200"


def test_ad_group_daily_rows_attributed_to_request_campaign_even_after_migration():
    # The ad group migrated to another campaign after 2026-08-26; the schema v2
    # contract still attributes the metrics to the campaign that issued the
    # request.  This must not be treated as an error.
    context = ctx(advertiser_id=3267878, campaign_id="200", metric_date="2026-08-26")
    result = map_ad_group_daily_metric_observations(
        [
            {
                "ad_group_id": "g-1",
                "campaign_id": "300",
                "date": "2026-08-26",
                "prints": 100,
                "clicks": 9,
                "cost": 1234.5,
                "direct_units_quantity": 1,
            }
        ],
        context,
    )
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["ad_group_id"] == "g-1"
    assert observation["campaign_id"] == "200"
    assert observation["advertiser_id"] == 3267878
    assert observation["metric_date"] == "2026-08-26"
    assert observation["prints"] == 100
    assert observation["direct_units_quantity"] == 1


def test_ad_group_daily_rows_without_request_campaign_use_row_campaign():
    context = ctx(advertiser_id=3267878)
    observation = map_ad_group_daily_metric_observations(
        [{"ad_group_id": "g-1", "campaign_id": "200", "date": "2026-08-26", "clicks": 1}],
        context,
    ).observations[0]
    assert observation["campaign_id"] == "200"


def test_ad_daily_observation_uses_item_id_identity_with_request_provenance():
    context = ctx(advertiser_id=3267878, campaign_id="200", ad_group_id="g-item-1", metric_date="2026-08-26")
    result = map_ad_daily_metric_observations(
        [
            {
                "item_id": "MLC123",
                "date": "2026-08-26",
                "prints": 50,
                "clicks": 2,
                "cost": 500.0,
            }
        ],
        context,
    )
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["item_id"] == "MLC123"
    assert observation["ad_group_id"] == "g-item-1"
    assert observation["campaign_id"] == "200"
    assert observation["metric_date"] == "2026-08-26"
    assert observation["prints"] == 50
    assert observation["cost"] == 500.0
    assert "ad_id" not in observation


def test_ad_daily_official_shape_without_id_alias_or_request_metric_date():
    # single-day request: rows carry item_id + metrics, no date, no id
    context = ctx(advertiser_id=3267878, campaign_id="200", ad_group_id="g-item-1", metric_date="2026-08-26")
    result = map_ad_daily_metric_observations(
        [{"item_id": "MLC789", "prints": 3, "clicks": 1}], context
    )
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["item_id"] == "MLC789"
    assert observation["metric_date"] == "2026-08-26"
    assert observation["prints"] == 3


def test_ad_daily_rows_missing_item_identity_or_date_are_errors():
    context = ctx(advertiser_id=3267878, campaign_id="200", ad_group_id="g-item-1", metric_date="2026-08-26")
    missing_id = map_ad_daily_metric_observations([{"date": "2026-08-26", "prints": 1}], context)
    assert missing_id.observations == ()
    assert error_types(missing_id) == [ERROR_MISSING_IDENTITY]
    missing_date = map_ad_daily_metric_observations([{"item_id": "MLC123", "prints": 1}], ctx(advertiser_id=1))
    assert missing_date.observations == ()
    assert error_types(missing_date) == [ERROR_MISSING_METRIC_DATE]


def test_ad_daily_same_item_and_date_is_duplicate_but_distinct_dates_or_items_are_not():
    rows = [
        {"item_id": "MLC123", "date": "2026-08-26", "prints": 1},
        {"item_id": "MLC123", "date": "2026-08-26", "prints": 2},
        {"item_id": "MLC123", "date": "2026-08-25", "prints": 3},
        {"item_id": "MLC124", "date": "2026-08-26", "prints": 4},
    ]
    result = map_ad_daily_metric_observations(rows, ctx(advertiser_id=1, campaign_id="200", ad_group_id="g-item-1"))
    assert len(result.observations) == 3
    assert [o["item_id"] for o in result.observations] == ["MLC123", "MLC123", "MLC124"]
    assert error_types(result) == [ERROR_DUPLICATE_OBSERVATION]


# ---------------------------------------------------------------------------
# Duplicates, empty results, no synthetic zeros
# ---------------------------------------------------------------------------


def test_duplicate_identity_within_one_response_is_an_error_and_first_row_wins():
    result = map_campaign_state_observations(
        [{"campaign_id": "200", "status": "active"}, {"campaign_id": "200", "status": "paused"}],
        ctx(advertiser_id=1),
    )
    assert len(result.observations) == 1
    assert result.observations[0]["status"] == "active"
    assert error_types(result) == [ERROR_DUPLICATE_OBSERVATION]
    assert result.errors[0]["identity"] == {"campaign_id": "200"}


def test_same_daily_identity_is_duplicate_but_different_dates_are_distinct():
    rows = [
        {"ad_group_id": "g-1", "date": "2026-08-26", "prints": 1},
        {"ad_group_id": "g-1", "date": "2026-08-26", "prints": 2},
        {"ad_group_id": "g-1", "date": "2026-08-25", "prints": 3},
    ]
    result = map_ad_group_daily_metric_observations(rows, ctx(campaign_id="200"))
    assert len(result.observations) == 2
    assert [o["metric_date"] for o in result.observations] == ["2026-08-26", "2026-08-25"]
    assert error_types(result) == [ERROR_DUPLICATE_OBSERVATION]


def test_empty_results_produce_no_observations_and_no_errors():
    context = ctx(campaign_id="200", metric_date="2026-08-26")
    mappers = [
        (map_advertiser_state_observations, []),
        (map_campaign_state_observations, []),
        (map_ad_group_state_observations, []),
        (map_ad_state_observations, []),
        (map_campaign_daily_metric_observations, []),
        (map_ad_group_daily_metric_observations, []),
        (map_ad_daily_metric_observations, []),
    ]
    for mapper, rows in mappers:
        result = mapper(rows, context)
        assert result.observations == ()
        assert result.errors == ()
        assert isinstance(result, MappingResult)
        # None is treated the same as an empty API result
        assert mapper(None, context).observations == ()


def test_no_synthetic_zero_rows_or_metric_defaults():
    result = map_campaign_daily_metric_observations(
        [{"campaign_id": "200", "date": "2026-08-26", "prints": 0, "clicks": None}],
        ctx(),
    )
    assert result.errors == ()
    observation = result.observations[0]
    # a real API zero is preserved as zero (raw), a missing metric stays missing
    assert observation["prints"] == 0
    assert observation["clicks"] is None
    assert "ctr" not in observation
    assert "cost" not in observation
    # an empty daily response is not expanded into zero rows either
    assert map_campaign_daily_metric_observations([], ctx(campaign_id="200")).observations == ()


# ---------------------------------------------------------------------------
# Forbidden analytical fields are never emitted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "baseline_acos",
        "lifetime_prints",
        "rolling_acos",
        "treatment",
        # numeric day-window parts
        "acos_3d",
        "acos_5d",
        "prints_7d",
        "roas_14d",
        "acos_30d",
        # combined analytical phrases
        "change_event_count",
        "transition_timeline",
    ],
)
def test_analytical_fields_are_rejected_with_a_stable_error(field):
    result = map_campaign_daily_metric_observations(
        [{"campaign_id": "200", "date": "2026-08-26", "prints": 1, field: 0.5}],
        ctx(),
    )
    assert result.observations == ()
    assert error_types(result) == [ERROR_UNEXPECTED_ANALYTICAL_FIELD]
    assert field in result.errors[0]["message"]


def test_analytical_fields_nested_inside_raw_objects_are_rejected_too():
    result = map_campaign_daily_metric_observations(
        [{"campaign_id": "200", "date": "2026-08-26", "metrics": {"clicks": 3, "ctr_14d": 0.2}}],
        ctx(),
    )
    assert result.observations == ()
    assert error_types(result) == [ERROR_UNEXPECTED_ANALYTICAL_FIELD]


def test_change_event_and_transition_timeline_phrases_are_rejected():
    """Relaxing the standalone words must not open the collector's analytical
    phrases: any key carrying the contiguous ``change_event`` or
    ``transition_timeline`` phrase (at any nesting depth) still fails with a
    stable error."""
    rejected_rows = [
        # `change_event_count` is exactly what a change-event analysis would
        # emit; it must stay rejected even though plain `event` is allowed.
        {"campaign_id": "200", "date": "2026-08-26", "change_event_count": 2},
        {"campaign_id": "200", "date": "2026-08-26", "change_event_id": "x", "prints": 1},
        {"campaign_id": "200", "date": "2026-08-26", "metrics": {"change_event_count": 1}},
        {"campaign_id": "200", "date": "2026-08-26", "transition_timeline": "fast"},
        {"campaign_id": "200", "date": "2026-08-26", "transition_timeline_id": 7},
    ]
    for row in rejected_rows:
        result = map_campaign_daily_metric_observations([row], ctx())
        assert result.observations == ()
        assert error_types(result) == [ERROR_UNEXPECTED_ANALYTICAL_FIELD]
        assert any(p in result.errors[0]["message"] for p in ("change_event", "transition_timeline"))


def test_numeric_day_window_fields_are_rejected():
    # 5d / 30d (and any other <digits>d part) are forbidden day-window semantics
    for field in ("acos_5d", "acos_30d", "prints_30d"):
        result = map_campaign_daily_metric_observations(
            [{"campaign_id": "200", "date": "2026-08-26", "prints": 1, field: 0.5}],
            ctx(),
        )
        assert result.observations == ()
        assert error_types(result) == [ERROR_UNEXPECTED_ANALYTICAL_FIELD]
        assert field in result.errors[0]["message"]


def test_standalone_event_change_window_transition_timeline_pass_through():
    # objective API fields that merely contain one of the standalone words
    # survive mapping verbatim; `window` in particular must not be forbidden.
    row = {
        "campaign_id": "200",
        "date": "2026-08-26",
        "prints": 1,
        "salesforce_event_id": "sf-ev-9",
        "event_name": "launch",
        "attribution_window": 30,
        "change_log": "c-1",
        "transition_rate": 0.2,
        "timeline": "q3",
    }
    result = map_campaign_daily_metric_observations([row], ctx())
    assert result.errors == ()
    observation = result.observations[0]
    assert observation["salesforce_event_id"] == "sf-ev-9"
    assert observation["event_name"] == "launch"
    assert observation["attribution_window"] == 30
    assert observation["change_log"] == "c-1"
    assert observation["transition_rate"] == 0.2
    assert observation["timeline"] == "q3"
    assert_no_analytical_keys(result.observations)


def test_clean_collection_never_contains_analytical_keys():
    observations = []
    context = ctx(advertiser_id=3267878, campaign_id="200", ad_group_id="g-item-1", metric_date="2026-08-26")
    observations += map_advertiser_state_observations([{"advertiser_id": 3267878, "status": "ACTIVE"}], ctx()).observations
    observations += map_campaign_state_observations([{"campaign_id": "200", "status": "paused", "roas_target": 5}], context).observations
    observations += map_ad_group_state_observations([{"ad_group_id": "g-item-1", "campaign_id": "200", "type": "ITEM"}], context).observations
    observations += map_ad_state_observations([{"item_id": "MLC1"}], context).observations
    observations += map_campaign_daily_metric_observations(
        [{"date": "2026-08-26", "prints": 1, "clicks": 0}], context
    ).observations
    observations += map_ad_group_daily_metric_observations(
        [{"ad_group_id": "g-item-1", "date": "2026-08-26", "prints": 1}], context
    ).observations
    observations += map_ad_daily_metric_observations(
        [{"item_id": "MLC1", "date": "2026-08-26", "prints": 1}], context
    ).observations
    assert observations
    assert_no_analytical_keys(observations)


# ---------------------------------------------------------------------------
# Pagination completeness
# ---------------------------------------------------------------------------


def test_incomplete_pagination_reports_one_stable_error_but_keeps_rows():
    context = ctx(campaign_id="200", metric_date="2026-08-26", pagination_complete=False)
    result = map_campaign_daily_metric_observations([{"date": "2026-08-26", "prints": 1}], context)
    assert len(result.observations) == 1
    assert error_types(result) == [ERROR_INCOMPLETE_PAGINATION]
    assert result.errors[0]["request_id"] == context.request_id
    # even a completely empty payload reports the pagination problem
    assert error_types(map_campaign_state_observations([], context)) == [ERROR_INCOMPLETE_PAGINATION]


# ---------------------------------------------------------------------------
# Purity, determinism and isolation
# ---------------------------------------------------------------------------


def test_module_has_no_io_imports_or_io_calls():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    allowed_imports = {"__future__", "copy", "dataclasses", "typing"}
    assert imported <= allowed_imports, f"unexpected imports: {imported - allowed_imports}"
    # no references to IO/clock/env/system identifiers anywhere in code
    forbidden_names = {
        "os", "sys", "time", "datetime", "date", "zoneinfo", "uuid", "random",
        "pathlib", "Path", "json", "yaml", "subprocess", "socket", "urllib",
        "requests", "http", "open", "print", "environ", "getenv", "now", "today",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in forbidden_names:
            pytest.fail(f"forbidden identifier {node.id!r} used at line {node.lineno}")
        if isinstance(node, ast.Attribute):
            root = node
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in forbidden_names and node.attr in (
                "now", "today", "utcnow", "sleep", "environ", "getenv", "mktime",
            ):
                pytest.fail(f"forbidden attribute {root.id}.{node.attr} used at line {node.lineno}")


def test_mapping_is_deterministic():
    rows = [
        {"campaign_id": "200", "date": "2026-08-26", "prints": 1200, "impression_share": 0.42, "metrics": {"clicks": 3}},
        {"campaign_id": "200", "date": "2026-08-25", "prints": 900},
    ]
    context = ctx(advertiser_id=1)
    first = map_campaign_daily_metric_observations(rows, context)
    second = map_campaign_daily_metric_observations(copy.deepcopy(rows), context)
    assert first.observations == second.observations
    assert first.errors == second.errors


def test_output_does_not_alias_caller_owned_mutable_structures():
    row = {"ad_group_id": "g-1", "campaign_id": "200", "date": "2026-08-26", "prints": 1, "metrics": {"clicks": [1, 2]}}
    result = map_ad_group_daily_metric_observations([row], ctx(campaign_id="200"))
    observation = result.observations[0]
    row["metrics"]["clicks"].append(3)
    row["prints"] = 999
    assert observation["metrics"]["clicks"] == [1, 2]
    assert observation["prints"] == 1


def test_every_observation_carries_full_request_linkage():
    context = ctx(
        advertiser_id=3267878,
        campaign_id="200",
        ad_group_id="g-item-1",
        metric_date="2026-08-26",
        request_id="req-trace-42",
    )
    mappers = [
        (map_advertiser_state_observations, [{"advertiser_id": 3267878}]),
        (map_campaign_state_observations, [{"campaign_id": "200"}]),
        (map_ad_group_state_observations, [{"ad_group_id": "g-item-1"}]),
        (map_ad_state_observations, [{"item_id": "MLC1"}]),
        (map_campaign_daily_metric_observations, [{"date": "2026-08-26", "prints": 1}]),
        (map_ad_group_daily_metric_observations, [{"ad_group_id": "g-item-1", "date": "2026-08-26"}]),
        (map_ad_daily_metric_observations, [{"item_id": "MLC1", "date": "2026-08-26"}]),
    ]
    for mapper, rows in mappers:
        for observation in mapper(rows, context).observations:
            ctx_keys_present(observation, context)
            assert observation["request_id"] == "req-trace-42"
            assert observation["site_id"] == "MLC"
            assert observation["site_timezone"] == "America/Santiago"


def test_observation_kind_constants_cover_both_families():
    state_kinds = {KIND_ADVERTISER_STATE, KIND_CAMPAIGN_STATE, KIND_AD_GROUP_STATE, KIND_AD_STATE}
    metric_kinds = {KIND_CAMPAIGN_DAILY_METRIC, KIND_AD_GROUP_DAILY_METRIC, KIND_AD_DAILY_METRIC}
    assert len(state_kinds) == 4
    assert len(metric_kinds) == 3
    # every error entry carries a kind that names one of the seven arrays
    kind_values = state_kinds | metric_kinds
    result = map_advertiser_state_observations([{"name": "no-id"}], ctx())
    assert result.errors[0]["kind"] in kind_values
