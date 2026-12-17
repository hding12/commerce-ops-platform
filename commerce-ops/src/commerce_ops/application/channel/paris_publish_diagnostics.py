"""Read-only diagnostics for a frozen Paris publish plan."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.plans import ListingPlan, ListingPlanStatus


class ParisPublishDiagnosticsStore(Protocol):
    def get_plan(self, plan_id: str) -> Any: ...
    def get_account(self, channel_account_key: str) -> Any: ...
    def list_submissions_for_plan(self, plan_id: str) -> Sequence[Any]: ...


class ParisPublishDiagnosticsGateway(Protocol):
    def search_products_by_seller_sku(self, account: object, seller_sku: str) -> Mapping[str, Any]: ...


_SKU_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


def _frozen_seller_skus(plan: ListingPlan) -> tuple[str, ...]:
    values = {member.effective_seller_sku for member in plan.members}
    payload = plan.frozen_payload
    if payload is not None:
        try:
            document = json.loads(payload.payload_bytes)
        except (TypeError, ValueError):
            raise InvalidStateError("the frozen Paris payload is invalid", details={"field": "plan", "reason": "invalid_frozen_payload"})

        def visit(node: object) -> None:
            if isinstance(node, Mapping):
                for key, value in node.items():
                    if key in {"sellerSku", "skuSeller"} and isinstance(value, str) and _SKU_RE.fullmatch(value):
                        values.add(value)
                    visit(value)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    visit(value)

        visit(document)
    return tuple(sorted(values))


def _submission_summary(submission: object, *, account_key: str, plan_id: str) -> dict[str, Any] | None:
    if (getattr(submission, "channel", None) is not Channel.PARIS
            or getattr(submission, "channel_account_key", None) != account_key
            or getattr(submission, "plan_id", None) != plan_id):
        return None
    summary: dict[str, Any] = {
        "submission_id": getattr(submission, "submission_id", None),
        "operation": getattr(getattr(submission, "operation", None), "value", None),
        "status": getattr(getattr(submission, "status", None), "value", None),
    }
    attempts = getattr(submission, "attempts", ())
    if attempts:
        attempt = attempts[-1]
        summary["latest_attempt"] = {
            "kind": getattr(getattr(attempt, "kind", None), "value", None),
            "outcome": getattr(getattr(attempt, "outcome", None), "value", None),
        }
        error = getattr(attempt, "error", None)
        if error is not None:
            safe_error: dict[str, Any] = {}
            kind = getattr(getattr(error, "kind", None), "value", None)
            code = getattr(error, "code", None)
            if isinstance(kind, str) and _SKU_RE.fullmatch(kind):
                safe_error["kind"] = kind
            if isinstance(code, str) and _SKU_RE.fullmatch(code):
                safe_error["code"] = code
            details = getattr(error, "details", {})
            if isinstance(details, Mapping):
                for key in ("http_status", "field", "reason", "affected_skus", "validation_fields", "validation_errors"):
                    value = details.get(key)
                    if key == "http_status" and isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
                        safe_error[key] = value
                    elif key in {"field", "reason"} and isinstance(value, str) and _SKU_RE.fullmatch(value):
                        safe_error[key] = value
                    elif key == "affected_skus" and isinstance(value, (list, tuple)):
                        safe_error[key] = [sku for sku in value if isinstance(sku, str) and _SKU_RE.fullmatch(sku)][:8]
                    elif key == "validation_fields" and isinstance(value, (list, tuple)):
                        safe_error[key] = [field for field in value if isinstance(field, str) and _SKU_RE.fullmatch(field)][:8]
                    elif key == "validation_errors" and isinstance(value, (list, tuple)):
                        safe_error[key] = [
                            {k: item[k] for k in ("sku_seller", "type", "message") if k in item and isinstance(item[k], str)}
                            for item in value[:8] if isinstance(item, Mapping)
                        ]
            summary["latest_attempt"]["error"] = safe_error
    return summary


class ParisPublishDiagnosticsService:
    """Inspect exact-plan submissions and read Paris by frozen seller SKU."""

    def __init__(self, *, store: ParisPublishDiagnosticsStore, gateway: ParisPublishDiagnosticsGateway) -> None:
        self._store = store
        self._gateway = gateway

    def inspect(
        self,
        context: object,
        *,
        plan_id: object,
        seller_skus: Sequence[str] | None = None,
    ) -> Mapping[str, Any]:
        if not isinstance(context, ExecutionContext):
            raise PermissionDeniedError("Paris publish diagnostics require an authorized context")
        for capability in (Capability.ADMIN, Capability.READ, Capability.CHANNEL_SYNC):
            if not context.has_capability(capability):
                raise PermissionDeniedError("actor lacks a required Paris diagnostics capability", details={"capability": capability.value})
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise InvalidArgumentError("plan_id is required", details={"field": "plan_id", "reason": "required"})
        plan = self._store.get_plan(plan_id)
        if plan is None:
            raise NotFoundError("the listing plan does not exist", details={"field": "plan_id", "reason": "not_found"})
        if not isinstance(plan, ListingPlan) or plan.channel is not Channel.PARIS:
            raise InvalidStateError("a Paris listing plan is required", details={"field": "plan_id", "reason": "not_paris_plan"})
        if plan.status is ListingPlanStatus.DRAFT or plan.frozen_payload is None:
            raise InvalidStateError("a frozen Paris listing plan is required", details={"field": "plan_id", "reason": "plan_not_frozen"})
        account = self._store.get_account(plan.channel_account_key)
        if account is None or getattr(account, "channel", None) is not Channel.PARIS or getattr(account, "channel_account_key", None) != plan.channel_account_key:
            raise InvalidStateError("the Paris plan account is unavailable", details={"field": "channel_account", "reason": "account_mismatch"})

        allowed_skus = _frozen_seller_skus(plan)
        if seller_skus is None:
            targets = allowed_skus
        else:
            if isinstance(seller_skus, (str, bytes)) or not isinstance(seller_skus, Sequence) or not seller_skus:
                raise InvalidArgumentError("seller_skus must be a non-empty sequence", details={"field": "seller_skus", "reason": "invalid_type"})
            if any(not isinstance(sku, str) or _SKU_RE.fullmatch(sku) is None for sku in seller_skus):
                raise InvalidArgumentError("seller_skus contains an invalid value", details={"field": "seller_skus", "reason": "invalid_value"})
            targets = tuple(dict.fromkeys(seller_skus))
            if not set(targets).issubset(allowed_skus):
                raise InvalidArgumentError("seller_skus must belong to the frozen plan", details={"field": "seller_skus", "reason": "not_in_frozen_plan"})

        submissions = [summary for item in self._store.list_submissions_for_plan(plan.plan_id)
                       if (summary := _submission_summary(item, account_key=plan.channel_account_key, plan_id=plan.plan_id)) is not None]
        observed = []
        batch = getattr(self._gateway, "search_products_by_seller_skus", None)
        results = batch(account, tuple(targets)) if callable(batch) else {
            sku: self._gateway.search_products_by_seller_sku(account, sku) for sku in targets
        }
        for seller_sku in targets:
            result = results.get(seller_sku) if isinstance(results, Mapping) else None
            if not isinstance(result, Mapping):
                raise InvalidStateError("the Paris diagnostic gateway returned an invalid result", details={"field": "gateway", "reason": "invalid_result"})
            products = result.get("products")
            complete = result.get("query_complete") is True
            if not isinstance(products, (list, tuple)):
                raise InvalidStateError("the Paris diagnostic gateway returned an invalid result", details={"field": "gateway", "reason": "invalid_products"})
            observed.append({"seller_sku": seller_sku, "query_complete": complete,
                             "matches_truncated": result.get("matches_truncated") is True,
                             "matches": list(products)[:20]})
        return {
            "plan_id": plan.plan_id,
            "channel_account_key": plan.channel_account_key,
            "submissions": submissions,
            "remote_queries": observed,
            "all_queries_complete": all(item["query_complete"] for item in observed),
            "absence_is_not_proven": True,
        }


__all__ = ["ParisPublishDiagnosticsService"]
