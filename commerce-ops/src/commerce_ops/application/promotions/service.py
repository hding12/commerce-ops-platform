"""Promotion planning, confirmation, execution and read-only recovery."""

from __future__ import annotations
import hashlib, json, re, uuid
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from zoneinfo import ZoneInfo
from commerce_ops.application.ads.permissions import require_ads_access
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.promotions.capabilities import (
    WRITABLE_PROMOTION_TYPES,
    activity_capability,
)

_TYPES = WRITABLE_PROMOTION_TYPES
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_CL = ZoneInfo("America/Santiago")


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _money(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise InvalidArgumentError(
            "price must be a positive CLP amount",
            details={"field": field, "reason": "invalid_type"},
        )
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise InvalidArgumentError(
            "price must be a positive CLP amount",
            details={"field": field, "reason": "invalid_value"},
        ) from exc
    if not result.is_finite() or result <= 0 or result != result.to_integral_value():
        raise InvalidArgumentError(
            "price must be a positive integer CLP amount",
            details={"field": field, "reason": "invalid_value"},
        )
    return result


def _local_day(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "date must use YYYY-MM-DD",
            details={"field": field, "reason": "invalid_type"},
        )
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            "date must use YYYY-MM-DD",
            details={"field": field, "reason": "invalid_value"},
        ) from exc
    if parsed.isoformat() != value:
        raise InvalidArgumentError(
            "date must use YYYY-MM-DD",
            details={"field": field, "reason": "invalid_value"},
        )
    return parsed


def _fingerprint(item: dict[str, Any], activity: dict[str, Any] | None) -> str:
    fields = (
        "seller_id",
        "site_id",
        "status",
        "current_price",
        "original_price",
        "available_quantity",
    )
    return _digest({**{k: item.get(k) for k in fields}, "activity": activity})


