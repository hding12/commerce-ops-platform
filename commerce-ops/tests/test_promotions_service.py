from datetime import datetime, timezone
from contextlib import contextmanager
from threading import Lock

import pytest

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
from commerce_ops.application.promotions.service import PromotionsService


class Accounts:
    def __init__(self):
        self.account = ChannelAccount(
            Channel.MERCADO_LIBRE,
            "acct-1",
            "Synthetic",
            "fake-ref",
            status=ChannelAccountStatus.ENABLED,
            config_profile={"listing_type_id": "gold_special"},
        )

    def list_accounts(self):
        return [self.account]

    def get_account(self, key):
        return self.account if key == "acct-1" else None


class Grants:
    def can_access(self, actor, key):
        return actor == "editor" and key == "acct-1"


class Gate:
    def require_write_allowed(self, *args):
        pass


class Gateway:
    def __init__(self, activities):
        self.activities = activities

    def catalog(self, account, cursor=None, limit=20):
        return {
            "items": [],
            "next_cursor": None,
            "complete": True,
            "total": 0,
            "queried_at": "now",
            "errors": [],
        }

    def inspect(self, account, item_id):
        return {
            "item_id": item_id,
            "seller_id": "seller-1",
            "site_id": "MLC",
            "status": "active",
            "original_price": 10000,
            "current_price": 10000,
            "available_quantity": 30,
            "activities_complete": True,
            "activities": self.activities,
        }

    def write(self, *args):
        raise AssertionError("preview must not write")


class Store:
    def __init__(self):
        self.plans = {}
        self._execution_lock = Lock()

    @contextmanager
    def execution_guard(self, plan_id):
        if not self._execution_lock.acquire(blocking=False):
            raise ConflictError(
                "Promotion plan is already being processed",
                details={"reason": "execution_in_progress"},
            )
        try:
            yield
        finally:
            self._execution_lock.release()

    def save_plan(self, context, plan, **kwargs):
        self.plans[plan["plan_id"]] = plan
        return plan

    def get_plan(self, key):
        return self.plans.get(key)

    def list_history(self, *args):
        return []

    def confirm_plan(self, *args, **kwargs):
        raise AssertionError

    def claim_next(self, *args, **kwargs):
        return None

    def finish_row(self, *args, **kwargs):
        raise AssertionError

    def reconcile_row(self, *args, **kwargs):
        raise AssertionError


def ctx(actor="editor", caps=None):
    return ExecutionContext(
        actor,
        Source.WEB,
        frozenset(caps or {Capability.READ, Capability.PRODUCT_WRITE}),
    )


def admin_ctx():
    return ctx("admin", {Capability.READ, Capability.ADMIN})


def make_service(activities):
    store = Store()
    svc = PromotionsService(
        Accounts(),
        Grants(),
        Gateway(activities),
        store,
        Gate(),
        clock=lambda: datetime(2026, 10, 12, 12, tzinfo=timezone.utc),
    )
    return svc, store


def test_deal_candidate_two_prices_and_no_real_write():
    svc, _ = make_service(
        [
            {
                "id": "P-1",
                "type": "DEAL",
                "status": "candidate",
                "original_price": 10000,
                "price": 0,
                "min_discounted_price": 2000,
                "max_discounted_price": 9500,
                "suggested_discounted_price": 9900,
            }
        ]
    )
    plan = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="join",
        rows=[
            {
                "item_id": "MLC100",
                "parameters": {"deal_price": 9000, "top_deal_price": 8500},
            }
        ],
        idempotency_key="preview-1",
    )
    row = plan["rows"][0]
    assert row["state"] == "READY"
    assert row["proposed_price"] == 9000
    assert row["proposed_top_price"] == 8500
    assert row["parameters"]["deal_price"] != 9900


def test_lightning_exit_preserves_offset_and_input_rules_include_required_prices():
    activity = {
        "type": "LIGHTNING",
        "status": "started",
        "start_date": "2026-10-12T08:00:00-05:00",
        "finish_date": "2026-10-13",
    }
    now = datetime(2026, 10, 12, 12, tzinfo=timezone.utc)
    svc, _ = make_service([])
    assert svc._validate_parameters("LIGHTNING", "exit", {}, {}, activity, now) == (
        None,
        {},
    )
    assert PromotionsService._input_rules({"type": "LIGHTNING"})["deal_price"]
    assert PromotionsService._input_rules({"type": "PRICE_DISCOUNT"})[
        "deal_price"
    ]


