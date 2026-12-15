from __future__ import annotations

import json
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlsplit

from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.infrastructure.ads.analytics_reader import MercadoAdsAnalyticsReader
from mercado_ops.adapters.v2.transport import FakeHttpTransport


class Resolver:
    def token_for(self, ref: str):
        from commerce_ops.infrastructure.credentials import MercadoToken

        assert ref == "synthetic-credential-ref"
        return MercadoToken(access_token="synthetic-token")


def account() -> ChannelAccount:
    return ChannelAccount(
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="mlc-synthetic-shop",
        display_name="Synthetic MLC shop",
        credential_ref="synthetic-credential-ref",
        config_profile={"site_id": "MLC"},
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def response(body: object, status: int = 200):
    return (status, {"content-type": "application/json"}, json.dumps(body).encode())


def reader(responses: list[object], *, max_calls: int = 256):
    transport = FakeHttpTransport(responses=responses)
    instance = MercadoAdsAnalyticsReader(
        token_provider=MercadoStringTokenProvider(Resolver()),
        transport=transport,
        max_calls=max_calls,
        today_provider=lambda: date(2026, 10, 18),
    )
    return instance, transport


def one_day_responses(*, item_metrics: dict | None = None, group_status: int = 200):
    item = {
        "clicks": 0, "prints": 8, "ctr": 1.25, "cost": 0,
        "units_quantity": 2, "total_amount": 25.5, "cvr": 12.5,
        "roas": 0, "sov": 0,
    }
    if item_metrics is not None:
        item = item_metrics
    return [
        response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
        response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
            {"id": 11, "name": "Synthetic campaign", "status": "active", "currency_id": "CLP"}
        ]}),
        response([{"date": "2026-10-18", "clicks": item.get("clicks", 0), "prints": item.get("prints", 0), "ctr": 1.5,
                   "cost": item.get("cost", 0), "units_quantity": item.get("units_quantity", 0), "total_amount": item.get("total_amount", 0),
                   "cvr": 2, "roas": 2.55, "impression_share": 50,
                   "top_impression_share": 20}]),
        response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
            {"id": 21, "campaign_id": 11, "title": "Synthetic group", "status": "ACTIVE"}
        ]}),
        response({"date": "2026-10-18", "results": [
            {"ad_group_id": 21, "metrics": {"clicks": item.get("clicks", 0), "prints": item.get("prints", 0), "ctr": 0.5,
              "cost": item.get("cost", 0), "units_quantity": item.get("units_quantity", 0), "total_amount": item.get("total_amount", 0), "cvr": 1.5,
              "roas": 2, "sov": 0}}
        ]}, status=group_status),
        response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
            {"item_id": "MLC12345", "campaign_id": 11, "ad_group_id": 21,
             "title": "Synthetic item", "status": "active",
             "thumbnail": "https://http2.mlstatic.com/synthetic.jpg", "metrics": item}
        ]}),
    ]


def historical_group_responses(*, campaign_ids: tuple[int, ...], current_group_campaign: int,
                               group_facts: dict[int, list[dict]] | None = None,
                               unassigned_metrics: dict | None = None,
                               item_campaign: int = 0, day: str = "2026-10-18"):
    group_facts = group_facts or {}
    group = {"id": 21, "campaign_id": current_group_campaign,
             "title": "Synthetic group", "status": "ACTIVE"}
    if unassigned_metrics is not None:
        group["metrics"] = unassigned_metrics
    results = [
        response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
        response({"paging": {"offset": 0, "total": len(campaign_ids), "limit": 50},
                  "results": [{"id": campaign_id, "name": f"Campaign {campaign_id}",
                              "status": "active", "currency_id": "CLP"}
                             for campaign_id in campaign_ids]}),
    ]
    for campaign_id in campaign_ids:
        metrics = [fact.get("metrics", fact) for fact in group_facts.get(campaign_id, [])]
        results.append(response([{"date": day,
            "clicks": sum(fact.get("clicks", 0) for fact in metrics),
            "prints": sum(fact.get("prints", 0) for fact in metrics),
            "cost": sum(fact.get("cost", 0) for fact in metrics),
            "units_quantity": sum(fact.get("units_quantity", 0) for fact in metrics),
            "total_amount": sum(fact.get("total_amount", 0) for fact in metrics)}]))
    results.append(response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [group]}))
    queried_campaigns = sorted({str(campaign_id) for campaign_id in campaign_ids}
                               | ({str(current_group_campaign)} if current_group_campaign else set()))
    for campaign_id in queried_campaigns:
        facts = group_facts.get(int(campaign_id), [])
        results.append(response({"date": day, "results": facts}))
    source_facts = next((facts for facts in group_facts.values() if facts), [])
    item_metrics = (source_facts[0].get("metrics", source_facts[0]) if source_facts else
                    {"clicks": 0, "prints": 0, "cost": 0, "units_quantity": 0, "total_amount": 0})
    results.append(response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "campaign_id": item_campaign, "ad_group_id": 21,
         "title": "Synthetic item", "status": "active",
         "thumbnail": "https://http2.mlstatic.com/synthetic.jpg",
         "metrics": item_metrics},
    ]}))
    return results


