from datetime import date, datetime, timezone

import pytest

from commerce_ops.application.ads.analytics_service import AdsAnalyticsService
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError
from commerce_ops.application.ads.analytics_service import _normalize_segment
from commerce_ops.application.ads.analytics_service import _aggregate_rows, _aggregate_daily
from commerce_ops.application.ads.metric_calculations import click_cost
from commerce_ops.infrastructure.sqlite.ads_analytics_repository import SQLiteAdsAnalyticsRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


ACCOUNT = ChannelAccount(Channel.MERCADO_LIBRE, "ml-test", "Test", "synthetic-reference", ChannelAccountStatus.ENABLED)


def test_query_derives_click_cost_from_aggregated_facts():
    entity = {"key":"campaign:c1", "level":"campaign", "id":"c1", "name":"Synthetic"}
    records = [{"key":"campaign:c1", "entity":entity, "date":day, "metrics":{"spend":spend, "clicks":clicks, "cpc":999}}
               for day, spend, clicks in [("2026-10-01", "10", 1), ("2026-10-02", "20", 10), ("2026-10-03", "30", 30)]]
    start, end = date(2026, 10, 1), date(2026, 10, 3)
    rows = _aggregate_rows(records, start, end)
    assert rows[0]["metrics"]["cpc"] == pytest.approx(60 / 41)
    daily = _aggregate_daily(records, start, end, "store")
    assert [d["metrics"]["cpc"] for d in daily if d["metrics"]] == [10, 2, 1]
    assert records[0]["metrics"]["cpc"] == 999  # query does not mutate saved facts

@pytest.mark.parametrize("spend,clicks,expected", [(0, 10, 0), (10, 0, None), (None, 10, None),
    (10, True, None), (-1, 1, None), ("NaN", 10, None), ("0.00325", 1, 0.00325)])
def test_click_cost_missing_zero_and_invalid_facts(spend, clicks, expected):
    assert click_cost({"spend":spend, "clicks":clicks}) == expected


class Accounts:
    def __init__(self):
        self.account = ACCOUNT

    def list_accounts(self):
        return [self.account]

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class Grants:
    def can_access(self, actor, key):
        return actor == "viewer" and key == ACCOUNT.channel_account_key


class Gate:
    def __init__(self, blocked=False):
        self.blocked = blocked

    def require_write_allowed_in_transaction(self, context, operation, connection):
        assert operation == "ads.analytics.sync"
        if self.blocked:
            raise RuntimeError("write gate denied")


class Reader:
    def __init__(self):
        self.amount = 100
        self.fail = False
        self.fail_date = None
        self.incomplete_date = None
        self.calls = []
        self.after_fetch = None

    def fetch_segment(self, account, *, date_from, date_to):
        self.calls.append((date_from, date_to))
        if self.fail or date_from == self.fail_date:
            raise RuntimeError("synthetic read failure")
        if self.after_fetch:
            self.after_fetch()
        return {
            "complete": date_from != self.incomplete_date,
            "warnings": ["campaign_daily_budget_reached", "safe code"],
            "metadata": {"advertiser_id": "adv-test", "site_id": "MLC", "ad_product": "PADS",
                         "time_zone": "America/Santiago", "currency_id": "CLP"},
            "entities": [
                {"key": "campaign:c1", "level": "campaign", "id": "c1", "parent_key": None, "name": "Campaign", "status": "active"},
                {"key": "group:g1", "level": "group", "id": "g1", "parent_key": "campaign:c1", "name": "Group", "status": "active"},
                {"key": "item:i1", "level": "item", "id": "i1", "parent_key": "group:g1", "name": "Item", "status": "active"},
            ],
            "daily": [
                {"entity_key": "campaign:c1", "date": date_from, "metrics": {"impressions": 1000, "clicks": 10, "revenue": self.amount, "spend": 10, "conversions": None, "ctr": 0.01, "cvr": 0.2, "share": 0.5}},
                {"entity_key": "group:g1", "date": date_from, "metrics": {"impressions": 1000, "clicks": 10, "revenue": self.amount, "spend": 10, "conversions": None, "ctr": 0.01, "cvr": 0.2, "share": 0.4}},
                {"entity_key": "item:i1", "date": date_from, "metrics": {"impressions": 1000, "clicks": 10, "revenue": self.amount, "spend": 10, "conversions": None, "ctr": 0.01, "cvr": 0.2, "share": 0.3}},
            ],
        }


def setup(tmp_path):
    db = SQLiteDatabase(tmp_path / "analytics.sqlite3")
    db.migrate()
    store = SQLiteAdsAnalyticsRepository(db)
    reader = Reader()
    now = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
    service = AdsAnalyticsService(accounts=Accounts(), grants=Grants(), store=store, collector=reader,
                                  write_gate=Gate(), clock=lambda: now)
    viewer = ExecutionContext("viewer", Source.WEB, capabilities_for_role(Role.VIEWER))
    worker = ExecutionContext("system:ads.analytics", Source.WORKER, frozenset(), triggered_by="system:scheduler")
    return db, store, reader, service, viewer, worker


def refresh(service, worker, day):
    result = service.run_once(worker)
    while result and result.get("status") == "running":
        result = service.run_once(worker)
    return result


def test_segment_diagnosis_is_admin_cli_only_and_does_not_persist_payload(tmp_path):
    db, store, reader, service, viewer, _ = setup(tmp_path)
    admin_cli = ExecutionContext("admin", Source.CLI, capabilities_for_role(Role.ADMIN))
    diagnosis = service.diagnose_segment(admin_cli, "ml-test", "2026-10-18", "2026-10-18")

    assert diagnosis == {
        "complete": True,
        "warnings": ["campaign_daily_budget_reached", "source_warning"],
        "entity_counts": {"campaign": 1, "group": 1, "item": 1},
        "daily_counts": {"campaign": 1, "group": 1, "item": 1},
    }
    assert reader.calls == [("2026-10-18", "2026-10-18")]
    assert store.latest_version("ml-test") is None
    assert store.run_status("ml-test") is None
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_analytics_segments").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("context", [
    ExecutionContext("viewer", Source.CLI, capabilities_for_role(Role.VIEWER)),
    ExecutionContext("admin", Source.WEB, capabilities_for_role(Role.ADMIN)),
    ExecutionContext("machine:admin", Source.CLI, capabilities_for_role(Role.ADMIN)),
])
def test_segment_diagnosis_rejects_non_admin_cli_identity(tmp_path, context):
    _, _, reader, service, _, _ = setup(tmp_path)

    with pytest.raises(PermissionDeniedError) as denied:
        service.diagnose_segment(context, "ml-test", "2026-10-18", "2026-10-18")

    assert denied.value.details["reason"] == "admin_cli_required"
    assert reader.calls == []


