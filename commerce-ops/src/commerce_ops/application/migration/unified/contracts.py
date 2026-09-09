"""统一迁移编排 —— 纯合同层（S7-02 M1：无 IO / 无 CLI / 无基础设施依赖）。

角色与边界：

- 本模块只承载 S7-02 §6/§8 的**确定性编排合同**：稳定 reason token、schema
  版本、``MappingDocument``（结构化映射值对象，与
  ``product_v1.apply_service.OfflineMigrationRequest`` 的转换解释表完全同型，
  构造校验**委托既有冻结校验**而不复制领域规则）与映射 canonical 字节工具。
- canonical 序列化统一复用 ``product_v1.contracts.canonical_json_bytes``
  （§8.1：UTF-8、键递归排序、紧凑、拒绝 NaN/Infinity）。任何 sha256 都是
  64 位小写 hex。
- 本模块零 IO、不读取环境变量、不触碰正式运行态；公开错误沿用既有
  ``CommerceOpsError`` 机器值，reason 使用冻结 token（§7.3），不新增 ErrorCode。
- 新增导出须 Codex 审核（与子包惯例一致）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Final, Mapping

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    Source,
)
from commerce_ops.application.migration.product_v1 import MigrationRunMode
from commerce_ops.application.migration.product_v1.apply_service import (
    OfflineMigrationRequest,
)
from commerce_ops.application.migration.product_v1.contracts import (
    SourceProductSnapshot,
    canonical_json_bytes,
    parse_product_json_document,
)

# ---------------------------------------------------------------------------
# 稳定 schema 版本（报告/快照/verify 共用 schema_version 1）
# ---------------------------------------------------------------------------

SCHEMA_VERSION: Final[int] = 1
KIND_MIGRATION_REPORT: Final[str] = "commerce-ops-migration-report"
KIND_MIGRATION_DRY_RUN: Final[str] = "commerce-ops-migration-dry-run"
KIND_TARGET_VERIFY: Final[str] = "commerce-ops-migration-verify"
KIND_BUSINESS_SNAPSHOT: Final[str] = "commerce-ops-normalized-business-snapshot"

# ---------------------------------------------------------------------------
# 稳定 reason token（§7.3 冻结词表；不新增 ErrorCode，只作 details.reason）
# ---------------------------------------------------------------------------

REASON_SOURCE_HASH_CHANGED: Final[str] = "source_hash_changed"
REASON_PLAN_HASH_MISMATCH: Final[str] = "plan_hash_mismatch"
REASON_UNEXPLAINED_DIFFERENCE: Final[str] = "unexplained_difference"
REASON_COMPARE_NOT_CLEAN: Final[str] = "compare_not_clean"
REASON_ALREADY_MIGRATED: Final[str] = "already_migrated"

REASON_INTEGRITY_FAILURE: Final[str] = "integrity_failure"
REASON_FOREIGN_KEY_VIOLATION: Final[str] = "foreign_key_violation"
REASON_SCHEMA_MISMATCH: Final[str] = "schema_mismatch"
REASON_SCHEMA_CHECKSUM_DRIFT: Final[str] = "schema_checksum_drift"
REASON_MISSING_BLOB: Final[str] = "missing_blob"
REASON_UNREFERENCED_BLOB: Final[str] = "unreferenced_blob"
REASON_REFERENCE_MISSING: Final[str] = "reference_missing"
REASON_UNKNOWN_TARGET_CONTENT: Final[str] = "unknown_target_content"
REASON_INVALID_STATE: Final[str] = "unexplained_difference"

#: 映射 media_metadata 声明了整棵源树中不存在的媒体（编排入口整体 fail-closed；
#: 与 product_v1 单商品转换的 ``media_evidence_unknown_file`` 分层：本 token 是
#: 统一编排对「真正未知项」的整体拒绝，而不是逐商品 blocked issue）。
REASON_MEDIA_METADATA_OUT_OF_TREE: Final[str] = "media_metadata_out_of_tree"

#: 映射 field_rules / supplementary_rules 声明了整棵源树任一商品 attributes 都
#: 不存在的旧属性 legacy_key（编排入口整体 fail-closed；与 product_v1 单商品
#: 转换的 ``attribute_value_missing`` 分层：本 token 是统一编排对「真正未知规
#: 则」的整体拒绝，而不是逐商品 blocked issue）。
REASON_ATTRIBUTE_RULE_OUT_OF_TREE: Final[str] = "attribute_rule_out_of_tree"

# 目标数据根受管布局（与 ``infrastructure/paths.py`` 冻结布局一致；本层只读
# 复用这些字符串常量，不自行创建/写入任何目录）。
ROOT_DIR_DB: Final[str] = "db"
ROOT_DIR_REVISIONS: Final[str] = "revisions"
ROOT_DIR_MEDIA_BLOBS: Final[str] = "media-blobs"
ROOT_DIR_STAGING: Final[str] = "staging"
STAGING_DIR_REVISIONS: Final[str] = "revisions"
STAGING_DIR_INTAKE: Final[str] = "intake"
DB_FILENAME: Final[str] = "commerce-ops.sqlite3"
DB_LOCK_SUFFIX: Final[str] = ".lock"
PRODUCT_DOC_FILENAME: Final[str] = "product.json"
MEDIA_MANIFEST_DOC_FILENAME: Final[str] = "media-manifest.json"
REVISION_DOC_FILENAMES: Final[frozenset[str]] = frozenset(
    {PRODUCT_DOC_FILENAME, MEDIA_MANIFEST_DOC_FILENAME}
)
#: db 目录内允许的已知条目：权威 DB 文件 + 全局写锁留下的锁文件（受管、无业务
#: 内容；与既有 ``GlobalWriteLock`` 语义一致）。其余条目一律未知。
DB_DIR_ALLOWED: Final[frozenset[str]] = frozenset(
    {DB_FILENAME, DB_FILENAME + DB_LOCK_SUFFIX}
)
#: staging 顶层允许的受管子目录（空桶；内容/符号链接一律 fail-closed）。
STAGING_ALLOWED_CHILDREN: Final[frozenset[str]] = frozenset(
    {STAGING_DIR_REVISIONS, STAGING_DIR_INTAKE}
)

_SHA256_HEX: Final[str] = "0123456789abcdef"


def is_sha256_hex(value: object) -> bool:
    """64 位小写 hex 判定（词法；零 IO）。"""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _SHA256_HEX for ch in value)
    )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# MappingDocument（结构化「显式（脱敏）映射」值对象）
# ---------------------------------------------------------------------------

_MAPPING_VALIDATION_ACTOR: Final[str] = "system:unified-mapping-validation"
_MAPPING_VALIDATION_KEY: Final[str] = "chal-azul-000"


def _validation_context() -> ExecutionContext:
    """构造 MappingDocument 校验骨架用的最小合法上下文（零 IO）。"""
    return ExecutionContext(actor=_MAPPING_VALIDATION_ACTOR, source=Source.CLI)


@dataclass(frozen=True, slots=True, init=False)
class MappingDocument:
    """一次整树迁移的显式解释表（不可变；与 ``OfflineMigrationRequest`` 同型）。

    字段与 ``OfflineMigrationRequest`` 的转换配置字段**逐项同型同语义**（整树
    共享：产品类型/状态/维度/Style 代码/字段规则/补充规则/媒体元数据/名称键）。
    构造校验直接委托 ``OfflineMigrationRequest`` 的冻结校验路径（用确定性子
    占位上下文/路径/键构造一次骨架请求，只复用其词法与重复键拒绝逻辑，零 IO，
    不复制任何领域校验代码）。

    本 DTO 不包含源/目标路径与运行身份（路径与上下文属于具体 apply 请求），
    因此可以作为「映射文件」的确定性身份：``to_canonical_bytes()`` 的字节即
    §8.3 ``mapping_file_sha256`` 的输入（排序、紧凑、稳定，与输入构造顺序
    无关）。
    """

    product_type_mappings: tuple[Any, ...]
    status_mappings: tuple[Any, ...]
    dimension_mappings: tuple[Any, ...]
    style_code_mappings: tuple[Any, ...]
    field_rules: tuple[Any, ...]
    supplementary_rules: tuple[Any, ...]
    media_metadata: tuple[Any, ...]
    name_localized_key: str

    def __init__(
        self,
        *,
        product_type_mappings: Any = (),
        status_mappings: Any = (),
        dimension_mappings: Any = (),
        style_code_mappings: Any = (),
        field_rules: Any = (),
        supplementary_rules: Any = (),
        media_metadata: Any = (),
        name_localized_key: str = "title",
    ) -> None:
        # 委托既有冻结校验：任何类型/重复键/名称问题都在这里以既有错误形状拒绝。
        OfflineMigrationRequest(
            context=_validation_context(),
            source_products_root="/",
            target_data_root="/",
            product_keys=(_MAPPING_VALIDATION_KEY,),
            mode=MigrationRunMode.APPLY,
            product_type_mappings=product_type_mappings,
            status_mappings=status_mappings,
            dimension_mappings=dimension_mappings,
            style_code_mappings=style_code_mappings,
            field_rules=field_rules,
            supplementary_rules=supplementary_rules,
            media_metadata=media_metadata,
            name_localized_key=name_localized_key,
        )
        object.__setattr__(self, "product_type_mappings", tuple(product_type_mappings))
        object.__setattr__(self, "status_mappings", tuple(status_mappings))
        object.__setattr__(self, "dimension_mappings", tuple(dimension_mappings))
        object.__setattr__(self, "style_code_mappings", tuple(style_code_mappings))
        object.__setattr__(self, "field_rules", tuple(field_rules))
        object.__setattr__(self, "supplementary_rules", tuple(supplementary_rules))
        object.__setattr__(self, "media_metadata", tuple(media_metadata))
        if not isinstance(name_localized_key, str):
            raise InvalidArgumentError(
                "name_localized_key must be a string",
                details={"field": "name_localized_key", "reason": "invalid_type"},
            )
        object.__setattr__(self, "name_localized_key", name_localized_key)

    def conversion_config(self) -> dict[str, object]:
        """→ ``OfflineMigrationRequest`` 共用的整树解释表（逐商品 ``ConversionRequest``
        使用 ``conversion_config_for_snapshot`` 把作用域收敛到当前商品）。"""
        return {
            "product_type_mappings": self.product_type_mappings,
            "status_mappings": self.status_mappings,
            "dimension_mappings": self.dimension_mappings,
            "style_code_mappings": self.style_code_mappings,
            "field_rules": self.field_rules,
            "supplementary_rules": self.supplementary_rules,
            "media_metadata": self.media_metadata,
            "name_localized_key": self.name_localized_key,
        }

    def field_rules_for_snapshot(self, snapshot: SourceProductSnapshot) -> tuple[Any, ...]:
        """当前商品 snapshot 的 field 规则子集（确定性、零 IO）。

        只保留 ``product.json attributes`` 中确实存在（按 legacy_key 判定）的
        field 规则，按 canonical 投影字节升序返回——``ConversionRequest`` 只接收
        它自己 attributes 内存在的规则，不会把其他商品的规则误判为
        ``attribute_value_missing``。映射中不在**任何**源商品 attributes 内的真正
        未知规则不在此处吞掉：由编排入口的 ``require_attribute_rules_in_tree``
        整体 fail-closed。
        """
        wanted = _snapshot_legacy_attribute_keys(snapshot)
        selected = [rule for rule in self.field_rules if rule.legacy_key in wanted]
        return _sorted_attribute_rules(selected, _field_rule_jsonable)

    def supplementary_rules_for_snapshot(
        self, snapshot: SourceProductSnapshot
    ) -> tuple[Any, ...]:
        """当前商品 snapshot 的 supplementary 规则子集（确定性、零 IO）。

        语义与 ``field_rules_for_snapshot`` 相同：只保留当前商品 attributes 内确实
        存在 legacy_key 的规则，按 canonical 投影字节升序返回；真正未知规则由编排
        入口 ``require_attribute_rules_in_tree`` 整体 fail-closed。
        """
        wanted = _snapshot_legacy_attribute_keys(snapshot)
        selected = [
            rule for rule in self.supplementary_rules if rule.legacy_key in wanted
        ]
        return _sorted_attribute_rules(selected, _supplementary_rule_jsonable)

    def media_metadata_for_snapshot(self, snapshot: SourceProductSnapshot) -> tuple[Any, ...]:
        """当前商品 snapshot 的媒体元数据子集（确定性、零 IO）。

        只保留 ``media_entries`` 中确实存在（按 sha256 判定）的媒体元数据，
        按 sha256 升序返回——``ConversionRequest`` 只接收它自己 snapshot 内
        的 SHA，不会把其他商品媒体误判为 ``media_evidence_unknown_file``。
        映射中不在**任何**源 snapshot 内的真正未知项不在此处吞掉：由编排入口
        的 ``require_media_metadata_in_tree`` 整体 fail-closed。
        """
        wanted = _snapshot_media_sha256s(snapshot)
        selected = [fact for fact in self.media_metadata if fact.sha256 in wanted]
        return tuple(sorted(selected, key=lambda fact: fact.sha256))

    def conversion_config_for_snapshot(self, snapshot: SourceProductSnapshot) -> dict[str, object]:
        """同 ``conversion_config()``，但 ``field_rules`` / ``supplementary_rules``
        确定性收敛到当前商品 product.json attributes 已存在 legacy_key 的子集，
        ``media_metadata`` 收敛到当前商品 snapshot 媒体（供每个商品的
        ``ConversionRequest``；其余解释表整树共享）。"""
        config = self.conversion_config()
        config["field_rules"] = self.field_rules_for_snapshot(snapshot)
        config["supplementary_rules"] = self.supplementary_rules_for_snapshot(snapshot)
        config["media_metadata"] = self.media_metadata_for_snapshot(snapshot)
        return config

    def to_jsonable(self) -> dict[str, object]:
        return mapping_document_jsonable(self)

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())

    def __repr__(self) -> str:
        return (
            "MappingDocument("
            f"product_type_mappings={len(self.product_type_mappings)}, "
            f"status_mappings={len(self.status_mappings)}, "
            f"dimension_mappings={len(self.dimension_mappings)}, "
            f"style_code_mappings={len(self.style_code_mappings)}, "
            f"field_rules={len(self.field_rules)}, "
            f"supplementary_rules={len(self.supplementary_rules)}, "
            f"media_metadata={len(self.media_metadata)}, "
            f"name_localized_key={self.name_localized_key!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, MappingDocument):
            return NotImplemented
        return self.to_canonical_bytes() == other.to_canonical_bytes()

    def __hash__(self) -> int:
        return hash(self.to_canonical_bytes())


def _snapshot_media_sha256s(snapshot: SourceProductSnapshot) -> frozenset[str]:
    """SourceProductSnapshot → 其 media_entries 的 sha256 集合（词法；零 IO）。

    快照类型与条目/哈希规范性由 product_v1 冻结合同保证（media_entries 严格
    按 relative_path 升序、无重复、sha256 小写 64 位 hex）；本函数不做 IO，
    也不复制领域校验。
    """
    if not isinstance(snapshot, SourceProductSnapshot):
        raise InvalidArgumentError(
            "media scope selection requires a SourceProductSnapshot",
            details={"field": "snapshot", "reason": "invalid_type"},
        )
    return frozenset(entry.sha256 for entry in snapshot.media_entries)


def _snapshot_legacy_attribute_keys(snapshot: SourceProductSnapshot) -> frozenset[str]:
    """SourceProductSnapshot → 其 product.json attributes 的旧属性键集合（零 IO）。

    复用 product_v1 冻结的严格 JSON 合同 ``parse_product_json_document`` 解析
    快照原始字节（快照构造期已保证严格通过，本层不自行宽松解析、不回显正文）；
    ``attributes`` 缺失或非 mapping 时返回空集（形态问题由 product_v1 转换以
    既有 issue 呈现，作用域选择不吞掉、也不越权替转换下结论）。
    """
    if not isinstance(snapshot, SourceProductSnapshot):
        raise InvalidArgumentError(
            "attribute rule scope selection requires a SourceProductSnapshot",
            details={"field": "snapshot", "reason": "invalid_type"},
        )
    parsed, _code = parse_product_json_document(snapshot.product_json)
    if parsed is None:
        return frozenset()
    raw_attributes = parsed.get("attributes")
    if isinstance(raw_attributes, Mapping):
        return frozenset(raw_attributes)
    return frozenset()


def require_media_metadata_in_tree(
    mapping: MappingDocument, snapshots: object
) -> None:
    """统一编排入口整体 fail-closed（零 IO）。

    ``mapping.media_metadata`` 的每个声明 sha 都必须存在于给定源快照集合
    （整棵源树的媒体，按每个商品的 ``media_entries`` 求并）内；任何真正未知项
    （映射声明了源树不存在的媒体）都让整个编排入口稳定拒绝，绝不静默吞掉——
    否则逐商品筛选会把这些项从每个 ``ConversionRequest`` 里无声丢弃。
    """
    union: set[str] = set()
    for snapshot in snapshots:
        if not isinstance(snapshot, SourceProductSnapshot):
            raise InvalidArgumentError(
                "media scope validation requires source product snapshots",
                details={"field": "snapshots", "reason": "invalid_type"},
            )
        union |= _snapshot_media_sha256s(snapshot)
    unknown = sorted(
        fact for fact in mapping.media_metadata if fact.sha256 not in union
    )
    if unknown:
        raise InvalidArgumentError(
            "media metadata declares a media file absent from the ready source products",
            details={
                "field": "media_metadata",
                "reason": REASON_MEDIA_METADATA_OUT_OF_TREE,
                "count": len(unknown),
            },
        )


def require_attribute_rules_in_tree(
    mapping: MappingDocument, snapshots: object
) -> None:
    """统一编排入口整体 fail-closed（零 IO）。

    ``mapping.field_rules`` / ``mapping.supplementary_rules`` 的每个声明 legacy_key
    都必须存在于给定源快照集合（整棵源树的 product.json attributes 键，按每个
    商品的 attributes 求并）内；声明源树不存在的旧属性规则（映射规则对整棵树都
    无意义）让整个编排入口稳定拒绝，绝不静默吞掉——否则逐商品筛选会把这些规则
    从每个 ``ConversionRequest`` 里无声丢弃。field 规则先校验、supplementary 规则
    后校验（顺序确定；details 只带稳定字段名/count，不回显键、路径或正文）。
    """
    union: set[str] = set()
    for snapshot in snapshots:
        if not isinstance(snapshot, SourceProductSnapshot):
            raise InvalidArgumentError(
                "attribute rule scope validation requires source product snapshots",
                details={"field": "snapshots", "reason": "invalid_type"},
            )
        union |= _snapshot_legacy_attribute_keys(snapshot)
    unknown_field = [
        rule for rule in mapping.field_rules if rule.legacy_key not in union
    ]
    if unknown_field:
        raise InvalidArgumentError(
            "field rules declare a legacy attribute absent from the ready source products",
            details={
                "field": "field_rules",
                "reason": REASON_ATTRIBUTE_RULE_OUT_OF_TREE,
                "count": len(unknown_field),
            },
        )
    unknown_supplementary = [
        rule
        for rule in mapping.supplementary_rules
        if rule.legacy_key not in union
    ]
    if unknown_supplementary:
        raise InvalidArgumentError(
            "supplementary rules declare a legacy attribute absent from the ready source products",
            details={
                "field": "supplementary_rules",
                "reason": REASON_ATTRIBUTE_RULE_OUT_OF_TREE,
                "count": len(unknown_supplementary),
            },
        )


def _plain_field(value: Any) -> object:
    """把单个映射字段值投影为 JSON 安全标量。

    枚举（DimensionKey/ProductStatus/FieldScope 等）与 core 值对象（如
    ``FormalText``）统一取其公开 ``value``（存在时），其余原样返回（字符串/
    整数/bool/None 都是 JSON 安全标量）。
    """
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    candidate = getattr(value, "value", None)
    if isinstance(candidate, (str, int, bool)) or candidate is None:
        return candidate
    raise InvalidArgumentError(
        "mapping field value cannot be serialized deterministically",
        details={"field": "mapping", "reason": "invalid_type"},
    )


def _definition_jsonable(definition: Any) -> dict[str, object]:
    """ProductTypeDefinition → canonical dict（复用 product-core 公开序列化器）。"""
    from core.product_types.serialization import definition_to_dict

    value = definition_to_dict(definition)
    if not isinstance(value, dict):
        raise InvalidArgumentError(
            "product type definition serialization failed",
            details={"field": "definition", "reason": "invalid_shape"},
        )
    return value


def _product_type_mapping_jsonable(item: Any) -> dict[str, object]:
    return {
        "legacy_product_type": _plain_field(item.legacy_product_type),
        "definition": _definition_jsonable(item.definition),
    }


def _status_mapping_jsonable(item: Any) -> dict[str, object]:
    return {
        "legacy_status": _plain_field(item.legacy_status),
        "product_status": _plain_field(item.product_status),
    }


def _dimension_mapping_jsonable(item: Any) -> dict[str, object]:
    return {
        "legacy_label": _plain_field(item.legacy_label),
        "dimension": _plain_field(item.dimension),
        "fact": _plain_field(item.fact),
        "code": _plain_field(item.code),
    }


def _style_code_mapping_jsonable(item: Any) -> dict[str, object]:
    return {
        "style_key": _plain_field(item.style_key),
        "code": _plain_field(item.code),
    }


def _field_rule_jsonable(item: Any) -> dict[str, object]:
    return {
        "legacy_key": _plain_field(item.legacy_key),
        "field_key": _plain_field(item.field_key),
        "scope": _plain_field(item.scope),
        "owner": _plain_field(item.owner),
        "unwrap_value": _plain_field(item.unwrap_value),
        "unit_code": _plain_field(item.unit_code),
        "identifier_scheme": _plain_field(item.identifier_scheme),
    }


def _supplementary_rule_jsonable(item: Any) -> dict[str, object]:
    name = _plain_field(item.name_es)
    return {
        "legacy_key": _plain_field(item.legacy_key),
        "key": _plain_field(item.key),
        "name_es": name,
        "value_unwrap": _plain_field(item.value_unwrap),
        "explanation_zh": _plain_field(item.explanation_zh),
        "source": _plain_field(item.source),
        "confidence": _plain_field(item.confidence),
    }


def _media_metadata_jsonable(item: Any) -> dict[str, object]:
    return {
        "sha256": _plain_field(item.sha256),
        "image_format": _plain_field(item.image_format),
        "width": _plain_field(item.width),
        "height": _plain_field(item.height),
        "decode_failed": _plain_field(item.decode_failed),
    }


def _sorted_jsonable_list(items: tuple[Any, ...], jsonable_of: Any) -> list[object]:
    """列表投影后按 canonical 字节稳定排序（输入顺序无关；总序确定）。"""
    projected = [jsonable_of(item) for item in items]
    return sorted(projected, key=lambda node: canonical_json_bytes(node))


def _sorted_attribute_rules(items: list[Any], jsonable_of: Any) -> tuple[Any, ...]:
    """field/supplementary 规则子集按 canonical 投影字节稳定排序。

    与 ``_sorted_jsonable_list``（整树映射身份的 canonical 排序）同序——逐商品
    子集排序 = 整树 canonical 顺序在该子集上的投影，输入构造顺序无关、总序确定
    （legacy_key 相同但定义不同的病态规则也落到其余字段的字节总序，不依赖输入
    顺序）。
    """
    return tuple(
        sorted(items, key=lambda rule: canonical_json_bytes(jsonable_of(rule)))
    )


def mapping_document_jsonable(document: MappingDocument) -> dict[str, object]:
    """映射文档 → canonical dict（§8.3 mapping_file_sha256 的输入结构）。

    投影为稳定身份面：逐类型 JSON 安全标量 + 列表 canonical 排序。**不复制**
    product_v1 转换/校验逻辑，只做结构化映射的确定性序列化。
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "product_type_mappings": _sorted_jsonable_list(
            document.product_type_mappings, _product_type_mapping_jsonable
        ),
        "status_mappings": _sorted_jsonable_list(
            document.status_mappings, _status_mapping_jsonable
        ),
        "dimension_mappings": _sorted_jsonable_list(
            document.dimension_mappings, _dimension_mapping_jsonable
        ),
        "style_code_mappings": _sorted_jsonable_list(
            document.style_code_mappings, _style_code_mapping_jsonable
        ),
        "field_rules": _sorted_jsonable_list(document.field_rules, _field_rule_jsonable),
        "supplementary_rules": _sorted_jsonable_list(
            document.supplementary_rules, _supplementary_rule_jsonable
        ),
        "media_metadata": _sorted_jsonable_list(
            document.media_metadata, _media_metadata_jsonable
        ),
        "name_localized_key": document.name_localized_key,
    }


