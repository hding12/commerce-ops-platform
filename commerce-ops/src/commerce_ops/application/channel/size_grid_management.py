"""Size-grid management use cases with CAS drafts and one-shot external writes."""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts import Capability, ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConflictError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)


@runtime_checkable
class SizeGridStore(Protocol):
    def create_draft(self, context: ExecutionContext, draft: dict[str, Any]) -> dict[str, Any]: ...
    def get_draft(self, draft_id: str) -> dict[str, Any]: ...
    def patch_draft(self, context: ExecutionContext, draft_id: str, expected_version: int,
                    changes: dict[str, Any]) -> dict[str, Any]: ...
    def save_preview(self, context: ExecutionContext, draft_id: str, expected_version: int,
                     preview: dict[str, Any], schema_fingerprint: str) -> dict[str, Any]: ...
    def claim_operation(self, context: ExecutionContext, **kwargs: Any) -> tuple[dict[str, Any], bool]: ...
    def settle_operation(self, context: ExecutionContext, operation_id: str, **kwargs: Any) -> dict[str, Any]: ...
    def get_operation(self, operation_id: str) -> dict[str, Any]: ...
    def import_managed(self, context: ExecutionContext, item: dict[str, Any]) -> dict[str, Any]: ...
    def list_managed(self, account_key: str, category_id: str) -> list[dict[str, Any]]: ...
    def get_managed(self, account_key: str, grid_id: str) -> dict[str, Any] | None: ...
    def set_managed_enabled(self, context: ExecutionContext, account_key: str, grid_id: str,
                            expected_version: int, enabled: bool) -> dict[str, Any]: ...


class AccountReader(Protocol):
    def get_account(self, channel_account_key: str) -> Any: ...


class WriteGate(Protocol):
    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None: ...


_CHANNEL_FAILURE_KINDS = frozenset({
    "sku", "listing", "account", "authentication", "rate_limit", "channel_unavailable",
})
_UNCERTAIN_CHANNEL_REASONS = frozenset({
    "timeout", "disconnect", "connection_dropped", "response_lost",
    "malformed_response", "response_parse_failed",
})


def _channel_call_error(exc: Exception) -> Exception | None:
    """Convert the frozen adapter ``to_public`` error shape to safe platform errors.

    Only stable kind/reason tokens and an integer HTTP status are consumed. Adapter
    messages, response bodies, and arbitrary details never cross into Web output.
    """
    public = getattr(exc, "to_public", None)
    if not callable(public):
        return None
    try:
        document = public()
    except Exception:
        return None
    if not isinstance(document, Mapping):
        return None

    kind = document.get("kind")
    details = document.get("details")
    status = details.get("http_status") if isinstance(details, Mapping) else None
    safe_details: dict[str, Any] = {"field": "channel"}
    if isinstance(status, int) and not isinstance(status, bool) and 400 <= status <= 599:
        safe_details["http_status"] = status

    if isinstance(kind, str) and kind in _CHANNEL_FAILURE_KINDS:
        if kind in {"authentication", "account"}:
            safe_details["reason"] = "credential_unavailable"
            return ConfigurationError("无法使用渠道授权，请检查店铺连接后重试", details=safe_details)
        if kind == "rate_limit":
            safe_details["reason"] = "rate_limited"
            return InvalidStateError("渠道请求过于频繁，请稍后重试", details=safe_details)
        safe_details["reason"] = "channel_unavailable"
        return InvalidStateError("暂时无法查询渠道尺码表，请稍后重试", details=safe_details)

    reason = document.get("reason")
    if isinstance(reason, str) and reason in _UNCERTAIN_CHANNEL_REASONS:
        safe_details["reason"] = "channel_unavailable"
        return InvalidStateError("暂时无法确认渠道查询结果，请稍后重试", details=safe_details)
    return None


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _require(context: ExecutionContext, capability: Capability) -> None:
    if not isinstance(context, ExecutionContext) or not context.has_capability(capability):
        raise PermissionDeniedError("actor lacks the required size-grid capability",
                                    details={"capability": capability.value, "reason": "missing_capability"})