def test_collects_campaign_group_and_item_daily_facts_without_averaging_or_substitution():
    instance, transport = reader(one_day_responses())

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is True, result
    assert result["metadata"] == {
        "advertiser_id": "7", "site_id": "MLC", "ad_product": "PADS",
        "time_zone": "America/Santiago", "currency_id": "CLP",
    }
    assert {entity["level"] for entity in result["entities"]} == {"campaign", "group", "item"}
    campaign_key = "campaign:11"
    group_key = "group:11:21"
    item_key = "item:21:MLC12345"
    daily = {row["entity_key"]: row for row in result["daily"]}
    assert set(daily) == {campaign_key, group_key, item_key}
    assert daily[campaign_key]["metrics"] == {
        "impressions": 8, "clicks": 0, "conversions": None, "units": 2,
        "revenue": 25.5, "spend": 0.0, "ctr": 1.5, "cvr": 2.0,
        "roas": 2.55, "share": 50.0, "topShare": 20.0,
    }
    assert daily[group_key]["metrics"]["conversions"] is None
    assert daily[group_key]["metrics"]["units"] == 2
    assert daily[group_key]["metrics"]["share"] is None
    assert daily[item_key]["metrics"]["units"] == 2
    assert daily[item_key]["metrics"]["conversions"] is None
    assert next(entity for entity in result["entities"] if entity["key"] == item_key)["thumbnail"] == \
        "https://http2.mlstatic.com/synthetic.jpg"
    assert all(call["method"] == "GET" and call["body"] is None for call in transport.calls)
    item_call = next(call for call in transport.calls if "/ad_groups/21/ads?" in call["url"])
    query = parse_qs(urlsplit(item_call["url"]).query)
    assert query["date_from"] == query["date_to"] == ["2026-10-18"]
    assert "aggregation_type" not in query


def test_missing_and_null_metric_fields_stay_unknown_and_bad_percentages_are_rejected():
    missing = {"clicks": None, "prints": 3, "ctr": 101, "cvr": None,
               "units_quantity": 0, "total_amount": None, "cost": None}
    instance, _ = reader(one_day_responses(item_metrics=missing))

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    item_fact = next(row for row in result["daily"] if row["entity_key"].startswith("item:"))
    metrics = item_fact["metrics"]
    assert metrics["impressions"] == 3
    assert metrics["clicks"] is None
    assert metrics["ctr"] is None
    assert metrics["cvr"] is None
    assert metrics["units"] == 0
    assert metrics["revenue"] is None
    assert metrics["spend"] is None
    assert metrics["conversions"] is None
    assert "invalid_metric_value" in result["warnings"]
    assert result["complete"] is False


def test_cvr_over_100_is_preserved_while_negative_cvr_is_rejected():
    valid, _ = reader(one_day_responses(item_metrics={
        "clicks": 1, "prints": 10, "ctr": 5, "cost": 1,
        "units_quantity": 1, "total_amount": 2, "cvr": 200, "roas": 2,
    }))
    valid_result = valid.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")
    item = next(row for row in valid_result["daily"] if row["entity_key"].startswith("item:"))
    assert item["metrics"]["cvr"] == 200.0
    assert "invalid_metric_value" not in valid_result["warnings"]
    assert valid_result["complete"] is True

    negative, _ = reader(one_day_responses(item_metrics={
        "clicks": 1, "prints": 10, "ctr": 5, "cost": 1,
        "units_quantity": 1, "total_amount": 2, "cvr": -1, "roas": 2,
    }))
    negative_result = negative.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")
    negative_item = next(row for row in negative_result["daily"] if row["entity_key"].startswith("item:"))
    assert negative_item["metrics"]["cvr"] is None
    assert "invalid_metric_value" in negative_result["warnings"]
    assert negative_result["complete"] is False


