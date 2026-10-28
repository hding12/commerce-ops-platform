"""Controlled edits to already-published channel titles and descriptions."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from commerce_ops.application.contracts import Capability, ExecutionContext, PermissionDeniedError, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError

_ITEM_ID = re.compile(r"MLC[0-9]{1,20}\Z")
_MAX_TEXT = 12000
_UNSET = object()
_OBSERVATION_FIELDS = frozenset({"item_id", "mode", "title", "family_name", "description", "description_exists",
    "status", "thumbnail", "permalink", "family_id", "user_product_id", "title_scope_id", "affected_item_ids",
    "title_fingerprint", "description_fingerprint", "fingerprint", "observed_at", "title_editable",
    "description_editable", "max_title_length", "title_reason"})


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class PublishedContentService:
    """Application service for preview, confirmation, and read-only reconciliation."""
    __slots__ = ("_accounts", "_gateway", "_store", "_write_gate", "_clock")

    def __init__(self, accounts: Any, gateway: Any, store: Any, write_gate: Any, clock: Callable[[], datetime] | None = None):
        self._accounts, self._gateway, self._store, self._write_gate = accounts, gateway, store, write_gate
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        required = ((accounts, ("get_account", "list_accounts")), (gateway, ("read", "write", "verify")),
            (store, ("save_preview", "get_plan", "list_plans", "confirm_plan", "claim_next", "finish_row", "execution_guard")),
            (write_gate, ("require_write_allowed",)))
        if any(not callable(getattr(dep, method, None)) for dep, methods in required for method in methods):
            raise InvalidArgumentError("Published content dependency is invalid", details={"reason": "dependency_invalid"})

    def read(self, ctx: ExecutionContext, account_key: str, targets: list[str]) -> dict[str, Any]:
        self._authorize(ctx, "read")
        account = self._account(ctx, account_key)
        return {"rows": self._read_many(account, self._targets(targets))}

    def accounts(self, ctx: ExecutionContext) -> dict[str, Any]:
        self._authorize(ctx, "read")
        rows = []
        for account in self._accounts.list_accounts(ctx):
            status = getattr(account, "status", None)
            status = getattr(status, "value", status)
            if status != "enabled" or getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)) != "mercado_libre":
                continue
            rows.append({"channel_account_key": getattr(account, "account_key", None) or getattr(account, "channel_account_key", None),
                         "channel": getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)),
                         "display_name": getattr(account, "display_name", None), "status": status})
        return {"accounts": [row for row in rows if row["channel_account_key"]]}

    def preview(self, ctx: ExecutionContext, account_key: str, targets: list[dict[str, Any]], reason: str) -> dict[str, Any]:
        self._authorize(ctx, "draft")
        if not ctx.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
            raise InvalidArgumentError("reason is required", details={"field": "reason", "reason": "invalid_value"})
        clean = self._targets(targets, structured=True)
        account = self._account(ctx, account_key)
        observed = {row["item_id"]: row for row in self._read_many(account, [item["item_id"] for item in clean])}
        rows: list[dict[str, Any]] = []
        title_groups: dict[str, list[tuple[dict, dict, str]]] = {}
        for request in clean:
            live = observed[request["item_id"]]
            if live.get("read_state") == "BLOCKED":
                for field in ("title", "description"):
                    if field in request: rows.append(self._blocked_row(request, field, live.get("reason_code", "channel_read_failed")))
                continue
            freshness = "READY" if request["expected_fingerprint"] == live.get("fingerprint") else "STALE"
            if "title" in request:
                scope = live.get("title_scope_id")
                if not isinstance(scope, str) or not scope:
                    rows.append(self._blocked_row(request, "title", "title_scope_unavailable"))
                else:
                    title_groups.setdefault(scope, []).append((request, live, freshness))
            if "description" in request:
                rows.append(self._field_row(request, live, "description", "description", freshness))
        for scope, group in title_groups.items():
            if len({entry[0]["title"] for entry in group}) != 1:
                affected = self._affected_ids(group)
                rows.extend(self._blocked_row(request, "title", "title_scope_conflict", affected) for request, _, _ in group)
                continue
            request, live, freshness = group[0]
            field_fingerprints = {row.get("title_fingerprint") for _, row, _ in group}
            current_values = {row.get("family_name") if row.get("mode") == "user_product" else row.get("title") for _, row, _ in group}
            if len(field_fingerprints) != 1 or len(current_values) != 1:
                affected = self._affected_ids(group)
                rows.extend(self._blocked_row(target, "title", "title_scope_drift", affected) for target, _, _ in group)
                continue
            if any(item_freshness != "READY" for _, _, item_freshness in group):
                freshness = "STALE"
            if not live.get("title_editable"):
                rows.append(self._blocked_row(request, "title", "title_not_editable", live.get("affected_item_ids"))); continue
            max_title_length = live.get("max_title_length")
            if isinstance(max_title_length, int) and not isinstance(max_title_length, bool) and len(request["title"]) > max_title_length:
                rows.append(self._blocked_row(request, "title", "title_too_long", live.get("affected_item_ids"))); continue
            field = "family_name" if live.get("mode") == "user_product" else "title"
            affected = sorted({request["item_id"], *(str(item) for _, row, _ in group for item in row.get("affected_item_ids", []))})
            row = self._field_row(request, live, "title", field, freshness)
            row.update(field="title", api_field=field, title_scope_id=scope, content_identity=f"title:{scope}", before=live.get("family_name") if field == "family_name" else live.get("title"), after=request["title"], fingerprint=live.get("title_fingerprint"), affected_item_ids=affected)
            rows.append(row)
        rows.sort(key=lambda r: (r["item_id"], r["field"], r["content_identity"]))
        now = self._now()
        plan = {"plan_id": uuid.uuid4().hex, "account_key": account_key, "status": "PREVIEW", "version": 1,
            "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=15)).isoformat(),
            "reason": reason.strip(), "rows": rows}
        request_fp = _digest({"account_key": account_key, "targets": clean, "reason": reason.strip()})
        self._write_gate.require_write_allowed(ctx, "channel.write")
        return self._store.save_preview(ctx, plan, fingerprint=request_fp, write_gate=self._write_gate)

    def confirm(self, ctx: ExecutionContext, account_key: str, plan_id: str, expected_version: int) -> dict[str, Any]:
        self._authorize(ctx, "execute")
        if not ctx.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise InvalidArgumentError("expected_version must be an integer", details={"field": "expected_version", "reason": "invalid_type"})
        self._plan(account_key, plan_id); self._account(ctx, account_key)
        fp = _digest({"account_key": account_key, "plan_id": plan_id, "expected_version": expected_version})
        self._write_gate.require_write_allowed(ctx, "channel.write")
        with self._store.execution_guard(plan_id):
            plan = self._store.confirm_plan(ctx, plan_id, expected_version=expected_version, fingerprint=fp, now=self._now().isoformat(), write_gate=self._write_gate)
            if plan.pop("_confirm_replay", False): return plan
            account = self._account(ctx, account_key)
            for _ in range(len(plan["rows"])):
                claim = self._store.claim_next(ctx, plan_id, write_gate=self._write_gate)
                if claim is None: break
                row = claim["row"]
                try:
                    live = self._read_one(account, row["item_id"])
                    is_description = row["field"] == "description"
                    field_fp = live.get("description_fingerprint" if is_description else "title_fingerprint")
                    before = live.get("description") if is_description else (live.get("family_name") if live.get("mode") == "user_product" else live.get("title"))
                    editable = live.get("description_editable" if is_description else "title_editable")
                    scope_changed = not is_description and row.get("title_scope_id") != live.get("title_scope_id")
                    if live.get("read_state") == "BLOCKED" or scope_changed or field_fp != row["fingerprint"] or before != row["before"] or editable is not True:
                        self._finish(ctx, plan_id, row, "STALE", "渠道内容或身份已变化，请重新预览。", live, True); continue
                except Exception:
                    self._finish(ctx, plan_id, row, "BLOCKED", "无法确认当前渠道内容。", None, True); continue
                try:
                    self._write_gate.require_write_allowed(ctx, "channel.write")
                except Exception:
                    self._finish(ctx, plan_id, row, "BLOCKED", "写入门禁当前拒绝执行。", None, True); continue
                try:
                    result = self._gateway.write(account, row)
                except Exception:
                    self._finish(ctx, plan_id, row, "UNKNOWN", "渠道写入结果未知，需只读对账。", None, False); continue
                state = result.get("status") if isinstance(result, dict) else None
                if state == "rejected":
                    code = result.get("reason_code") if isinstance(result, dict) else None
                    self._finish(ctx, plan_id, row, "FAILED", code, None, True); continue
                if state != "accepted":
                    self._finish(ctx, plan_id, row, "UNKNOWN", "渠道写入结果未知，需只读对账。", None, False); continue
                try:
                    verified = self._sanitize_verification(self._gateway.verify(account, row))
                    matches = isinstance(verified, dict) and verified.get("matches") is True
                    self._finish(ctx, plan_id, row, "SUCCEEDED" if matches else "UNKNOWN", None if matches else "回读尚未确认目标内容。", verified, matches)
                except Exception:
                    self._finish(ctx, plan_id, row, "UNKNOWN", "回读未确认目标内容。", None, False); continue
            return self._plan(account_key, plan_id)

    def get(self, ctx: ExecutionContext, account_key: str, plan_id: str) -> dict[str, Any]:
        self._authorize(ctx, "read"); self._account(ctx, account_key); return self._plan(account_key, plan_id)

    def list(self, ctx: ExecutionContext, account_key: str, limit: int = 50) -> list[dict[str, Any]]:
        self._authorize(ctx, "read"); self._account(ctx, account_key)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("limit must be between 1 and 100", details={"field": "limit", "reason": "out_of_range"})
        # The repository is shared with Paris maintenance, whose snapshots contain
        # full product payloads. Legacy Mercado plans have no schema field; keep
        # those readable while isolating explicitly typed plans.
        plans = self._store.list_plans(account_key, limit=100)
        return [plan for plan in plans if plan.get("schema") is None][:limit]

    def reconcile(self, ctx: ExecutionContext, account_key: str, plan_id: str) -> dict[str, Any]:
        self._authorize(ctx, "execute"); self._account(ctx, account_key)
        self._write_gate.require_write_allowed(ctx, "channel.write")
        with self._store.execution_guard(plan_id):
            plan = self._plan(account_key, plan_id); account = self._account(ctx, account_key)
            if plan["status"] == "PREVIEW":
                return plan
            for row in plan["rows"]:
                if row["status"] not in {"SENDING", "UNKNOWN"}: continue
                try:
                    verified = self._sanitize_verification(self._gateway.verify(account, row))
                    matches = isinstance(verified, dict) and verified.get("matches") is True
                    self._finish(ctx, plan_id, row, "SUCCEEDED" if matches else "UNKNOWN", None if matches else "只读对账尚未确认目标内容。", verified, matches, reconcile=True)
                except Exception:
                    self._finish(ctx, plan_id, row, "UNKNOWN", "只读对账失败。", None, False, reconcile=True)
            refreshed = self._plan(account_key, plan_id)
            for row in refreshed["rows"]:
                if row["status"] == "READY":
                    self._finish(ctx, plan_id, row, "STALE", "执行进程中断；请重新预览后再确认。", None, True, reconcile=True)
            return self._plan(account_key, plan_id)

    def _finish(self, ctx, plan_id, row, status, reason, observed, release, reconcile=False):
        return self._store.finish_row(ctx, plan_id, row["row_id"], status=status, reason=reason, observed=observed, now=self._now().isoformat(), release_lock=release, reconcile=reconcile, write_gate=self._write_gate)

    def _account(self, ctx, key):
        account = self._accounts.get_account(ctx, key)
        if account is None or str(getattr(account, "status", "")) not in {"enabled", "ChannelAccountStatus.ENABLED"}:
            raise NotFoundError("Channel account was not found", details={"reason": "account_not_found"})
        return account

    def _plan(self, account_key, plan_id):
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.get("account_key") != account_key or plan.get("schema") is not None:
            raise NotFoundError("Published content plan was not found", details={"reason": "plan_not_found"})
        return plan

    def _read_many(self, account, item_ids):
        method = getattr(self._gateway, "read_many", None)
        if not callable(method):
            return [self._read_one(account, item_id) for item_id in item_ids]
        try:
            results = method(account, list(item_ids))
        except Exception:
            results = None
        if not isinstance(results, list) or len(results) != len(item_ids):
            return [self._read_failure(item_id) for item_id in item_ids]
        return [self._read_one(account, item_id, raw) for item_id, raw in zip(item_ids, results)]

    def _read_one(self, account, item_id, raw=_UNSET):
        try:
            if raw is _UNSET:
                raw = self._gateway.read(account, item_id)
            if not isinstance(raw, dict) or raw.get("item_id") != item_id: raise ValueError()
            result = {key: value for key, value in raw.items() if key in _OBSERVATION_FIELDS}
            result["listing_status"] = raw.get("status")
            result["read_state"] = "READY" if raw.get("status") in {"active", "paused", "READY"} else "BLOCKED"
            result["reason_code"] = None if result["read_state"] == "READY" else "listing_not_editable"
            return result
        except Exception:
            return self._read_failure(item_id)

    @staticmethod
    def _read_failure(item_id):
        return {"item_id": item_id, "read_state": "BLOCKED", "reason_code": "channel_read_failed"}

    @staticmethod
    def _sanitize_verification(value):
        if not isinstance(value, dict):
            return None
        observed = value.get("observed")
        safe = {key: item for key, item in observed.items() if key in _OBSERVATION_FIELDS} if isinstance(observed, dict) else {}
        return {"matches": value.get("matches") is True, "observed": safe}

    def _authorize(self, ctx, action):
        if not isinstance(ctx, ExecutionContext) or ctx.source not in {Source.WEB, Source.CLI}:
            raise PermissionDeniedError("Published content requires an authorized request", details={"reason": "unsupported_identity"})
        cap = Capability.READ if action == "read" else Capability.PRODUCT_WRITE if action == "draft" else Capability.CHANNEL_PUBLISH
        if not ctx.has_capability(cap):
            raise PermissionDeniedError("Insufficient capability", details={"reason": "insufficient_capability", "capability": cap.value})

    @staticmethod
    def _targets(targets, structured=False):
        if not isinstance(targets, list) or not 1 <= len(targets) <= 50:
            raise InvalidArgumentError("targets must contain 1 to 50 rows", details={"field": "targets", "reason": "out_of_range"})
        seen = set(); result = []
        for raw in targets:
            if not structured:
                item_id = raw.strip() if isinstance(raw, str) else None
                item = item_id
            else:
                if not isinstance(raw, dict) or set(raw) - {"item_id", "title", "description", "expected_fingerprint"}:
                    raise InvalidArgumentError("Invalid published content target", details={"field": "targets", "reason": "invalid_fields"})
                item_id = raw.get("item_id")
                fields = {}
                for key in ("title", "description"):
                    if key in raw:
                        value = raw[key]
                        if not isinstance(value, str) or not value.strip(): raise InvalidArgumentError("Content must be non-empty", details={"field": key, "reason": "empty_content"})
                        if len(value.strip()) > _MAX_TEXT: raise InvalidArgumentError("Content is too long", details={"field": key, "reason": "too_long"})
                        fields[key] = value.strip()
                fp = raw.get("expected_fingerprint")
                if not fields or not isinstance(fp, str) or not re.fullmatch(r"[0-9a-f]{64}", fp):
                    raise InvalidArgumentError("Target fields or expected fingerprint are invalid", details={"field": "targets", "reason": "invalid_value"})
                item = {"item_id": item_id, **fields, "expected_fingerprint": fp}
            if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id): raise InvalidArgumentError("Item id is invalid", details={"field": "item_id", "reason": "invalid_value"})
            if item_id in seen: raise InvalidArgumentError("Duplicate item id", details={"field": "targets", "reason": "duplicate_item"})
            seen.add(item_id); result.append(item)
        return result

    @staticmethod
    def _field_row(request, live, request_field, field, status):
        desc = request_field == "description"
        before = live.get("description") if desc else (live.get("family_name") if live.get("mode") == "user_product" else live.get("title"))
        fp = live.get("description_fingerprint" if desc else "title_fingerprint")
        editable = live.get("description_editable" if desc else "title_editable") is True
        if not editable: status = "BLOCKED"
        if not isinstance(fp, str) or not re.fullmatch(r"[0-9a-f]{64}", fp):
            status = "BLOCKED"
        if status == "READY" and before == request[request_field]:
            status = "UNCHANGED"
        item_id = request["item_id"]
        return {"row_id": uuid.uuid4().hex, "item_id": item_id, "field": "description" if desc else "title", "api_field": field, "title_scope_id": live.get("title_scope_id") if not desc else None, "content_identity": f"{request_field}:{item_id}",
            "before": before, "after": request[request_field], "status": status,
            "reason": None if status in {"READY", "UNCHANGED"} else ("field_fingerprint_unavailable" if not isinstance(fp, str) or not re.fullmatch(r"[0-9a-f]{64}", fp) else "field_not_editable" if status == "BLOCKED" else "preview_fingerprint_stale"),
            "fingerprint": fp, "observed_at": live.get("observed_at"), "affected_item_ids": [item_id]}

    @staticmethod
    def _affected_ids(group):
        return sorted({request["item_id"] for request, _, _ in group} | {str(item) for _, live, _ in group for item in live.get("affected_item_ids", [])})

    @staticmethod
    def _blocked_row(request, field, reason, affected=None):
        return {"row_id": uuid.uuid4().hex, "item_id": request["item_id"], "field": field,
            "content_identity": f"{field}:{request['item_id']}", "before": None, "after": request.get(field),
            "status": "BLOCKED", "reason": reason, "fingerprint": None,
            "affected_item_ids": sorted(set(affected or [request["item_id"]]))}

    def _now(self):
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidArgumentError("clock must return an aware datetime", details={"reason": "invalid_clock"})
        return now.astimezone(timezone.utc)


__all__ = ["PublishedContentService"]