class PromotionsService:
    """Application boundary; repository transactions never include network I/O."""

    __slots__ = ("_accounts", "_grants", "_gateway", "_store", "_write_gate", "_clock")

    def __init__(
        self,
        accounts: Any,
        grants: Any,
        gateway: Any,
        store: Any,
        write_gate: Any,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._accounts, self._grants, self._gateway, self._store, self._write_gate = (
            accounts,
            grants,
            gateway,
            store,
            write_gate,
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        for dep, methods in (
            (accounts, ("list_accounts", "get_account")),
            (grants, ("can_access",)),
            (gateway, ("catalog", "inspect", "write")),
            (
                store,
                (
                    "save_plan",
                    "get_plan",
                    "list_history",
                    "execution_guard",
                    "confirm_plan",
                    "claim_next",
                    "finish_row",
                    "reconcile_row",
                ),
            ),
            (write_gate, ("require_write_allowed",)),
        ):
            if any(not callable(getattr(dep, m, None)) for m in methods):
                raise InvalidArgumentError(
                    "Promotions dependency is invalid",
                    details={"reason": "dependency_invalid"},
                )

    def accounts(self, ctx: ExecutionContext) -> list[dict[str, Any]]:
        self._interactive(ctx)
        result = []
        for account in self._accounts.list_accounts():
            key = getattr(account, "channel_account_key", None)
            if not isinstance(key, str):
                continue
            if (
                getattr(account, "channel", None) != Channel.MERCADO_LIBRE
                or getattr(account, "status", None) != ChannelAccountStatus.ENABLED
            ):
                continue
            try:
                self._authorize(ctx, key, "read")
            except PermissionDeniedError:
                continue
            result.append(
                {
                    "account_key": key,
                    "label": getattr(account, "display_name", key),
                    "can_draft": ctx.has_capability(Capability.PRODUCT_WRITE)
                    or ctx.has_capability(Capability.ADMIN),
                    "can_execute": ctx.has_capability(Capability.ADMIN),
                }
            )
        return result

    def catalog(
        self,
        ctx: ExecutionContext,
        account_key: str,
        cursor: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        self._authorize(ctx, account_key, "read")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 50
        ):
            raise InvalidArgumentError(
                "limit must be between 1 and 50",
                details={"field": "limit", "reason": "out_of_range"},
            )
        data = self._gateway.catalog(
            self._account(account_key), cursor=cursor, limit=limit
        )
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise InvalidStateError(
                "Promotion catalog response is invalid",
                details={"reason": "invalid_catalog"},
            )
        now = self._now()
        today = now.astimezone(_CL).date()
        data["date_defaults"] = {
            "timezone": "America/Santiago",
            "min_start_date": today.isoformat(),
            "default_start_date": today.isoformat(),
            "default_finish_date": (today + timedelta(days=13)).isoformat(),
            "max_duration_days": 14,
        }
        for item in data["items"]:
            if not isinstance(item, dict):
                continue
            for activity in item.get("activities", []):
                if isinstance(activity, dict):
                    actions = self._actions(activity, now)
                    activity.update(activity_capability(activity.get("type"), actions))
        return data

    def preview(
        self,
        ctx: ExecutionContext,
        account_key: str,
        *,
        promotion_id: str,
        promotion_type: str,
        action: str,
        rows: list[dict[str, Any]],
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._authorize(ctx, account_key, "draft")
        self._ident(idempotency_key, "idempotency_key")
        if promotion_id is None and promotion_type in {"PRICE_DISCOUNT", "LIGHTNING"}:
            promotion_id = ""
        if promotion_id != "" or promotion_type not in {"PRICE_DISCOUNT", "LIGHTNING"}:
            self._ident(promotion_id, "promotion_id")
        request_fingerprint = _digest(
            {
                "account_key": account_key,
                "promotion_id": promotion_id,
                "promotion_type": promotion_type,
                "action": action,
                "rows": rows,
            }
        )
        if promotion_type not in _TYPES or action not in {"join", "modify", "exit"}:
            raise InvalidArgumentError(
                "unsupported promotion action", details={"reason": "unsupported_action"}
            )
        if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
            raise InvalidArgumentError(
                "rows must contain 1 to 200 items",
                details={"field": "rows", "reason": "out_of_range"},
            )
        account, now, seen, planned = self._account(account_key), self._now(), set(), []
        for src in rows:
            if not isinstance(src, dict):
                raise InvalidArgumentError(
                    "each row must be an object",
                    details={"field": "rows", "reason": "invalid_type"},
                )
            item_id = self._ident(src.get("item_id"), "item_id")
            if item_id in seen:
                raise InvalidArgumentError(
                    "an item may appear only once per plan",
                    details={"field": "rows", "reason": "duplicate_item"},
                )
            seen.add(item_id)
            params = src.get("parameters", {})
            if not isinstance(params, dict) or set(params) - {
                "deal_price",
                "top_deal_price",
                "stock",
                "start_date",
                "finish_date",
            }:
                raise InvalidArgumentError(
                    "parameters contain unsupported fields",
                    details={"field": "parameters", "reason": "unsupported_field"},
                )
            item, activity = {"item_id": item_id, "activities": []}, None
            try:
                item = self._gateway.inspect(account, item_id)
                self._validate_item(item)
                activity = self._find(item, promotion_id, promotion_type)
                proposed, clean = self._validate_parameters(
                    promotion_type, action, params, item, activity, now
                )
                state, reason = "READY", None
            except Exception as exc:
                proposed, clean, state, reason = (
                    None,
                    deepcopy(params),
                    "BLOCKED",
                    self._reason(exc),
                )
            row = {
                "row_id": uuid.uuid4().hex,
                "item_id": item_id,
                "title": item.get("title", ""),
                "thumbnail_url": item.get("thumbnail_url"),
                "original_price": (activity or {}).get(
                    "original_price", item.get("original_price")
                ),
                "current_price": item.get("current_price"),
                "parameters": clean,
                "proposed_price": (proposed or {}).get("deal_price"),
                "proposed_top_price": (proposed or {}).get("top_deal_price"),
                "state": state,
                "reason": reason,
                "warning": "已报名活动未提供价格区间，提交时由平台校验。"
                if promotion_type == "DEAL"
                and action == "modify"
                and activity
                and (
                    activity.get("min_discounted_price") is None
                    or activity.get("max_discounted_price") is None
                )
                else None,
                "fingerprint": _fingerprint(item, activity),
                "promotion": activity or {"id": promotion_id, "type": promotion_type},
                "observed": {
                    "seller_id": item.get("seller_id"),
                    "site_id": item.get("site_id"),
                    "activity_status": (activity or {}).get("status"),
                },
            }
            planned.append(row)
        ready = any(r["state"] == "READY" for r in planned)
        plan = {
            "plan_id": uuid.uuid4().hex,
            "account_key": account_key,
            "promotion_id": promotion_id,
            "promotion_type": promotion_type,
            "type_label": activity_capability(promotion_type)["type_label"],
            "action": action,
            "version": 1,
            "state": "READY" if ready else "BLOCKED",
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=10)).isoformat(),
            "rows": planned,
            "can_execute": bool(ready and ctx.has_capability(Capability.ADMIN)),
        }
        self._write_gate.require_write_allowed(ctx, "promotions.preview")
        return self._store.save_plan(
            ctx,
            plan,
            actor=ctx.actor,
            idempotency_key=idempotency_key,
            fingerprint=request_fingerprint,
            write_gate=self._write_gate,
        )

    def get_plan(self, ctx: ExecutionContext, plan_id: str) -> dict[str, Any]:
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "read")
        plan["can_execute"] = ctx.has_capability(Capability.ADMIN)
        return plan

    def history(self, ctx: ExecutionContext, account_key: str) -> list[dict[str, Any]]:
        self._authorize(ctx, account_key, "read")
        rows = self._store.list_history(account_key, 50)
        for row in rows:
            row["can_execute"] = bool(
                ctx.has_capability(Capability.ADMIN)
                and row.get("counts", {}).get("READY", 0) > 0
                and row.get("state") in {"READY", "SENDING"}
            )
        return rows

    def confirm(
        self,
        ctx: ExecutionContext,
        plan_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        confirm: bool,
    ) -> dict[str, Any]:
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "execute")
        self._account(plan["account_key"])
        if confirm is not True:
            raise InvalidArgumentError(
                "explicit confirmation is required",
                details={"field": "confirm", "reason": "required"},
            )
        self._ident(idempotency_key, "idempotency_key")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise InvalidArgumentError(
                "expected_version must be an integer",
                details={"field": "expected_version", "reason": "invalid_type"},
            )
        self._write_gate.require_write_allowed(ctx, "promotions.confirm")
        result = self._store.confirm_plan(
            ctx,
            plan_id,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            fingerprint=_digest(
                {"plan": plan_id, "version": expected_version, "confirm": True}
            ),
            now=self._now().isoformat(),
            write_gate=self._write_gate,
        )
        result["can_execute"] = bool(
            ctx.has_capability(Capability.ADMIN)
            and any(r.get("state") == "READY" for r in result.get("rows", []))
        )
        return result

    def execute_next(self, ctx: ExecutionContext, plan_id: str) -> dict[str, Any]:
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "execute")
        self._write_gate.require_write_allowed(ctx, "promotions.execute")
        with self._store.execution_guard(plan_id):
            return self._execute_next_locked(ctx, plan_id)

    def authorize_unknown_retry(
        self,
        ctx: ExecutionContext,
        plan_id: str,
        row_id: str,
        expected_version: int,
        idempotency_key: str,
        confirm: bool = False,
        acknowledge_unknown: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Explicitly re-prepare one unresolved PRICE_DISCOUNT join for execution."""
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "execute")
        if ctx.source is not Source.CLI or not ctx.has_capability(Capability.ADMIN):
            raise PermissionDeniedError(
                "Only an Admin CLI user may authorize an UNKNOWN retry",
                details={"reason": "admin_cli_required"},
            )
        if confirm is not True or acknowledge_unknown is not True:
            raise InvalidArgumentError(
                "explicit confirmation and UNKNOWN acknowledgement are required",
                details={"reason": "explicit_confirmation_required"},
            )
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidArgumentError(
                "a reason is required for UNKNOWN retry authorization",
                details={"field": "reason", "reason": "required"},
            )
        reason = reason.strip()
        if len(reason) > 500:
            raise InvalidArgumentError(
                "reason must not exceed 500 characters",
                details={"field": "reason", "reason": "out_of_range"},
            )
        self._ident(idempotency_key, "idempotency_key")
        if len(idempotency_key) > 160:
            raise InvalidArgumentError(
                "idempotency_key must not exceed 160 characters",
                details={"field": "idempotency_key", "reason": "out_of_range"},
            )
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise InvalidArgumentError(
                "expected_version must be an integer",
                details={"field": "expected_version", "reason": "invalid_type"},
            )
        self._account(plan["account_key"])
        self._write_gate.require_write_allowed(ctx, "promotions.authorize_unknown_retry")
        fingerprint = _digest(
            {
                "plan": plan_id,
                "row": row_id,
                "action": "authorize_unknown_retry",
                "version": expected_version,
                "confirm": confirm,
                "acknowledge_unknown": acknowledge_unknown,
                "reason": reason,
            }
        )
        with self._store.execution_guard(plan_id):
            # A replay must remain idempotent after this row has advanced or finished.
            lookup = getattr(self._store, "get_authorized_retry", None)
            if callable(lookup):
                prior = lookup(ctx.actor, idempotency_key, fingerprint)
                if prior is not None:
                    return prior
            plan = self._plan(plan_id)
            self._authorize(ctx, plan["account_key"], "execute")
            row = next((r for r in plan["rows"] if r.get("row_id") == row_id), None)
            if row is None:
                raise NotFoundError(
                    "promotion row was not found", details={"reason": "row_not_found"}
                )
            if (
                plan.get("promotion_type") != "PRICE_DISCOUNT"
                or plan.get("action") != "join"
                or row.get("state") != "UNKNOWN"
            ):
                raise InvalidStateError(
                    "only an UNKNOWN PRICE_DISCOUNT join can be authorized",
                    details={"reason": "retry_not_eligible"},
                )
            if any(
                r is not row and r.get("state") in {"READY", "SENDING"}
                for r in plan["rows"]
            ):
                raise InvalidStateError(
                    "other plan rows must be settled before UNKNOWN retry",
                    details={"reason": "other_rows_pending"},
                )
            claimed_at = row.get("claimed_at")
            try:
                claimed = datetime.fromisoformat(claimed_at)
                claimed = claimed.replace(tzinfo=timezone.utc) if claimed.tzinfo is None else claimed
            except (TypeError, ValueError):
                claimed = None
            now = self._now()
            if claimed is None or now - claimed.astimezone(timezone.utc) < timedelta(minutes=10):
                raise InvalidStateError(
                    "at least ten minutes must pass after the original claim",
                    details={"reason": "unknown_wait_required"},
                )
            old = row.get("observed")
            old_activity = old.get("activity") if isinstance(old, dict) else None
            old_original_price = (
                old.get("original_price")
                if isinstance(old, dict)
                else None
            )
            if old_original_price is None and isinstance(old_activity, dict):
                old_original_price = old_activity.get("original_price")
            if (
                not isinstance(old, dict)
                or not isinstance(old_activity, dict)
                or str(old_activity.get("status", "")).lower()
                != "candidate"
                or old.get("current_price") is None
                or old_original_price is None
                or str(old.get("current_price")) != str(old_original_price)
            ):
                raise InvalidStateError(
                    "the original observation does not meet retry evidence criteria",
                    details={"reason": "unknown_evidence_insufficient"},
                )
            try:
                account = self._account(plan["account_key"])
                fresh = self._gateway.inspect(account, row["item_id"])
                self._validate_item(fresh)
                if fresh.get("item_id") != row["item_id"]:
                    raise InvalidStateError(
                        "inspected item identity changed",
                        details={"reason": "item_identity_changed"},
                    )
                activity = self._find(
                    fresh, plan["promotion_id"], plan["promotion_type"]
                )
                if activity is not None and self._participating(activity):
                    # The original request may have succeeded; resolve it by the normal
                    # read-only reconcile path and never submit it again in this case.
                    return self._reconcile_locked(ctx, plan_id, only_row_id=row_id)
                if (
                    not isinstance(activity, dict)
                    or str(activity.get("status", "")).lower()
                    != "candidate"
                    or str(fresh.get("current_price")) != str(old.get("current_price"))
                    or str(fresh.get("current_price")) != str(fresh.get("original_price"))
                ):
                    raise InvalidStateError(
                        "current item or candidate price differs from the UNKNOWN observation",
                        details={"reason": "retry_fingerprint_changed"},
                    )
                proposed, clean = self._validate_parameters(
                    "PRICE_DISCOUNT", "join", row["parameters"], fresh, activity, now
                )
                if (
                    clean != row["parameters"]
                    or activity != row["promotion"]
                    or proposed.get("deal_price") != row.get("proposed_price")
                    or proposed.get("top_deal_price") != row.get("proposed_top_price")
                ):
                    raise InvalidStateError(
                        "promotion eligibility or parameters changed",
                        details={"reason": "parameters_changed"},
                    )
            except Exception as exc:
                if isinstance(exc, (InvalidArgumentError, InvalidStateError, NotFoundError)):
                    raise
                raise InvalidStateError(
                    "the current promotion state could not be verified",
                    details={"reason": "retry_inspection_failed"},
                ) from exc
            self._authorize(ctx, plan["account_key"], "execute")
            self._write_gate.require_write_allowed(
                ctx, "promotions.authorize_unknown_retry"
            )
            return self._store.authorize_unknown_retry(
                ctx,
                plan_id,
                row_id,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                fresh_fingerprint=_fingerprint(fresh, activity),
                observed=self._safe_observed(fresh, activity),
                promotion=activity,
                confirmed_at=now.isoformat(),
                reason=reason,
                write_gate=self._write_gate,
            )

    def _execute_next_locked(
        self, ctx: ExecutionContext, plan_id: str
    ) -> dict[str, Any]:
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "execute")
        self._write_gate.require_write_allowed(ctx, "promotions.execute")
        claim = self._store.claim_next(
            ctx, plan_id, now=self._now().isoformat(), write_gate=self._write_gate
        )
        if claim is None:
            return self._plan(plan_id)
        row, plan = claim["row"], claim["plan"]
        if isinstance(row.get("retry_authorization"), dict):
            try:
                retry_expires = datetime.fromisoformat(plan["expires_at"])
                retry_expires = (
                    retry_expires.replace(tzinfo=timezone.utc)
                    if retry_expires.tzinfo is None
                    else retry_expires
                )
                retry_expired = self._now() >= retry_expires.astimezone(timezone.utc)
            except (KeyError, TypeError, ValueError):
                retry_expired = True
            if retry_expired:
                return self._store.finish_row(
                    ctx,
                    plan_id,
                    row["row_id"],
                    state="STALE",
                    reason="UNKNOWN恢复确认已过期，请重新只读核对。",
                    observed=row.get("observed"),
                    now=self._now().isoformat(),
                    release_lock=True,
                    write_gate=self._write_gate,
                )
        # Failures before the platform write are certain and release the durable claim.
        try:
            account = self._account(plan["account_key"])
            self._authorize(ctx, plan["account_key"], "execute")
            self._write_gate.require_write_allowed(ctx, "promotions.execute")
            fresh = self._gateway.inspect(account, row["item_id"])
            self._validate_item(fresh)
            activity = self._find(fresh, plan["promotion_id"], plan["promotion_type"])
        except Exception as exc:
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="BLOCKED",
                reason=self._reason(exc),
                observed=None,
                now=self._now().isoformat(),
                release_lock=True,
                write_gate=self._write_gate,
            )
        if _fingerprint(fresh, activity) != row["fingerprint"]:
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="STALE",
                reason="商品或活动状态已变化，请重新预览。",
                observed=self._safe_observed(fresh, activity),
                now=self._now().isoformat(),
                release_lock=True,
                write_gate=self._write_gate,
            )
        try:
            current, current_params = self._validate_parameters(
                plan["promotion_type"],
                plan["action"],
                row["parameters"],
                fresh,
                activity,
                self._now(),
            )
            if current_params != row["parameters"]:
                raise InvalidStateError(
                    "活动参数或资格已变化，请重新预览。",
                    details={"reason": "parameters_changed"},
                )
        except Exception as exc:
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="STALE",
                reason=self._reason(exc),
                observed=self._safe_observed(fresh, activity),
                now=self._now().isoformat(),
                release_lock=True,
                write_gate=self._write_gate,
            )
        # Recheck authority and write gate immediately before the one permitted write.
        try:
            self._authorize(ctx, plan["account_key"], "execute")
            self._write_gate.require_write_allowed(ctx, "promotions.execute")
        except Exception as exc:
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="BLOCKED",
                reason=self._reason(exc),
                observed=None,
                now=self._now().isoformat(),
                release_lock=True,
                write_gate=self._write_gate,
            )
        try:
            response = self._gateway.write(
                account,
                row["item_id"],
                plan["action"],
                row["promotion"],
                row["parameters"],
            )
        except Exception as exc:
            exc_status = getattr(exc, "http_status", None)
            known_no_effect = getattr(exc, "known_no_effect", False) is True or (
                isinstance(exc_status, int)
                and 400 <= exc_status < 500
                and exc_status != 408
            )
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="FAILED" if known_no_effect else "UNKNOWN",
                reason=self._reason(exc),
                observed=None,
                now=self._now().isoformat(),
                release_lock=known_no_effect,
                write_gate=self._write_gate,
            )
        status = response.get("http_status") if isinstance(response, dict) else None
        if not isinstance(status, int) or not 200 <= status < 300:
            no_write = False
            if isinstance(response, dict):
                no_write = (
                    response.get("definitely_not_written") is True
                    or response.get("known_no_effect") is True
                )
                no_write = no_write or (
                    isinstance(status, int) and 400 <= status < 500 and status != 408
                )
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="FAILED" if no_write else "UNKNOWN",
                reason="平台未确认活动变更。",
                observed=None,
                now=self._now().isoformat(),
                release_lock=no_write,
                write_gate=self._write_gate,
            )
        try:
            self._authorize(ctx, plan["account_key"], "execute")
            observed = self._gateway.inspect(account, row["item_id"])
            self._validate_item(observed)
            activity = self._find(
                observed, plan["promotion_id"], plan["promotion_type"]
            )
            ok = self._verify(observed, plan, row)
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="SUCCEEDED" if ok else "UNKNOWN",
                reason=None if ok else "写入后回读未能确认结果。",
                observed=self._safe_observed(observed, activity),
                now=self._now().isoformat(),
                release_lock=ok,
                write_gate=self._write_gate,
            )
        except Exception as exc:
            return self._store.finish_row(
                ctx,
                plan_id,
                row["row_id"],
                state="UNKNOWN",
                reason=self._reason(exc),
                observed=None,
                now=self._now().isoformat(),
                release_lock=False,
                write_gate=self._write_gate,
            )

    def reconcile(self, ctx: ExecutionContext, plan_id: str) -> dict[str, Any]:
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "execute")
        self._write_gate.require_write_allowed(ctx, "promotions.reconcile")
        with self._store.execution_guard(plan_id):
            return self._reconcile_locked(ctx, plan_id)

    def _reconcile_locked(
        self, ctx: ExecutionContext, plan_id: str, *, only_row_id: str | None = None
    ) -> dict[str, Any]:
        plan = self._plan(plan_id)
        self._authorize(ctx, plan["account_key"], "execute")
        self._write_gate.require_write_allowed(ctx, "promotions.reconcile")
        for row in plan["rows"]:
            if only_row_id is not None and row["row_id"] != only_row_id:
                continue
            if row["state"] not in {"SENDING", "UNKNOWN"}:
                continue
            try:
                account = self._account(plan["account_key"])
                self._authorize(ctx, plan["account_key"], "execute")
                item = self._gateway.inspect(account, row["item_id"])
                self._validate_item(item)
                activity = self._find(
                    item, plan["promotion_id"], plan["promotion_type"]
                )
                ok = self._verify(item, plan, row)
                self._store.reconcile_row(
                    ctx,
                    plan_id,
                    row["row_id"],
                    state="SUCCEEDED" if ok else "UNKNOWN",
                    reason=None if ok else "只读对账尚未确认活动结果。",
                    observed=self._safe_observed(item, activity),
                    now=self._now().isoformat(),
                    release_lock=ok,
                    write_gate=self._write_gate,
                )
            except Exception as exc:
                self._store.reconcile_row(
                    ctx,
                    plan_id,
                    row["row_id"],
                    state="UNKNOWN",
                    reason=self._reason(exc),
                    observed=None,
                    now=self._now().isoformat(),
                    release_lock=False,
                    write_gate=self._write_gate,
                )
        return self._plan(plan_id)

    def _authorize(self, ctx, key, action):
        self._interactive(ctx)
        require_ads_access(ctx, key, grants=self._grants, action=action)

    @staticmethod
    def _interactive(ctx):
        if (
            not isinstance(ctx, ExecutionContext)
            or ctx.source not in (Source.WEB, Source.CLI)
            or ctx.actor.startswith("machine:")
        ):
            raise PermissionDeniedError(
                "Promotions require an interactive user",
                details={"reason": "unsupported_identity"},
            )

    def _account(self, key):
        account = self._accounts.get_account(key)
        if (
            account is None
            or getattr(account, "channel", None) != Channel.MERCADO_LIBRE
            or getattr(account, "status", None) != ChannelAccountStatus.ENABLED
        ):
            raise NotFoundError(
                "Mercado Libre account is not enabled",
                details={"reason": "account_not_found"},
            )
        return account

    def _plan(self, key):
        self._ident(key, "plan_id")
        plan = self._store.get_plan(key)
        if plan is None:
            raise NotFoundError(
                "Promotion plan was not found", details={"reason": "plan_not_found"}
            )
        return plan

    def _now(self):
        value = self._clock()
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() is None
        ):
            raise InvalidStateError(
                "Promotions clock must return an aware datetime",
                details={"reason": "invalid_clock"},
            )
        return value.astimezone(timezone.utc)

    @staticmethod
    def _ident(value, field):
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise InvalidArgumentError(
                "identifier is invalid",
                details={"field": field, "reason": "invalid_value"},
            )
        return value

    @staticmethod
    def _validate_item(item):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("item_id"), str)
            or not isinstance(item.get("activities"), list)
            or item.get("error")
            or item.get("activities_complete") is not True
            or item.get("identity_valid") is False
            or str(item.get("status", "")).lower() != "active"
        ):
            raise InvalidStateError(
                "商品归属或活动资格无法验证。",
                details={"reason": "incomplete_inspection"},
            )

    @staticmethod
    def _find(item, pid, kind):
        found = [
            a
            for a in item.get("activities", [])
            if isinstance(a, dict)
            and a.get("type") == kind
            and (
                (kind in {"PRICE_DISCOUNT", "LIGHTNING"} and not pid)
                or str(a.get("id") or a.get("ref_id") or a.get("offer_id") or "") == pid
            )
        ]
        if len(found) > 1:
            raise InvalidStateError(
                "活动匹配不唯一。", details={"reason": "ambiguous_activity"}
            )
        return found[0] if found else None

    @staticmethod
    def _participating(activity):
        return str(activity.get("status", "")).lower() in {
            "started",
            "pending",
            "ongoing",
            "active",
        }

    @staticmethod
    def _time_valid(activity, kind, action, now):
        local = now.astimezone(_CL)
        for key in ("start_date", "finish_date"):
            raw = activity.get(key)
            if not raw:
                continue
            try:
                token = str(raw)
                if len(token) == 10:
                    day = date.fromisoformat(token)
                    if key == "finish_date" and local.date() > day:
                        return False
                    if (
                        kind == "LIGHTNING"
                        and action in {"join", "exit"}
                        and key == "start_date"
                        and local.date() > day
                    ):
                        return False
                    continue
                parsed = datetime.fromisoformat(token)
                parsed = (
                    parsed.replace(tzinfo=_CL)
                    if parsed.tzinfo is None
                    else parsed.astimezone(_CL)
                )
                if key == "finish_date" and local > parsed:
                    return False
                if (
                    kind == "LIGHTNING"
                    and action in {"join", "exit"}
                    and key == "start_date"
                    and local >= parsed
                ):
                    return False
            except ValueError:
                try:
                    day = date.fromisoformat(str(raw))
                    if key == "finish_date" and local.date() > day:
                        return False
                    if (
                        kind == "LIGHTNING"
                        and action in {"join", "exit"}
                        and key == "start_date"
                        and local.date() > day
                    ):
                        return False
                except ValueError:
                    return False
        return True

    @staticmethod
    def _actions(activity, now):
        kind = activity.get("type")
        status = str(activity.get("status", "")).lower()
        supported = activity_capability(kind)["actions_supported"]
        participating = PromotionsService._participating(activity)
        if participating:
            actions = [action for action in ("modify", "exit") if action in supported]
            if "exit" in actions and kind == "LIGHTNING" and not PromotionsService._time_valid(
                activity, kind, "exit", now
            ):
                actions.remove("exit")
            return actions
        if status in {"candidate", "eligible", "pending_start"} and "join" in supported:
            return ["join"]
        return []

    @staticmethod
    def _input_rules(a):
        return activity_capability(a.get("type"))["input_rules"]

    def _validate_parameters(self, kind, action, p, item, activity, now):
        if activity is None:
            raise InvalidStateError(
                "未找到唯一官方活动候选。",
                details={"reason": "official_candidate_unavailable"},
            )
        joined = self._participating(activity)
        if action == "join" and joined:
            raise InvalidStateError(
                "商品已参加该活动。", details={"reason": "already_joined"}
            )
        if action == "join" and str(activity.get("status", "")).lower() not in {
            "candidate",
            "eligible",
            "pending_start",
        }:
            raise InvalidStateError(
                "活动当前不接受报名。", details={"reason": "not_eligible"}
            )
        if not self._time_valid(activity, kind, action, now):
            raise InvalidStateError(
                "活动已开始或已过期，请重新预览。",
                details={"reason": "activity_expired"},
            )
        if action in {"modify", "exit"} and not joined:
            raise InvalidStateError(
                "商品未参加该活动。", details={"reason": "not_joined"}
            )
        if action == "modify" and kind != "DEAL":
            raise InvalidStateError(
                "仅可修改已参加的 DEAL。", details={"reason": "not_modifiable"}
            )
        if action == "exit":
            if kind == "LIGHTNING":
                try:
                    start = datetime.fromisoformat(str(activity["start_date"]))
                    start = (
                        start.replace(tzinfo=_CL)
                        if start.tzinfo is None
                        else start.astimezone(_CL)
                    )
                    future = start > now.astimezone(_CL)
                except Exception:
                    future = False
                if not future:
                    raise InvalidStateError(
                        "LIGHTNING活动开始后不可退出。",
                        details={"reason": "activity_started"},
                    )
            if p:
                raise InvalidArgumentError(
                    "exit does not accept parameters",
                    details={"field": "parameters", "reason": "unsupported_field"},
                )
            return None, {}
        if kind in {"DEAL", "LIGHTNING", "PRICE_DISCOUNT"}:
            expected = {"deal_price"}
            if kind == "LIGHTNING":
                expected.add("stock")
            if kind == "PRICE_DISCOUNT":
                expected |= {"start_date", "finish_date", "top_deal_price"}
            if kind == "DEAL":
                expected.add("top_deal_price")
            if set(p) - expected or "deal_price" not in p:
                raise InvalidArgumentError(
                    "promotion parameters do not match the type",
                    details={"field": "parameters", "reason": "invalid_fields"},
                )
            if kind == "PRICE_DISCOUNT" and not {"start_date", "finish_date"} <= set(p):
                raise InvalidArgumentError(
                    "PRICE_DISCOUNT requires start and finish dates",
                    details={"field": "parameters", "reason": "required"},
                )
            if ("start_date" in p) != ("finish_date" in p):
                raise InvalidArgumentError(
                    "both dates must be supplied together",
                    details={"field": "parameters", "reason": "invalid_fields"},
                )
            price = _money(p["deal_price"], "deal_price")
            base = _money(
                activity.get("original_price", item.get("original_price")),
                "original_price",
            )
            low, high = (
                activity.get("min_discounted_price"),
                activity.get("max_discounted_price"),
            )
            if (
                kind in {"DEAL", "PRICE_DISCOUNT"}
                and action == "join"
                and (low is None or high is None)
            ):
                raise InvalidStateError(
                    "官方活动价格范围缺失。",
                    details={"reason": "official_range_unavailable"},
                )
            if (
                low is not None
                and price < _money(low, "min_discounted_price")
                or high is not None
                and price > _money(high, "max_discounted_price")
            ):
                raise InvalidStateError(
                    "活动价格超出平台允许范围。",
                    details={"reason": "price_out_of_range"},
                )
            if price >= base:
                raise InvalidStateError(
                    "活动价必须低于官方活动原价。",
                    details={"reason": "invalid_discount"},
                )
            clean = {"deal_price": int(price)}
            top = (
                activity.get("top_deal_price")
                if action == "modify" and "top_deal_price" not in p
                else p.get("top_deal_price")
            )
            if top is not None:
                top_value = _money(top, "top_deal_price")
                if top_value >= price:
                    raise InvalidArgumentError(
                        "Meli+价必须低于普通活动价",
                        details={"field": "top_deal_price", "reason": "invalid_value"},
                    )
                clean["top_deal_price"] = int(top_value)
            elif action == "modify" and activity.get("top_deal_price") is not None:
                raise InvalidStateError(
                    "已参加商品的 Meli+ 价无法验证，请重新预览。",
                    details={"reason": "top_price_unverified"},
                )
            if kind == "LIGHTNING":
                stock = p.get("stock")
                bounds = (
                    activity.get("stock")
                    if isinstance(activity.get("stock"), dict)
                    else {}
                )
                if not {"min", "max"} <= set(bounds):
                    raise InvalidStateError(
                        "LIGHTNING官方预留数量范围缺失。",
                        details={"reason": "official_range_unavailable"},
                    )
                lo, hi = bounds["min"], bounds["max"]
                if (
                    isinstance(stock, bool)
                    or not isinstance(stock, int)
                    or stock < int(lo)
                    or stock > min(int(hi), int(item.get("available_quantity", 0)))
                ):
                    raise InvalidArgumentError(
                        "LIGHTNING预留数量超出官方范围或可用库存",
                        details={"field": "stock", "reason": "out_of_range"},
                    )
                clean["stock"] = stock
            if kind == "PRICE_DISCOUNT" and "start_date" in p:
                start, end = (
                    _local_day(p["start_date"], "start_date"),
                    _local_day(p["finish_date"], "finish_date"),
                )
                today = now.astimezone(_CL).date()
                if start < today or end < start or (end - start).days + 1 > 14:
                    raise InvalidArgumentError(
                        "PRICE_DISCOUNT日期须按智利日期且含首尾不超过14天",
                        details={"field": "finish_date", "reason": "out_of_range"},
                    )
                clean.update(start_date=start.isoformat(), finish_date=end.isoformat())
            return clean, clean
        if kind in {"SMART", "PRICE_MATCHING"}:
            if set(p) - {"offer_id"}:
                raise InvalidArgumentError(
                    "SMART accepts only the official offer",
                    details={"field": "parameters", "reason": "unsupported_field"},
                )
            ref = activity.get("ref_id")
            if not isinstance(ref, str) or not ref or p:
                raise InvalidStateError(
                    "SMART官方报价引用缺失或输入包含非官方参数。",
                    details={"reason": "official_offer_unavailable"},
                )
            official_price = activity.get("price")
            display = (
                {"deal_price": int(_money(official_price, "official_price"))}
                if official_price not in (None, 0)
                else {}
            )
            return display, {}
        if kind == "VOLUME":
            if p:
                raise InvalidArgumentError(
                    "VOLUME accepts only the official activity rules",
                    details={"field": "parameters", "reason": "unsupported_field"},
                )
            quantity = activity.get("buy_quantity")
            pct = activity.get("discount_percentage")
            if (
                isinstance(quantity, bool)
                or not isinstance(quantity, int)
                or quantity < 2
                or pct is None
            ):
                raise InvalidStateError(
                    "VOLUME官方活动规则不完整。",
                    details={"reason": "official_rules_unavailable"},
                )
            original = _money(
                activity.get("original_price", item.get("original_price")),
                "original_price",
            )
            discount = Decimal(str(activity.get("discount_percentage")))
            if not discount.is_finite() or discount <= 0 or discount >= 100:
                raise InvalidStateError(
                    "VOLUME官方折扣超出范围。", details={"reason": "invalid_discount"}
                )
            display = {
                "deal_price": int(
                    (original * (Decimal(100) - discount) / Decimal(100)).quantize(
                        Decimal("1")
                    )
                )
            }
            return display, {}
        raise InvalidArgumentError(
            "unsupported promotion type",
            details={"field": "promotion_type", "reason": "unsupported"},
        )

    @staticmethod
    def _verify(item, plan, row):
        a = PromotionsService._find(item, plan["promotion_id"], plan["promotion_type"])
        if plan["action"] == "exit":
            return a is None or str(a.get("status", "")).lower() in {
                "finished",
                "ended",
                "cancelled",
            }
        if a is None or not PromotionsService._participating(a):
            return False
        p = row["parameters"]
        kind = plan["promotion_type"]
        if kind in {"DEAL", "LIGHTNING", "PRICE_DISCOUNT"}:
            if int(Decimal(str(a.get("price", -1)))) != p.get("deal_price"):
                return False
            if (
                p.get("top_deal_price") is not None
                and int(Decimal(str(a.get("top_deal_price", -1))))
                != p["top_deal_price"]
            ):
                return False
        if kind == "LIGHTNING":
            stock = a.get("stock") if isinstance(a.get("stock"), dict) else {}
            exact = stock.get("reserved_stock", a.get("reserved_stock"))
            observed = stock.get("remaining_stock")
            if exact is not None:
                if int(exact) != p.get("stock"):
                    return False
            elif observed is None or int(observed) != p.get("stock"):
                return False
        if kind == "PRICE_DISCOUNT" and (
            PromotionsService._chile_date(a.get("start_date")) != p.get("start_date")
            or PromotionsService._chile_date(a.get("finish_date"))
            != p.get("finish_date")
        ):
            return False
        if kind in {"SMART", "PRICE_MATCHING"}:
            expected = row["promotion"]

            def decimal_value(value):
                if isinstance(value, bool) or value is None:
                    return None
                try:
                    number = Decimal(str(value))
                except (InvalidOperation, TypeError, ValueError):
                    return None
                return number if number.is_finite() else None

            # Reconciliation confirms the observed result only; it does not authorize
            # changing the promotion or relaxing the strict pre-write quote check.
            expected_price = decimal_value(expected.get("price"))
            observed_price = decimal_value(a.get("price"))
            if (
                expected_price is None
                or observed_price is None
                or expected_price <= 0
                or observed_price <= 0
                or observed_price != expected_price
            ):
                return False

            for key in ("original_price", "discount_percentage"):
                if key in expected:
                    expected_number = decimal_value(expected.get(key))
                    observed_number = decimal_value(a.get(key))
                    if (
                        expected_number is None
                        or observed_number is None
                        or observed_number != expected_number
                    ):
                        return False

            for key in ("meli_percentage", "seller_percentage"):
                if key not in expected:
                    continue
                expected_number = decimal_value(expected.get(key))
                observed_number = decimal_value(a.get(key))
                if (
                    expected_number is None
                    or observed_number is None
                    or not Decimal(0) <= expected_number <= Decimal(100)
                    or not Decimal(0) <= observed_number <= Decimal(100)
                ):
                    return False
                # Mercado Libre may improve its share or reduce the seller share
                # after joining. Any movement against the seller stays UNKNOWN.
                if key == "meli_percentage" and observed_number < expected_number:
                    return False
                if key == "seller_percentage" and observed_number > expected_number:
                    return False
            return True
        if kind == "VOLUME":
            return all(
                a.get(k) == row["promotion"].get(k)
                for k in (
                    "buy_quantity",
                    "discount_percentage",
                    "allow_combination",
                    "meli_percentage",
                    "seller_percentage",
                )
                if k in row["promotion"]
            )
        return True

    @staticmethod
    def _chile_date(value):
        if not isinstance(value, str):
            return None
        try:
            if len(value) == 10:
                return date.fromisoformat(value).isoformat()
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_CL)
            return parsed.astimezone(_CL).date().isoformat()
        except ValueError:
            return None

    @staticmethod
    def _safe_observed(item, activity):
        return {
            "item_id": item.get("item_id"),
            "seller_id": item.get("seller_id"),
            "site_id": item.get("site_id"),
            "current_price": item.get("current_price"),
            "activity": activity,
        }

    @staticmethod
    def _reason(exc):
        if isinstance(
            exc,
            (
                InvalidArgumentError,
                InvalidStateError,
                NotFoundError,
                PermissionDeniedError,
            ),
        ):
            return str(exc)[:300]
        return "平台响应异常或连接中断，结果待只读对账。"