def test_admin_cli_can_enqueue_exact_backfill_days_after_all_dates_validate(tmp_path):
    db, store, _, service, _, _ = setup(tmp_path)
    admin_cli = ExecutionContext("admin", Source.CLI, capabilities_for_role(Role.ADMIN))

    queued = service.enqueue_backfill_days(
        admin_cli, "ml-test", ["2026-10-11", "2026-10-14", "2026-10-15"])

    assert [(row["date_from"], row["date_to"], row["status"]) for row in queued] == [
        ("2026-10-11", "2026-10-11", "QUEUED"),
        ("2026-10-14", "2026-10-14", "QUEUED"),
        ("2026-10-15", "2026-10-15", "QUEUED"),
    ]
    assert store.run_status("ml-test", queued[0]["run_id"])["date_from"] == "2026-10-11"
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_analytics_runs").fetchone()[0] == 3
    finally:
        conn.close()


def test_backfill_validates_every_date_before_enqueue_and_rejects_non_admin_cli(tmp_path):
    db, store, reader, service, viewer, _ = setup(tmp_path)
    admin_cli = ExecutionContext("admin", Source.CLI, capabilities_for_role(Role.ADMIN))
    machine_admin = ExecutionContext("machine:admin", Source.CLI, capabilities_for_role(Role.ADMIN))

    with pytest.raises(InvalidArgumentError) as duplicate:
        service.enqueue_backfill_days(admin_cli, "ml-test", ["2026-10-11", "2026-10-11"])
    assert duplicate.value.details["reason"] == "duplicate_date"
    with pytest.raises(InvalidArgumentError) as future:
        service.enqueue_backfill_days(admin_cli, "ml-test", ["2026-10-11", "2026-10-19"])
    assert future.value.details["reason"] == "future_date"
    with pytest.raises(InvalidArgumentError) as stale:
        service.enqueue_backfill_days(admin_cli, "ml-test", ["2026-07-20"])
    assert stale.value.details["reason"] == "outside_supported_window"
    with pytest.raises(PermissionDeniedError) as denied:
        service.enqueue_backfill_days(viewer, "ml-test", ["2026-10-11"])
    assert denied.value.details["reason"] == "admin_cli_required"
    with pytest.raises(PermissionDeniedError):
        service.enqueue_backfill_days(machine_admin, "ml-test", ["2026-10-11"])
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_analytics_runs").fetchone()[0] == 0
    finally:
        conn.close()
    assert reader.calls == []


def test_backfill_enqueue_obeys_maintenance_gate(tmp_path):
    db = SQLiteDatabase(tmp_path / "analytics-gate.sqlite3")
    db.migrate()
    store, reader, blocked = SQLiteAdsAnalyticsRepository(db), Reader(), Gate(blocked=True)
    service = AdsAnalyticsService(accounts=Accounts(), grants=Grants(), store=store, collector=reader,
                                  write_gate=blocked,
                                  clock=lambda: datetime(2026, 10, 18, 12, tzinfo=timezone.utc))
    admin_cli = ExecutionContext("admin", Source.CLI, capabilities_for_role(Role.ADMIN))

    with pytest.raises(RuntimeError, match="write gate denied"):
        service.enqueue_backfill_days(admin_cli, "ml-test", ["2026-10-11", "2026-10-14"])

    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_analytics_runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_refresh_versions_are_append_only_and_pinned_reports_reproduce_old_values(tmp_path):
    db, store, reader, service, viewer, worker = setup(tmp_path)
    queued = service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    first = refresh(service, worker, "2026-10-15")
    assert first["status"] == "complete"
    first_version = store.latest_version("ml-test")
    old = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15", version=first_version)
    assert old["daily"][-1]["metrics"]["revenue"] == 100
    assert old["sync"]["status"] == "SUCCEEDED"
    assert store.dataset("ml-test", first_version)["identity_metadata"] == {"advertiser_id": "adv-test", "site_id": "MLC", "ad_product": "PADS"}
    assert all(row["level"] == "campaign" for row in old["rows"])
    assert old["rows"][0]["metrics"]["cvr"] == 0.2
    assert old["rows"][0]["metrics"]["ctr"] == 1.0
    assert old["daily"][-1]["metrics"]["share"] is None
    campaign = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15", scope_key="campaign:c1", version=first_version)
    assert [row["level"] for row in campaign["rows"]] == ["group"]
    campaign_items = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15", scope_key="campaign:c1", view="items", version=first_version)
    assert [row["level"] for row in campaign_items["rows"]] == ["item"]
    group = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15", scope_key="group:g1", version=first_version)
    assert [row["level"] for row in group["rows"]] == ["item"]

    # A same-content reread records a check without inventing another numeric dataset version.
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    refresh(service, worker, "2026-10-15")
    assert store.latest_version("ml-test") == first_version

    reader.amount = 120
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    second = refresh(service, worker, "2026-10-15")
    assert second["version"] > first_version
    assert service.report(viewer, "ml-test", "2026-10-15", "2026-10-15", version=first_version)["daily"][-1]["metrics"]["revenue"] == 100
    current = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15")
    assert current["daily"][-1]["metrics"]["revenue"] == 120
    assert any(c["metric"] == "revenue" and c["before"] == 100 and c["after"] == 120 for c in current["changes"])

    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_daily_versions").fetchone()[0] == 42
        with pytest.raises(Exception):
            conn.execute("UPDATE ads_daily_versions SET metrics_json='{}'")
    finally:
        conn.close()