def _safe_error(exc: Exception) -> dict[str, str]:
    """Do not persist raw adapter text, input, credential references, or response bodies."""
    code = getattr(exc, "code", None)
    return {"code": code if isinstance(code, str) and code[:1].isalpha() and len(code) <= 64 else "external_operation_failed",
            "message": "The channel result could not be confirmed. Reconcile before taking another action."}


def _grid_fingerprint(grid: Mapping[str, Any]) -> str:
    return _fingerprint({key: grid.get(key) for key in ("grid_id", "name", "domain_id", "site_id",
        "seller_id", "type", "category_id", "measure_type", "filters", "rows")})


def _expected_public_rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    expected: list[dict[str, Any]] = []
    for row in payload.get("rows", []):
        attrs = row.get("attributes", []) if isinstance(row, Mapping) else []
        by_id = {item.get("id"): item.get("values", []) for item in attrs if isinstance(item, Mapping)}
        size_values = by_id.get("SIZE", [])
        if not size_values or not isinstance(size_values[0], Mapping):
            return []
        expected.append({"size": size_values[0].get("name"),
                         "filtrable_size": by_id.get("FILTRABLE_SIZE", []),
                         "measurements": {key: values for key, values in by_id.items()
                                          if key not in {"SIZE", "FILTRABLE_SIZE"}}})
    return expected


def _expected_public_filters(payload: Mapping[str, Any]) -> dict[str, Any]:
    attrs = payload.get("attributes", [])
    if not isinstance(attrs, list):
        return {}
    return {item["id"]: item.get("values", []) for item in attrs
            if isinstance(item, Mapping) and isinstance(item.get("id"), str)}


def _value_signature(value: Any) -> tuple[Any, ...]:
    if not isinstance(value, Mapping):
        return ("scalar", value)
    struct = value.get("struct")
    if isinstance(struct, Mapping):
        number, unit = struct.get("number"), struct.get("unit")
        if isinstance(number, (int, float)) and not isinstance(number, bool) and isinstance(unit, str):
            try:
                return ("number_unit", str(Decimal(str(number)).normalize()), unit)
            except InvalidOperation:
                pass
    official_id = value.get("id")
    if isinstance(official_id, str) and official_id:
        return ("id", official_id)
    name = value.get("name")
    if isinstance(name, str):
        return ("name", name)
    return ("struct", _canonical(struct) if struct is not None else None)


def _values_match(expected: Any, actual: Any) -> bool:
    if not isinstance(expected, list) or not isinstance(actual, list) or len(expected) != len(actual):
        return False
    return sorted(map(_value_signature, expected), key=repr) == sorted(map(_value_signature, actual), key=repr)


def _attribute_values_match(expected: Any, actual: Any) -> bool:
    if not isinstance(expected, Mapping) or not isinstance(actual, Mapping):
        return False
    if expected.keys() != actual.keys():
        return False
    return all(_values_match(expected[key], actual[key]) for key in expected)


def _canonical_domain(value: Any, site_id: Any) -> Any:
    if isinstance(value, str) and isinstance(site_id, str):
        return value.removeprefix(site_id + "-")
    return value


def _rows_match(expected: Any, actual: Any) -> bool:
    if not isinstance(expected, list) or not expected or not isinstance(actual, list) or len(expected) != len(actual):
        return False
    expected_by_size: dict[str, dict[str, Any]] = {}
    actual_by_size: dict[str, dict[str, Any]] = {}
    for target, rows in ((expected_by_size, expected), (actual_by_size, actual)):
        for row in rows:
            if not isinstance(row, Mapping) or not isinstance(row.get("size"), str):
                return False
            size = row["size"]
            if size in target:
                return False
            target[size] = dict(row)
    if expected_by_size.keys() != actual_by_size.keys():
        return False
    for size, wanted in expected_by_size.items():
        found = actual_by_size[size]
        if not _values_match(wanted.get("filtrable_size"), found.get("filtrable_size")):
            return False
        expected_measurements = wanted.get("measurements")
        actual_measurements = found.get("measurements")
        if not isinstance(expected_measurements, Mapping) or not isinstance(actual_measurements, Mapping):
            return False
        if expected_measurements.keys() != actual_measurements.keys():
            return False
        if any(not _values_match(expected_measurements[key], actual_measurements[key])
               for key in expected_measurements):
            return False
    return True