def test_ctr_and_campaign_shares_remain_bounded_to_100():
    responses = one_day_responses(item_metrics={
        "clicks": 1, "prints": 10, "ctr": 101, "cost": 1,
        "units_quantity": 1, "total_amount": 2, "cvr": 200, "roas": 2,
    })
    responses[2] = response([{"date": "2026-10-18", "clicks": 1, "prints": 10,
                              "ctr": 101, "cost": 1, "units_quantity": 0,
                              "total_amount": 0, "cvr": 200, "roas": 0,
                              "impression_share": 101, "top_impression_share": 20}])
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    campaign = next(row for row in result["daily"] if row["entity_key"] == "campaign:11")
    item = next(row for row in result["daily"] if row["entity_key"].startswith("item:"))
    assert campaign["metrics"]["ctr"] is None
    assert campaign["metrics"]["share"] is None
    assert campaign["metrics"]["topShare"] == 20.0
    assert item["metrics"]["ctr"] is None
    assert item["metrics"]["cvr"] == 200.0
    assert result["complete"] is False
    assert "invalid_metric_value" in result["warnings"]


def test_campaign_zero_is_retained_as_unassigned_group_with_its_metrics_and_items():
    responses = one_day_responses()
    responses[3] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"id": 31, "campaign_id": 0, "title": "Synthetic unassigned group", "status": "ACTIVE",
         "metrics": {"clicks": 4, "prints": 4527, "cost": 142, "ctr": 0.09,
                     "units_quantity": 0, "total_amount": 0, "cvr": 200, "roas": 0}},
    ]})
    responses[4] = response({"date": "2026-10-18", "results": []})
    responses.insert(5, response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "campaign_id": 77, "ad_group_id": 31,
         "title": "Synthetic unassigned item", "status": "active",
         "thumbnail": "https://http2.mlstatic.com/synthetic.jpg",
         "metrics": {"clicks": 4, "prints": 4527, "cost": 142, "ctr": 0.09,
                     "units_quantity": 0, "total_amount": 0, "cvr": 200, "roas": 0}},
    ]}))
    instance, transport = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    unassigned_group = next(entity for entity in result["entities"] if entity["level"] == "group")
    assert unassigned_group == {"key": "group:unassigned:31", "level": "group", "id": "31",
                                "parent_key": None, "name": "Synthetic unassigned group",
                                "status": "ACTIVE", "thumbnail": None, "currency_id": None}
    group_fact = next(fact for fact in result["daily"] if fact["entity_key"] == "group:unassigned:31")
    assert group_fact["metrics"]["clicks"] == 4
    assert group_fact["metrics"]["impressions"] == 4527
    assert group_fact["metrics"]["spend"] == 142.0
    assert group_fact["metrics"]["cvr"] == 200.0
    item = next(entity for entity in result["entities"] if entity["level"] == "item")
    assert item["parent_key"] == "group:unassigned:31"
    assert "group_identity_unusable" not in result["warnings"]
    assert "item_campaign_identity_mismatch" not in result["warnings"]
    assert "daily_item_campaign_mismatch" not in result["warnings"]
    assert result["complete"] is False
    assert "campaign_group_metrics_mismatch" in result["warnings"]
    assert not any("/campaigns/0/" in call["url"] for call in transport.calls)


def test_historical_group_is_attributed_to_its_dated_campaign_not_current_search_assignment():
    fact = {"ad_group_id": 21, "metrics": {"clicks": 8, "prints": 80, "cost": 9,
                                           "units_quantity": 1, "total_amount": 90}}
    responses = historical_group_responses(
        campaign_ids=(100, 200), current_group_campaign=200,
        group_facts={100: [fact]}, item_campaign=0,
    )
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    group_facts = [row for row in result["daily"] if row["entity_key"].startswith("group:")]
    assert result["complete"] is True
    assert [(row["entity_key"], row["metrics"]["clicks"]) for row in group_facts] == [
        ("group:100:21", 8),
    ]
    item = next(entity for entity in result["entities"] if entity["level"] == "item")
    assert item["key"] == "item:21:MLC12345"
    assert item["parent_key"] == "group:100:21"
    assert sum(row["entity_key"] == item["key"] for row in result["daily"]) == 1
    assert "item_campaign_identity_mismatch" not in result["warnings"]


def test_historical_group_fact_replaces_current_unassigned_search_metrics():
    responses = historical_group_responses(
        campaign_ids=(100,), current_group_campaign=0,
        group_facts={100: [{"ad_group_id": 21, "metrics": {"clicks": 8, "prints": 80, "cost": 9,
                                                               "units_quantity": 1, "total_amount": 90}}]},
        unassigned_metrics={"clicks": 99, "prints": 990, "cost": 999}, item_campaign=200,
    )
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    group_facts = [row for row in result["daily"] if row["entity_key"].startswith("group:")]
    assert result["complete"] is True
    assert [(row["entity_key"], row["metrics"]["clicks"]) for row in group_facts] == [
        ("group:100:21", 8),
    ]
    assert sum(row["entity_key"] == "item:21:MLC12345" for row in result["daily"]) == 1


