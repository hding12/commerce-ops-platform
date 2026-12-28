"""受控的 Mercado Libre 直接渠道可售库存修改。"""
from __future__ import annotations
from commerce_ops.application.api_usage import metered

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from commerce_ops.application.contracts import Capability, ExecutionContext, PermissionDeniedError, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError

_ITEM_ID = re.compile(r"(?:MLC[0-9]{1,24}|MK[A-Z0-9]{1,30})\Z")
_VARIATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SAFE_REASON_CODE = re.compile(r"[a-zA-Z0-9_:-]{1,64}\Z")
_SAFE_USER_PRODUCT_ID = re.compile(r"ML[A-Z]U[0-9]{1,24}\Z")
_MAX_QUANTITY = 2_147_483_647
_UNSET = object()


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _safe_projection_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized[:limit] or None


def _safe_projection_id(value: object) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value) else None


def _safe_projection_user_product_id(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_USER_PRODUCT_ID.fullmatch(value) else None


def _safe_projection_thumbnail(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme != "https" or not host.endswith(".mlstatic.com")
                or parts.username is not None or parts.password is not None or parts.port is not None):
            return None
        return value
    except ValueError:
        return None


class DirectChannelStockService:
    """Application orchestrator; local physical inventory is intentionally absent."""
    __slots__ = ("_accounts", "_gateway", "_store", "_write_gate", "_clock")

    def __init__(self, accounts: Any, gateway: Any, store: Any, write_gate: Any, clock: Callable[[], datetime] | None = None):
        self._accounts, self._gateway, self._store, self._write_gate = accounts, gateway, store, write_gate
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        for dep, methods in ((accounts, ("get_account", "list_accounts")), (gateway, ("read", "write")), (store, ("save_preview", "get_plan", "list_plans", "confirm_plan", "claim_next", "finish_row", "execution_guard")), (write_gate, ("require_write_allowed",))):
            if any(not callable(getattr(dep, method, None)) for method in methods):
                raise InvalidArgumentError("Direct stock dependency is invalid", details={"reason": "dependency_invalid"})

    @metered("渠道库存", "查询库存")
    def read(self, ctx: ExecutionContext, account_key: str, targets: list[dict[str, Any]]) -> dict[str, Any]:
        self._authorize(ctx, "read")
        account = self._account(ctx, account_key)
        clean = self._targets(targets, quantities=False)
        rows = self._read_targets(account, clean)
        self._group_targets([{**row, "quantity": 0, "expected_quantity": 0} for row in clean], rows)
        return {"rows": rows}

    @metered("渠道库存", "预览库存")
    def preview(self, ctx: ExecutionContext, account_key: str, targets: list[dict[str, Any]], reason: str, *, paused_action=None) -> dict[str, Any]:
        self._authorize(ctx, "preview")
        key = ctx.idempotency_key
        if not key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
            raise InvalidArgumentError("reason is required", details={"field": "reason", "reason": "invalid_value"})
        clean = self._targets(targets, quantities=True)
        if paused_action is not None and (ctx.source != Source.WEB or paused_action not in ("resume", "keep_paused")
                or len(clean) != 1 or not clean[0]["item_id"].startswith("MLC") or clean[0]["variation_id"] is not None
                or not clean[0]["quantity"] or (paused_action == "resume") != (clean[0]["quantity"] == clean[0]["expected_quantity"])):
            raise InvalidArgumentError("Invalid paused listing action", details={"reason": "invalid_paused_action"})
        action_fields = {"paused_action": paused_action} if paused_action else {}
        request_fingerprint = _digest({"account_key": account_key, "targets": clean, "reason": reason.strip(), **action_fields})
        account = self._account(ctx, account_key)
        observed = self._read_targets(account, clean)
        clean, observed = self._group_targets(clean, observed)
        now = self._now()
        rows = []
        for requested, live in zip(clean, observed):
            status, why = "READY", None
            if live["quantity"] is None or not self._allowed(live, paused_action):
                status, why = "BLOCKED", "无法读取或修改该渠道库存。"
            elif live.get("listing_status") not in {"active", "paused"}:
                status, why = "BLOCKED", "渠道商品当前不可修改。"
            elif requested["expected_quantity"] != live["quantity"]:
                status, why = "STALE", "当前渠道库存与预览输入不一致。"
            elif paused_action != "resume" and requested["quantity"] == live["quantity"]:
                status, why = "UNCHANGED", "目标数量与当前数量相同。"
            rows.append({**action_fields, "row_id": uuid.uuid4().hex, "item_id": requested["item_id"], "variation_id": requested["variation_id"], "label": live.get("label"), "before_quantity": live["quantity"], "target_quantity": requested["quantity"], "status": status, "reason": why, "reason_code": live.get("reason_code"), "stock_identity": live["stock_identity"], "fingerprint": live["fingerprint"], "observed_at": live["observed_at"], "affected_item_ids": live.get("affected_item_ids", [requested["item_id"]]), "closed_item_ids": live.get("closed_item_ids", [])})
        plan = {"plan_id": uuid.uuid4().hex, "account_key": account_key, "status": "PREVIEW", "version": 1, "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=15)).isoformat(), "reason": reason.strip(), "rows": rows}
        self._write_gate.require_write_allowed(ctx, "channel.write")
        return self._store.save_preview(ctx, plan, actor=ctx.actor, idempotency_key=key, fingerprint=request_fingerprint, write_gate=self._write_gate)

    @metered("渠道库存", "确认调整")
    def confirm(self, ctx: ExecutionContext, account_key: str, plan_id: str, expected_version: int, *, enqueue=None, paused_action=None) -> dict[str, Any]:
        self._authorize(ctx, "execute")
        idempotency_key = ctx.idempotency_key
        if not idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        plan = self._plan(ctx, account_key, plan_id)
        self._account(ctx, account_key)
        if (any(row.get("paused_action") != paused_action for row in plan["rows"])
                or (paused_action is not None and ctx.source != Source.WEB)):
            raise InvalidArgumentError("Action does not match preview", details={"reason": "action_mismatch"})
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise InvalidArgumentError("expected_version must be an integer", details={"field": "expected_version", "reason": "invalid_type"})
        self._write_gate.require_write_allowed(ctx, "channel.write")
        with self._store.execution_guard(plan_id):
            plan = self._store.confirm_plan(ctx, plan_id, expected_version=expected_version, idempotency_key=idempotency_key, fingerprint=_digest({"account_key": account_key, "plan_id": plan_id, "expected_version": expected_version}), now=self._now().isoformat(), write_gate=self._write_gate)
            replay = plan.pop("_confirm_replay", False)
            if replay:
                return plan
            if enqueue is not None and len(plan["rows"]) == 1:
                claim = self._store.claim_next(ctx, plan_id, write_gate=self._write_gate)
                if claim is not None:
                    enqueue(self._run_claim, ctx, account_key, plan_id, claim["row"]["row_id"])
                return self._plan(ctx, account_key, plan_id)
            return self._execute(ctx, account_key, plan_id, plan)

    @metered("渠道库存", "执行调整")
    def _run_claim(self, ctx, account_key, plan_id, row_id):
        # The task may only consume the single claim persisted by this confirmation.
        self._authorize(ctx, "execute")
        with self._store.execution_guard(plan_id):
            plan = self._plan(ctx, account_key, plan_id)
            row, = plan["rows"]
            if (plan["status"] != "RUNNING" or row["status"] != "SENDING"
                    or row["row_id"] != row_id or plan["confirmed_by"] != ctx.actor):
                return plan
            return self._execute(ctx, account_key, plan_id, plan, claimed=row)

    def _execute(self, ctx, account_key, plan_id, plan, *, claimed=None):
        account = self._account(ctx, account_key)
        for _ in range(len(plan["rows"])):
            claim = ({"row": claimed} if claimed is not None else
                     self._store.claim_next(ctx, plan_id, write_gate=self._write_gate))
            if claim is None:
                break
            row = claim["row"]
            # Only trusted adapters supporting the guard may combine the two reads.
            # The private channel response never enters the plan or the audit log.
            paused_action = row.get("paused_action")
            fresh = None
            def authorize_snapshot(raw):
                nonlocal fresh
                fresh = self._read_one(account, row, raw)
                if (not self._allowed(fresh, paused_action) or fresh["listing_status"] not in {"active", "paused"}
                        or fresh["fingerprint"] != row["fingerprint"]
                        or not self._target_verified({**row, "target_quantity": row["before_quantity"]}, fresh, before=True)):
                    return False
                self._write_gate.require_write_allowed(ctx, "channel.write")
                return True

            checked = getattr(self._gateway, "write_checked", None)
            args = (account, row["item_id"], row["variation_id"], row["target_quantity"], row["fingerprint"])
            try:
                if paused_action:
                    if not callable(checked):
                        raise InvalidStateError("Guarded channel operation unavailable")
                    result = checked(*args, authorize_snapshot=authorize_snapshot, paused_action=paused_action)
                elif callable(checked):
                    result = checked(*args, authorize_snapshot=authorize_snapshot)
                elif authorize_snapshot(_UNSET):
                    result = self._gateway.write(*args)
                else:
                    result = {"status": "stale"}
            except Exception:
                self._finish(ctx, plan_id, row, "UNKNOWN", "渠道写入结果未知，需只读对账。", None, False)
                continue
            status = result.get("status") if isinstance(result, dict) else None
            if status == "stale" and fresh is not None:
                self._finish(ctx, plan_id, row, "STALE", "渠道商品或库存已变化，请重新预览。", fresh, True)
            elif status == "rejected":
                self._finish(ctx, plan_id, row, "FAILED", "渠道拒绝了库存修改。", None, True)
            elif status != "accepted":
                self._finish(ctx, plan_id, row, "UNKNOWN", "渠道写入结果未知，需只读对账。", None, False)
            else:
                try:
                    observed = self._read_one(account, row)
                    ok = self._target_verified(row, observed)
                    self._finish(ctx, plan_id, row, "SUCCEEDED" if ok else "UNKNOWN", None if ok else "回读未确认目标库存。", observed, ok)
                except Exception:
                    self._finish(ctx, plan_id, row, "UNKNOWN", "回读未确认目标库存。", None, False)
        return self._plan(ctx, account_key, plan_id)

    def get(self, ctx: ExecutionContext, account_key: str, plan_id: str) -> dict[str, Any]:
        self._authorize(ctx, "read")
        self._account(ctx, account_key)
        return self._plan(ctx, account_key, plan_id)

    def list(self, ctx: ExecutionContext, account_key: str, limit: int = 50) -> list[dict[str, Any]]:
        self._authorize(ctx, "read")
        self._account(ctx, account_key)
        return self._store.list_plans(account_key, limit=limit)

    @metered("渠道库存", "库存对账")
    def reconcile(self, ctx: ExecutionContext, account_key: str, plan_id: str) -> dict[str, Any]:
        self._authorize(ctx, "execute")
        self._account(ctx, account_key)
        self._write_gate.require_write_allowed(ctx, "channel.write")
        with self._store.execution_guard(plan_id):
            plan = self._plan(ctx, account_key, plan_id)
            account = self._account(ctx, account_key)
            for row in plan["rows"]:
                if row["status"] not in {"SENDING", "UNKNOWN"}:
                    continue
                try:
                    observed = self._read_one(account, row)
                    ok = self._target_verified(row, observed)
                    self._finish(ctx, plan_id, row, "SUCCEEDED" if ok else "UNKNOWN", None if ok else "只读对账尚未确认目标库存。", observed, ok, reconcile=True)
                except Exception:
                    self._finish(ctx, plan_id, row, "UNKNOWN", "只读对账失败。", None, False, reconcile=True)
            refreshed = self._plan(ctx, account_key, plan_id)
            if refreshed["status"] in {"RUNNING", "UNKNOWN"}:
                for row in refreshed["rows"]:
                    if row["status"] == "READY":
                        self._finish(ctx, plan_id, row, "STALE", "执行进程中断；请重新预览后再确认。", None, True, reconcile=True)
            return self._plan(ctx, account_key, plan_id)

    def _finish(self, ctx, plan_id, row, state, reason, observed, release, reconcile=False):
        return self._store.finish_row(ctx, plan_id, row["row_id"], status=state, reason=reason, observed=observed, now=self._now().isoformat(), release_lock=release, reconcile=reconcile, write_gate=self._write_gate)

    def _authorize(self, ctx, action):
        if not isinstance(ctx, ExecutionContext) or ctx.source not in (Source.WEB, Source.CLI):
            raise PermissionDeniedError("Direct channel stock requires an interactive user", details={"reason": "unsupported_identity"})
        cap = Capability.READ if action == "read" else Capability.PRODUCT_WRITE if action == "preview" else Capability.CHANNEL_PUBLISH
        if not ctx.has_capability(cap):
            raise PermissionDeniedError("Insufficient capability", details={"reason": "insufficient_capability", "capability": cap.value})

    def _account(self, ctx, key):
        account = self._accounts.get_account(ctx, key)
        if account is None or str(getattr(account, "status", "")) not in {"enabled", "ChannelAccountStatus.ENABLED"}:
            raise NotFoundError("Channel account was not found", details={"reason": "account_not_found"})
        return account

    def _plan(self, ctx, account_key, plan_id):
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.get("action") or plan.get("account_key") != account_key:
            raise NotFoundError("Stock plan was not found", details={"reason": "plan_not_found"})
        return plan

    def _read_targets(self, account, targets):
        read_many = getattr(self._gateway, "read_many", None)
        if callable(read_many):
            try:
                results = read_many(account, [{"item_id": row["item_id"], "variation_id": row.get("variation_id")} for row in targets])
            except Exception:
                results = None
            if isinstance(results, list):
                return [self._read_one(account, target, results[index]) if index < len(results) else self._read_failure(target) for index, target in enumerate(targets)]
            return [self._read_failure(target) for target in targets]
        return [self._read_one(account, target) for target in targets]

    def _read_one(self, account, target, raw=_UNSET):
        try:
            row = self._gateway.read(account, target["item_id"], target.get("variation_id")) if raw is _UNSET else raw
            if not isinstance(row, dict) or row.get("item_id") != target["item_id"] or row.get("variation_id") != target.get("variation_id"):
                raise ValueError()
            quantity = row.get("quantity")
            if quantity is not None and (isinstance(quantity, bool) or not isinstance(quantity, int) or not 0 <= quantity <= _MAX_QUANTITY):
                raise ValueError()
            stock_identity = row.get("stock_identity") if isinstance(row.get("stock_identity"), str) and row["stock_identity"] else None
            fingerprint = row.get("fingerprint") if isinstance(row.get("fingerprint"), str) and row["fingerprint"] else None
            can_write = row.get("can_write") is True and quantity is not None and stock_identity is not None and fingerprint is not None
            reason = row.get("reason")
            reason_code = reason if isinstance(reason, str) and _SAFE_REASON_CODE.fullmatch(reason) else ("channel_identity_unavailable" if not can_write and quantity is not None else None)
            listing_status = _safe_projection_text(row.get("listing_status"), 80)
            read_reason = row.get("read_reason")
            if not isinstance(read_reason, str) or not _SAFE_REASON_CODE.fullmatch(read_reason):
                read_reason = None
            read_stage = row.get("read_stage")
            if read_stage not in {"stock_check", "related_items", "up_stock", "authentication", "product"}:
                read_stage = None
            http_status = row.get("http_status")
            if isinstance(http_status, bool) or not isinstance(http_status, int) or not 100 <= http_status <= 599:
                http_status = None
            return {
                "item_id": target["item_id"], "variation_id": target.get("variation_id"),
                "quantity": quantity, "can_write": can_write, "reason": reason_code,
                "reason_code": reason_code, "read_reason": read_reason,
                "read_stage": read_stage, "http_status": http_status,
                "observed_at": row.get("observed_at"), "fingerprint": fingerprint,
                "stock_identity": stock_identity, "listing_status": listing_status,
                "pause_reason": row.get("pause_reason") if listing_status == "paused" and row.get("pause_reason") in ("paused_by_seller", "out_of_stock") else None,
                "can_manage_paused": (row.get("can_manage_paused") is True and listing_status == "paused"
                                      and row.get("pause_reason") == "paused_by_seller" and quantity is not None
                                      and bool(stock_identity and fingerprint and row.get("user_product_id"))
                                      and row.get("group_verified") is True and row.get("affected_item_ids") == [target["item_id"]]),
                "approval_status": row.get("approval_status") if row.get("approval_status") in {"approved", "pending", "rejected"} else None,
                "variant_status": _safe_projection_text(row.get("variant_status"), 80),
                "rejection_reason": _safe_projection_text(row.get("rejection_reason"), 600),
                "title": _safe_projection_text(row.get("title"), 512),
                "thumbnail": _safe_projection_thumbnail(row.get("thumbnail")),
                "label": _safe_projection_text(row.get("label"), 300),
                "family_id": _safe_projection_id(row.get("family_id")),
                "family_name": _safe_projection_text(row.get("family_name"), 512),
                "user_product_id": _safe_projection_user_product_id(row.get("user_product_id")),
                "affected_item_ids": self._group_ids(row.get("affected_item_ids", [target["item_id"]])),
                "closed_item_ids": self._group_ids(row.get("closed_item_ids", [])),
                "group_verified": row.get("group_verified", not row.get("user_product_id")) is True,
            }
        except Exception:
            return self._read_failure(target)

    @staticmethod
    def _read_failure(target):
        return {"item_id": target["item_id"], "variation_id": target.get("variation_id"), "quantity": None, "can_write": False, "reason": "channel_read_failed", "reason_code": "channel_read_failed", "read_reason": None, "read_stage": None, "http_status": None, "observed_at": None, "fingerprint": None, "stock_identity": None, "listing_status": None, "title": None, "thumbnail": None, "label": None, "family_id": None, "family_name": None, "user_product_id": None}

    @staticmethod
    def _group_ids(value):
        if not isinstance(value, list) or len(value) > 100 or any(not isinstance(v, str) or not _ITEM_ID.fullmatch(v) for v in value) or len(set(value)) != len(value):
            raise ValueError("invalid stock group")
        return sorted(value)

    @staticmethod
    def _allowed(live, action):
        if action is None:
            return live["can_write"] and live.get("pause_reason") != "paused_by_seller"
        return action in ("resume", "keep_paused") and live.get("can_manage_paused") is True

    @staticmethod
    def _target_verified(row, observed, *, before=False):
        if not before and row.get("paused_action"):
            if row["paused_action"] == "resume":
                if observed.get("listing_status") != "active":
                    return False
            elif not observed.get("can_manage_paused"):
                return False
        return (observed["quantity"] == row["target_quantity"]
                and observed["stock_identity"] == row["stock_identity"]
                and observed.get("group_verified", False)
                and observed.get("affected_item_ids") == row.get("affected_item_ids", [row["item_id"]])
                and observed.get("closed_item_ids") == row.get("closed_item_ids", []))

    @staticmethod
    def _group_targets(targets, observed):
        selected, live, seen = [], [], {}
        for target, row in zip(targets, observed):
            identity = row.get("stock_identity")
            if identity and identity in seen:
                previous_target, previous = seen[identity]
                if (not row.get("group_verified") or not previous.get("group_verified")
                        or target["item_id"] not in previous.get("affected_item_ids", [])
                        or previous.get("affected_item_ids") != row.get("affected_item_ids")
                        or previous.get("closed_item_ids") != row.get("closed_item_ids")
                        or any(target[k] != previous_target[k] for k in ("quantity", "expected_quantity"))):
                    raise InvalidArgumentError("Targets resolve to conflicting or unverified duplicate channel stock", details={"field": "targets", "reason": "duplicate_stock_identity"})
                continue
            selected.append(target); live.append(row)
            if identity: seen[identity] = (target, row)
        return selected, live

    @staticmethod
    def _targets(targets, quantities):
        if not isinstance(targets, list) or not 1 <= len(targets) <= 100:
            raise InvalidArgumentError("targets must contain 1 to 100 rows", details={"field": "targets", "reason": "out_of_range"})
        out, seen = [], set()
        for src in targets:
            if not isinstance(src, dict):
                raise InvalidArgumentError("target must be an object", details={"field": "targets", "reason": "invalid_type"})
            item = src.get("item_id"); variation = src.get("variation_id")
            allowed = {"item_id", "variation_id", "quantity", "expected_quantity"} if quantities else {"item_id", "variation_id"}
            if set(src) - allowed or not isinstance(item, str) or not _ITEM_ID.fullmatch(item) or (variation is not None and (not isinstance(variation, str) or not _VARIATION_ID.fullmatch(variation))):
                raise InvalidArgumentError("target identity is invalid", details={"field": "targets", "reason": "invalid_identity"})
            if item.startswith("MLC") and variation is not None and not re.fullmatch(r"[0-9]{1,24}", variation):
                raise InvalidArgumentError("target identity is invalid", details={"field": "targets", "reason": "invalid_identity"})
            ident = (item, variation)
            if ident in seen:
                raise InvalidArgumentError("duplicate target", details={"field": "targets", "reason": "duplicate_target"})
            seen.add(ident)
            row = {"item_id": item, "variation_id": variation}
            if quantities:
                for field in ("quantity", "expected_quantity"):
                    val = src.get(field)
                    if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= _MAX_QUANTITY:
                        raise InvalidArgumentError("quantity must be a non-negative integer", details={"field": field, "reason": "invalid_value"})
                    row[field] = val
            out.append(row)
        return out

    def _now(self):
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidStateError("Clock returned an invalid time", details={"reason": "invalid_clock"})
        return now.astimezone(timezone.utc)
