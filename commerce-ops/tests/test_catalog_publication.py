"""商品卡片发布摘要：只读、本地聚合和保守状态语义。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from commerce_ops.application.channel.services import ChannelQueryService
from commerce_ops.application.channel import (
    AttemptKind,
    AttemptOutcome,
    ChannelError,
    ChannelFailureKind,
    SanitizedExchange,
    SubmissionAttempt,
)
from commerce_ops.application.contracts import Capability, InvalidStateError, Role
from commerce_ops.web.api.channel import _execute_catalog_publications

from test_channel_services import (
    FakeChannelStore,
    confirm_scenario,
    create_validated_draft,
    ctx_for,
    ctx_with_capabilities,
    make_account,
    service_pair,
    _make_reconcile_success_attempt,
    _make_unknown_attempt,
    t,
)


def test_catalog_publications_groups_all_accounts_without_sensitive_fields() -> None:
    store = FakeChannelStore().seed(make_account())
    paris = make_account(channel="paris", key="paris-main-01")
    store.seed(paris)
    ml_other = make_account(key="ml-secondary-01")
    store.seed(ml_other)
    ml_result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="ml-plan")
    ml_other_result, _ = confirm_scenario(
        store, ctx_for(Role.VIEWER), plan_id="ml-other-plan", account_key=ml_other.channel_account_key,
    )
    paris_result, _ = confirm_scenario(
        store, ctx_for(Role.VIEWER), plan_id="paris-plan", account_key=paris.channel_account_key,
    )
    for account_key, result, external_id, lifecycle in (
        ("ml-main-01", ml_result, "EXT-ML-1", "archived"),
        ("ml-secondary-01", ml_other_result, "EXT-ML-2", "active"),
        ("paris-main-01", paris_result, "EXT-PA-1", "external_deleted"),
    ):
        listing = store.get_listing(account_key, result.submissions[0].listing_key)
        store.save_listing(replace(listing, external_listing_id=external_id, lifecycle_status=lifecycle))

    response = _execute_catalog_publications(
        ChannelQueryService(store=store), ctx=ctx_with_capabilities(Capability.READ),
    )
    body = json.loads(response.body)["data"]
    summary = body["products"]["prod-1"]

    assert summary["state"] == "published"
    assert summary["pending_count"] == 0
    assert {row["channel"] for row in summary["channels"]} == {"mercado_libre", "paris"}
    ml = next(row for row in summary["channels"] if row["channel"] == "mercado_libre")
    assert {account["channel_account_key"] for account in ml["accounts"]} == {
        "ml-main-01", "ml-secondary-01",
    }
    assert "credential_ref" not in response.body.decode()
    assert "config_profile" not in response.body.decode()


def test_catalog_publications_counts_draft_pending_and_missing_products_are_unpublished() -> None:
    store = FakeChannelStore().seed(make_account())
    store.save_plan(
        # Existing helper creates a valid draft without creating a Submission.
        create_validated_draft(
            service_pair(store)[0],
            ctx_with_capabilities(Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE),
            plan_id="draft-only",
        )
    )
    response = _execute_catalog_publications(
        ChannelQueryService(store=store), ctx=ctx_with_capabilities(Capability.READ),
    )
    products = json.loads(response.body)["data"]["products"]
    assert products["prod-1"] == {"state": "unpublished", "pending_count": 1, "channels": []}


def test_catalog_publications_requires_read_before_any_query() -> None:
    class Query:
        def list_accounts(self, context: object):
            pytest.fail("must reject before touching the query service")

    with pytest.raises(Exception) as exc:
        _execute_catalog_publications(Query(), ctx=ctx_with_capabilities(Capability.CHANNEL_SYNC))
    assert getattr(exc.value, "details", {}).get("reason") == "read_required"


def test_sending_without_external_id_is_uncertain_during_concurrent_publication() -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="sending-plan")
    submission = result.submissions[0]
    sending = submission.send_started(at=t(7))
    store.save_submission(sending)

    response = _execute_catalog_publications(
        ChannelQueryService(store=store), ctx=ctx_with_capabilities(Capability.READ),
    )

    summary = json.loads(response.body)["data"]["products"]["prod-1"]
    assert summary["state"] == "uncertain"
    assert summary["pending_count"] == 1


def test_failed_only_confirmed_plan_is_not_counted_as_pending() -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.PUBLISHER), plan_id="failed-plan")
    submission = result.submissions[0]
    sending = submission.send_started(at=t(7))
    failed_attempt = SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=AttemptKind.SEND,
        outcome=AttemptOutcome.FAILED,
        started_at=t(7),
        finished_at=t(8),
        exchange=SanitizedExchange(request_headers={}, occurred_at=t(8)),
        error=ChannelError(kind=ChannelFailureKind.LISTING, message="channel rejected"),
    )
    store.save_submission(sending.fail(failed_attempt))

    response = _execute_catalog_publications(
        ChannelQueryService(store=store), ctx=ctx_with_capabilities(Capability.READ),
    )

    summary = json.loads(response.body)["data"]["products"]["prod-1"]
    assert summary["state"] == "unpublished"
    assert summary["pending_count"] == 0


@pytest.mark.parametrize("outcome", ["unknown", "succeeded"])
def test_uncertain_outcomes_without_external_id_are_never_unpublished(outcome: str) -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id=f"{outcome}-plan")
    submission = result.submissions[0]
    sending = submission.send_started(at=t(7))
    uncertain = sending.mark_unknown(_make_unknown_attempt(sending, t(7), t(8)))
    if outcome == "succeeded":
        uncertain = uncertain.reconcile_start(at=t(9)).reconcile_succeeded(
            _make_reconcile_success_attempt(uncertain, t(9), t(10)),
        )
    store.save_submission(uncertain)

    response = _execute_catalog_publications(
        ChannelQueryService(store=store), ctx=ctx_with_capabilities(Capability.READ),
    )

    summary = json.loads(response.body)["data"]["products"]["prod-1"]
    assert summary["state"] == "uncertain"
    assert summary["pending_count"] == 0


def test_submission_without_listing_or_plan_fails_closed() -> None:
    store = FakeChannelStore().seed(make_account())
    confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="orphan-plan")
    store._listings.clear()
    store._plans.clear()

    with pytest.raises(InvalidStateError):
        _execute_catalog_publications(
            ChannelQueryService(store=store), ctx=ctx_with_capabilities(Capability.READ),
        )