def test_unknown_group_id_and_unverified_cross_campaign_facts_stay_incomplete():
    unknown, _ = reader(historical_group_responses(
        campaign_ids=(100,), current_group_campaign=100,
        group_facts={100: [{"ad_group_id": 99, "metrics": {"clicks": 8}}]},
    ))
    unknown_result = unknown.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")
    assert unknown_result["complete"] is False
    assert "group_daily_identity_unmatched" in unknown_result["warnings"]
    assert not any(row["entity_key"].startswith("group:") for row in unknown_result["daily"])

    duplicate, _ = reader(historical_group_responses(
        campaign_ids=(100, 200), current_group_campaign=200,
        group_facts={100: [{"ad_group_id": 21, "metrics": {"clicks": 8}}],
                     200: [{"ad_group_id": 21, "metrics": {"clicks": 8}}]},
    ))
    duplicate_result = duplicate.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")
    assert duplicate_result["complete"] is False
    assert "group_daily_split_total_mismatch" in duplicate_result["warnings"]
    assert not any(row["entity_key"].startswith("group:") for row in duplicate_result["daily"])
    assert not any(entity["level"] == "item" for entity in duplicate_result["entities"])

    mismatched, _ = reader(historical_group_responses(
        campaign_ids=(100,), current_group_campaign=100,
        group_facts={100: [{"ad_group_id": 21, "campaign_id": 200,
                            "metrics": {"clicks": 8}}]},
    ))
    mismatched_result = mismatched.fetch_segment(
        account(), date_from="2026-10-18", date_to="2026-10-18")
    assert mismatched_result["complete"] is False
    assert "group_daily_campaign_mismatch" in mismatched_result["warnings"]
    assert not any(row["entity_key"].startswith("group:") for row in mismatched_result["daily"])


def test_split_group_metrics_require_matching_total_and_campaign_filtered_member_sums():
    day = "2026-10-18"
    def split_responses(*, filtered=True, group_totals=None):
        group_totals = group_totals or {"clicks": 8, "prints": 80, "cost": 9,
                                       "total_amount": 90, "units_quantity": 4}
        rows = [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 2, "limit": 50}, "results": [
                {"id": 100, "name": "Campaign 100"}, {"id": 200, "name": "Campaign 200"}]}),
            response([{"date": day, "clicks": 3, "prints": 30, "cost": 4,
                       "units_quantity": 1, "total_amount": 40}]),
            response([{"date": day, "clicks": 5, "prints": 50, "cost": 5,
                       "units_quantity": 3, "total_amount": 50}]),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
                {"id": 21, "campaign_id": 200, "title": "Synthetic group", "status": "ACTIVE", "metrics": group_totals}]}),
            response({"date": day, "results": [{"ad_group_id": 21, "metrics": {"clicks": 3, "prints": 30, "cost": 4, "total_amount": 40, "units_quantity": 1}}]}),
            response({"date": day, "results": [{"ad_group_id": 21, "metrics": {"clicks": 5, "prints": 50, "cost": 5, "total_amount": 50, "units_quantity": 3}}]}),
        ]
        for campaign_id, returned_campaign, clicks, prints, cost, units in ((100, 200, 3, 30, 4, 1), (200, 100, 5, 50, 5, 3)):
            member_rows = [{"item_id": "MLC12345", "campaign_id": returned_campaign, "ad_group_id": 21,
                                "title": f"Item {campaign_id}", "metrics": {"clicks": clicks, "prints": prints,
                                   "cost": cost, "total_amount": cost * 10, "units_quantity": units},
                            "thumbnail": "https://http2.mlstatic.com/synthetic.jpg"}]
            if not filtered:
                member_rows = [
                    {"item_id": "MLC12345", "campaign_id": 200, "ad_group_id": 21,
                     "title": "Item", "metrics": {"clicks": 8, "prints": 80, "cost": 9,
                        "total_amount": 90, "units_quantity": 4},
                     "thumbnail": "https://http2.mlstatic.com/synthetic.jpg"},
                ]
            rows.append(response({"paging": {"offset": 0, "total": len(member_rows), "limit": 50}, "results": member_rows}))
        return rows

    instance, transport = reader(split_responses())
    result = instance.fetch_segment(account(), date_from=day, date_to=day)
    groups = [row for row in result["daily"] if row["entity_key"].startswith("group:")]
    items = [row for row in result["daily"] if row["entity_key"].startswith("item:")]
    assert result["complete"] is True, (result["warnings"], result["daily"])
    assert {(row["entity_key"], row["metrics"]["clicks"]) for row in groups} == {
        ("group:100:21", 3), ("group:200:21", 5)}
    assert {(row["entity_key"], row["metrics"]["clicks"]) for row in items} == {
        ("item:100:21:MLC12345", 3), ("item:200:21:MLC12345", 5)}
    item_calls = [call for call in transport.calls if "/ad_groups/21/ads?" in call["url"]]
    assert [parse_qs(urlsplit(call["url"]).query).get("filters[campaign_id]") for call in item_calls] == [["100"], ["200"]]

    ignored, _ = reader(split_responses(filtered=False))
    ignored_result = ignored.fetch_segment(account(), date_from=day, date_to=day)
    assert ignored_result["complete"] is False
    assert "item_campaign_metrics_mismatch" in ignored_result["warnings"]

    bad_total, _ = reader(split_responses(group_totals={"clicks": 9, "prints": 80, "cost": 9, "units_quantity": 4}))
    bad_total_result = bad_total.fetch_segment(account(), date_from=day, date_to=day)
    assert bad_total_result["complete"] is False
    assert "group_daily_split_total_mismatch" in bad_total_result["warnings"]