def mapping_sha256(document: MappingDocument) -> str:
    """映射文档确定性指纹（= 报告 §8.3 的 mapping_file_sha256 输入）。"""
    return sha256_hex(document.to_canonical_bytes())


__all__ = [
    "SCHEMA_VERSION",
    "KIND_MIGRATION_REPORT",
    "KIND_MIGRATION_DRY_RUN",
    "KIND_TARGET_VERIFY",
    "KIND_BUSINESS_SNAPSHOT",
    "REASON_SOURCE_HASH_CHANGED",
    "REASON_PLAN_HASH_MISMATCH",
    "REASON_UNEXPLAINED_DIFFERENCE",
    "REASON_COMPARE_NOT_CLEAN",
    "REASON_ALREADY_MIGRATED",
    "REASON_INTEGRITY_FAILURE",
    "REASON_FOREIGN_KEY_VIOLATION",
    "REASON_SCHEMA_MISMATCH",
    "REASON_SCHEMA_CHECKSUM_DRIFT",
    "REASON_MISSING_BLOB",
    "REASON_UNREFERENCED_BLOB",
    "REASON_REFERENCE_MISSING",
    "REASON_UNKNOWN_TARGET_CONTENT",
    "REASON_MEDIA_METADATA_OUT_OF_TREE",
    "REASON_ATTRIBUTE_RULE_OUT_OF_TREE",
    "ROOT_DIR_DB",
    "ROOT_DIR_REVISIONS",
    "ROOT_DIR_MEDIA_BLOBS",
    "ROOT_DIR_STAGING",
    "STAGING_DIR_REVISIONS",
    "STAGING_DIR_INTAKE",
    "DB_FILENAME",
    "DB_LOCK_SUFFIX",
    "PRODUCT_DOC_FILENAME",
    "MEDIA_MANIFEST_DOC_FILENAME",
    "REVISION_DOC_FILENAMES",
    "DB_DIR_ALLOWED",
    "STAGING_ALLOWED_CHILDREN",
    "is_sha256_hex",
    "sha256_hex",
    "MappingDocument",
    "mapping_document_jsonable",
    "mapping_sha256",
    "require_media_metadata_in_tree",
    "require_attribute_rules_in_tree",
]