def test_catalog_exposes_backend_activity_capabilities_for_matching_and_read_only_types():
    activities = [
        {"id": "PM-1", "type": "PRICE_MATCHING", "status": "candidate"},
        {"id": "AUTO-1", "type": "PRICE_MATCHING_MELI_ALL", "status": "candidate"},
        {"id": "FUTURE-1", "type": "FUTURE_TYPE", "status": "candidate"},
        {"id": "D-1", "type": "DEAL", "status": "candidate"},
    ]
    svc, _ = make_service(activities)
    svc._gateway.catalog = lambda account, cursor=None, limit=20: {
        "items": [{"item_id": "MLC123", "activities": [dict(a) for a in activities]}],
        "next_cursor": None, "complete": True, "total": 1, "queried_at": "now", "errors": [],
    }

    result = svc.catalog(ctx(), "acct-1")
    by_type = {a["type"]: a for a in result["items"][0]["activities"]}
    assert by_type["PRICE_MATCHING"]["actions"] == ["join"]
    assert by_type["PRICE_MATCHING"]["input_rules"]["official_offer_only"] is True
    assert by_type["PRICE_MATCHING"]["type_label"]
    assert by_type["PRICE_MATCHING"]["support_reason"] is None
    assert by_type["PRICE_MATCHING_MELI_ALL"]["actions"] == []
    assert by_type["PRICE_MATCHING_MELI_ALL"]["support_reason"]
    assert by_type["FUTURE_TYPE"]["actions"] == []
    assert by_type["FUTURE_TYPE"]["support_reason"]
    assert by_type["DEAL"]["actions"] == ["join"]


def test_price_matching_result_readback_uses_official_offer_snapshot():
    svc, _ = make_service([{"id": "PM-1", "type": "PRICE_MATCHING", "status": "candidate",
                           "price": 9000, "ref_id": "OFFER-1"}])
    plan = svc.preview(ctx(), "acct-1", promotion_id="PM-1", promotion_type="PRICE_MATCHING",
                       action="join", rows=[{"item_id": "MLC100", "parameters": {}}],
                       idempotency_key="price-matching-preview")
    assert plan["type_label"] == "价格匹配"
    assert plan["rows"][0]["state"] == "READY"
    observed = {"activities": [{"id": "PM-1", "type": "PRICE_MATCHING", "status": "started",
                                "price": 9000, "ref_id": "OFFER-1"}]}
    assert PromotionsService._verify(observed, plan, plan["rows"][0]) is True


@pytest.mark.parametrize("action,parameters", [
    ("join", {"deal_price": 8500}),
    ("modify", {}),
])
def test_price_matching_rejects_manual_price_and_modify(action, parameters):
    svc, _ = make_service([{"id": "PM-1", "type": "PRICE_MATCHING",
                            "status": "started" if action == "modify" else "candidate",
                            "price": 9000, "ref_id": "OFFER-1"}])
    plan = svc.preview(ctx(), "acct-1", promotion_id="PM-1", promotion_type="PRICE_MATCHING",
                       action=action, rows=[{"item_id": "MLC100", "parameters": parameters}],
                       idempotency_key=f"price-matching-reject-{action}")
    assert plan["rows"][0]["state"] == "BLOCKED"


def test_catalog_exposes_server_clock_chile_date_defaults():
    svc, _ = make_service([])
    result = svc.catalog(ctx(), "acct-1")
    assert result["date_defaults"] == {
        "timezone": "America/Santiago",
        "min_start_date": "2026-10-12",
        "default_start_date": "2026-10-12",
        "default_finish_date": "2026-10-25",
        "max_duration_days": 14,
    }


