"""Offline end-to-end tests for the schema v2 ads snapshot orchestrator.

Every HTTP request is served by a fake request callable bound to the real
``AdsApiClient``, so audits, pagination and raw response retention are
exercised exactly as in production.  No filesystem state, no network and no
credentials are involved.

The suite covers the eight acceptance scenario groups of the frozen Ads Fact
Collector V2 design:

1.  schema v2 top-level contract with uppercase statuses and no v1 leftovers;
2.  default period of the three most recent fully completed Santiago days;
3.  explicit closed intervals split into at most 90-day windows with per-day
    request contexts for the daily facts;
4.  full traceability: every observation links to a request audit and raw
    response; empty results stay empty;
5.  historical ad group facts use the metrics-request campaign_id, never the
    current membership; ad facts use item_id as the sole identity;
6.  partial failures are visible (PARTIAL_SUCCESS, sanitised errors) while
    already-collected facts are kept;
7.  main-query failures (discovery/site/period/campaign listing) are FAILED
    with stable, sanitised errors;
8.  redaction and determinism.
"""
from __future__ import annotations

import json
import re
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mercado_ops.core.ads_snapshot import (
    COLLECTOR_VERSION,
    SCHEMA_VERSION,
    AdsSnapshotRequest,
    build_ads_snapshot,
)
from mercado_ops.meli.ads_api import AdsApiClient
from mercado_ops.meli.api_client import MeliApiResponse

NOW = datetime(2026, 8, 27, 5, 0, 0, tzinfo=timezone.utc)  # Santiago 2026-08-27 01:00 (-04)
DEFAULT_DAYS = ("2026-08-24", "2026-08-25", "2026-08-26")
MLC, ADV = "MLC", 12345

TOP_LEVEL_KEYS = [
    "schema_version",
    "collector_version",
    "status",
    "snapshot_metadata",
    "advertiser_state_observations",
    "campaign_state_observations",
    "ad_group_state_observations",
    "ad_state_observations",
    "campaign_daily_metric_observations",
    "ad_group_daily_metric_observations",
    "ad_daily_metric_observations",
    "api_request_audits",
    "raw_responses",
    "collector_errors",
]
V1_KEYS = ("products", "product_ads", "metrics_summary", "api_calls", "errors")
CREDENTIAL_MARKERS = ("Bearer", "Authorization", "access_token", "refresh_token", "client_secret")
UTC_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
SITE_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")


def day_range(start_iso: str, end_iso: str) -> list[str]:
    days = []
    cursor, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
    while cursor <= end:
        days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def parse_query(path: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(path).query).items()}


def paged_body(rows, offset=0, limit=100):
    return {"results": rows, "paging": {"total": len(rows), "offset": offset, "limit": limit}}