class SizeGridManagement:
    """Application service. Adapter methods are pure DTO boundaries; persistence is injected."""

    def __init__(self, adapter: object, store: SizeGridStore, accounts: AccountReader,
                 write_gate: WriteGate, *, related_products: object | None = None,
                 id_factory: Any = None) -> None:
        self._adapter = adapter
        self._store = store
        self._accounts = accounts
        self._write_gate = write_gate
        self._related_products = related_products
        self._id = id_factory or (lambda: uuid.uuid4().hex)

    def _account(self, key: str) -> Any:
        account = self._accounts.get_account(key)
        if account is None:
            raise NotFoundError("channel account was not found", details={"reason": "channel_account_not_found"})
        if getattr(account, "channel_account_key", None) != key:
            raise InvalidStateError("channel account identity is invalid", details={"reason": "account_identity_mismatch"})
        return account

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        candidate = getattr(self._adapter, method, None)
        if not callable(candidate):
            raise InvalidStateError("size-grid adapter is unavailable", details={"reason": "adapter_unavailable"})
        try:
            return candidate(*args, **kwargs)
        except Exception as exc:
            converted = _channel_call_error(exc)
            if converted is None:
                raise
            raise converted from exc

    def schema(self, context: ExecutionContext, account_key: str, category_id: str,
               template_attributes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        _require(context, Capability.READ)
        result = self._call("size_grid_schema", self._account(account_key), category_id,
                            template_attributes=template_attributes or {})
        if not isinstance(result, dict):
            raise InvalidStateError("size-grid schema result is invalid", details={"reason": "adapter_invalid_result"})
        return {**result, "schema_fingerprint": _fingerprint(result)}

    def discover(self, context: ExecutionContext, account_key: str, category_id: str,
                 *, grid_id: str | None = None,
                 template_attributes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        _require(context, Capability.READ)
        result = self._call("discover_size_grids", self._account(account_key), category_id,
                            grid_id=grid_id, template_attributes=template_attributes or {})
        if not isinstance(result, dict) or not isinstance(result.get("grids"), list):
            raise InvalidStateError("size-grid search result is invalid", details={"reason": "adapter_invalid_result"})
        return result

    def get_grid(self, context: ExecutionContext, account_key: str, category_id: str,
                 grid_id: str, template_attributes: Mapping[str, Any] | None = None, *,
                 include_related_products: bool = False) -> dict[str, Any]:
        result = self.discover(context, account_key, category_id, grid_id=grid_id,
                               template_attributes=template_attributes)
        grids = [item for item in result["grids"] if isinstance(item, dict) and item.get("grid_id") == grid_id]
        if len(grids) != 1:
            raise NotFoundError("size grid was not found in this account and category", details={"reason": "size_grid_not_found"})
        grid = dict(grids[0])
        grid["category_id"] = result.get("category_id", category_id)
        grid["retrieved_at"] = result.get("retrieved_at")
        managed = self._store.get_managed(account_key, grid_id)
        grid["enabled"] = managed["enabled"] if managed else True
        grid["remote_fingerprint"] = _grid_fingerprint(grid)
        if include_related_products:
            list_plans = getattr(self._related_products, "list_plans_for_account", None)
            related = []
            if callable(list_plans):
                for plan in list_plans(context, account_key):
                    content = getattr(plan, "content", None)
                    attributes = getattr(content, "attributes", {}) or {}
                    if (getattr(plan, "channel_account_key", None) == account_key
                            and getattr(content, "category_id", None) == category_id
                            and attributes.get("SIZE_GRID_ID") == grid_id):
                        status = getattr(plan, "status", None)
                        related.append({"plan_id": plan.plan_id, "product_key": plan.product_key,
                                        "title": content.title,
                                        "status": getattr(status, "value", status)})
            grid["related_products"] = {"items": related[:50], "count": len(related),
                                        "truncated": len(related) > 50,
                                        "completeness": "known_local_plan_references_only"}
        return grid

    def create_draft(self, context: ExecutionContext, *, account_key: str, category_id: str,
                     name: str, template_attributes: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
                     measure_type: str | None = None) -> dict[str, Any]:
        _require(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(context, "size_grid.draft")
        schema = self.schema(context, account_key, category_id, template_attributes)
        return self._store.create_draft(context, {"id": self._id(), "channel_account_key": account_key,
            "category_id": category_id, "domain_id": schema.get("domain_id"), "name": name,
            "template_attributes": dict(template_attributes), "rows": list(rows),
            "measure_type": measure_type, "schema_fingerprint": schema["schema_fingerprint"]})

    def get_draft(self, context: ExecutionContext, draft_id: str) -> dict[str, Any]:
        _require(context, Capability.READ)
        return self._store.get_draft(draft_id)

    def patch_draft(self, context: ExecutionContext, draft_id: str, *, expected_version: int,
                    changes: dict[str, Any]) -> dict[str, Any]:
        _require(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(context, "size_grid.draft")
        current = self._store.get_draft(draft_id)
        template_attributes = changes.get("template_attributes", current["template_attributes"])
        schema = self.schema(context, current["channel_account_key"], current["category_id"], template_attributes)
        clean = {key: changes[key] for key in ("name", "template_attributes", "rows", "measure_type") if key in changes}
        clean.update(domain_id=schema.get("domain_id"), schema_fingerprint=schema["schema_fingerprint"])
        return self._store.patch_draft(context, draft_id, expected_version, clean)

    def preview(self, context: ExecutionContext, draft_id: str, *, expected_version: int) -> dict[str, Any]:
        _require(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(context, "size_grid.draft")
        draft = self._store.get_draft(draft_id)
        if draft["version"] != expected_version:
            raise ConflictError("size-grid draft changed", details={"reason": "version_conflict"})
        schema = self.schema(context, draft["channel_account_key"], draft["category_id"], draft["template_attributes"])
        if schema["schema_fingerprint"] != draft["schema_fingerprint"]:
            raise ConflictError("official size-grid schema changed; update and preview again", details={"reason": "schema_changed"})
        result = self._call("preview_size_grid", self._account(draft["channel_account_key"]), draft["category_id"],
                            name=draft["name"], template_attributes=draft["template_attributes"],
                            rows=draft["rows"], measure_type=draft["measure_type"])
        if not isinstance(result, dict) or not isinstance(result.get("valid"), bool):
            raise InvalidStateError("size-grid preview result is invalid", details={"reason": "adapter_invalid_result"})
        if result["valid"] and not (isinstance(result.get("seller_id"), str) and result["seller_id"]):
            raise InvalidStateError("size-grid preview has no verified owner", details={"reason": "grid_owner_missing"})
        preview = {"preview_id": self._id(), "draft_id": draft_id, "draft_version": expected_version,
                   "valid": result["valid"], "errors": result.get("errors", []), "warnings": result.get("warnings", []),
                   "payload": result.get("payload"), "domain_id": result.get("domain_id"),
                   "category_id": result.get("category_id", draft["category_id"]),
                   "name": result.get("name", draft["name"]), "site_id": result.get("site_id"),
                   "seller_id": result.get("seller_id"), "measure_type": result.get("measure_type"),
                   "schema_fingerprint": schema["schema_fingerprint"]}
        preview["request_fingerprint"] = _fingerprint({"account": draft["channel_account_key"],
            "category": preview["category_id"], "domain": preview["domain_id"],
            "site_id": preview["site_id"], "seller_id": preview["seller_id"],
            "name": preview["name"], "template_attributes": draft["template_attributes"],
            "rows": draft["rows"], "measure_type": draft["measure_type"],
            "schema_fingerprint": schema["schema_fingerprint"]})
        saved = self._store.save_preview(context, draft_id, expected_version, preview, schema["schema_fingerprint"])
        persisted_preview = saved.get("preview") or preview
        return {"draft": saved, "preview": {key: value for key, value in persisted_preview.items() if key != "payload"}}

    def publish(self, context: ExecutionContext, draft_id: str, *, expected_version: int,
                preview_id: str) -> dict[str, Any]:
        _require(context, Capability.CHANNEL_PUBLISH)
        self._write_gate.require_write_allowed(context, "size_grid.publish")
        if not isinstance(context.idempotency_key, str) or not context.idempotency_key:
            raise InvalidArgumentError("Idempotency-Key is required", details={"field": "idempotency_key", "reason": "missing_idempotency_key"})
        draft = self._store.get_draft(draft_id)
        preview = draft.get("preview")
        if draft["version"] != expected_version or not isinstance(preview, dict) or preview.get("preview_id") != preview_id or preview.get("draft_version") != expected_version or preview.get("valid") is not True:
            raise ConflictError("a current valid preview is required", details={"reason": "preview_required"})
        replay = self._store.replay_operation(context, idempotency_key=context.idempotency_key,
            kind="create", account_key=draft["channel_account_key"], category_id=draft["category_id"],
            grid_id=None, draft_id=draft_id,
            identity={"draft_id": draft_id, "expected_version": expected_version, "preview_id": preview_id})
        if replay is not None:
            return replay
        schema = self.schema(context, draft["channel_account_key"], draft["category_id"], draft["template_attributes"])
        if schema["schema_fingerprint"] != preview.get("schema_fingerprint"):
            raise ConflictError("official size-grid schema changed; preview again", details={"reason": "schema_changed"})
        operation_id = self._id()
        request = {"draft_id": draft_id, "expected_version": expected_version, "preview_id": preview_id,
                   "preview": preview, "schema_fingerprint": schema["schema_fingerprint"]}
        operation, claimed = self._store.claim_operation(context, operation_id=operation_id, kind="create",
            account_key=draft["channel_account_key"], category_id=draft["category_id"], grid_id=None,
            draft_id=draft_id, idempotency_key=context.idempotency_key,
            request_fingerprint=preview["request_fingerprint"], request=request)
        if not claimed or operation["status"] != "pending":
            return operation
        try:
            result = self._call("create_size_grid", self._account(draft["channel_account_key"]), preview)
            if not isinstance(result, dict) or not isinstance(result.get("grid_id"), str):
                raise ValueError("adapter returned invalid grid")
            if (_canonical_domain(result.get("domain_id"), result.get("site_id"))
                    != _canonical_domain(draft.get("domain_id"), result.get("site_id"))):
                raise ValueError("created grid domain mismatch")
            if (result.get("category_id") not in (None, preview.get("category_id"))
                    or result.get("site_id") != preview.get("site_id")
                    or result.get("seller_id") != preview.get("seller_id")
                    or result.get("name") != preview.get("name")
                    or result.get("measure_type") != preview.get("measure_type")
                    or result.get("type") != "SPECIFIC"):
                raise ValueError("created grid metadata mismatch")
            settled = self._store.settle_operation(context, operation_id, status="succeeded",
                expected_version=operation["version"], result=result)
        except Exception as exc:  # external mutation may have succeeded; never make it retryable
            http_status = getattr(exc, "details", {}).get("http_status") if isinstance(getattr(exc, "details", None), Mapping) else None
            status = "failed" if isinstance(http_status, int) and 400 <= http_status < 500 else "unknown"
            settled = self._store.settle_operation(context, operation_id, status=status,
                expected_version=operation["version"], error=_safe_error(exc))
        return settled

    def get_operation(self, context: ExecutionContext, operation_id: str) -> dict[str, Any]:
        _require(context, Capability.READ)
        return self._store.get_operation(operation_id)

    def reconcile(self, context: ExecutionContext, operation_id: str, *, expected_version: int) -> dict[str, Any]:
        _require(context, Capability.CHANNEL_PUBLISH)
        self._write_gate.require_write_allowed(context, "size_grid.reconcile")
        operation = self._store.get_operation(operation_id)
        if operation["version"] != expected_version or operation["status"] not in {"pending", "unknown"}:
            raise ConflictError("size-grid operation cannot be reconciled at this version", details={"reason": "operation_state_changed"})
        request = operation.get("request")
        if not isinstance(request, dict):
            raise InvalidStateError("size-grid operation record is unavailable", details={"reason": "operation_request_missing"})
        try:
            result = self._call("discover_size_grids", self._account(operation["channel_account_key"]),
                                operation["category_id"], template_attributes=(
                                    self._store.get_draft(request["draft_id"])["template_attributes"]
                                    if operation["kind"] == "create" and request.get("draft_id") else
                                    request.get("template_attributes", {})))
            grids = result.get("grids", []) if isinstance(result, dict) else []
            exact: list[dict[str, Any]] = []
            if operation["kind"] == "create":
                preview = request.get("preview", {})
                payload = preview.get("payload", {}) if isinstance(preview, dict) else {}
                expected_rows = _expected_public_rows(payload) if isinstance(payload, dict) else []
                for grid in grids:
                    if (isinstance(grid, dict) and bool(preview.get("seller_id"))
                            and grid.get("type") == "SPECIFIC"
                            and grid.get("name") == preview.get("name")
                            and grid.get("category_id", operation["category_id"]) == operation["category_id"]
                            and grid.get("seller_id") == preview.get("seller_id")
                            and _canonical_domain(grid.get("domain_id"), grid.get("site_id"))
                                == _canonical_domain(preview.get("domain_id"), preview.get("site_id"))
                            and grid.get("site_id") == preview.get("site_id")
                            and grid.get("measure_type") == preview.get("measure_type")
                            and _attribute_values_match(_expected_public_filters(payload), grid.get("filters"))
                            and _rows_match(expected_rows, grid.get("rows"))):
                        exact.append(grid)
            elif operation["kind"] == "rename":
                for grid in grids:
                    normalized_grid = ({**grid, "category_id": grid.get("category_id", operation["category_id"])}
                                       if isinstance(grid, dict) else {})
                    if (isinstance(grid, dict) and grid.get("grid_id") == operation.get("grid_id")
                            and grid.get("name") == request.get("new_name")
                            and _grid_fingerprint(normalized_grid) == _grid_fingerprint(request.get("expected_grid", {}))):
                        exact.append(normalized_grid)
            if len(exact) == 1:
                return self._store.settle_operation(context, operation_id, status="succeeded",
                    expected_version=expected_version, result=exact[0])
            return self._store.settle_operation(context, operation_id, status="unknown",
                expected_version=expected_version, error={"code": "reconcile_inconclusive",
                    "message": "No single complete matching grid was found. Do not retry this operation."})
        except Exception as exc:
            return self._store.settle_operation(context, operation_id, status="unknown",
                expected_version=expected_version, error=_safe_error(exc))

    def managed(self, context: ExecutionContext, account_key: str, category_id: str) -> list[dict[str, Any]]:
        _require(context, Capability.READ)
        return self._store.list_managed(account_key, category_id)

    def import_managed(self, context: ExecutionContext, account_key: str, category_id: str,
                       grid_id: str) -> dict[str, Any]:
        _require(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(context, "size_grid.managed")
        # A direct known-id lookup verifies site/domain and seller ownership in the
        # adapter, including a seller-scoped search when the remote chart omits owner.
        result = self.discover(context, account_key, category_id, grid_id=grid_id)
        matches = [item for item in result["grids"] if item.get("grid_id") == grid_id]
        if len(matches) != 1:
            raise NotFoundError("owned size grid was not found", details={"reason": "owned_grid_not_found"})
        grid = matches[0]
        if grid.get("type") != "SPECIFIC" or not isinstance(grid.get("seller_id"), str) or not grid["seller_id"]:
            raise ConflictError("only verified seller-owned specific grids can be managed", details={"reason": "grid_not_manageable"})
        normalized_grid = {**grid, "category_id": grid.get("category_id", category_id)}
        return self._store.import_managed(context, {"channel_account_key": account_key, "category_id": category_id,
            "grid_id": grid_id, "domain_id": grid["domain_id"], "name": grid["name"],
            "remote_fingerprint": _grid_fingerprint(normalized_grid)})

    def set_enabled(self, context: ExecutionContext, account_key: str, grid_id: str,
                    *, expected_version: int, enabled: bool) -> dict[str, Any]:
        _require(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(context, "size_grid.managed")
        return self._store.set_managed_enabled(context, account_key, grid_id, expected_version, enabled)

    def rename(self, context: ExecutionContext, account_key: str, category_id: str, grid_id: str,
               *, new_name: str, expected_remote_fingerprint: str) -> dict[str, Any]:
        _require(context, Capability.CHANNEL_PUBLISH)
        self._write_gate.require_write_allowed(context, "size_grid.publish")
        if not isinstance(context.idempotency_key, str) or not context.idempotency_key:
            raise InvalidArgumentError("Idempotency-Key is required", details={"field": "idempotency_key", "reason": "missing_idempotency_key"})
        replay = self._store.replay_operation(context, idempotency_key=context.idempotency_key,
            kind="rename", account_key=account_key, category_id=category_id,
            grid_id=grid_id, draft_id=None,
            identity={"grid_id": grid_id, "new_name": new_name,
                      "expected_remote_fingerprint": expected_remote_fingerprint})
        if replay is not None:
            return replay
        managed = self._store.get_managed(account_key, grid_id)
        if managed is None or managed["category_id"] != category_id:
            raise NotFoundError("managed owned size grid was not found", details={"reason": "owned_grid_not_found"})
        remote = self.get_grid(context, account_key, category_id, grid_id)
        if remote.get("type") != "SPECIFIC":
            raise ConflictError("only seller-owned specific size grids can be renamed", details={"reason": "grid_not_renameable"})
        if remote["remote_fingerprint"] != expected_remote_fingerprint or remote["remote_fingerprint"] != managed["remote_fingerprint"]:
            raise ConflictError("remote size-grid content changed", details={"reason": "remote_grid_changed"})
        request = {"grid_id": grid_id, "new_name": new_name, "domain_id": remote["domain_id"],
                   "expected_remote_fingerprint": expected_remote_fingerprint,
                   "expected_grid": {key: (new_name if key == "name" else remote.get(key))
                                     for key in ("grid_id", "name", "domain_id", "site_id", "seller_id", "type",
                                                 "category_id", "measure_type", "filters", "rows")},
                   "template_attributes": {field_id: ([value.get("id") for value in values]
                       if len(values) != 1 else values[0].get("id"))
                       for field_id, values in remote.get("filters", {}).items() if isinstance(values, list)} }
        operation, claimed = self._store.claim_operation(context, operation_id=self._id(), kind="rename",
            account_key=account_key, category_id=category_id, grid_id=grid_id, draft_id=None,
            idempotency_key=context.idempotency_key, request_fingerprint=_fingerprint(request), request=request)
        if not claimed or operation["status"] != "pending":
            return operation
        try:
            result = self._call("rename_size_grid", self._account(account_key), grid_id, name=new_name)
            if not isinstance(result, dict):
                raise ValueError("adapter returned an invalid renamed grid")
            result = {**result, "category_id": result.get("category_id", category_id)}
            expected_after = {key: (new_name if key == "name" else remote.get(key))
                              for key in ("grid_id", "name", "domain_id", "site_id", "seller_id", "type",
                                          "category_id", "measure_type", "filters", "rows")}
            if (result.get("grid_id") != grid_id or result.get("type") != "SPECIFIC"
                    or result.get("seller_id") != remote.get("seller_id")
                    or result.get("name") != new_name
                    or _grid_fingerprint(result) != _grid_fingerprint(expected_after)):
                raise ValueError("adapter returned a mismatched renamed grid")
            return self._store.settle_operation(context, operation["id"], status="succeeded",
                expected_version=operation["version"], result=result)
        except Exception as exc:
            return self._store.settle_operation(context, operation["id"], status="unknown",
                expected_version=operation["version"], error=_safe_error(exc))

    def rename_managed(self, context: ExecutionContext, account_key: str, grid_id: str, *,
                       new_name: str, expected_remote_fingerprint: str) -> dict[str, Any]:
        managed = self._store.get_managed(account_key, grid_id)
        if managed is None:
            raise NotFoundError("managed owned size grid was not found", details={"reason": "owned_grid_not_found"})
        return self.rename(context, account_key, managed["category_id"], grid_id,
                           new_name=new_name, expected_remote_fingerprint=expected_remote_fingerprint)


__all__ = ["SizeGridManagement", "SizeGridStore", "AccountReader", "WriteGate"]