def test_failed_segment_keeps_prior_published_version_and_worker_is_fenced(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    refresh(service, worker, "2026-10-15")
    reader.fail = True
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    failure = refresh(service, worker, "2026-10-15")
    assert failure["status"] == "failed"
    assert store.latest_version("ml-test") == 7
    report = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15")
    assert report["daily"][-1]["metrics"]["revenue"] == 100
    assert report["status"] == "partial"  # retained data is visible as stale after a failed refresh


def test_reports_are_local_and_authorization_is_rechecked(tmp_path):
    _, _, reader, service, viewer, worker = setup(tmp_path)
    with pytest.raises(PermissionDeniedError):
        service.report(ExecutionContext("other", Source.WEB, capabilities_for_role(Role.VIEWER)), "ml-test", "2026-10-15", "2026-10-15")
    with pytest.raises(PermissionDeniedError):
        service.run_once(ExecutionContext("viewer", Source.WEB, frozenset({Capability.ADMIN})))
    with pytest.raises(NotFoundError):
        service.report(ExecutionContext("admin", Source.WEB, capabilities_for_role(Role.ADMIN)), "missing", "2026-10-15", "2026-10-15")
    assert reader.calls == []


def test_changed_account_binding_prevents_segment_publication(tmp_path):
    db = SQLiteDatabase(tmp_path / "binding.sqlite3")
    db.migrate()
    store, accounts, reader = SQLiteAdsAnalyticsRepository(db), Accounts(), Reader()
    now = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
    service = AdsAnalyticsService(accounts=accounts, grants=Grants(), store=store, collector=reader,
                                  write_gate=Gate(), clock=lambda: now)
    viewer = ExecutionContext("viewer", Source.WEB, capabilities_for_role(Role.VIEWER))
    worker = ExecutionContext("system:ads.analytics", Source.WORKER, frozenset(), triggered_by="system:scheduler")
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    reader.after_fetch = lambda: setattr(accounts, "account", ChannelAccount(Channel.MERCADO_LIBRE, "ml-test", "Test", "rotated-reference", ChannelAccountStatus.ENABLED))
    with pytest.raises(InvalidStateError):
        service.run_once(worker)
    assert store.latest_version("ml-test") is None


def test_reader_metadata_is_normalized_from_nested_and_legacy_shapes():
    base = {"complete": True, "entities": [], "daily": []}
    nested = _normalize_segment({**base, "metadata": {"advertiser_id": "adv-1", "site_id": "MLC", "ad_product": "PADS",
                                                        "time_zone": "America/Santiago", "currency_id": "CLP"}},
                                date_from="2026-10-15", date_to="2026-10-15")
    assert nested["metadata"] == {"advertiser_id": "adv-1", "site_id": "MLC", "ad_product": "PADS",
                                  "time_zone": "America/Santiago", "currency_id": "CLP"}
    legacy = _normalize_segment({**base, "time_zone": "America/Santiago", "currency_id": "CLP",
                                 "advertiser_id": "adv-legacy", "site_id": "MLC", "ad_product": "PADS"},
                                date_from="2026-10-15", date_to="2026-10-15")
    assert legacy["metadata"]["advertiser_id"] == "adv-legacy"
    assert legacy["currency_id"] == "CLP"


def test_segment_normalization_preserves_cvr_above_100_and_rejects_negative_cvr():
    segment = {
        "complete": True,
        "entities": [
            {"key": "campaign:c1", "level": "campaign", "id": "c1", "parent_key": None},
            {"key": "group:unassigned:g1", "level": "group", "id": "g1", "parent_key": None},
        ],
        "daily": [
            {"entity_key": "campaign:c1", "date": "2026-10-18", "metrics": {"cvr": 200.0}},
            {"entity_key": "group:unassigned:g1", "date": "2026-10-18", "metrics": {"clicks": 4}},
        ],
    }
    normalized = _normalize_segment(segment, date_from="2026-10-18", date_to="2026-10-18")
    assert normalized["daily"][0]["metrics"]["cvr"] == 200.0
    assert normalized["entities"][1]["parent_key"] is None

    segment["daily"][0]["metrics"]["cvr"] = -0.1
    with pytest.raises(InvalidArgumentError) as invalid:
        _normalize_segment(segment, date_from="2026-10-18", date_to="2026-10-18")
    assert invalid.value.details["reason"] == "invalid_metric_value"
    assert invalid.value.details["field"] == "cvr"


def test_unassigned_group_is_reported_without_being_added_to_store_campaign_totals(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)

    def fetch_segment(_account, *, date_from, date_to):
        assert date_from == date_to
        return {
            "complete": True, "warnings": [],
            "metadata": {"advertiser_id": "adv-test", "site_id": "MLC", "ad_product": "PADS",
                         "time_zone": "America/Santiago", "currency_id": "CLP"},
            "entities": [
                {"key": "campaign:c1", "level": "campaign", "id": "c1", "parent_key": None,
                 "name": "Campaign", "status": "active"},
                {"key": "group:unassigned:g1", "level": "group", "id": "g1", "parent_key": None,
                 "name": "Unassigned group", "status": "active"},
            ],
            "daily": [
                {"entity_key": "campaign:c1", "date": date_from, "metrics": {"spend": 10}},
                {"entity_key": "group:unassigned:g1", "date": date_from, "metrics": {"spend": 142}},
            ],
        }

    reader.fetch_segment = fetch_segment
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    result = refresh(service, worker, "2026-10-15")
    assert result["status"] == "complete"

    report = service.report(viewer, "ml-test", "2026-10-15", "2026-10-15")

    assert [(row["key"], row["metrics"]["spend"]) for row in report["rows"]] == [
        ("campaign:c1", 10),
        ("group:unassigned:g1", 142),
    ]
    requested_day = next(row for row in report["daily"] if row["date"] == "2026-10-15")
    assert requested_day["metrics"]["spend"] == 10
    assert store.dataset("ml-test")["coverage"]["failed_segments"] == []


def test_manual_refresh_rejects_future_or_wider_than_90_day_ranges(tmp_path):
    _, store, _, service, viewer, _ = setup(tmp_path)
    with pytest.raises(InvalidArgumentError) as future:
        service.enqueue_refresh(viewer, "ml-test", "2026-10-18", "2026-10-19")
    assert future.value.details["reason"] == "future_date"
    with pytest.raises(InvalidArgumentError) as too_wide:
        service.enqueue_refresh(viewer, "ml-test", "2026-07-20", "2026-10-18")
    assert too_wide.value.details["reason"] == "outside_supported_window"
    assert not store.has_active("ml-test")


def test_running_sync_reports_segment_progress_and_safe_normalization_error(tmp_path):
    db, store, reader, service, viewer, worker = setup(tmp_path)
    reader.incomplete_date = "2026-10-08"
    service.enqueue_refresh(viewer, "ml-test", "2026-10-14", "2026-10-15")
    result = service.run_once(worker)
    assert result["status"] == "running"
    report = service.report(viewer, "ml-test", "2026-10-14", "2026-10-15")
    sync = report["sync"]
    assert sync["status"] == "RUNNING"
    assert sync["error"] == sync["last_error"] == "incomplete_segment"
    assert {key: sync[key] for key in ("completed_days", "failed_days", "total_days")} == {
        "completed_days": 0, "failed_days": 1, "total_days": 8}
    assert (sync["date_from"], sync["date_to"]) == ("2026-10-08", "2026-10-15")
    assert sync["failed_segments"] == [{"date_from": "2026-10-08", "date_to": "2026-10-08",
                                        "error": "incomplete_segment",
                                        "warnings": ["campaign_daily_budget_reached", "source_warning"]}]
    conn = db.connect()
    try:
        row = conn.execute("SELECT warning_json FROM ads_analytics_segments WHERE run_id=?", (result["run_id"],)).fetchone()
        assert row[0] == '["campaign_daily_budget_reached","source_warning"]'
    finally:
        conn.close()


def test_large_run_yields_after_one_day_and_resumes_from_durable_checkpoint(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)
    service.enqueue_refresh(viewer, "ml-test", "2026-10-14", "2026-10-15")
    first = service.run_once(worker)
    assert first["status"] == "running"
    assert len(reader.calls) == 1
    mid = service.report(viewer, "ml-test", "2026-10-14", "2026-10-15")
    assert mid["version"] == 1
    second = refresh(service, worker, "2026-10-15")
    assert second["status"] == "complete"
    assert len(reader.calls) == 8
    assert store.latest_version("ml-test") == 8


def test_partial_range_publishes_complete_days_and_keeps_failed_day_missing(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)
    reader.fail_date = "2026-10-15"
    service.enqueue_refresh(viewer, "ml-test", "2026-10-14", "2026-10-15")
    result = refresh(service, worker, "2026-10-14")
    assert result["status"] == "partial"
    report = service.report(viewer, "ml-test", "2026-10-14", "2026-10-15")
    assert report["status"] == "partial"
    assert report["coverage"] == {"expected_days": 2, "available_days": 1}
    assert report["daily"][-1]["metrics"] is None
    assert store.latest_version("ml-test") == 7


def test_item_scope_uses_each_days_saved_parent_when_group_changes_campaign(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)

    def fetch_segment(account, *, date_from, date_to):
        historical = date_from <= "2026-10-15"
        campaign_id = "old" if historical else "new"
        campaign_key = f"campaign:{campaign_id}"
        group_key = f"group:{campaign_id}:g1"
        item_key = "item:g1:MLC12345"
        return {
            "complete": True,
            "metadata": {"advertiser_id": "adv-test", "site_id": "MLC", "ad_product": "PADS",
                         "time_zone": "America/Santiago", "currency_id": "CLP"},
            "entities": [
                {"key": campaign_key, "level": "campaign", "id": campaign_id,
                 "parent_key": None, "name": campaign_id, "status": "active"},
                {"key": group_key, "level": "group", "id": "g1",
                 "parent_key": campaign_key, "name": "Group", "status": "active"},
                {"key": item_key, "level": "item", "id": "MLC12345",
                 "parent_key": group_key, "name": "Item", "status": "active"},
            ],
            "daily": [
                {"entity_key": campaign_key, "date": date_from, "metrics": {"clicks": 1}},
                {"entity_key": group_key, "date": date_from, "metrics": {"clicks": 1}},
                {"entity_key": item_key, "date": date_from,
                 "metrics": {"clicks": 10 if historical else 20}},
            ],
        }

    reader.fetch_segment = fetch_segment
    service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-16")
    result = refresh(service, worker, "2026-10-16")

    assert result["status"] == "complete"
    items = [record for record in store.records("ml-test", store.latest_version("ml-test"),
                                                 date_from="2026-10-15", date_to="2026-10-16")
             if record["key"] == "item:g1:MLC12345"]
    assert [(record["date"], record["entity"]["parent_key"], record["metrics"]["clicks"])
            for record in items] == [
                ("2026-10-15", "group:old:g1", 10),
                ("2026-10-16", "group:new:g1", 20),
            ]
    old = service.report(viewer, "ml-test", "2026-10-15", "2026-10-16",
                         scope_key="group:old:g1", view="items")
    new = service.report(viewer, "ml-test", "2026-10-15", "2026-10-16",
                         scope_key="group:new:g1", view="items")
    assert [(row["key"], row["metrics"]["clicks"]) for row in old["rows"]] == [
        ("item:g1:MLC12345", 10),
    ]
    assert [(row["key"], row["metrics"]["clicks"]) for row in new["rows"]] == [
        ("item:g1:MLC12345", 20),
    ]


def test_complete_day_replacement_retracts_old_keys_and_preserves_versions_and_unchanged_facts(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)
    day = "2026-10-15"

    def payload(kind, date_text):
        campaign = {"key": "campaign:c1", "level": "campaign", "id": "c1",
                    "parent_key": None, "name": "Campaign", "status": "active"}
        if kind == "old":
            entities = [campaign,
                        {"key": "group:old:g", "level": "group", "id": "g", "parent_key": "campaign:c1",
                         "name": "Group", "status": "active"},
                        {"key": "item:old:g:MLC12345", "level": "item", "id": "MLC12345",
                         "parent_key": "group:old:g", "name": "Item", "status": "active"}]
            daily = [("campaign:c1", 5), ("group:old:g", 5), ("item:old:g:MLC12345", 3)]
        elif kind == "split":
            campaign2 = {"key": "campaign:c2", "level": "campaign", "id": "c2",
                         "parent_key": None, "name": "Campaign 2", "status": "active"}
            entities = [campaign, campaign2,
                        {"key": "group:c1:g", "level": "group", "id": "g", "parent_key": "campaign:c1",
                         "name": "Group", "status": "active"},
                        {"key": "group:c2:g", "level": "group", "id": "g", "parent_key": "campaign:c2",
                         "name": "Group", "status": "active"},
                        {"key": "item:c1:g:MLC12345", "level": "item", "id": "MLC12345",
                         "parent_key": "group:c1:g", "name": "Item", "status": "active"},
                        {"key": "item:c2:g:MLC12345", "level": "item", "id": "MLC12345",
                         "parent_key": "group:c2:g", "name": "Item", "status": "active"}]
            daily = [("campaign:c1", 5), ("campaign:c2", 1), ("group:c1:g", 3),
                     ("group:c2:g", 2), ("item:c1:g:MLC12345", 2), ("item:c2:g:MLC12345", 1)]
        else:
            entities = [campaign,
                        {"key": "group:old:g", "level": "group", "id": "g", "parent_key": "campaign:c1",
                         "name": "Group", "status": "active"},
                        {"key": "item:old:g:MLC12345", "level": "item", "id": "MLC12345",
                         "parent_key": "group:old:g", "name": "Item", "status": "active"}]
            daily = [("campaign:c1", 5), ("group:old:g", 6), ("item:old:g:MLC12345", 4)]
        return {"complete": True,
                "metadata": {"advertiser_id": "adv-test", "site_id": "MLC", "ad_product": "PADS",
                             "time_zone": "America/Santiago", "currency_id": "CLP"},
                "entities": entities,
                "daily": [{"entity_key": key, "date": date_text, "metrics": {"clicks": clicks}}
                          for key, clicks in daily]}

    selected = {"kind": "old"}
    reader.fetch_segment = lambda account, *, date_from, date_to: payload(selected["kind"], date_from)

    def exact_refresh(requested_at):
        store.enqueue(viewer, account_key="ml-test", date_from=day, date_to=day,
                      trigger_kind="manual", trigger_is_admin=False, triggered_by="viewer",
                      requested_at=requested_at, write_gate=Gate())
        result = refresh(service, worker, day)
        assert result["status"] == "complete"
        return store.latest_version("ml-test")

    old_version = exact_refresh("2026-10-18T12:00:00+00:00")
    selected["kind"] = "split"
    split_version = exact_refresh("2026-10-18T12:01:00+00:00")
    old_records = store.records("ml-test", old_version, date_from=day, date_to=day)
    current_records = store.records("ml-test", split_version, date_from=day, date_to=day)
    assert {row["key"] for row in old_records} >= {"campaign:c1", "group:old:g", "item:old:g:MLC12345"}
    assert {row["key"] for row in current_records} == {
        "campaign:c1", "campaign:c2", "group:c1:g", "group:c2:g",
        "item:c1:g:MLC12345", "item:c2:g:MLC12345"}
    assert next(row for row in current_records if row["key"] == "campaign:c1")["metrics"]["clicks"] == 5

    selected["kind"] = "old-again"
    restored_version = exact_refresh("2026-10-18T12:02:00+00:00")
    restored = store.records("ml-test", restored_version, date_from=day, date_to=day)
    assert {row["key"] for row in restored} == {"campaign:c1", "group:old:g", "item:old:g:MLC12345"}
    assert {row["key"] for row in store.records("ml-test", split_version, date_from=day, date_to=day)} == {
        "campaign:c1", "campaign:c2", "group:c1:g", "group:c2:g",
        "item:c1:g:MLC12345", "item:c2:g:MLC12345"}


def test_overlapping_refreshes_coalesce_and_stale_worker_cannot_publish(tmp_path):
    db, store, _, service, viewer, worker = setup(tmp_path)
    old = service.enqueue_refresh(viewer, "ml-test", "2026-10-14", "2026-10-14")
    claim = store.claim_next(worker, started_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    assert claim["run_id"] == old["run_id"]
    newer = service.enqueue_refresh(viewer, "ml-test", "2026-10-15", "2026-10-15")
    assert newer["run_id"] == old["run_id"]
    assert newer["coalesced"] is True
    assert newer["date_to"] == "2026-10-15"
    assert store.save_segment(worker, run_id=claim["run_id"], generation=claim["generation"], claim_token=claim["claim_token"], segment_key="2026-10-14:2026-10-14",
                       date_from="2026-10-14", date_to="2026-10-14", payload={"entities": [], "daily": []}, warnings=[], error=None,
                       observed_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    conn = db.connect()
    try:
        conn.execute("UPDATE ads_analytics_fences SET generation=generation+1 WHERE channel_account_key='ml-test'")
    finally:
        conn.close()
    publication = store.publish(worker, run_id=claim["run_id"], claim_token=claim["claim_token"], finished_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    assert publication["reason"] == "stale_generation"
    assert store.latest_version("ml-test") is None
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_daily_versions").fetchone()[0] == 0
    finally:
        conn.close()


def test_expired_lease_reclaim_rejects_old_claim_token(tmp_path):
    _, store, _, _, viewer, worker = setup(tmp_path)
    queued = store.enqueue(viewer, account_key="ml-test", date_from="2026-10-15", date_to="2026-10-15",
                           trigger_kind="manual", trigger_is_admin=False, triggered_by="viewer",
                           requested_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    old_claim = store.claim_next(worker, started_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    new_claim = store.claim_next(worker, started_at="2026-10-18T12:21:00+00:00", write_gate=Gate())
    assert old_claim["run_id"] == new_claim["run_id"] == queued["run_id"]
    assert old_claim["claim_token"] != new_claim["claim_token"]
    assert not store.save_segment(worker, run_id=old_claim["run_id"], generation=old_claim["generation"], claim_token=old_claim["claim_token"],
                                  segment_key="2026-10-15:2026-10-15", date_from="2026-10-15", date_to="2026-10-15",
                                  payload={"entities": [], "daily": []}, warnings=[], error=None,
                                  observed_at="2026-10-18T12:22:00+00:00", write_gate=Gate())
    stale = store.publish(worker, run_id=old_claim["run_id"], claim_token=old_claim["claim_token"],
                           finished_at="2026-10-18T12:22:00+00:00", write_gate=Gate())
    assert stale["reason"] == "claim_lost"


def test_inflight_range_extension_publishes_finished_days_without_finalizing_early(tmp_path):
    db = SQLiteDatabase(tmp_path / "extension.sqlite3")
    db.migrate()
    store = SQLiteAdsAnalyticsRepository(db)
    viewer = ExecutionContext("viewer", Source.WEB, capabilities_for_role(Role.VIEWER))
    worker = ExecutionContext("system:ads.analytics", Source.WORKER, frozenset(), triggered_by="system:scheduler")
    queued = store.enqueue(viewer, account_key="ml-test", date_from="2026-10-15", date_to="2026-10-15",
                           trigger_kind="manual", trigger_is_admin=False, triggered_by="viewer",
                           requested_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    claim = store.claim_next(worker, started_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    extended = store.enqueue(viewer, account_key="ml-test", date_from="2026-10-15", date_to="2026-10-16",
                             trigger_kind="manual", trigger_is_admin=False, triggered_by="viewer",
                             requested_at="2026-10-18T12:01:00+00:00", write_gate=Gate())
    assert extended["run_id"] == queued["run_id"]
    assert extended["date_to"] == "2026-10-16"
    payload = {"time_zone": "America/Santiago", "currency_id": "CLP",
               "entities": [{"key": "campaign:c1", "level": "campaign", "id": "c1", "parent_key": None,
                             "name": "Campaign", "status": "active", "thumbnail": None}],
               "daily": [{"entity_key": "campaign:c1", "date": "2026-10-15", "metrics": {"clicks": 3}}]}
    assert store.save_segment(worker, run_id=claim["run_id"], generation=claim["generation"], claim_token=claim["claim_token"],
                              segment_key="2026-10-15:2026-10-15", date_from="2026-10-15", date_to="2026-10-15",
                              payload=payload, warnings=[], error=None, observed_at="2026-10-18T12:01:00+00:00", write_gate=Gate())
    interim = store.publish(worker, run_id=claim["run_id"], claim_token=claim["claim_token"],
                            finished_at="2026-10-18T12:02:00+00:00", final=True, write_gate=Gate())
    assert interim["status"] == "running" and interim["published"] is True and interim["needs_more"] is True
    assert store.run_status("ml-test", queued["run_id"])["status"] == "running"
    resumed = store.claim_next(worker, started_at="2026-10-18T12:02:00+00:00", write_gate=Gate())
    payload["daily"][0]["date"] = "2026-10-16"
    assert store.save_segment(worker, run_id=resumed["run_id"], generation=resumed["generation"], claim_token=resumed["claim_token"],
                              segment_key="2026-10-16:2026-10-16", date_from="2026-10-16", date_to="2026-10-16",
                              payload=payload, warnings=[], error=None, observed_at="2026-10-18T12:03:00+00:00", write_gate=Gate())
    complete = store.publish(worker, run_id=resumed["run_id"], claim_token=resumed["claim_token"],
                             finished_at="2026-10-18T12:04:00+00:00", final=True, write_gate=Gate())
    assert complete["status"] == "complete"
    assert store.latest_version("ml-test") == 2


def test_write_gate_rejection_rolls_back_enqueue_claim_and_publish(tmp_path):
    db = SQLiteDatabase(tmp_path / "gate.sqlite3")
    db.migrate()
    store = SQLiteAdsAnalyticsRepository(db)
    viewer = ExecutionContext("viewer", Source.WEB, capabilities_for_role(Role.VIEWER))
    worker = ExecutionContext("system:ads.analytics", Source.WORKER, frozenset(), triggered_by="system:scheduler")
    blocked = Gate(blocked=True)
    with pytest.raises(RuntimeError):
        store.enqueue(viewer, account_key="ml-test", date_from="2026-10-15", date_to="2026-10-15",
                      trigger_kind="manual", trigger_is_admin=False, triggered_by="viewer",
                      requested_at="2026-10-18T12:00:00+00:00", write_gate=blocked)
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_analytics_runs").fetchone()[0] == 0
    finally:
        conn.close()
    queued = store.enqueue(viewer, account_key="ml-test", date_from="2026-10-15", date_to="2026-10-15",
                           trigger_kind="manual", trigger_is_admin=False, triggered_by="viewer",
                           requested_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    with pytest.raises(RuntimeError):
        store.claim_next(worker, started_at="2026-10-18T12:00:00+00:00", write_gate=blocked)
    claim = store.claim_next(worker, started_at="2026-10-18T12:00:00+00:00", write_gate=Gate())
    assert claim["run_id"] == queued["run_id"]
    payload = {"time_zone": "America/Santiago", "currency_id": "CLP",
               "entities": [{"key": "campaign:c1", "level": "campaign", "id": "c1", "parent_key": None,
                             "name": "Campaign", "status": "active", "thumbnail": None}],
               "daily": [{"entity_key": "campaign:c1", "date": "2026-10-15", "metrics": {"clicks": 3}}]}
    assert store.save_segment(worker, run_id=claim["run_id"], generation=claim["generation"], claim_token=claim["claim_token"],
                              segment_key="2026-10-15:2026-10-15", date_from="2026-10-15", date_to="2026-10-15",
                              payload=payload, warnings=[], error=None,
                              observed_at="2026-10-18T12:01:00+00:00", write_gate=Gate())
    with pytest.raises(RuntimeError):
        store.publish(worker, run_id=claim["run_id"], claim_token=claim["claim_token"],
                      finished_at="2026-10-18T12:02:00+00:00", write_gate=blocked)
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_dataset_versions").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM ads_analytics_runs WHERE run_id=?", (queued["run_id"],)).fetchone()[0] == "running"
        conn.execute("CREATE TRIGGER fail_dataset_insert BEFORE INSERT ON ads_dataset_versions BEGIN SELECT RAISE(ABORT,'synthetic publish failure'); END")
    finally:
        conn.close()
    with pytest.raises(Exception):
        store.publish(worker, run_id=claim["run_id"], claim_token=claim["claim_token"],
                      finished_at="2026-10-18T12:03:00+00:00", write_gate=Gate())
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ads_daily_versions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM ads_daily_heads").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_dataset_insert")
    finally:
        conn.close()
    published = store.publish(worker, run_id=claim["run_id"], claim_token=claim["claim_token"],
                              finished_at="2026-10-18T12:04:00+00:00", write_gate=Gate())
    assert published["published"] is True


def test_schedule_only_recent_seven_days_every_twelve_hours(tmp_path):
    from datetime import timedelta
    _, _, reader, service, _, worker = setup(tmp_path)
    now = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
    service._clock = lambda: now
    queued = service.schedule_due(worker)
    assert len(queued) == 1
    assert queued[0]["date_from"] == "2026-10-11"
    assert queued[0]["date_to"] == "2026-10-17"
    refresh(service, worker, None)
    assert len(reader.calls) == 7
    assert service.schedule_due(worker) == []  # no weekly older-history job
    now += timedelta(hours=11)
    assert service.schedule_due(worker) == []
    now += timedelta(hours=1, seconds=1)
    queued = service.schedule_due(worker)
    assert len(queued) == 1
    assert queued[0]["date_from"] == "2026-10-11"
    assert queued[0]["date_to"] == "2026-10-17"


@pytest.mark.parametrize("outcome", ["failed", "partial"])
def test_incomplete_scheduled_run_observes_twelve_hour_cooldown(tmp_path, outcome):
    from datetime import timedelta
    _, store, reader, service, _, worker = setup(tmp_path)
    now = datetime(2026, 10, 18, 3, tzinfo=timezone.utc)
    service._clock = lambda: now
    if outcome == "failed":
        reader.fail = True
    else:
        reader.incomplete_date = "2026-10-11"
    queued = service.schedule_due(worker)
    assert len(queued) == 1
    failed = refresh(service, worker, None)
    assert failed["status"] == outcome
    assert service.schedule_due(worker) == []
    bounds = {key: queued[0][key] for key in ("date_from", "date_to")}
    finished = datetime.fromisoformat(store.run_status("ml-test")["finished_at"])
    before_now = finished + timedelta(hours=11, minutes=59)
    before_cutoff = (before_now - timedelta(hours=12)).isoformat()
    assert not store.is_due("ml-test", **bounds,
                            cutoff=before_cutoff)
    after_now = finished + timedelta(hours=12, seconds=1)
    after_cutoff = (after_now - timedelta(hours=12)).isoformat()
    assert store.is_due("ml-test", **bounds,
                        cutoff=after_cutoff)


def test_derived_ratios_without_raw_ratio_keys_match_report_and_exports():
    import csv
    import io
    import json
    from datetime import date
    from commerce_ops.application.ads.analytics_service import _aggregate_rows, _aggregate_daily
    from commerce_ops.application.ads.export_service import export_analytics

    day = date(2026, 10, 7)
    def fact(key, **metrics):
        return {"key": key, "date": day.isoformat(), "entity": {"key": key, "id": key, "level": "campaign", "name": key}, "metrics": metrics}
    facts = [fact("c1", spend=500, revenue=2800, clicks=10, impressions=100, conversions=2),
             fact("c2", spend=2000, revenue=10600, clicks=30, impressions=300, conversions=3)]
    rows = _aggregate_rows(facts, day, day)
    daily = _aggregate_daily(facts, day, day, "store")
    current = next(row for row in daily if row["date"] == day.isoformat())
    assert rows[0]["metrics"]["roas"] == 5.6
    assert current["metrics"]["roas"] == 5.36
    assert current["metrics"]["ctr"] == 10
    assert current["metrics"]["cvr"] == 12.5
    report = {"version": 44, "rows": rows, "daily": [current]}
    for kind, expected in (("daily", 5.36), ("table", 5.6)):
        exported = export_analytics(report, kind=kind, format="json", sort="roas")
        assert json.loads(exported)["rows"][0]["metrics"]["roas"] == expected
        exported_csv = export_analytics(report, kind=kind, format="csv", sort="roas")
        assert float(next(csv.DictReader(io.StringIO(exported_csv.lstrip("\ufeff"))))["roas"]) == expected
    for metrics in ({"spend": 0, "revenue": 5}, {"spend": 5}, {"revenue": 5}):
        incomplete = [fact("c1", **metrics)]
        assert _aggregate_rows(incomplete, day, day)[0]["metrics"]["roas"] is None
        assert _aggregate_daily(incomplete, day, day, "store")[-1]["metrics"]["roas"] is None


def test_seven_day_sync_no_redundant_publish_or_per_entity_head_reads(tmp_path, monkeypatch):
    db, store, reader, service, viewer, worker = setup(tmp_path)
    statements = []
    connect = type(db).connect

    def traced(database):
        conn = connect(database)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(type(db), "connect", traced)
    import json
    decoded = []
    loads = json.loads
    def watch(text, *args, **kwargs):
        payload = loads(text, *args, **kwargs)
        if isinstance(payload, dict) and "daily" in payload and "entities" in payload:
            decoded.append(payload["date_from"])
        return payload
    monkeypatch.setattr(json, "loads", watch)
    service.schedule_due(worker)
    assert refresh(service, worker, None)["status"] == "complete"
    assert len(decoded) == len(set(decoded)) == 7
    assert len(reader.calls) == 7
    assert len([s for s in statements if s.startswith("SELECT segment_key,status,payload_json")]) == 7
    assert not any("SELECT v.version_id,v.metrics_json,v.entity_json FROM ads_daily_heads" in s for s in statements)


def test_ads_worker_restart_reconstructs_previous_days_from_sqlite(tmp_path):
    db, store, reader, service, viewer, worker = setup(tmp_path)
    service.schedule_due(worker)
    assert service.run_once(worker)["status"] == "running"
    pinned = store.latest_version("ml-test")
    assert pinned == 1
    service._store = SQLiteAdsAnalyticsRepository(db)
    reader.amount = 120
    result = refresh(service, worker, None)
    assert result["status"] == "complete"
    assert result["complete_segments"] == 7
    assert result["version"] == 7
    assert len(reader.calls) == 7
    assert len(store.dataset("ml-test", 7)["coverage"]["segments"]) == 7
    assert len(store.dataset("ml-test", pinned)["coverage"]["segments"]) == 1


def test_non_ad_product_snapshots_use_gate_cas_and_keep_previous_visits(tmp_path):
    db,store,reader,service,viewer,worker = setup(tmp_path)
    with db.connect() as c:
        c.execute("""INSERT INTO channel_accounts VALUES('ml-test','mercado_libre','Demo','enabled',
                   'synthetic','{}','2026-01-01T00:00:00.000000+00:00')""")
    history = dict(days=[("2026-10-17",7,"2026-10-17T00:00:00Z","2026-10-18T00:00:00Z")],
                   started="2026-10-01",family="123",price=1200,stock=0)
    day=date(2026,10,18)
    now="2026-10-18T09:00:00+00:00"
    with pytest.raises(RuntimeError):
        store.save_product(worker,"ml-test","MLC1",None,history,now,str(day),Gate(True))
    store.save_product(worker,"ml-test","MLC1",None,history,now,str(day),Gate())
    store.save_product(worker,"ml-test","MLC1",None,dict(history,stock=80),now,str(day),Gate())
    store.save_product(worker,"ml-test","MLC1",now,{},"2026-10-19T09:00:00+00:00","2026-10-19",Gate())
    ads,traffic,meta,samples=service.product_metrics(viewer,"ml-test",{"MLC1"},date(2026,10,17),day)
    assert not ads and traffic[0]["visits"]==7 and samples[0]["stock"]==0 and meta["MLC1"]["family"]=="123"
    assert store.next_product(["ml-test"],today=str(day),now=now) is None
    with pytest.raises(PermissionDeniedError):
        service.collect_product(viewer)


def test_visit_schedule_priority_backoff_and_replay(tmp_path):
    from datetime import timedelta
    db,store,reader,service,viewer,worker = setup(tmp_path)
    admin = ExecutionContext("admin",Source.WEB,capabilities_for_role(Role.ADMIN))
    store._visit_links = """SELECT 'ml-test' AS account_key,'MLC1' AS item
                            UNION SELECT 'ml-test','MLC2'"""
    with db.connect() as c:
        c.execute("""INSERT INTO channel_accounts VALUES('ml-test','mercado_libre','Demo','enabled',
                   'synthetic','{}','2026-01-01T00:00:00.000000+00:00')""")
        c.execute("""INSERT INTO sales_orders(account_key,order_id,status,date_created,currency_id,item_rows_json,payments_json,fetched_at)
            VALUES('ml-test','1','paid','2026-10-17','CLP','[{"item_id":"MLC2"}]','[]','2026-10-17')""")
    now=service._clock()
    groups={"ml-test":{"MLC1","MLC9"}}
    assert store.next_product(["ml-test"],today="2026-10-18",now=now.isoformat())[1]=="MLC2"
    with pytest.raises(PermissionDeniedError):
        service.enqueue_products(viewer,groups)
    with pytest.raises(RuntimeError):
        store.enqueue_products(admin,groups,now.isoformat(),"2026-10-18",Gate(True))
    assert service.enqueue_products(admin,groups)==1
    assert service.enqueue_products(admin,groups)==0
    calls=[]
    def collect(account,item,day,span):
        calls.append(item)
        if len(calls)==1:
            return {"http_status":429}
        return {"days":[("2026-10-17",7,"lo","hi")]}
    reader.product_history=collect
    assert service.collect_product(worker)
    assert calls==["MLC1"]
    assert service.enqueue_products(admin,groups)==0
    assert not service.collect_product(worker)
    day=now.date()
    meta,_=store.product_history("ml-test",groups["ml-test"],day,day)
    assert meta["MLC1"]["visit_failure"]=="rate_limit"
    assert not meta["MLC1"]["visit_success"]
    service._clock=lambda:now+timedelta(minutes=5)
    assert service.collect_product(worker)
    assert calls[-1]=="MLC1"
    assert service.enqueue_products(admin,groups)==0
    assert service.collect_product(worker)
    assert calls[-1]=="MLC2"
    assert not service.collect_product(worker)
    meta,_=store.product_history("ml-test",groups["ml-test"],day,day)
    assert meta["MLC1"]["visit_success"] and not meta["MLC1"]["visit_failure"]
    assert not meta["MLC1"]["visit_queued"]


def test_verified_products_do_not_publish_failed_store_or_duplicate_prior_day(tmp_path):
    _, store, reader, service, viewer, worker = setup(tmp_path)
    admin = ExecutionContext("admin", Source.CLI, capabilities_for_role(Role.ADMIN))
    day = date(2026, 10, 11)
    def sync():
        service.enqueue_backfill_days(admin, "ml-test", [day.isoformat()])
        refresh(service, worker, day)
    def ads():
        return service.product_metrics(viewer, "ml-test", {"i1"}, day, day)[0]
    sync()
    version = store.latest_version("ml-test")
    assert ads()[0]["direct"] is None
    fetch = reader.fetch_segment
    def partial(*args, **kwargs):
        raw = fetch(*args, **kwargs)
        raw.update(complete=False, verified_item_keys=["item:i1"], warnings=["group_item_metrics_mismatch"])
        raw["daily"][-1]["metrics"]["direct"] = 2
        return raw
    reader.fetch_segment = partial
    sync()
    assert store.latest_version("ml-test") == version
    assert [a["direct"] for a in ads()] == [2]
    assert not store.verified_items("other", {"i1"}, day, day)
    reader.fetch_segment = fetch
    sync()
    assert [a["direct"] for a in ads()] == [None]