def test_price_discount_join_cannot_start_in_the_past():
    svc, _ = make_service([{
        "type": "PRICE_DISCOUNT", "status": "candidate", "original_price": 10000,
        "min_discounted_price": 1000, "max_discounted_price": 9500,
    }])
    plan = svc.preview(
        ctx(), "acct-1", promotion_id="", promotion_type="PRICE_DISCOUNT", action="join",
        rows=[{"item_id": "MLC100", "parameters": {"deal_price": 8990, "start_date": "2026-10-10", "finish_date": "2026-10-23"}}],
        idempotency_key="price-discount-no-past-join",
    )
    assert plan["rows"][0]["state"] == "BLOCKED"


def test_admin_can_reconcile_unknown_only_plan():
    svc, store = make_service([])
    store.plans["plan-unknown"] = {
        "plan_id": "plan-unknown",
        "account_key": "acct-1",
        "promotion_id": "P-1",
        "promotion_type": "DEAL",
        "action": "join",
        "rows": [{"row_id": "row-1", "item_id": "MLC100", "state": "UNKNOWN"}],
    }

    plan = svc.get_plan(admin_ctx(), "plan-unknown")

    assert plan["can_execute"] is True


def test_existing_deal_preserves_or_explicitly_changes_top_price():
    activity = {
        "id": "P-1",
        "type": "DEAL",
        "status": "started",
        "original_price": 10000,
        "price": 9000,
        "top_deal_price": 8500,
    }
    svc, _ = make_service([activity])
    keep = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="modify",
        rows=[{"item_id": "MLC100", "parameters": {"deal_price": 8800}}],
        idempotency_key="preview-2",
    )
    assert keep["rows"][0]["parameters"]["top_deal_price"] == 8500
    change = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="modify",
        rows=[
            {
                "item_id": "MLC100",
                "parameters": {"deal_price": 8800, "top_deal_price": 8200},
            }
        ],
        idempotency_key="preview-3",
    )
    assert change["rows"][0]["parameters"]["top_deal_price"] == 8200


def test_price_discount_inclusive_14_days_and_strict_date():
    svc, _ = make_service(
        [
            {
                "id": "PD-1",
                "type": "PRICE_DISCOUNT",
                "status": "candidate",
                "original_price": 10000,
                "price": 0,
                "min_discounted_price": 1000,
                "max_discounted_price": 9500,
            }
        ]
    )
    ok = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="PD-1",
        promotion_type="PRICE_DISCOUNT",
        action="join",
        rows=[
            {
                "item_id": "MLC100",
                "parameters": {
                    "deal_price": 9000,
                    "start_date": "2026-10-12",
                    "finish_date": "2026-10-25",
                },
            }
        ],
        idempotency_key="preview-4",
    )
    assert ok["rows"][0]["state"] == "READY"
    blocked = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="PD-1",
        promotion_type="PRICE_DISCOUNT",
        action="join",
        rows=[
            {
                "item_id": "MLC100",
                "parameters": {
                    "deal_price": 9000,
                    "start_date": "2026-10-12",
                    "finish_date": "2026-10-26",
                },
            }
        ],
        idempotency_key="preview-5",
    )
    assert blocked["rows"][0]["state"] == "BLOCKED"


def test_incomplete_activity_scan_is_blocked_and_machine_is_denied():
    svc, _ = make_service(
        [
            {
                "id": "P-1",
                "type": "DEAL",
                "status": "candidate",
                "original_price": 10000,
                "min_discounted_price": 2000,
                "max_discounted_price": 9500,
            }
        ]
    )
    # Gateway's normal inspection marks complete; remove signal to ensure missing candidates don't authorize.
    svc._gateway.inspect = lambda account, item_id: {
        "item_id": item_id,
        "activities": [{"id": "P-1", "type": "DEAL", "status": "candidate"}],
    }
    plan = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="join",
        rows=[{"item_id": "MLC100", "parameters": {"deal_price": 9000}}],
        idempotency_key="preview-6",
    )
    assert plan["rows"][0]["state"] == "BLOCKED"
    with pytest.raises(Exception):
        svc.catalog(
            ExecutionContext("machine:test", Source.WEB, frozenset({Capability.ADMIN})),
            "acct-1",
        )