class Backend:
    """Offline response generator for the real AdsApiClient."""

    def __init__(self):
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.advertisers = [
            {"advertiser_id": ADV, "site_id": MLC, "advertiser_name": "SHOP", "account_name": "MLC-SHOP"}
        ]
        self.campaign_rows = [{"id": "200", "name": "Paused", "status": "paused"}]
        self.ad_group_rows = [
            {"id": "g-1", "type": "ITEM", "campaign_id": "200", "status": "ACTIVE"},
            {"id": "g-fam", "type": "FAMILY", "campaign_id": "200", "status": "ACTIVE"},
        ]
        # current ad/items under each ad group (state rows)
        self.item_state = {
            "g-1": [{"item_id": "MLC123", "type": "ITEM", "status": "ACTIVE"}],
            "g-fam": [{"item_id": "MLC456", "type": "FAMILY", "status": "ACTIVE"}],
        }

    # -- response helpers ----------------------------------------------------
    def ok(self, body):
        return MeliApiResponse(200, body, {})

    def error(self, status, body=None):
        return MeliApiResponse(status, body or {"message": "boom"}, {})

    # -- endpoint handlers (override in tests to inject failures) ------------
    def discovery(self, query):
        return self.ok({"advertisers": self.advertisers})

    def campaign_listing(self, query):
        return self.ok(paged_body(self.campaign_rows, int(query.get("offset", "0"))))

    def ad_group_listing(self, query):
        return self.ok(paged_body(self.ad_group_rows, int(query.get("offset", "0"))))

    def campaign_detail(self, query):
        campaign_id = query.get("campaign_id", "200")
        rows = []
        for day in day_range(query["date_from"], query["date_to"]):
            rows.append(
                {
                    "campaign_id": campaign_id,
                    "date": day,
                    "prints": 100,
                    "clicks": 3,
                    "cost": 300.5,
                    "impression_share": 0.42,
                    "health": {"status": "ok"},
                }
            )
        return self.ok(rows)

    def ad_group_metrics(self, query):
        campaign_id = query.get("campaign_id", "200")
        day = query["date_from"]
        results = []
        for group in self.ad_group_rows:
            if str(group.get("campaign_id")) == campaign_id:
                results.append(
                    {
                        "ad_group_id": group["id"],
                        "metrics": {"clicks": 2, "prints": 40, "cost": 120.5},
                    }
                )
        # official date-bucket shape: one bucket per requested day
        return self.ok([{"date": day, "results": results}])

    def ads_state(self, query):
        ad_group_id = query.get("ad_group_id")
        return self.ok(paged_body(list(self.item_state.get(ad_group_id, [])), int(query.get("offset", "0"))))

    def ads_daily(self, query):
        ad_group_id = query.get("ad_group_id")
        day = query["date_from"]
        rows = []
        for row in self.item_state.get(ad_group_id, []):
            rows.append(
                {"item_id": row["item_id"], "date": day, "prints": 5, "clicks": 1, "cost": 25.0}
            )
        return self.ok(paged_body(rows, int(query.get("offset", "0"))))

    # -- router ---------------------------------------------------------------
    def request(self, path, workspace, store, *, headers):
        raw_path = urlsplit(path).path
        query = parse_query(path)
        self.calls.append((raw_path, query))
        if raw_path == "/advertising/advertisers":
            return self.discovery(query)
        if raw_path.endswith("/product_ads/campaigns/search"):
            return self.campaign_listing(query)
        if raw_path.endswith("/product_ads/ad_groups/search"):
            return self.ad_group_listing(query)
        match = re.match(r"^/advertising/MLC/product_ads/campaigns/(?P<cid>[^/]+)/ad_groups/metrics$", raw_path)
        if match:
            query["campaign_id"] = match.group("cid")
            return self.ad_group_metrics(query)
        match = re.match(r"^/advertising/MLC/product_ads/campaigns/(?P<cid>[^/]+)$", raw_path)
        if match:
            query["campaign_id"] = match.group("cid")
            return self.campaign_detail(query)
        match = re.match(r"^/advertising/MLC/product_ads/ad_groups/(?P<gid>[^/]+)/ads$", raw_path)
        if match:
            query["ad_group_id"] = match.group("gid")
            if "metrics" in query:
                return self.ads_daily(query)
            return self.ads_state(query)
        raise AssertionError(f"unexpected request path: {raw_path} {query!r}")


def client_for(backend: Backend, tmp_path) -> AdsApiClient:
    return AdsApiClient(Path(tmp_path), "shop-mlc", backend.request)


def build(backend: Backend, tmp_path, date_from=None, date_to=None, now=NOW):
    return build_ads_snapshot(
        AdsSnapshotRequest("shop-mlc", Path(tmp_path), date_from, date_to),
        client=client_for(backend, tmp_path),
        now=now,
    )


def audits_by(out, operation):
    return [audit for audit in out["api_request_audits"] if audit["operation"] == operation]


def request_ids(out):
    return {audit["request_id"] for audit in out["api_request_audits"]}


def rendered_no_credentials(value) -> bool:
    blob = json.dumps(value)
    return not any(marker in blob for marker in CREDENTIAL_MARKERS)