def test_same_campaign_duplicate_group_daily_facts_remain_incomplete():
    duplicate, _ = reader(historical_group_responses(
        campaign_ids=(100,), current_group_campaign=100,
        group_facts={100: [
            {"ad_group_id": 21, "metrics": {"clicks": 8}},
            {"ad_group_id": 21, "metrics": {"clicks": 8}},
        ]},
    ))

    result = duplicate.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "group_daily_duplicate" in result["warnings"] or "group_daily_identity_ambiguous" in result["warnings"]
    assert not any(row["entity_key"].startswith("group:") for row in result["daily"])


def test_campaign_without_current_groups_is_still_queried_for_historical_daily_facts():
    instance, transport = reader([
        response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
        response({"paging": {"offset": 0, "total": 2, "limit": 50}, "results": [
            {"id": 100, "name": "Campaign 100"}, {"id": 200, "name": "Campaign 200"},
        ]}),
            response([{"date": "2026-10-18", "clicks": 0, "prints": 0, "cost": 0,
                       "units_quantity": 0, "total_amount": 0}]),
            response([{"date": "2026-10-18", "clicks": 0, "prints": 0, "cost": 0,
                       "units_quantity": 0, "total_amount": 0}]),
        response({"paging": {"offset": 0, "total": 0, "limit": 50}, "results": []}),
        response({"date": "2026-10-18", "results": []}),
        response({"date": "2026-10-18", "results": []}),
    ])

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is True
    assert any("/campaigns/100/ad_groups/metrics?" in call["url"] for call in transport.calls)
    assert any("/campaigns/200/ad_groups/metrics?" in call["url"] for call in transport.calls)


def test_daily_item_parent_tracks_campaign_change_across_daily_segments():
    first = historical_group_responses(
        campaign_ids=(100,), current_group_campaign=200,
        group_facts={100: [{"ad_group_id": 21, "metrics": {"clicks": 8, "prints": 80, "cost": 9,
                                                               "units_quantity": 1, "total_amount": 90}}]},
        day="2026-10-17",
    )
    second = historical_group_responses(
        campaign_ids=(200,), current_group_campaign=200,
        group_facts={200: [{"ad_group_id": 21, "metrics": {"clicks": 5, "prints": 50, "cost": 6,
                                                               "units_quantity": 1, "total_amount": 60}}]},
        day="2026-10-18",
    )
    instance, _ = reader(first + second)

    historical = instance.fetch_segment(account(), date_from="2026-10-17", date_to="2026-10-17")
    current = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    for result in (historical, current):
        assert result["complete"] is True
        assert sum(row["entity_key"] == "item:21:MLC12345" for row in result["daily"]) == 1
    historical_item = next(entity for entity in historical["entities"] if entity["level"] == "item")
    current_item = next(entity for entity in current["entities"] if entity["level"] == "item")
    assert historical_item["key"] == current_item["key"]
    assert historical_item["parent_key"] == "group:100:21"
    assert current_item["parent_key"] == "group:200:21"


