#!/usr/bin/env python3
"""Admin-only preview and confirmation for one-color inventory reclassification.

The command reads current Product/SKU/inventory facts through Application query
services and submits one atomic Application batch. It never edits structure,
costs, stocktakes, repositories, databases, or channel state.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence


SCHEMA_VERSION = 1
OPERATION = "inventory.authorized-color-reclassification"
MAX_JSON_BYTES = 256 * 1024
_SKU_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


class ReclassificationError(ValueError):
    """Stable safe error for CLI output; messages never contain business data."""


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _sha(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _derive_leg_tokens(batch_operation_id: str, batch_idempotency_key: str,
                       index: int) -> tuple[str, str]:
    leg_id = "reclass-leg-" + hashlib.sha256(
        f"{batch_operation_id}:leg:{index}".encode("utf-8")).hexdigest()[:40]
    leg_idempotency_key = hashlib.sha256(
        f"{batch_idempotency_key}:leg:{index}".encode("utf-8")).hexdigest()
    return leg_id, leg_idempotency_key


def _manifest_fingerprint(manifest: Mapping[str, Any]) -> str:
    unsigned = dict(manifest)
    unsigned.pop("fingerprint", None)
    return _sha(unsigned)


def load_private_json(path: str | Path, *, maximum: int = MAX_JSON_BYTES) -> dict[str, Any]:
    candidate = Path(path)
    try:
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum or info.st_mode & 0o077:
            raise ReclassificationError("private_file_required")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(candidate, flags)
        try:
            opened = os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_mode & 0o077
                    or opened.st_ino != info.st_ino or opened.st_dev != info.st_dev):
                raise ReclassificationError("private_file_required")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(maximum + 1)
        finally:
            os.close(fd)
        if len(raw) > maximum:
            raise ReclassificationError("private_file_required")
        value = json.loads(raw)
    except ReclassificationError:
        raise
    except Exception:
        raise ReclassificationError("private_file_unreadable") from None
    if not isinstance(value, dict):
        raise ReclassificationError("invalid_json_shape")
    return value


def write_private_json(path: str | Path, value: Mapping[str, Any]) -> None:
    target = Path(path)
    parent = target.parent
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink() or target.is_symlink():
            raise ReclassificationError("unsafe_manifest_path")
        parent_info = parent.stat()
        if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_mode & 0o077:
            raise ReclassificationError("private_directory_required")
        fd, temporary = tempfile.mkstemp(prefix=".inventory-reclassify-", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(_canonical(value) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            if target.exists() and not stat.S_ISREG(target.lstat().st_mode):
                raise ReclassificationError("unsafe_manifest_path")
            os.replace(temporary, target)
            dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    except ReclassificationError:
        raise
    except Exception:
        raise ReclassificationError("private_file_unwritable") from None


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or _SKU_TOKEN.fullmatch(value) is None:
        raise ReclassificationError(f"invalid_{field}")
    return value


def _positive_int(value: object, field: str, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if type(value) is not int or value < minimum:
        raise ReclassificationError(f"invalid_{field}")
    return value


def _targets(value: object, source_sku: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, list) or not value or len(value) > 32:
        raise ReclassificationError("invalid_targets")
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"destination_sku", "quantity"}:
            raise ReclassificationError("invalid_targets")
        sku = _token(item["destination_sku"], "destination_sku")
        quantity = _positive_int(item["quantity"], "quantity")
        if sku == source_sku or sku in seen:
            raise ReclassificationError("duplicate_or_source_destination")
        seen.add(sku)
        targets.append({"destination_sku": sku, "quantity": quantity})
    return tuple(targets)


def _current_cost_projection(record: object) -> dict[str, Any] | None:
    if record is None:
        return None
    amount = getattr(record, "amount", None)
    currency = getattr(getattr(record, "currency", None), "value", getattr(record, "currency", None))
    if type(amount) is not int or amount <= 0 or currency != "CLP":
        raise ReclassificationError("invalid_cost_query_result")
    return {"amount": amount, "currency": currency}


def _validate_cost_projection(value: object) -> None:
    if not isinstance(value, dict) or set(value) != {"amount", "currency"} \
            or type(value.get("amount")) is not int or value["amount"] <= 0 \
            or value.get("currency") != "CLP":
        raise ReclassificationError("invalid_manifest_cost")


def _require_admin(context: object) -> None:
    from commerce_ops.application.contracts import Capability
    has_capability = getattr(context, "has_capability", None)
    if not callable(has_capability) or not has_capability(Capability.ADMIN) \
            or not has_capability(Capability.PRODUCT_WRITE):
        raise ReclassificationError("admin_product_write_required")


def _active_sku_mappings(workspace: object) -> dict[str, tuple[str, str, str | None]]:
    """Map active SKU to (style_id, color, optional size) from the workspace DTO."""
    active: dict[str, tuple[str, str, str | None]] = {}
    for style in getattr(workspace, "styles", ()):
        if getattr(style, "status", None) != "active":
            continue
        style_id = getattr(style, "style_id", None)
        if not isinstance(style_id, str) or not style_id:
            raise ReclassificationError("active_style_identity_unavailable")
        for variant in getattr(style, "variants", ()):
            if getattr(variant, "status", None) != "active":
                continue
            sku = getattr(variant, "internal_sku", None)
            if sku is None:
                continue
            dims = dict(getattr(variant, "dimensions", ()))
            color, size = dims.get("color"), dims.get("size")
            if not isinstance(color, str) or not color or (size is not None and not isinstance(size, str)):
                raise ReclassificationError("active_sku_dimensions_unavailable")
            if sku in active:
                raise ReclassificationError("duplicate_active_sku")
            active[sku] = (style_id, color, size)
    return active


def _balance_projection(view: object) -> tuple[int, int]:
    balance = getattr(view, "balance", None)
    if balance is None:
        raise ReclassificationError("inventory_balance_required")
    on_hand = _positive_int(getattr(balance, "on_hand", None), "balance", allow_zero=True)
    revision = _positive_int(getattr(balance, "revision", None), "balance_revision")
    return on_hand, revision


def _validate_manifest(manifest: Mapping[str, Any]) -> None:
    required = {
        "schema_version", "operation", "actor", "product_key", "product_revision_id",
        "product_revision_number", "color", "source", "targets", "reason",
        "context_source", "idempotency_key", "operation_id", "prepared_at", "fingerprint",
    }
    if set(manifest) != required or manifest.get("schema_version") != SCHEMA_VERSION \
            or manifest.get("operation") != OPERATION:
        raise ReclassificationError("invalid_manifest_shape")
    if not isinstance(manifest.get("fingerprint"), str) or not _FINGERPRINT.fullmatch(manifest["fingerprint"]):
        raise ReclassificationError("invalid_fingerprint")
    if _manifest_fingerprint(manifest) != manifest["fingerprint"]:
        raise ReclassificationError("manifest_fingerprint_mismatch")
    for key in ("actor", "product_key", "product_revision_id", "color", "reason", "idempotency_key", "operation_id"):
        if not isinstance(manifest.get(key), str) or not manifest[key] or len(manifest[key]) > 512:
            raise ReclassificationError("invalid_manifest_shape")
    if manifest.get("context_source") != "cli":
        raise ReclassificationError("invalid_manifest_context")
    _positive_int(manifest.get("product_revision_number"), "product_revision_number")
    if not isinstance(manifest.get("prepared_at"), str):
        raise ReclassificationError("invalid_manifest_shape")
    source = manifest.get("source")
    if not isinstance(source, dict) or set(source) != {
            "internal_sku", "style_id", "size", "on_hand", "balance_revision", "current_cost"}:
        raise ReclassificationError("invalid_manifest_shape")
    _token(source["internal_sku"], "source_sku")
    _token(source["style_id"], "source_style_id")
    if source["size"] is not None and (not isinstance(source["size"], str) or not source["size"]):
        raise ReclassificationError("invalid_manifest_shape")
    _positive_int(source["on_hand"], "source_balance", allow_zero=True)
    _positive_int(source["balance_revision"], "source_balance_revision")
    _validate_cost_projection(source["current_cost"])
    if not isinstance(manifest.get("targets"), list) or not manifest["targets"]:
        raise ReclassificationError("invalid_manifest_shape")
    destinations: set[str] = set()
    for target in manifest["targets"]:
        if not isinstance(target, dict) or set(target) != {
                "internal_sku", "style_id", "size", "quantity", "on_hand", "balance_revision", "current_cost"}:
            raise ReclassificationError("invalid_manifest_shape")
        sku = _token(target["internal_sku"], "destination_sku")
        if sku in destinations or sku == source["internal_sku"]:
            raise ReclassificationError("invalid_manifest_shape")
        destinations.add(sku)
        _token(target["style_id"], "destination_style_id")
        _positive_int(target["quantity"], "quantity")
        _positive_int(target["on_hand"], "destination_balance", allow_zero=True)
        _positive_int(target["balance_revision"], "destination_balance_revision")
        _validate_cost_projection(target["current_cost"])
        if target["current_cost"] != source["current_cost"]:
            raise ReclassificationError("manifest_cost_mismatch")
        if target["style_id"] != source["style_id"]:
            raise ReclassificationError("manifest_style_mismatch")
        if not isinstance(target["size"], str) or not target["size"]:
            raise ReclassificationError("invalid_manifest_shape")
    if sum(target["quantity"] for target in manifest["targets"]) > source["on_hand"]:
        raise ReclassificationError("quantity_exceeds_source_balance")


class InventoryReclassificationOperator:
    def __init__(self, *, services: object, runtime: object, context: object,
                 now: Any = None, request_factory: Any = None) -> None:
        self.services = services
        self.runtime = runtime
        self.context = context
        self.now = now or services.clock.now
        self.request_factory = request_factory

    def _snapshot(self, product_key: str) -> tuple[object, tuple[object, ...], object]:
        workspace = self.services.product_workspace_query.query(product_key, self.context)
        if getattr(workspace, "product_key", None) != product_key or getattr(workspace, "product_status", None) != "active":
            raise ReclassificationError("active_product_required")
        views = self.services.inventory_query.get_product_inventory(product_key, self.context)
        return workspace, tuple(views), self.services.clock

    def preview(self, *, product_key: str, expected_revision_id: str, source_sku: str,
                target_rows: object, reason: str, idempotency_key: str) -> dict[str, Any]:
        _require_admin(self.context)
        product_key = _token(product_key, "product_key")
        expected_revision_id = _token(expected_revision_id, "product_revision")
        source_sku = _token(source_sku, "source_sku")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason or len(reason) > 1000 or any(ord(c) < 32 and c not in "\t\n\r" for c in reason):
            raise ReclassificationError("invalid_reason")
        idempotency_key = _token(idempotency_key, "idempotency_key")
        targets = _targets(target_rows, source_sku)
        with self.runtime.lock:
            workspace, views, _clock = self._snapshot(product_key)
            revision_id = getattr(workspace, "revision_id", None)
            if revision_id != expected_revision_id:
                raise ReclassificationError("product_revision_conflict")
            active = _active_sku_mappings(workspace)
            source_mapping = active.get(source_sku)
            if source_mapping is None:
                raise ReclassificationError("source_sku_not_active")
            source_style_id, color, source_size = source_mapping
            inventory = {getattr(view, "internal_sku", None): view for view in views}
            if len(inventory) != len(views) or source_sku not in inventory:
                raise ReclassificationError("sku_inventory_mapping_invalid")
            source_view = inventory[source_sku]
            source_on_hand, source_revision = _balance_projection(source_view)
            source_cost = _current_cost_projection(getattr(source_view, "cost_current", None))
            target_docs: list[dict[str, Any]] = []
            for row in targets:
                sku = row["destination_sku"]
                mapping = active.get(sku)
                if mapping is None:
                    raise ReclassificationError("destination_sku_not_active")
                style_id, target_color, size = mapping
                if style_id != source_style_id:
                    raise ReclassificationError("destination_style_mismatch")
                if target_color != color:
                    raise ReclassificationError("destination_color_mismatch")
                if not isinstance(size, str) or not size:
                    raise ReclassificationError("destination_size_required")
                if sku not in inventory:
                    raise ReclassificationError("sku_inventory_mapping_invalid")
                view = inventory[sku]
                on_hand, revision = _balance_projection(view)
                current_cost = _current_cost_projection(getattr(view, "cost_current", None))
                if source_cost is None or current_cost != source_cost:
                    raise ReclassificationError("destination_cost_mismatch")
                target_docs.append({"internal_sku": sku, "style_id": style_id, "size": size,
                    "quantity": row["quantity"], "on_hand": on_hand,
                    "balance_revision": revision, "current_cost": current_cost})
            if len({target["size"] for target in target_docs}) != len(target_docs):
                raise ReclassificationError("duplicate_destination_size")
            if sum(target["quantity"] for target in target_docs) > source_on_hand:
                raise ReclassificationError("quantity_exceeds_source_balance")
            now = self.now()
            if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
                raise ReclassificationError("clock_invalid")
            operation_id = "reclass-" + _sha({"operation": OPERATION, "product_key": product_key,
                "source_sku": source_sku, "idempotency_key": idempotency_key})[:48]
            document: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION, "operation": OPERATION,
                "actor": self.context.actor, "product_key": product_key,
                "context_source": self.context.source.value,
                "product_revision_id": revision_id,
                "product_revision_number": getattr(workspace, "revision_number", None),
                "color": color,
                "source": {"internal_sku": source_sku, "style_id": source_style_id,
                    "size": source_size, "on_hand": source_on_hand,
                    "balance_revision": source_revision, "current_cost": source_cost},
                "targets": target_docs, "reason": reason,
                "idempotency_key": idempotency_key, "operation_id": operation_id,
                "prepared_at": now.astimezone(timezone.utc).isoformat(),
            }
            document["fingerprint"] = _manifest_fingerprint(document)
            _validate_manifest(document)
            return document

    def apply(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        _require_admin(self.context)
        _validate_manifest(manifest)
        if confirmed_fingerprint != manifest["fingerprint"]:
            raise ReclassificationError("confirmation_mismatch")
        if manifest["actor"] != self.context.actor:
            raise ReclassificationError("actor_mismatch")
        from commerce_ops.application.contracts import ExecutionContext
        from commerce_ops.application.inventory.contracts import SkuReclassifyRequest

        if self.request_factory is None:
            factory = SkuReclassifyRequest
        else:
            factory = self.request_factory
        context = ExecutionContext(actor=self.context.actor, source=self.context.source,
            capabilities=self.context.capabilities, request_id=manifest["operation_id"],
            idempotency_key=manifest["idempotency_key"])
        with self.runtime.lock:
            workspace, views, _clock = self._snapshot(manifest["product_key"])
            if (self.context.source.value != manifest["context_source"]
                    or getattr(workspace, "revision_id", None) != manifest["product_revision_id"]
                    or getattr(workspace, "revision_number", None) != manifest["product_revision_number"]
                    or getattr(workspace, "product_status", None) != "active"):
                raise ReclassificationError("product_revision_conflict")
            active = _active_sku_mappings(workspace)
            source_sku = manifest["source"]["internal_sku"]
            if active.get(source_sku) != (manifest["source"]["style_id"], manifest["color"], manifest["source"]["size"]):
                raise ReclassificationError("source_sku_mapping_changed")
            inventory = {getattr(view, "internal_sku", None): view for view in views}
            for target in manifest["targets"]:
                sku = target["internal_sku"]
                if active.get(sku) != (target["style_id"], manifest["color"], target["size"]):
                    raise ReclassificationError("destination_sku_mapping_changed")
                if target["style_id"] != manifest["source"]["style_id"]:
                    raise ReclassificationError("destination_sku_mapping_changed")
                view = inventory.get(sku)
                if view is None or _current_cost_projection(getattr(view, "cost_current", None)) != target["current_cost"]:
                    raise ReclassificationError("destination_cost_changed")
            source_view = inventory.get(source_sku)
            if source_view is None or _current_cost_projection(getattr(source_view, "cost_current", None)) != manifest["source"]["current_cost"]:
                raise ReclassificationError("source_cost_changed")
            occurred_at = datetime.fromisoformat(manifest["prepared_at"])
            requests = []
            source_initial_revision = manifest["source"]["balance_revision"]
            for index, target in enumerate(manifest["targets"]):
                operation_id, leg_idempotency_key = _derive_leg_tokens(
                    manifest["operation_id"], manifest["idempotency_key"], index)
                requests.append(factory(
                    operation_id=operation_id, actor_id=context.actor,
                    reason=manifest["reason"], idempotency_key=leg_idempotency_key,
                    occurred_at=occurred_at, source_internal_sku=source_sku,
                    destination_internal_sku=target["internal_sku"], quantity=target["quantity"],
                    expected_source_balance_revision=source_initial_revision + index,
                    expected_destination_balance_revision=target["balance_revision"],
                ))
            results = self.services.inventory_commands.reclassify_batch(
                context, manifest["product_key"], tuple(requests))
        if not isinstance(results, Sequence) or len(results) != len(requests):
            raise ReclassificationError("service_result_invalid")
        return {"status": "completed", "fingerprint": manifest["fingerprint"],
                "legs": len(results)}


def _build_operator(*, require_write: bool) -> tuple[InventoryReclassificationOperator, object]:
    from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.cli.inventory_composition import build_inventory_api_services
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    actor = authorization.principal_username()
    if os.geteuid() == 0:
        sudo_user = os.environ.get("SUDO_USER", "")
        if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", sudo_user):
            actor = sudo_user
    config = resolve_config()
    if require_write:
        from commerce_ops.infrastructure.paths import DataPaths
        try:
            database_owner = Path(DataPaths(config).db_path).stat().st_uid
        except OSError:
            raise ReclassificationError("database_storage_owner_unavailable") from None
        if os.geteuid() != database_owner:
            raise ReclassificationError("apply_must_run_as_database_storage_owner")
    runtime = open_runtime(config)
    services = build_inventory_api_services(runtime)
    context = ExecutionContext(actor=actor, source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id=OPERATION)
    return InventoryReclassificationOperator(services=services, runtime=runtime, context=context), authorization


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Admin-only per-color inventory reclassification")
    sub = parser.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview", help="create a private frozen preview manifest")
    preview.add_argument("--product-key", required=True)
    preview.add_argument("--expected-revision", required=True)
    preview.add_argument("--source-sku", required=True)
    preview.add_argument("--targets-json", required=True)
    preview.add_argument("--reason", required=True)
    preview.add_argument("--idempotency-key", required=True)
    preview.add_argument("--manifest-out", required=True)
    apply = sub.add_parser("apply", help="submit one confirmed atomic reclassification batch")
    apply.add_argument("--manifest", required=True)
    apply.add_argument("--confirm-fingerprint", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "preview":
            operator, authorization = _build_operator(require_write=False)
            authorization.require_system_operator()
            targets = load_private_json(args.targets_json)
            if set(targets) != {"targets"}:
                raise ReclassificationError("invalid_targets_shape")
            manifest = operator.preview(product_key=args.product_key,
                expected_revision_id=args.expected_revision, source_sku=args.source_sku,
                target_rows=targets["targets"], reason=args.reason,
                idempotency_key=args.idempotency_key)
            write_private_json(args.manifest_out, manifest)
            print(json.dumps({"preview": True, "manifest": str(Path(args.manifest_out)),
                              "fingerprint": manifest["fingerprint"]}, sort_keys=True))
            return 0
        operator, authorization = _build_operator(require_write=True)
        authorization.require_system_operator()
        manifest = load_private_json(args.manifest)
        result = operator.apply(manifest, confirmed_fingerprint=args.confirm_fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        details = getattr(exc, "details", {})
        reason = details.get("reason") if isinstance(details, dict) else None
        safe = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,80}", reason) else str(exc) if isinstance(exc, ReclassificationError) and re.fullmatch(r"[a-z0-9_]{1,80}", str(exc)) else "operation_failed"
        print(json.dumps({"error": safe}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
