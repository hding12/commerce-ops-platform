"""将历史未分类商品修订为结构兼容的受控类型；保留既有 SKU 与商品事实。"""
from dataclasses import replace
from hashlib import sha256

import json

from commerce_ops.application.contracts import (
    Capability, ExecutionContext, InvalidStateError, PermissionDeniedError,
    ConflictError,
)
from commerce_ops.application.mutation.contracts import MutationRequest
from commerce_ops.application.intake.contracts import PENDING_PRODUCT_TYPE_KEY

OPERATION = "product.type.correct"
_SCHEMA_FIELDS = ("definition_schema_version", "fields", "dimension_policy",
                  "uniqueness", "copy_rules", "media_requirements")


def corrected_product(product, registry, target_key, target_version):
    """只允许未分类到等价 schema；非等价类型必须走完整人工修订。"""
    if product.product_type_key != PENDING_PRODUCT_TYPE_KEY or target_key == PENDING_PRODUCT_TYPE_KEY:
        raise InvalidStateError("only unclassified products can use this correction",
                                details={"reason": "type_correction_not_applicable"})
    source = registry.require(product.product_type_key, product.adapter_version)
    target = registry.require(target_key, target_version)
    if any(getattr(source, name) != getattr(target, name) for name in _SCHEMA_FIELDS):
        raise InvalidStateError("target type requires rebuilding product fields",
                                details={"reason": "type_schema_incompatible"})
    # 品类代码只影响新 SKU 分配；历史 SKU 是不变身份，不能在改类型时重新分配。
    return replace(product, product_type_key=target_key, adapter_version=target_version)


class TypeCorrectionPrecondition:
    """在 MutationExecutor 持锁提交时重查源修订与完整文档差异。"""
    def __init__(self, *, products, registry, snapshots):
        self.products = products
        self.registry = registry
        self.snapshots = snapshots

    def check(self, request, latest):
        if not isinstance(request, MutationRequest) or request.operation != OPERATION:
            raise InvalidStateError("unsupported type correction operation",
                                    details={"reason": "unsupported_operation"})
        if latest is None or latest.product_key != request.snapshot.product_key or \
                latest.revision_id != request.parent_revision_id or \
                latest.revision_number + 1 != request.revision_number:
            raise ConflictError("product revision changed before correction",
                                details={"reason": "revision_chain_mismatch"})
        original = self.products.get(latest.product_key, latest.revision_id)
        document = json.loads(request.snapshot.product_json)
        expected = corrected_product(original, self.registry,
                                     document.get("product_type_key"), document.get("adapter_version"))
        snapshot = self.snapshots.make_snapshot(expected, request.snapshot.revision_id)
        if snapshot != request.snapshot:
            raise InvalidStateError("type correction must preserve all product facts",
                                    details={"reason": "type_correction_content_drift"})


class ProductTypeCorrectionService:
    """显式预览生成正常 MutationRequest；执行器负责授权、门禁、审计与恢复。"""
    def __init__(self, *, metadata, products, registry, snapshots, executor):
        self.metadata = metadata
        self.products = products
        self.registry = registry
        self.snapshots = snapshots
        self.executor = executor

    def prepare(self, context, *, product_key, expected_revision_id,
                target_key, target_version, reason):
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product write capability is required",
                                        details={"reason": "product_write_required"})
        latest = self.metadata.latest(product_key)
        if latest is None or latest.revision_id != expected_revision_id:
            raise ConflictError("product revision changed before correction",
                                details={"reason": "revision_chain_mismatch"})
        original = self.products.get(product_key, latest.revision_id)
        updated = corrected_product(original, self.registry, target_key, target_version)
        identity = sha256((OPERATION + '\0' + product_key + '\0' + expected_revision_id +
                           '\0' + target_key + '\0' + target_version).encode()).hexdigest()
        snapshot = self.snapshots.make_snapshot(updated, 'type-' + identity)
        return MutationRequest(mutation_id='type-' + identity, operation=OPERATION,
            context=context, snapshot=snapshot, revision_number=latest.revision_number + 1,
            parent_revision_id=latest.revision_id, change_reason=reason,
            restored_from_revision_id=None)

    def apply(self, request):
        return self.executor.execute(request)