def test_campaign_zero_range_metrics_are_not_fabricated_as_daily_facts():
    responses = one_day_responses()
    responses[3] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"id": 31, "campaign_id": 0, "title": "Synthetic unassigned group", "status": "ACTIVE",
         "metrics": {"clicks": 4, "prints": 4527, "cost": 142, "ctr": 0.09}},
    ]})
    instance, _ = reader(responses, max_calls=4)

    result = instance.fetch_segment(account(), date_from="2026-10-17", date_to="2026-10-18")

    assert any(entity["key"] == "group:unassigned:31" and entity["parent_key"] is None
               for entity in result["entities"])
    assert not any(fact["entity_key"] == "group:unassigned:31" for fact in result["daily"])
    assert "unassigned_group_range_not_daily" in result["warnings"]
    assert result["complete"] is False


def test_unassigned_group_without_search_metrics_stays_incomplete():
    responses = one_day_responses()
    responses[3] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"id": 31, "campaign_id": 0, "title": "Synthetic unassigned group", "status": "ACTIVE"},
    ]})
    instance, _ = reader(responses, max_calls=4)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert any(entity["key"] == "group:unassigned:31" for entity in result["entities"])
    assert not any(fact["entity_key"] == "group:unassigned:31" for fact in result["daily"])
    assert "unassigned_group_metrics_missing" in result["warnings"]
    assert result["complete"] is False


def test_unassigned_group_requires_exact_group_identity_even_if_campaign_differs():
    responses = one_day_responses()
    responses[3] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"id": 31, "campaign_id": 0, "title": "Synthetic unassigned group", "status": "ACTIVE",
         "metrics": {"clicks": 0, "prints": 0}},
    ]})
    responses[4] = response({"date": "2026-10-18", "results": []})
    responses.insert(5, response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "campaign_id": 77,
         "title": "Synthetic missing-group item", "status": "active"},
    ]}))
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert "item_campaign_identity_mismatch" not in result["warnings"]
    assert "item_group_identity_mismatch" in result["warnings"]
    assert not any(entity["level"] == "item" for entity in result["entities"])
    assert result["complete"] is False


def test_accepts_existing_daily_group_response_list_and_id_field_shape():
    responses = one_day_responses()
    responses[2] = response([{"date": "2026-10-18", "clicks": 5, "prints": 20,
                              "cost": 4, "units_quantity": 1, "total_amount": 40}])
    responses[4] = response([{"date": "2026-10-18", "results": [
        {"id": 21, "campaign_id": 11, "clicks": 5, "prints": 20,
         "ctr": 25, "cost": 4, "total_amount": 40,
         "cvr": 10, "roas": 2, "units_quantity": 1}
    ]}])
    responses[5] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "campaign_id": 11, "ad_group_id": 21,
         "title": "Synthetic item", "metrics": {"clicks": 5, "prints": 20, "cost": 4,
             "total_amount": 40, "units_quantity": 1}}
    ]})
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    group_fact = next(row for row in result["daily"] if row["entity_key"] == "group:11:21")
    assert result["complete"] is True
    assert group_fact["metrics"]["clicks"] == 5
    assert group_fact["metrics"]["impressions"] == 20


def test_malformed_group_daily_row_marks_segment_incomplete():
    responses = one_day_responses()
    responses[4] = response({"date": "2026-10-18", "results": [None]})
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "malformed_group_daily_row" in result["warnings"]


def test_null_and_missing_metrics_remain_unknown_and_block_complete_coverage():
    responses = one_day_responses(item_metrics={"clicks": None, "prints": None,
                                               "cost": None, "total_amount": None})
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    item_fact = next(row for row in result["daily"] if row["entity_key"].startswith("item:"))
    assert result["complete"] is False
    assert item_fact["metrics"]["clicks"] is None
    assert item_fact["metrics"]["impressions"] is None
    assert item_fact["metrics"]["spend"] is None
    assert item_fact["metrics"]["revenue"] is None


def test_malformed_campaign_daily_date_marks_segment_incomplete():
    responses = one_day_responses()
    responses[2] = response([{"date": "not-a-date", "clicks": 1, "prints": 2}])
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "campaign_coverage_incomplete" in result["warnings"]
    assert "daily_date_invalid" in result["warnings"]