class SchemaAndDefaultPeriodTests(unittest.TestCase):
    def test_success_top_level_schema_v2_and_default_three_day_period(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            backend = Backend()
            out = build(backend, raw)

        # status and envelope
        self.assertEqual(out["status"], "SUCCESS")
        self.assertEqual(out["schema_version"], SCHEMA_VERSION)
        self.assertEqual(out["schema_version"], 2)
        self.assertEqual(out["collector_version"], COLLECTOR_VERSION)
        self.assertEqual(list(out), TOP_LEVEL_KEYS)
        self.assertEqual(list(out["snapshot_metadata"]), ["generated_at", "store_key", "site_id", "site_timezone", "period", "windows"])
        self._assert_no_v1_keys(out)
        self.assertTrue(UTC_ISO.fullmatch(out["snapshot_metadata"]["generated_at"]))
        self.assertEqual(out["snapshot_metadata"]["store_key"], "shop-mlc")
        self.assertEqual(out["snapshot_metadata"]["site_id"], "MLC")
        self.assertEqual(out["snapshot_metadata"]["site_timezone"], "America/Santiago")
        self.assertEqual(
            out["snapshot_metadata"]["period"],
            {"date_from": "2026-08-24", "date_to": "2026-08-26", "defaulted": True},
        )
        self.assertEqual(out["snapshot_metadata"]["windows"], [{"date_from": "2026-08-24", "date_to": "2026-08-26"}])

        # current state observations
        advertiser = out["advertiser_state_observations"]
        self.assertEqual(len(advertiser), 1)
        self.assertEqual(advertiser[0]["advertiser_id"], ADV)
        self.assertEqual(advertiser[0]["site_id"], "MLC")
        self.assertEqual(advertiser[0]["advertiser_name"], "SHOP")
        campaigns = out["campaign_state_observations"]
        self.assertEqual(len(campaigns), 1)
        self.assertEqual(campaigns[0]["campaign_id"], "200")
        self.assertEqual(campaigns[0]["status"], "paused")
        self.assertEqual(campaigns[0]["advertiser_id"], ADV)
        groups = out["ad_group_state_observations"]
        self.assertEqual([g["ad_group_id"] for g in groups], ["g-1", "g-fam"])
        self.assertEqual(groups[0]["campaign_id"], "200")
        self.assertEqual({g["type"] for g in groups}, {"ITEM", "FAMILY"})
        ads = out["ad_state_observations"]
        self.assertEqual({a["item_id"] for a in ads}, {"MLC123", "MLC456"})
        self.assertFalse(any("ad_id" in a for a in ads))

        # daily metric observations: one per entity per day
        campaign_daily = out["campaign_daily_metric_observations"]
        self.assertEqual([o["metric_date"] for o in campaign_daily], list(DEFAULT_DAYS))
        self.assertEqual(campaign_daily[0]["campaign_id"], "200")
        self.assertEqual(campaign_daily[0]["prints"], 100)
        self.assertEqual(campaign_daily[0]["impression_share_api_raw"], 0.42)
        self.assertEqual(campaign_daily[0]["health"], {"status": "ok"})
        group_daily = out["ad_group_daily_metric_observations"]
        self.assertEqual(len(group_daily), 6)
        self.assertEqual({(o["ad_group_id"], o["metric_date"]) for o in group_daily},
                         {(g, d) for g in ("g-1", "g-fam") for d in DEFAULT_DAYS})
        ad_daily = out["ad_daily_metric_observations"]
        self.assertEqual(len(ad_daily), 6)
        self.assertEqual({(o["item_id"], o["metric_date"]) for o in ad_daily},
                         {(i, d) for i in ("MLC123", "MLC456") for d in DEFAULT_DAYS})
        self.assertFalse(any("ad_id" in o for o in ad_daily))

        # v1 aggregate sections and nested structures are gone everywhere;
        # (audit ``path`` values legitimately contain the ``product_ads``
        # resource segment, so only key-level checks apply to that name)
        for key in ("metrics_summary", "ad_group_metrics_daily"):
            self.assertNotIn(key, json.dumps(out))
        self.assertNotIn("clicks_3d", json.dumps(out))
        self.assertEqual(out["collector_errors"], [])
        self.assertTrue(rendered_no_credentials(out))

    def _assert_no_v1_keys(self, value):
        """No dict key anywhere (raw bodies included) carries a v1 section name."""
        if isinstance(value, dict):
            for key, item in value.items():
                self.assertNotIn(key, V1_KEYS, f"legacy key {key!r} re-emerged")
                self._assert_no_v1_keys(item)
        elif isinstance(value, list):
            for item in value:
                self._assert_no_v1_keys(item)

    def test_success_request_plan_and_single_day_audits(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            backend = Backend()
            out = build(backend, raw)
            backend_calls = backend.calls

        self.assertEqual(len(out["api_request_audits"]), len(backend_calls))
        self.assertEqual(len(out["raw_responses"]), len(backend_calls))
        operations = [a["operation"] for a in out["api_request_audits"]]
        # 1 discovery + 1 campaign search + 1 ad group search + 1 campaign
        # detail + 3 single-day ad group metrics + 2 * (1 ads state + 3 daily)
        self.assertEqual(operations.count("discover"), 1)
        self.assertEqual(operations.count("campaign_search"), 1)
        self.assertEqual(operations.count("ad_group_search"), 1)
        self.assertEqual(operations.count("campaign_detail"), 1)
        self.assertEqual(operations.count("campaign_ad_group_metrics"), 3)
        self.assertEqual(operations.count("ad_group_ads"), 8)
        self.assertEqual(operations[0], "discover")

        discovery = audits_by(out, "discover")[0]
        self.assertEqual(discovery["api_version"], "1")
        self.assertEqual(discovery["path"], "/advertising/advertisers")
        for audit in out["api_request_audits"][1:]:
            self.assertEqual(audit["api_version"], "2")

        detail = audits_by(out, "campaign_detail")[0]
        self.assertEqual(detail["aggregation_type"], "DAILY")
        self.assertEqual((detail["date_from"], detail["date_to"]), ("2026-08-24", "2026-08-26"))

        for operation in ("campaign_ad_group_metrics",):
            for audit in audits_by(out, operation):
                self.assertEqual(audit["date_from"], audit["date_to"])
                self.assertIn(audit["date_from"], DEFAULT_DAYS)
        ad_group_ads = audits_by(out, "ad_group_ads")
        # index 0 is the windowed current-state listing (no metrics requested);
        # every metrics-bearing request is a single-day fact request
        self.assertEqual(
            (ad_group_ads[0]["date_from"], ad_group_ads[0]["date_to"]),
            ("2026-08-24", "2026-08-26"),
        )
        self.assertNotIn("metrics", ad_group_ads[0]["query_params"])
        for audit in ad_group_ads:
            if "metrics" in audit["query_params"]:
                self.assertEqual(audit["date_from"], audit["date_to"])
                self.assertIn(audit["date_from"], DEFAULT_DAYS)
        self.assertIn("metrics", ad_group_ads[2]["query_params"])
        self.assertNotIn("metrics", ad_group_ads[4]["query_params"])  # g-fam state listing

    def test_every_fact_traces_to_audit_and_raw_response(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            out = build(Backend(), raw)

        audit_ids = request_ids(out)
        raw_ids = {entry["request_id"] for entry in out["raw_responses"]}
        self.assertEqual(raw_ids, audit_ids)
        self.assertEqual(len(audit_ids), len(out["api_request_audits"]))
        for array_name in (
            "advertiser_state_observations",
            "campaign_state_observations",
            "ad_group_state_observations",
            "ad_state_observations",
            "campaign_daily_metric_observations",
            "ad_group_daily_metric_observations",
            "ad_daily_metric_observations",
        ):
            for observation in out[array_name]:
                self.assertIn(observation["request_id"], audit_ids, array_name)
                self.assertTrue(UTC_ISO.fullmatch(observation["observed_at_utc"]), observation)
                self.assertTrue(SITE_ISO.fullmatch(observation["observed_at_site_timezone"]), observation)
                self.assertEqual(observation["site_id"], "MLC")
                self.assertEqual(observation["site_timezone"], "America/Santiago")
        for entry in out["raw_responses"]:
            self.assertTrue(entry["raw_response_hash"].startswith("sha256:"))
            self.assertIsInstance(entry["body"], (dict, list))
        for audit in out["api_request_audits"]:
            self.assertTrue(UTC_ISO.fullmatch(audit["requested_at_utc"]))
            self.assertTrue(UTC_ISO.fullmatch(audit["response_received_at"]))
        self.assertTrue(rendered_no_credentials(out))

    def test_observation_observed_at_matches_its_request_audit(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            out = build(Backend(), raw)
        audits = {audit["request_id"]: audit for audit in out["api_request_audits"]}
        for observation in out["ad_group_daily_metric_observations"] + out["ad_daily_metric_observations"]:
            audit = audits[observation["request_id"]]
            self.assertEqual(observation["observed_at_utc"], audit["response_received_at"])

    def test_explicit_short_range_is_not_defaulted(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            out = build(Backend(), raw, "2026-08-25", "2026-08-26")
        self.assertEqual(out["status"], "SUCCESS")
        self.assertEqual(
            out["snapshot_metadata"]["period"],
            {"date_from": "2026-08-25", "date_to": "2026-08-26", "defaulted": False},
        )
        dates = {o["metric_date"] for o in out["ad_daily_metric_observations"]}
        self.assertEqual(dates, {"2026-08-25", "2026-08-26"})


class EmptyResultTests(unittest.TestCase):
    def test_empty_results_stay_empty_without_synthetic_rows(self):
        import tempfile
        backend = Backend()
        backend.campaign_rows = []
        backend.ad_group_rows = []
        backend.item_state = {}
        with tempfile.TemporaryDirectory() as raw:
            out = build(backend, raw)
        self.assertEqual(out["status"], "SUCCESS")
        # the advertiser was discovered; campaigns/groups/ads are all empty
        self.assertEqual(len(out["advertiser_state_observations"]), 1)
        self.assertEqual(out["campaign_state_observations"], [])
        self.assertEqual(out["ad_group_state_observations"], [])
        self.assertEqual(out["ad_state_observations"], [])
        self.assertEqual(out["campaign_daily_metric_observations"], [])
        self.assertEqual(out["ad_group_daily_metric_observations"], [])
        self.assertEqual(out["ad_daily_metric_observations"], [])
        self.assertEqual(out["collector_errors"], [])
        # the empty listings are still audited as empty results
        empty_audits = [a for a in out["api_request_audits"] if a["results_empty"]]
        self.assertEqual({a["operation"] for a in empty_audits}, {"campaign_search", "ad_group_search"})
        for array_name in (
            "campaign_daily_metric_observations",
            "ad_group_daily_metric_observations",
            "ad_daily_metric_observations",
        ):
            self.assertEqual(out[array_name], [])

    def test_single_day_with_no_group_metrics_produces_no_zero_rows(self):
        import tempfile
        class Sparse(Backend):
            def ad_group_metrics(self, query):
                return self.ok([])  # campaign has no ad group rows that day
        with tempfile.TemporaryDirectory() as raw:
            out = build(Sparse(), raw)
        self.assertEqual(out["status"], "SUCCESS")
        self.assertEqual(out["ad_group_daily_metric_observations"], [])
        self.assertEqual(out["collector_errors"], [])
        audit = audits_by(out, "campaign_ad_group_metrics")[0]
        self.assertTrue(audit["results_empty"])


class DateBucketMetricsIntegrationTests(unittest.TestCase):
    def test_real_date_bucket_payload_maps_to_identity_date_and_nested_metrics(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            out = build(Backend(), raw)

        self.assertEqual(out["status"], "SUCCESS")
        group_daily = out["ad_group_daily_metric_observations"]
        self.assertEqual(len(group_daily), 6)
        by_group_day = {(o["ad_group_id"], o["metric_date"]): o for o in group_daily}
        self.assertEqual(
            set(by_group_day),
            {(g, d) for g in ("g-1", "g-fam") for d in DEFAULT_DAYS},
        )
        for observation in group_daily:
            self.assertEqual(observation["campaign_id"], "200")
            self.assertEqual(observation["advertiser_id"], ADV)
            # the bucket result row becomes a nested-metrics fact carrying the
            # inherited response date; the bucket wrapper never leaks through
            self.assertEqual(
                observation["metrics"], {"clicks": 2, "prints": 40, "cost": 120.5}
            )
            self.assertNotIn("results", observation)
        # expanding the official buckets drops no ad group row and invents no
        # identity: no missing_identity error reaches the collector
        self.assertEqual(out["collector_errors"], [])
        self.assertNotIn("missing_identity", json.dumps(out))
        # raw responses still carry the official bucket shape untouched
        raw_by_id = {entry["request_id"]: entry for entry in out["raw_responses"]}
        for audit in audits_by(out, "campaign_ad_group_metrics"):
            body = raw_by_id[audit["request_id"]]["body"]
            self.assertIsInstance(body, list)
            self.assertEqual(len(body), 1)  # one bucket per single-day request
            bucket = body[0]
            self.assertEqual(bucket["date"], audit["date_from"])
            self.assertEqual(sorted(bucket), ["date", "results"])
            self.assertIsInstance(bucket["results"], list)


class WindowSplittingTests(unittest.TestCase):
    RANGE = ("2026-06-01", "2026-08-31")  # 92 natural days -> 90 + 2

    def test_long_explicit_range_is_split_into_90_day_windows(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            backend = Backend()
            out = build(backend, raw, *self.RANGE)
            backend_calls = backend.calls

        self.assertEqual(out["status"], "SUCCESS")
        self.assertEqual(
            out["snapshot_metadata"]["windows"],
            [
                {"date_from": "2026-06-01", "date_to": "2026-08-29"},
                {"date_from": "2026-08-30", "date_to": "2026-08-31"},
            ],
        )
        # every window gets its own campaign/ad group listing and campaign detail
        expected_windows = [
            ("2026-06-01", "2026-08-29"),
            ("2026-08-30", "2026-08-31"),
        ]
        search_windows = [
            (a["date_from"], a["date_to"]) for a in audits_by(out, "campaign_search")
        ]
        self.assertEqual(search_windows, expected_windows)
        self.assertEqual(len(audits_by(out, "ad_group_search")), 2)
        detail_windows = [
            (a["date_from"], a["date_to"]) for a in audits_by(out, "campaign_detail")
        ]
        self.assertEqual(detail_windows, expected_windows)
        # per-day requests cover the full interval exactly once
        expected_days = set(day_range(*self.RANGE))
        metrics_days = {a["date_from"] for a in audits_by(out, "campaign_ad_group_metrics")}
        self.assertEqual(metrics_days, expected_days)
        ads_days = {
            a["date_from"] for a in audits_by(out, "ad_group_ads") if "metrics" in a["query_params"]
        }
        self.assertEqual(ads_days, expected_days)
        for audit in audits_by(out, "campaign_ad_group_metrics"):
            self.assertEqual(audit["date_from"], audit["date_to"])
        # daily observations exist for every day of the interval
        group_days = {o["metric_date"] for o in out["ad_group_daily_metric_observations"]}
        ad_days = {o["metric_date"] for o in out["ad_daily_metric_observations"]}
        self.assertEqual(group_days, expected_days)
        self.assertEqual(ad_days, expected_days)
        # per-window state observations are intentionally kept (window context)
        self.assertEqual(len(out["campaign_state_observations"]), 2)
        self.assertEqual(len(out["ad_group_state_observations"]), 4)
        self.assertEqual(out["collector_errors"], [])


class MigrationAttributionTests(unittest.TestCase):
    def test_historical_ad_group_facts_keep_the_metrics_request_campaign(self):
        import tempfile
        backend = Backend()
        # the ad group currently belongs to campaign 300, but its historical
        # daily metrics are collected through campaign 200's metrics request
        backend.ad_group_rows = [{"id": "g-1", "type": "ITEM", "campaign_id": "300", "status": "ACTIVE"}]

        class Migrated(Backend):
            def ad_group_metrics(self, query):
                # response rows still expose the *current* membership (300)
                return self.ok(
                    [
                        {
                            "date": query["date_from"],
                            "results": [
                                {
                                    "ad_group_id": "g-1",
                                    "campaign_id": "300",
                                    "clicks": 2,
                                    "prints": 40,
                                }
                            ],
                        }
                    ]
                )

        migrated = Migrated()
        migrated.advertisers = backend.advertisers
        migrated.campaign_rows = backend.campaign_rows
        migrated.ad_group_rows = backend.ad_group_rows
        migrated.item_state = backend.item_state
        with tempfile.TemporaryDirectory() as raw:
            out = build(migrated, raw)
        self.assertEqual(out["status"], "SUCCESS")
        # current membership is only recorded as the observed state fact
        self.assertEqual(out["ad_group_state_observations"][0]["campaign_id"], "300")
        # daily facts are attributed to the campaign that issued the request
        for observation in out["ad_group_daily_metric_observations"]:
            self.assertEqual(observation["ad_group_id"], "g-1")
            self.assertEqual(observation["campaign_id"], "200")
            self.assertEqual(observation["advertiser_id"], ADV)
        self.assertEqual(len(out["ad_group_daily_metric_observations"]), 3)
        self.assertEqual(out["collector_errors"], [])

    def test_ad_facts_use_item_id_as_sole_identity(self):
        import tempfile
        backend = Backend()
        backend.item_state = {
            "g-fam": [
                {"id": "ad-x1", "item_id": "MLC700", "type": "FAMILY", "status": "ACTIVE"},
                {"item_id": "MLC701", "type": "FAMILY", "status": "ACTIVE"},
            ]
        }
        with tempfile.TemporaryDirectory() as raw:
            out = build(backend, raw)
        self.assertEqual(out["status"], "SUCCESS")
        for observation in out["ad_state_observations"] + out["ad_daily_metric_observations"]:
            self.assertIn("item_id", observation)
            self.assertNotIn("ad_id", observation)
        self.assertEqual({a["item_id"] for a in out["ad_state_observations"]}, {"MLC700", "MLC701"})
        self.assertEqual(len(out["ad_daily_metric_observations"]), 6)
        # a raw `id` from the API response is preserved verbatim, never promoted
        state = next(o for o in out["ad_state_observations"] if o["item_id"] == "MLC700")
        self.assertEqual(state["id"], "ad-x1")


class PartialFailureTests(unittest.TestCase):
    def test_single_day_ads_failure_is_partial_and_sanitised(self):
        import tempfile
        backend = Backend()

        class FlakyAds(Backend):
            def ads_daily(self, query):
                if query["ad_group_id"] == "g-1" and query["date_from"] == "2026-08-25":
                    return self.error(500, {"message": "server exploded"})
                return super().ads_daily(query)

        with tempfile.TemporaryDirectory() as raw:
            out = build(FlakyAds(), raw)
        self.assertEqual(out["status"], "PARTIAL_SUCCESS")
        self.assertEqual(len(out["collector_errors"]), 1)
        error = out["collector_errors"][0]
        self.assertEqual(error["error_type"], "request_failed")
        self.assertEqual(error["operation"], "ad_group_ads_daily")
        self.assertEqual(error["scope"], "ad_group:g-1")
        self.assertEqual(error["http_status"], 500)
        self.assertTrue(error["retryable"])
        self.assertIn(error["request_id"], request_ids(out))
        self.assertTrue(rendered_no_credentials(error))
        # every other fact of that day and group is still collected
        self.assertEqual(len(out["ad_group_daily_metric_observations"]), 6)
        self.assertEqual(len(out["ad_daily_metric_observations"]), 5)
        self.assertEqual(len(out["campaign_daily_metric_observations"]), 3)
        ad_days = {o["metric_date"] for o in out["ad_daily_metric_observations"]}
        self.assertIn("2026-08-25", ad_days)  # the g-fam item is still observed that day

    def test_metric_request_failure_is_partial(self):
        import tempfile
        backend = Backend()

        class FlakyMetrics(Backend):
            def campaign_detail(self, query):
                return self.error(503, {"message": "unavailable"})

        with tempfile.TemporaryDirectory() as raw:
            out = build(FlakyMetrics(), raw)
        self.assertEqual(out["status"], "PARTIAL_SUCCESS")
        errors = out["collector_errors"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["operation"], "campaign_detail")
        self.assertEqual(errors[0]["http_status"], 503)
        self.assertTrue(errors[0]["retryable"])
        # ad group and ad daily facts were still collected successfully
        self.assertEqual(len(out["ad_group_daily_metric_observations"]), 6)
        self.assertEqual(len(out["ad_daily_metric_observations"]), 6)
        self.assertEqual(out["campaign_daily_metric_observations"], [])


class FailedInvocationTests(unittest.TestCase):
    def _assert_failed(self, out, error_type, retryable):
        self.assertEqual(out["status"], "FAILED")
        self.assertTrue(out["collector_errors"], "expected a collector error")
        self.assertEqual(out["collector_errors"][0]["error_type"], error_type)
        self.assertEqual(out["collector_errors"][0]["retryable"], retryable)
        self.assertTrue(rendered_no_credentials(out["collector_errors"]))

    def test_discovery_404_fails(self):
        import tempfile
        backend = Backend()

        class NoAccess(Backend):
            def discovery(self, query):
                return self.error(404, {"status": 404, "error": "not_found"})

        with tempfile.TemporaryDirectory() as raw:
            out = build(NoAccess(), raw)
        self._assert_failed(out, "advertiser_unavailable", False)
        self.assertEqual(out["advertiser_state_observations"], [])
        self.assertEqual(out["campaign_state_observations"], [])
        self.assertEqual(out["api_request_audits"], audits_by(out, "discover"))
        self.assertEqual(len(out["raw_responses"]), 1)

    def test_discovery_transport_error_fails_and_is_redacted(self):
        import tempfile
        backend = Backend()

        class Broken(Backend):
            def discovery(self, query):
                raise RuntimeError("Bearer leak-check-token refused")

        with tempfile.TemporaryDirectory() as raw:
            out = build(Broken(), raw)
        self._assert_failed(out, "advertiser_discovery_failed", True)
        blob = json.dumps(out["collector_errors"])
        self.assertNotIn("leak-check-token", blob)
        self.assertIn("[redacted]", blob)
        self.assertEqual(out["advertiser_state_observations"], [])

    def test_malformed_discovery_body_fails(self):
        import tempfile
        backend = Backend()

        class Malformed(Backend):
            def discovery(self, query):
                return self.ok({"results": []})

        with tempfile.TemporaryDirectory() as raw:
            out = build(Malformed(), raw)
        self._assert_failed(out, "malformed_advertiser_response", False)

    def test_missing_site_id_fails(self):
        import tempfile
        backend = Backend()
        backend.advertisers = [{"advertiser_id": ADV, "advertiser_name": "SHOP"}]
        with tempfile.TemporaryDirectory() as raw:
            out = build(backend, raw)
        self._assert_failed(out, "missing_site_id", False)
        self.assertIsNone(out["snapshot_metadata"]["site_id"])

    def test_unsupported_site_fails(self):
        import tempfile
        backend = Backend()
        backend.advertisers = [{"advertiser_id": ADV, "site_id": "MLX"}]
        with tempfile.TemporaryDirectory() as raw:
            out = build(backend, raw)
        self._assert_failed(out, "unsupported_site", False)
        self.assertEqual(out["advertiser_state_observations"], [])

    def test_campaign_listing_failure_fails(self):
        import tempfile
        backend = Backend()

        class BrokenList(Backend):
            def campaign_listing(self, query):
                return self.error(500, {"message": "server"})

        with tempfile.TemporaryDirectory() as raw:
            out = build(BrokenList(), raw)
        self._assert_failed(out, "request_failed", True)
        self.assertEqual(out["collector_errors"][0]["operation"], "campaign_search")
        # advertiser facts collected before the main query failure are retained
        self.assertEqual(len(out["advertiser_state_observations"]), 1)
        self.assertEqual(out["campaign_state_observations"], [])

    def test_invalid_period_fails(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            inverted = build(Backend(), raw, "2026-08-27", "2026-08-26")
            lone = build(Backend(), raw, date_from="2026-08-26")
            malformed = build(Backend(), raw, "2026/08/26", "2026-08-27")
        for out, message in (
            (inverted, "must not be after"),
            (lone, "must be supplied together"),
            (malformed, "YYYY-MM-DD"),
        ):
            self._assert_failed(out, "invalid_request_period", False)
            self.assertIn(message, out["collector_errors"][0]["message"])
        self.assertEqual(inverted["snapshot_metadata"]["period"]["defaulted"], False)


class DeterminismAndPurityTests(unittest.TestCase):
    @staticmethod
    def _scrub(value):
        volatile = {
            "request_id",
            "requested_at_utc",
            "response_received_at",
            "elapsed_ms",
            "generated_at",
            "observed_at_utc",
            "observed_at_site_timezone",
        }
        if isinstance(value, dict):
            return {key: DeterminismAndPurityTests._scrub(item) for key, item in value.items() if key not in volatile}
        if isinstance(value, list):
            return [DeterminismAndPurityTests._scrub(item) for item in value]
        return value

    def test_repeated_invocations_are_deterministic(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            first = build(Backend(), raw)
            second = build(Backend(), raw)
        scrubbed_first = self._scrub(first)
        scrubbed_second = self._scrub(second)
        self.assertEqual(scrubbed_first, scrubbed_second)

    def test_output_has_no_v1_status_values(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            out = build(Backend(), raw)
        self.assertIn(out["status"], {"SUCCESS", "PARTIAL_SUCCESS", "FAILED"})
        self.assertNotIn(out["status"], {"success", "partial", "failed"})


if __name__ == "__main__":
    unittest.main()