@pytest.mark.parametrize(
    "kind,activity,params,expected",
    [
        (
            "SMART",
            {
                "id": "S-1",
                "type": "SMART",
                "status": "candidate",
                "ref_id": "official-1",
                "price": 7000,
                "original_price": 10000,
            },
            {},
            7000,
        ),
        (
            "VOLUME",
            {
                "id": "V-1",
                "type": "VOLUME",
                "status": "candidate",
                "buy_quantity": 2,
                "discount_percentage": 20,
                "original_price": 10000,
            },
            {},
            8000,
        ),
        (
            "LIGHTNING",
            {
                "type": "LIGHTNING",
                "status": "candidate",
                "original_price": 10000,
                "min_discounted_price": 5000,
                "max_discounted_price": 9000,
                "stock": {"min": 5, "max": 20},
                "start_date": "2026-10-12T16:00:00-04:00",
            },
            {"deal_price": 8000, "stock": 10},
            8000,
        ),
    ],
)
def test_official_smart_volume_and_lightning_quotes(kind, activity, params, expected):
    svc, _ = make_service([activity])
    promo_id = None if kind == "LIGHTNING" else activity["id"]
    plan = svc.preview(
        ctx(),
        "acct-1",
        promotion_id=promo_id,
        promotion_type=kind,
        action="join",
        rows=[{"item_id": "MLC100", "parameters": params}],
        idempotency_key="preview-" + kind,
    )
    row = plan["rows"][0]
    assert row["state"] == "READY"
    assert row["proposed_price"] == expected
    if kind in {"SMART", "VOLUME"}:
        assert row["parameters"] == {}


def test_readback_uses_official_offer_terms_chile_dates_and_remaining_stock():
    smart_plan = {"promotion_id": "S-1", "promotion_type": "SMART", "action": "join"}
    smart_row = {
        "parameters": {},
        "promotion": {
            "id": "S-1",
            "type": "SMART",
            "ref_id": "CANDIDATE-1",
            "price": 7000,
            "original_price": 10000,
            "meli_percentage": 5,
            "seller_percentage": 10,
        },
    }
    offered = {
        "item_id": "MLC100",
        "activities_complete": True,
        "activities": [
            {
                "id": "S-1",
                "type": "SMART",
                "status": "started",
                "ref_id": "OFFER-1",
                "price": 7000,
                "original_price": 10000,
                "meli_percentage": 5,
                "seller_percentage": 10,
            }
        ],
    }
    assert PromotionsService._verify(offered, smart_plan, smart_row)
    light_plan = {"promotion_id": "", "promotion_type": "LIGHTNING", "action": "join"}
    light_row = {"parameters": {"deal_price": 8000, "stock": 10}}
    observed = {
        "item_id": "MLC100",
        "activities_complete": True,
        "activities": [
            {
                "type": "LIGHTNING",
                "status": "started",
                "price": 8000,
                "stock": {"remaining_stock": 10},
            }
        ],
    }
    assert PromotionsService._verify(observed, light_plan, light_row)
    observed["activities"][0]["stock"]["remaining_stock"] = 8
    assert not PromotionsService._verify(observed, light_plan, light_row)
    dates_plan = {
        "promotion_id": "PD-1",
        "promotion_type": "PRICE_DISCOUNT",
        "action": "join",
    }
    dates_row = {
        "parameters": {
            "deal_price": 9000,
            "start_date": "2026-10-12",
            "finish_date": "2026-10-25",
        }
    }
    dates_item = {
        "activities_complete": True,
        "activities": [
            {
                "id": "PD-1",
                "type": "PRICE_DISCOUNT",
                "status": "started",
                "price": 9000,
                "start_date": "2026-10-12T00:00:00-03:00",
                "finish_date": "2026-10-25T23:59:59-03:00",
            }
        ],
    }
    assert PromotionsService._verify(dates_item, dates_plan, dates_row)


def test_already_joined_candidate_cannot_be_joined_again():
    svc, _ = make_service(
        [
            {
                "id": "P-1",
                "type": "DEAL",
                "status": "started",
                "original_price": 10000,
                "price": 9000,
                "top_deal_price": 8500,
            }
        ]
    )
    plan = svc.preview(
        ctx(),
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="join",
        rows=[{"item_id": "MLC100", "parameters": {"deal_price": 8800}}],
        idempotency_key="already-joined",
    )
    assert plan["rows"][0]["state"] == "BLOCKED"
    assert "已参加" in plan["rows"][0]["reason"]