def test_multiday_item_results_come_from_separate_single_day_queries():
    base = one_day_responses()
    base[2] = response([
        {"date": "2026-10-17", "clicks": 1, "prints": 10, "cost": 2},
        {"date": "2026-10-18", "clicks": 2, "prints": 20, "cost": 4},
    ])
    base[4] = response({"date": "2026-10-17", "results": []})
    base.insert(5, response({"date": "2026-10-18", "results": []}))
    base[6] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "campaign_id": 11, "ad_group_id": 21,
         "title": "Synthetic item", "thumbnail": "https://http2.mlstatic.com/synthetic.jpg"}
    ]})
    base.append(response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "clicks": 1, "prints": 10, "cost": 2}
    ]}))
    base.append(response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        {"item_id": "MLC12345", "clicks": 2, "prints": 20, "cost": 4}
    ]}))
    instance, transport = reader(base)

    result = instance.fetch_segment(account(), date_from="2026-10-17", date_to="2026-10-18")

    item_facts = sorted((row for row in result["daily"] if row["entity_key"].startswith("item:")),
                        key=lambda row: row["date"])
    assert [row["date"] for row in item_facts] == ["2026-10-17", "2026-10-18"]
    assert [row["metrics"]["spend"] for row in item_facts] == [2.0, 4.0]
    item_calls = [call for call in transport.calls if "/ad_groups/21/ads?" in call["url"]]
    assert len(item_calls) == 3  # one membership/range query plus one query per day
    day_ranges = [parse_qs(urlsplit(call["url"]).query) for call in item_calls[1:]]
    assert [query["date_from"] for query in day_ranges] == [["2026-10-17"], ["2026-10-18"]]
    assert all(query["date_from"] == query["date_to"] for query in day_ranges)


def test_thumbnail_fallback_is_cached_across_daily_segments_for_the_account():
    def with_missing_thumbnail():
        rows = one_day_responses()
        rows[-1] = response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
            {"item_id": "MLC12345", "campaign_id": 11, "ad_group_id": 21,
             "title": "Synthetic item", "status": "active"}
        ]})
        return rows

    first = with_missing_thumbnail()
    first.append(response({"id": "MLC12345", "secure_thumbnail": "https://http2.mlstatic.com/fallback.jpg"}))
    second = with_missing_thumbnail()
    instance, transport = reader(first + second)

    first_result = instance.fetch_segment(account(), date_from="2026-10-17", date_to="2026-10-17")
    second_result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    expected = "https://http2.mlstatic.com/fallback.jpg"
    assert next(row for row in first_result["entities"] if row["level"] == "item")["thumbnail"] == expected
    assert next(row for row in second_result["entities"] if row["level"] == "item")["thumbnail"] == expected
    assert sum("/items/MLC12345" in call["url"] for call in transport.calls) == 1


def test_upstream_group_daily_failure_marks_partial_coverage_and_keeps_other_facts():
    instance, _ = reader(one_day_responses(group_status=503))

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "group_coverage_incomplete" in result["warnings"]
    assert any(row["entity_key"] == "campaign:11" for row in result["daily"])
    assert any(row["entity_key"] == "item:21:MLC12345" for row in result["daily"])
    assert not any(row["entity_key"] == "group:11:21" for row in result["daily"])


def test_call_cap_returns_incomplete_coverage_instead_of_retrying_or_claiming_success():
    instance, transport = reader(one_day_responses(), max_calls=4)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert len(transport.calls) == 4
    assert "group_coverage_incomplete" in result["warnings"]


def test_empty_group_day_stays_a_gap_and_is_not_fabricated_as_zero():
    responses = one_day_responses()
    responses[4] = response({"date": "2026-10-18", "results": []})
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "campaign_group_metrics_mismatch" in result["warnings"]
    assert not any(row["entity_key"] == "group:11:21" for row in result["daily"])


def test_regular_group_nonzero_summary_with_empty_members_is_incomplete():
    responses = one_day_responses()
    responses[5] = response({"paging": {"offset": 0, "total": 0, "limit": 50}, "results": []})
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "group_item_metrics_mismatch" in result["warnings"]


def test_regular_group_zero_summary_with_empty_members_is_complete():
    responses = one_day_responses(item_metrics={
        "clicks": 0, "prints": 0, "cost": 0, "units_quantity": 0, "total_amount": 0,
    })
    responses[5] = response({"paging": {"offset": 0, "total": 0, "limit": 50}, "results": []})
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is True


def test_regular_group_member_missing_additive_metric_is_incomplete():
    responses = one_day_responses(item_metrics={
        "clicks": 0, "prints": 8, "cost": 0, "units_quantity": 2,
        # total_amount intentionally omitted to stay unknown
    })
    instance, _ = reader(responses)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert result["complete"] is False
    assert "group_item_metrics_mismatch" in result["warnings"]


def test_no_store_entity_is_emitted_and_page_requests_are_bounded():
    instance, transport = reader(one_day_responses(), max_calls=6)

    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")

    assert all(entity["level"] != "store" for entity in result["entities"])
    assert len(transport.calls) == 6


