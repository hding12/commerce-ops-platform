#!/usr/bin/env python3
"""受控修正单个 Style 的 parametros_usuario 文本并创建标准 Product Revision。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from core.product_types import FieldType, TextConstraint
from core.v2 import (
    FieldScope, FieldState, FieldValue, FormalText, ItemStatus, Product,
    ProductStatus, Style, product_from_json,
)
from commerce_ops.application.contracts import (
    Capability, ConfigurationError, ConflictError, ExecutionContext,
    InvalidArgumentError, InvalidStateError, PermissionDeniedError, Role,
    Source, capabilities_for_role,
)
from commerce_ops.application.contracts._tokens import clean_free_text, clean_required_token
from commerce_ops.application.mutation.contracts import MutationRequest
from commerce_ops.application.mutation.executor import MutationExecutor

OPERATION = "product.style-pack-note-correction"
FIELD_KEY = "parametros_usuario"


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _target_fingerprint(*, product_key: str, style_id: str, expected_revision_id: str,
                        expected_old: str, new_value: str, reason: str,
                        idempotency_key: str) -> str:
    return hashlib.sha256(_canonical({
        "operation": OPERATION, "product_key": product_key, "style_id": style_id,
        "expected_revision_id": expected_revision_id, "expected_old": expected_old,
        "new_value": new_value, "reason": reason, "idempotency_key": idempotency_key,
    })).hexdigest()


def _require_admin_write(context: ExecutionContext) -> None:
    if (not context.has_capability(Capability.ADMIN)
            or not context.has_capability(Capability.PRODUCT_WRITE)):
        raise PermissionDeniedError("Admin and product.write are required",
                                    details={"reason": "admin_product_write_required"})


def _validate_request_fields(*, product_key: str, style_id: str, expected_revision_id: str,
                             expected_old: str, new_value: str, reason: str,
                             idempotency_key: str) -> tuple[str, str, str, str]:
    key = clean_required_token(product_key, field="product_key")
    style = clean_required_token(style_id, field="style_id")
    revision = clean_required_token(expected_revision_id, field="expected_revision_id")
    idem = clean_required_token(idempotency_key, field="idempotency_key")
    if not isinstance(expected_old, str) or not expected_old:
        raise InvalidArgumentError("expected old style note is required",
                                   details={"field": FIELD_KEY, "reason": "required"})
    if not isinstance(new_value, str) or not new_value:
        raise InvalidArgumentError("new style note is required",
                                   details={"field": FIELD_KEY, "reason": "required"})
    if clean_free_text(reason, field="change_reason") is None:
        raise InvalidArgumentError("a change reason is required",
                                   details={"field": "change_reason", "reason": "required"})
    return key, style, revision, idem


def _field_definition(product: Product, registry: Any) -> Any:
    definition = registry.get(product.product_type_key, product.adapter_version)
    if definition is None:
        raise InvalidStateError("the product type definition is unavailable",
                                details={"reason": "product_type_unavailable"})
    field = next((item for item in definition.fields if item.field_key == FIELD_KEY), None)
    if (field is None or field.field_type is not FieldType.TEXT
            or not isinstance(field.constraints, TextConstraint)
            or not any(policy.scope is FieldScope.STYLE for policy in field.scope_policies)):
        raise InvalidStateError("parametros_usuario is not a registered Style TEXT field",
                                details={"reason": "style_pack_note_field_unregistered"})
    return field


def _target_style(product: Product, style_id: str) -> Style:
    style = next((item for item in product.styles if item.style_id == style_id), None)
    if style is None:
        raise InvalidStateError("the target style does not exist",
                                details={"field": "style_id", "reason": "style_not_found"})
    if style.status is not ItemStatus.ACTIVE:
        raise InvalidStateError("only active styles can be corrected",
                                details={"field": "style_id", "reason": "style_not_active"})
    return style


def _field_text(product: Product, style_id: str, registry: Any) -> str:
    _field_definition(product, registry)
    value = _target_style(product, style_id).fields.get(FIELD_KEY)
    if (not isinstance(value, FieldValue) or value.state is not FieldState.VALUE
            or not isinstance(value.value, FormalText)):
        raise InvalidStateError("parametros_usuario has no Style text value",
                                details={"field": FIELD_KEY, "reason": "style_pack_note_value_unavailable"})
    return value.value.value


def _updated_product(product: Product, style_id: str, registry: Any, new_value: str) -> Product:
    field = _field_definition(product, registry)
    style = _target_style(product, style_id)
    try:
        text = FormalText(new_value)
    except InvalidArgumentError as exc:
        raise InvalidArgumentError("new parametros_usuario value is invalid",
                                   details={"field": FIELD_KEY, "reason": "invalid_text"}) from exc
    if len(text.value) > field.constraints.max_length:
        raise InvalidArgumentError("new parametros_usuario value exceeds the registered field length",
                                   details={"field": FIELD_KEY, "reason": "too_long"})
    fields = dict(style.fields)
    fields[FIELD_KEY] = FieldValue(FieldState.VALUE, value=text)
    updated_style = replace(style, fields=fields)
    styles = tuple(updated_style if item.style_id == style_id else item for item in product.styles)
    return replace(product, styles=styles)


class StylePackNoteCorrectionPrecondition:
    """Lock-scoped CAS and complete Product/media scope check."""

    def __init__(self, *, products: Any, snapshots: Any, registry: Any,
                 product_key: str, style_id: str, expected_revision_id: str,
                 expected_old: str, new_value: str) -> None:
        self.products, self.snapshots, self.registry = products, snapshots, registry
        self.product_key, self.style_id = product_key, style_id
        self.expected_revision_id, self.expected_old, self.new_value = expected_revision_id, expected_old, new_value

    def check(self, request: MutationRequest, latest: Any) -> None:
        if request.operation != OPERATION or request.snapshot.product_key != self.product_key:
            raise ConflictError("the correction request targets a different operation or product",
                                details={"reason": "scope_violation"})
        if (latest is None or latest.product_key != self.product_key
                or latest.revision_id != self.expected_revision_id
                or request.parent_revision_id != self.expected_revision_id
                or request.revision_number != latest.revision_number + 1):
            raise ConflictError("the product revision changed before correction",
                                details={"reason": "revision_conflict"})
        current = self.products.get(self.product_key, self.expected_revision_id)
        if not isinstance(current, Product) or current.status is not ProductStatus.ACTIVE:
            raise InvalidStateError("only active products can be corrected",
                                    details={"reason": "product_not_active"})
        if _field_text(current, self.style_id, self.registry) != self.expected_old:
            raise ConflictError("parametros_usuario changed before correction",
                                details={"field": FIELD_KEY, "reason": "value_conflict"})
        expected = _updated_product(current, self.style_id, self.registry, self.new_value)
        try:
            proposed = product_from_json(request.snapshot.product_json.decode("utf-8"))
        except Exception:
            raise InvalidStateError("the proposed Product snapshot is invalid",
                                    details={"reason": "snapshot_invalid"}) from None
        if proposed != expected:
            raise ConflictError("the correction changed fields outside the target Style parametros_usuario",
                                details={"field": FIELD_KEY, "reason": "scope_violation"})
        expected_snapshot = self.snapshots.make_snapshot(expected, request.snapshot.revision_id)
        if (expected_snapshot != request.snapshot
                or request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256):
            raise ConflictError("the correction changed product media or snapshot metadata",
                                details={"reason": "media_scope_violation"})


class StylePackNoteCorrection:
    def __init__(self, *, metadata: Any, products: Any, snapshots: Any,
                 registry: Any, executor_factory: Any, context: ExecutionContext) -> None:
        self.metadata, self.products, self.snapshots = metadata, products, snapshots
        self.registry, self.executor_factory, self.context = registry, executor_factory, context

    def preview(self, *, product_key: str, style_id: str, expected_revision_id: str,
                expected_old: str, new_value: str, reason: str,
                idempotency_key: str) -> dict[str, Any]:
        _require_admin_write(self.context)
        product_key, style_id, expected_revision_id, idempotency_key = _validate_request_fields(
            product_key=product_key, style_id=style_id, expected_revision_id=expected_revision_id,
            expected_old=expected_old, new_value=new_value, reason=reason, idempotency_key=idempotency_key)
        latest = self.metadata.latest(product_key)
        if latest is None or latest.revision_id != expected_revision_id:
            raise ConflictError("the expected revision is not current", details={"reason": "revision_conflict"})
        product = self.products.get(product_key, expected_revision_id)
        if not isinstance(product, Product) or product.status is not ProductStatus.ACTIVE:
            raise InvalidStateError("only active products can be corrected", details={"reason": "product_not_active"})
        actual_old = _field_text(product, style_id, self.registry)
        if actual_old != expected_old:
            raise ConflictError("the confirmed old parametros_usuario value does not match",
                                details={"field": FIELD_KEY, "reason": "value_conflict"})
        updated = _updated_product(product, style_id, self.registry, new_value)
        if updated == product:
            raise InvalidArgumentError("new value must change parametros_usuario",
                                       details={"field": FIELD_KEY, "reason": "unchanged"})
        fingerprint = _target_fingerprint(product_key=product_key, style_id=style_id,
            expected_revision_id=expected_revision_id, expected_old=expected_old,
            new_value=new_value, reason=reason, idempotency_key=idempotency_key)
        return {"preview": True, "product_key": product_key, "style_id": style_id,
                "revision_id": expected_revision_id, "old_value_sha256": _sha(actual_old),
                "new_value_sha256": _sha(new_value), "fingerprint": fingerprint}

    def apply(self, *, product_key: str, style_id: str, expected_revision_id: str,
              expected_old: str, new_value: str, reason: str,
              idempotency_key: str, confirmed_fingerprint: str) -> dict[str, Any]:
        _require_admin_write(self.context)
        product_key, style_id, expected_revision_id, idempotency_key = _validate_request_fields(
            product_key=product_key, style_id=style_id, expected_revision_id=expected_revision_id,
            expected_old=expected_old, new_value=new_value, reason=reason, idempotency_key=idempotency_key)
        fingerprint = _target_fingerprint(product_key=product_key, style_id=style_id,
            expected_revision_id=expected_revision_id, expected_old=expected_old,
            new_value=new_value, reason=reason, idempotency_key=idempotency_key)
        if not isinstance(confirmed_fingerprint, str) or confirmed_fingerprint != fingerprint:
            raise ConflictError("the confirmation fingerprint does not match the request",
                                details={"reason": "confirmation_mismatch"})
        metadata = self.metadata.get(expected_revision_id)
        if metadata is None or metadata.product_key != product_key:
            raise ConflictError("the expected revision does not belong to this product",
                                details={"reason": "revision_conflict"})
        product = self.products.get(product_key, expected_revision_id)
        if not isinstance(product, Product) or product.status is not ProductStatus.ACTIVE:
            raise InvalidStateError("only active products can be corrected",
                                    details={"reason": "product_not_active"})
        if _field_text(product, style_id, self.registry) != expected_old:
            raise ConflictError("the confirmed old parametros_usuario value does not match",
                                details={"field": FIELD_KEY, "reason": "value_conflict"})
        updated = _updated_product(product, style_id, self.registry, new_value)
        if updated == product:
            raise InvalidArgumentError("new value must change parametros_usuario",
                                       details={"field": FIELD_KEY, "reason": "unchanged"})
        mutation_id = "style-note-" + _sha(product_key + "\0" + style_id + "\0" + idempotency_key)[:32]
        revision_id = _sha(expected_revision_id + ":" + OPERATION + ":" + style_id + ":" + idempotency_key)
        context = replace(self.context, request_id=mutation_id, idempotency_key=idempotency_key)
        request = MutationRequest(mutation_id=mutation_id, operation=OPERATION,
            context=context, snapshot=self.snapshots.make_snapshot(updated, revision_id),
            revision_number=metadata.revision_number + 1,
            parent_revision_id=expected_revision_id, change_reason=reason,
            restored_from_revision_id=None)
        checker = StylePackNoteCorrectionPrecondition(products=self.products,
            snapshots=self.snapshots, registry=self.registry, product_key=product_key,
            style_id=style_id, expected_revision_id=expected_revision_id,
            expected_old=expected_old, new_value=new_value)
        result = self.executor_factory(checker).execute(request)
        return {"status": "completed", "product_key": product_key, "style_id": style_id,
                "revision_id": result.revision_id, "replayed": result.replayed,
                "fingerprint": fingerprint}


def _require_revision_storage_owner(revisions_root: str | Path, *, effective_uid: int | None = None) -> None:
    uid = os.geteuid() if effective_uid is None else effective_uid
    try:
        owner_uid = Path(revisions_root).stat().st_uid
    except OSError:
        raise ConfigurationError("the revision storage owner cannot be verified",
                                 details={"reason": "revision_storage_owner_unavailable"}) from None
    if uid != owner_uid:
        raise ConfigurationError("apply must run as the revision storage owner",
                                 details={"reason": "revision_storage_owner_required"})


def _build_application(*, require_write: bool = False) -> tuple[StylePackNoteCorrection, Any]:
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
    from commerce_ops.cli.bootstrap import SystemClock, open_runtime, resolve_config
    from commerce_ops.cli.intake_settings import load_intake_product_types
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
    from commerce_ops.infrastructure.paths import DataPaths

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    actor = authorization.principal_username()
    if os.geteuid() == 0:
        sudo_user = os.environ.get("SUDO_USER", "")
        if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", sudo_user):
            actor = sudo_user
    config = resolve_config()
    if require_write:
        _require_revision_storage_owner(DataPaths(config).revisions_root)
    runtime = open_runtime(config)
    products = ProductCoreRevisionAdapter(runtime.revision_files)

    def executor_factory(precondition_checker: Any) -> MutationExecutor:
        return MutationExecutor(write_lock=runtime.lock,
            maintenance_gate=runtime.maintenance_gate,
            journal_repository=runtime.journal_repository,
            intent_repository=runtime.mutation_unit_of_work,
            revision_metadata_repository=runtime.revision_metadata_repository,
            snapshot_repository=runtime.revision_files,
            unit_of_work=runtime.mutation_unit_of_work,
            precondition_checker=precondition_checker, clock=SystemClock())

    context = ExecutionContext(actor=actor, source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="style-pack-note-correction")
    return StylePackNoteCorrection(metadata=runtime.revision_metadata_repository,
        products=products, snapshots=products, registry=load_intake_product_types(),
        executor_factory=executor_factory, context=context), authorization


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="受控修正单个 Style 的 parametros_usuario 文本")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("preview", "apply"):
        item = sub.add_parser(command)
        item.add_argument("--product-key", required=True)
        item.add_argument("--style-id", required=True)
        item.add_argument("--expected-revision", required=True)
        item.add_argument("--expected-old", required=True)
        item.add_argument("--new-value", required=True)
        item.add_argument("--reason", required=True)
        item.add_argument("--idempotency-key", required=True)
        if command == "apply":
            item.add_argument("--confirm-fingerprint", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        app, authorization = _build_application(require_write=args.command == "apply")
        authorization.require_system_operator()
        common = dict(product_key=args.product_key, style_id=args.style_id,
            expected_revision_id=args.expected_revision, expected_old=args.expected_old,
            new_value=args.new_value, reason=args.reason, idempotency_key=args.idempotency_key)
        output = (app.preview(**common) if args.command == "preview" else
                  app.apply(**common, confirmed_fingerprint=args.confirm_fingerprint))
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:
        reason = getattr(exc, "details", {}).get("reason", "operation_failed")
        print(json.dumps({"error": reason}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