def test_product_history_does_not_require_ad_or_advertiser_and_accepts_real_zeroes():
    instance, transport = reader([
        response(dict(id="MLC123",site_id="MLC",currency_id="CLP",price=100,available_quantity=0,
                      start_time="2026-10-12T12:00:00Z",user_product_id="MLCU123",seller_id=7)),
        response(dict(item_id="MLC123",date_from="2026-10-17T00:00:00Z",date_to="2026-10-18T00:00:00Z",
                      total_visits=0,unit="day",results=[dict(date="2026-10-17T00:00:00Z",total=0)])),
        response(dict(id="MLCU123",user_id=7,family_id=123)),
    ])
    projection = instance.product_history(account(),"MLC123",date(2026,10,18),1)
    assert projection["family"]=="123" and projection["started"]=="2026-10-12"
    assert projection["days"][0][1]==0 and projection["price"]==100 and projection["stock"]==0
    assert len(transport.calls)==3 and all(c["method"]=="GET" for c in transport.calls)


def test_product_history_never_matches_another_account_or_fabricates_failed_days():
    instance,_ = reader([
        response(dict(id="MLC123",site_id="MLC",user_product_id="MLCU123",seller_id=7)),
        response({},429),
    ])
    projection = instance.product_history(account(),"MLC123",date(2026,10,18),1)
    assert projection["throttle"] and projection["days"]==[] and projection["family"] is None


def test_mlc_sparse_daily_labels_follow_window_offset_and_reconcile_total():
    read = MercadoAdsAnalyticsReader._visit_days
    end = date(2026, 9, 5)
    rows = [dict(date="2026-09-04T00:00:00Z", total=4), dict(date="2026-09-02T00:00:00Z", total=2)]
    window = dict(item_id="MLC123", unit="day", last=3, total_visits=6,
                  date_from="2026-09-02T00:00:00-04:00", date_to="2026-09-05T00:00:00-04:00", results=rows)
    days = read(window, "MLC123", end, 3)
    assert [v[1] for v in days] == [2, 0, 4]
    assert days[1] == ("2026-09-03", 0, "2026-09-03T00:00:00-04:00", "2026-09-04T00:00:00-04:00")
    assert days[0][2] == window["date_from"] and days[-1][3] == window["date_to"]
    empty = dict(window, last=1, date_from=days[2][2], total_visits=0, results=[])
    assert read(empty, "MLC123", end, 1) == [(days[2][0], 0, *days[2][2:])]
    for change in (dict(last=4), dict(last=True), dict(total_visits=7), dict(results=[]),
                   dict(date_from="2026-09-02T04:00:00Z"), dict(date_to="2026-09-05T00:00:00-03:00"),
                   dict(results=rows+[dict(rows[0], total=0)]),
                   dict(results=[dict(rows[0], date="2026-09-05T00:00:00Z"), rows[1]]),
                   dict(results=[dict(rows[0], date="2026-09-04T01:00:00Z"), rows[1]]),
                   dict(results=[dict(rows[0], total=-1), rows[1]], total_visits=1),
                   dict(results=[dict(rows[0], total=True), rows[1]], total_visits=3)):
        assert not read(dict(window, **change), "MLC123", end, 3)
    del window["last"]
    assert not read(window, "MLC123", end, 3)


def test_only_items_whose_every_group_reconciles_can_supplement_product_report():
    responses = one_day_responses()
    def unpack(i):
        return json.loads(responses[i][2])
    groups = unpack(3)
    groups["paging"]["total"] = 2
    groups["results"].append(dict(groups["results"][0], id=22))
    summary = unpack(4)
    discrepancy = dict(summary["results"][0]["metrics"], prints=0, units_quantity=0, total_amount=0)
    summary["results"].append(dict(ad_group_id=22, metrics=discrepancy))
    responses[3:5] = [response(groups), response(summary)]
    good = unpack(5)
    original = good["results"][0]
    good["results"].append(dict(original, item_id="MLC67890", metrics=discrepancy))
    good["paging"]["total"] = 2
    responses[5] = response(good)
    responses.append(response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
        dict(original, ad_group_id=22, metrics=dict(discrepancy, prints=1))]}))
    instance, _ = reader(responses)
    result = instance.fetch_segment(account(), date_from="2026-10-18", date_to="2026-10-18")
    assert not result["complete"]
    assert "group_item_metrics_mismatch" in result["warnings"]
    assert result["verified_item_keys"] == ["item:21:MLC67890"]
