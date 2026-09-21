"""统一迁移编排 —— 规范化业务快照抽取与逐项 compare（S7-02 M1）。

角色与边界：

- 从目标 SQLite（只读）与权威 Revision 文档抽取 **canonical 规范化业务快照**
  （§6.3）：**覆盖当前 schema（v16）全部业务事实表族**（product/SKU/mutation/
  migration 证据与 run 头、intake、gallery/hero/media mutation、inventory/cost、
  allocation/reconciliation、channel account/price/plan/listing/submission/job/
  observed snapshot、账号级渠道媒体上传记录（channel_media_uploads）、
  users/system_state），保留实体关系、业务值与确定性指纹；
  journal/intent/evidence 只保留确定性身份/指纹/状态面。排除面 = wall-clock/
  时间锚列（任何 ``*_at`` 与 created/updated/completed 等）与 BLOB payload 字节
  副本；审计事件整表不逐行进入，以确定性计数（audit_events 条数）纳入快照。
  同一输入的重复抽取字节一致。
- 逐表**冻结投影列清单与排序键**（本文件模块级常量）：跨目标字节比较的字段面
  以这里为准；新增/调整列清单属实现波次清单，须 Codex 审核。
- ``compare_snapshots`` 输出**逐项差异清单**（稳定 code + 表/键/字段身份，不
  回显业务值/正文/哈希对应内容）；零差异才 ``identical``。
- 本模块只读：不写目标、不读环境变量、不复制 product 转换/Mutation/Repository
  逻辑；JSON 文本列先严格解码为对象再经 canonical 序列化，避免依赖存储文本的
  字节形态。
"""

from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote

from commerce_ops.application.contracts import InvalidArgumentError, InvalidStateError
from commerce_ops.application.migration.product_v1.contracts import (
    canonical_json_bytes,
)

from .contracts import (
    KIND_BUSINESS_SNAPSHOT,
    MEDIA_MANIFEST_DOC_FILENAME,
    PRODUCT_DOC_FILENAME,
    REASON_REFERENCE_MISSING,
    REASON_UNKNOWN_TARGET_CONTENT,
    SCHEMA_VERSION,
    is_sha256_hex,
    sha256_hex,
)

# ---------------------------------------------------------------------------
# 冻结逐表投影（schema v16 全业务表族，§6.3「覆盖全部冻结业务事实表」）
#
# - 逐表覆盖 product/SKU/mutation/evidence、migration run 头、intake、
#   gallery/hero/media mutation、inventory/cost、allocation/reconciliation、
#   channel account/price/plan/listing/submission/job/observed snapshot、
#   账号级渠道媒体上传记录（channel_media_uploads）与
#   users/system_state 全部**业务事实表族**；行按主键升序、逐列 canonical
#   投影（跨目标字节可比）。
# - **排除面（两 run 合法不同的易变面）**：所有 wall-clock/时间锚列（任何
#   ``*_at`` 及 created/updated/completed 等）不进入投影；BLOB payload 字节副本
#   不入投影（保留其 sha256/结构列，正文面由 verify/引用检查兜底）；
#   audit_events 整表不逐行进入（其行含 occurred_at 与审计正文），只以确定性
#   计数参与快照 ``counts``；schema_migrations 台账由 verify 的 schema 校验
#   承担，不入快照。
# - JSON 文本列（``*_json``/canonical_document 等）先严格解码为结构再 canonical
#   编码，不依赖存储文本字节形态。新增/调整列清单属实现波次清单，须 Codex
#   审核。
# ---------------------------------------------------------------------------

_SNAPSHOT_TABLES: Final[tuple[dict[str, Any], ...]] = (
    {"table": "channel_accounts",
        "columns": ("channel_account_key", "channel", "display_name", "status", "credential_ref", "config_profile"),
        "json_columns": (),
        "order": ("channel_account_key",),
    },
    {"table": "channel_allocations",
        "columns": ("internal_sku", "channel_account_key", "confirmed_quantity", "unknown_exposure_quantity", "writer_type", "writer_id", "writer_state"),
        "json_columns": (),
        "order": ("internal_sku", "channel_account_key"),
    },
    {"table": "channel_jobs",
        "columns": ("job_id", "job_type", "submission_id", "created_by", "status", "note", "lease_owner"),
        "json_columns": (),
        "order": ("job_id",),
    },
    {"table": "channel_listing_members",
        "columns": ("channel_account_key", "listing_key", "member_key", "product_key", "variant_key", "internal_sku", "seller_sku", "external_variant_id"),
        "json_columns": (),
        "order": ("channel_account_key", "listing_key", "member_key"),
    },
    {"table": "channel_listings",
        "columns": ("channel_account_key", "listing_key", "channel", "listing_mode", "product_key", "source_revision_id", "created_from_plan_id", "created_by", "lifecycle_status", "external_listing_id", "supersedes_listing_key"),
        "json_columns": (),
        "order": ("channel_account_key", "listing_key"),
    },
    {"table": "channel_media_uploads",
        "columns": ("upload_id", "channel_account_key", "media_id", "sha256", "status", "external_picture_id", "failure_kind"),
        "json_columns": (),
        "order": ("upload_id",),
    },
    {"table": "channel_observed_snapshots",
        "columns": ("channel_account_key", "listing_key", "channel", "external_listing_id", "values_json"),
        "json_columns": ("values_json",),
        "order": ("channel_account_key", "listing_key"),
    },
    {"table": "channel_price_records",
        "columns": ("channel_account_key", "channel", "internal_sku", "price_record_seq", "amount", "currency", "set_by", "note"),
        "json_columns": (),
        "order": ("channel_account_key", "internal_sku", "price_record_seq"),
    },
    {"table": "hero_version_bindings",
        "columns": ("hero_version_id", "variant_id", "sort_order", "media_sha256"),
        "json_columns": (),
        "order": ("hero_version_id", "variant_id"),
    },
    {"table": "hero_versions",
        "columns": ("hero_version_id", "product_key", "version_name", "name_key", "source_mutation_id", "source_hero_mutation_id", "status", "created_by"),
        "json_columns": (),
        "order": ("hero_version_id",),
    },
    {"table": "intake_sessions",
        "columns": ("session_id", "version", "mutation_id"),
        "json_columns": (),
        "order": ("session_id",),
    },
    {"table": "inventory_balances",
        "columns": ("internal_sku", "on_hand", "revision"),
        "json_columns": (),
        "order": ("internal_sku",),
    },
    {"table": "inventory_movements",
        "columns": ("movement_id", "operation_id", "internal_sku", "movement_type", "quantity_delta", "resulting_balance", "reason", "actor_id", "idempotency_key", "reference_type", "reference_id"),
        "json_columns": (),
        "order": ("movement_id",),
    },
    {"table": "inventory_operations",
        "columns": ("operation_id", "kind", "idempotency_key", "request_fingerprint"),
        "json_columns": (),
        "order": ("operation_id",),
    },
    {"table": "listing_plan_members",
        "columns": ("plan_id", "snapshot_seq", "member_ordinal", "internal_sku", "variant_key", "price_clp", "publish_quantity", "units_per_sale", "seller_sku"),
        "json_columns": (),
        "order": ("plan_id", "snapshot_seq", "member_ordinal"),
    },
    {"table": "listing_plan_snapshots",
        "columns": ("plan_id", "snapshot_seq", "status", "stale", "stale_reasons_json", "content_json", "account_config_json", "hero_version_refs_json", "validation_json", "frozen_payload_sha256", "payload_schema_version", "confirmed_by", "canceled_reason", "canceled_by"),
        "json_columns": ("stale_reasons_json", "content_json", "account_config_json", "hero_version_refs_json", "validation_json"),
        "order": ("plan_id", "snapshot_seq"),
    },
    {"table": "listing_plans",
        "columns": ("plan_id", "channel", "channel_account_key", "product_key", "source_revision_id", "listing_mode", "adapter_version", "rules_version", "schema_version", "created_by"),
        "json_columns": (),
        "order": ("plan_id",),
    },
    {"table": "media_asset_facts",
        "columns": ("sha256", "image_format", "width", "height", "byte_size"),
        "json_columns": (),
        "order": ("sha256",),
    },
    {"table": "media_mutations",
        "columns": ("mutation_id", "operation", "action", "idempotency_key", "request_fingerprint", "actor", "source", "request_id", "triggered_by", "product_key", "object_id", "status", "needs_review_reason"),
        "json_columns": (),
        "order": ("mutation_id",),
    },
    {"table": "migration_product_evidence",
        "columns": ("run_id", "product_key", "source_sha256", "conversion_sha256", "mutation_id", "revision_id", "status", "needs_review_reason", "product_number", "product_sha256", "media_manifest_sha256", "sku_allocation_sha256"),
        "json_columns": (),
        "order": ("run_id", "product_key"),
    },
    {"table": "migration_run_intents",
        "columns": ("run_id", "source_inventory_sha256", "source_facts_sha256", "conversion_plan_sha256", "product_count", "status", "needs_review_reason"),
        "json_columns": (),
        "order": ("run_id",),
    },
    {"table": "mutation_intents",
        "columns": ("mutation_id", "operation", "actor", "source", "capabilities_json", "request_id", "idempotency_key", "triggered_by", "product_key", "revision_id", "revision_number", "parent_revision_id", "product_sha256", "media_manifest_sha256", "change_reason", "restored_from_revision_id"),
        "json_columns": ("capabilities_json",),
        "order": ("mutation_id",),
    },
    {"table": "mutation_journal",
        "columns": ("mutation_id", "operation", "status", "idempotency_key", "payload_ref", "needs_review_reason"),
        "json_columns": (),
        "order": ("mutation_id",),
    },
    {"table": "occupancy_change_history",
        "columns": ("change_id", "status", "operation_id", "internal_sku", "channel_account_key", "quantity_delta", "confirmed_after", "unknown_after", "request_fingerprint"),
        "json_columns": (),
        "order": ("change_id", "status"),
    },
    {"table": "product_apply_intents",
        "columns": ("mutation_id", "sku_request_json"),
        "json_columns": ("sku_request_json",),
        "order": ("mutation_id",),
    },
    {"table": "product_structure_intents",
        "columns": ("mutation_id", "sku_request_json"),
        "json_columns": ("sku_request_json",),
        "order": ("mutation_id",),
    },
    {"table": "product_gallery_assets",
        "columns": ("product_key", "sha256", "basename", "created_by"),
        "json_columns": (),
        "order": ("product_key", "sha256"),
    },
    {"table": "product_initial_hero_intents",
        "columns": ("mutation_id", "hero_intent_json"),
        "json_columns": ("hero_intent_json",),
        "order": ("mutation_id",),
    },
    {"table": "product_revisions",
        "columns": ("revision_id", "product_key", "revision_number", "parent_revision_id", "product_sha256", "media_manifest_sha256", "mutation_id", "changed_by", "change_reason", "restored_from_revision_id"),
        "json_columns": (),
        "order": ("revision_id",),
    },
    {"table": "purchase_cost_records",
        "columns": ("cost_record_id", "internal_sku", "amount", "currency", "recorded_by", "reason", "receipt_reference", "set_as_current"),
        "json_columns": (),
        "order": ("cost_record_id",),
    },
    {"table": "reallocation_plan_history",
        "columns": ("plan_id", "status", "step_index", "channel_account_key", "confirmed_after", "unknown_after", "request_fingerprint"),
        "json_columns": (),
        "order": ("plan_id", "status", "step_index"),
    },
    {"table": "reallocation_plan_steps",
        "columns": ("plan_id", "ordinal", "channel_account_key", "quantity_delta"),
        "json_columns": (),
        "order": ("plan_id", "ordinal"),
    },
    {"table": "reallocation_plans",
        "columns": ("plan_id", "operation_id", "internal_sku", "status", "step_index", "content_fingerprint"),
        "json_columns": (),
        "order": ("plan_id",),
    },
    {"table": "reconcile_evidence",
        "columns": ("reconcile_id", "internal_sku", "channel_account_key", "outcome", "reason", "actor_id", "reference_type", "reference_id", "request_fingerprint"),
        "json_columns": (),
        "order": ("reconcile_id",),
    },
    {"table": "sku_assignments",
        "columns": ("internal_sku", "product_id", "variant_id", "variant_key", "variant_legacy_key", "basis_json"),
        "json_columns": ("basis_json",),
        "order": ("internal_sku",),
    },
    {"table": "sku_counters",
        "columns": ("product_type_key", "last_product_number"),
        "json_columns": (),
        "order": ("product_type_key",),
    },
    {"table": "sku_product_allocations",
        "columns": ("product_id", "product_key", "product_type_key", "category_code", "product_number", "legacy_key"),
        "json_columns": (),
        "order": ("product_id",),
    },
    {"table": "submission_attempts",
        "columns": ("attempt_id", "submission_id", "sequence", "kind", "outcome", "exchange_json", "error_json", "uncertain_reason", "note"),
        "json_columns": ("exchange_json", "error_json"),
        "order": ("attempt_id",),
    },
    {"table": "submissions",
        "columns": ("submission_id", "channel", "channel_account_key", "operation", "listing_key", "plan_id", "source_revision_id", "payload_sha256", "payload_schema", "idempotency_key", "resubmits_submission_id", "created_by", "status", "blocked_reason", "needs_review_reason", "canceled_reason", "canceled_by"),
        "json_columns": (),
        "order": ("submission_id",),
    },
    {"table": "system_state",
        "columns": ("id", "mode", "updated_by", "reason"),
        "json_columns": (),
        "order": ("id",),
    },
    {"table": "users",
        "columns": ("username", "role", "enabled", "created_by", "updated_by"),
        "json_columns": (),
        "order": ("username",),
    },
)

#: 排除行投影、只以确定性计数参与字节比较的表（audit 事件为 wall-clock/正文面）。
_COUNT_ONLY_TABLES: Final[tuple[str, ...]] = ("audit_events",)

_JSON_ERROR: Final[str] = "non_finite_json_constant"


def _open_read_only(db_path: str) -> sqlite3.Connection:
    """只读打开（mode=ro；不创建文件）。打开/查询失败映射为稳定内部错误。"""
    try:
        conn = sqlite3.connect(
            f"file:{quote(os.fspath(db_path))}?mode=ro", uri=True, autocommit=True
        )
    except sqlite3.Error as exc:  # pragma: no cover - 防御
        raise InvalidStateError(
            "the target database cannot be opened read-only",
            details={"reason": "integrity_failure"},
        ) from exc
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:  # pragma: no cover - 防御
        conn.close()
        raise InvalidStateError(
            "the target database cannot be opened read-only",
            details={"reason": "integrity_failure"},
        )
    return conn


def _strict_json_value(text: object, *, field: str) -> Any:
    """严格 JSON 值解码（拒绝重复键与非有限常量；顶层可为任意 JSON 值）。

    只用于把 DB 中既存 canonical JSON 文本列投影为结构（随后重新 canonical
    编码）；非法文本 → ``reference_missing``（调用方按上下文映射）。JSON 文本
    列既有冻结语义可为 object（sku_request/basis）或 list（capabilities）。
    """
    import json as _json

    if not isinstance(text, str) or not text:
        raise InvalidArgumentError(
            "a stored JSON column is not decodable",
            details={"field": field, "reason": REASON_REFERENCE_MISSING},
        )

    def _reject_constant(constant: str) -> Any:
        raise ValueError(_JSON_ERROR)

    def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_key")
            result[key] = value
        return result

    try:
        decoded = _json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_reject_constant,
        )
    except (ValueError, TypeError) as exc:
        raise InvalidArgumentError(
            "a stored JSON column is not decodable",
            details={"field": field, "reason": REASON_REFERENCE_MISSING},
        ) from exc
    return decoded


def _row_value(spec: dict[str, Any], column: str, value: object) -> object:
    """行值 → JSON 安全标量（JSON 文本列先严格解码为对象再 canonical 编码）。"""
    if value is None:
        return None
    if column in spec["json_columns"]:
        return _strict_json_value(value, field=column)
    if isinstance(value, (str, int, float, bool)):
        if isinstance(value, float):
            # 规范数据库不应存 float；防御性拒绝非有限/尾数漂移面。
            import math

            if not math.isfinite(value):
                raise InvalidArgumentError(
                    "a stored row value is not finite",
                    details={"field": column, "reason": "non_finite"},
                )
        return value
    # 其它（如日期文本已作 str 处理；bytes 不存在）一律拒绝。
    raise InvalidArgumentError(
        "a stored row value is not JSON safe",
        details={"field": column, "reason": "invalid_type"},
    )


def _row_key(spec: dict[str, Any], row: dict[str, Any]) -> tuple[object, ...]:
    return tuple(row[column] for column in spec["order"])


# ---------------------------------------------------------------------------
# 权威 Revision 文档的媒体引用（只读结构走查；不实现 product-core 语义）
# ---------------------------------------------------------------------------


def _walk_product_media_refs(product_doc: dict[str, Any]) -> tuple[str, ...]:
    """从 canonical V2 product 文档提取变体详情图引用 sha（文档冻结结构走查）。

    只读取 ``styles[].variants[].detail_media_refs[].sha256``（形状非法即拒绝
    → reference_missing）；不实现任何 product-core 语义/校验。
    """
    found: list[str] = []
    styles = product_doc.get("styles")
    if styles is None:
        return ()
    if not isinstance(styles, list):
        raise InvalidStateError(
            "the product document shape is not decodable",
            details={"reason": REASON_REFERENCE_MISSING},
        )
    for style in styles:
        if not isinstance(style, dict):
            raise InvalidStateError(
                "the product document shape is not decodable",
                details={"reason": REASON_REFERENCE_MISSING},
            )
        variants = style.get("variants")
        if variants is None:
            continue
        if not isinstance(variants, list):
            raise InvalidStateError(
                "the product document shape is not decodable",
                details={"reason": REASON_REFERENCE_MISSING},
            )
        for variant in variants:
            if not isinstance(variant, dict):
                raise InvalidStateError(
                    "the product document shape is not decodable",
                    details={"reason": REASON_REFERENCE_MISSING},
                )
            refs = variant.get("detail_media_refs")
            if refs is None:
                continue
            if not isinstance(refs, list):
                raise InvalidStateError(
                    "the product document shape is not decodable",
                    details={"reason": REASON_REFERENCE_MISSING},
                )
            for ref in refs:
                if not isinstance(ref, dict):
                    raise InvalidStateError(
                        "the product document shape is not decodable",
                        details={"reason": REASON_REFERENCE_MISSING},
                    )
                sha = ref.get("sha256")
                if sha is not None and not is_sha256_hex(sha):
                    raise InvalidStateError(
                        "a product media reference is malformed",
                        details={"reason": REASON_REFERENCE_MISSING},
                    )
                if isinstance(sha, str):
                    found.append(sha)
    return tuple(sorted(set(found)))


def _decode_document_file(path: str) -> dict[str, Any]:
    import json as _json

    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        raise InvalidStateError(
            "an authoritative revision document is unreadable",
            details={"reason": REASON_REFERENCE_MISSING},
        )
    return _strict_json_value(raw.decode("utf-8"), field="revision_document")


def _media_manifest_blobs(manifest: dict[str, Any]) -> tuple[str, ...]:
    """media-manifest 的 blobs[].sha256（冻结结构；非法 → reference_missing）。"""
    blobs = manifest.get("blobs")
    if blobs is None:
        return ()
    if not isinstance(blobs, list):
        raise InvalidStateError(
            "the media manifest shape is not decodable",
            details={"reason": REASON_REFERENCE_MISSING},
        )
    found: list[str] = []
    for entry in blobs:
        if not isinstance(entry, dict):
            raise InvalidStateError(
                "the media manifest shape is not decodable",
                details={"reason": REASON_REFERENCE_MISSING},
            )
        sha = entry.get("sha256")
        if sha is not None and not is_sha256_hex(sha):
            raise InvalidStateError(
                "a media manifest blob reference is malformed",
                details={"reason": REASON_REFERENCE_MISSING},
            )
        if isinstance(sha, str):
            found.append(sha)
    return tuple(sorted(set(found)))


# ---------------------------------------------------------------------------
# 快照 DTO 与抽取
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BusinessSnapshot:
    """规范化业务快照（不可变；canonical 字节确定性）。"""

    payload: dict[str, Any]

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.payload)

    @property
    def sha256(self) -> str:
        return sha256_hex(self.canonical_bytes)

    def __repr__(self) -> str:
        return f"BusinessSnapshot(sha256={self.sha256})"


def extract_business_snapshot(target_data_root: str) -> BusinessSnapshot:
    """从目标数据根只读抽取规范化业务快照（§6.3；零写目标）。

    - DB 只读打开（mode=ro + query_only）；缺少 DB 或无法读取 → 稳定错误。
    - ``target_data_root`` 只用于定位 ``db/commerce-ops.sqlite3`` 与权威文档树；
      快照正文不含任何路径/时间值。
    """
    db_path = os.path.join(os.fspath(target_data_root), "db", "commerce-ops.sqlite3")
    tables: dict[str, list[dict[str, object]]] = {}
    counts: dict[str, int] = {}
    conn = _open_read_only(db_path)
    try:
        for spec in _SNAPSHOT_TABLES:
            table = spec["table"]
            select = ", ".join(spec["columns"])
            order = ", ".join(spec["order"])
            rows: list[dict[str, object]] = []
            cursor = conn.execute(
                f'SELECT {select} FROM "{table}" ORDER BY {order}'
            )
            for raw in cursor:
                row: dict[str, object] = {}
                for column, value in zip(spec["columns"], raw):
                    row[column] = _row_value(spec, column, value)
                rows.append(row)
            tables[table] = rows
        for table in _COUNT_ONLY_TABLES:
            row = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()
            counts[table] = int(row[0])
    except sqlite3.Error as exc:
        raise InvalidStateError(
            "the target database could not be read for the business snapshot",
            details={"reason": "integrity_failure"},
        ) from exc
    finally:
        conn.close()

    media_refs = _collect_media_references(os.fspath(target_data_root))
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND_BUSINESS_SNAPSHOT,
        "tables": tables,
        "media_references": [
            {"product_key": pk, "revision_id": rid, "blobs": list(blobs)}
            for (pk, rid), blobs in media_refs
        ],
        "counts": counts,
    }
    return BusinessSnapshot(payload=payload)


def _collect_media_references(
    target_data_root: str,
) -> list[tuple[tuple[str, str], tuple[str, ...]]]:
    """逐权威 Revision 读取文档引用（product.json 详情图 + media-manifest）。

    返回按 (product_key, revision_id) 升序的引用表；同时做文档形状 fail-closed。
    """
    revisions_root = os.path.join(target_data_root, "revisions")
    result: list[tuple[tuple[str, str], tuple[str, ...]]] = []
    if not os.path.isdir(revisions_root):
        raise InvalidStateError(
            "the target revisions tree is missing",
            details={"reason": REASON_REFERENCE_MISSING},
        )
    for product_name in sorted(os.listdir(revisions_root)):
        product_dir = os.path.join(revisions_root, product_name)
        if not stat.S_ISDIR(os.lstat(product_dir).st_mode):
            raise InvalidStateError(
                "the target revisions tree carries an unknown entry",
                details={"reason": REASON_UNKNOWN_TARGET_CONTENT},
            )
        for revision_name in sorted(os.listdir(product_dir)):
            revision_dir = os.path.join(product_dir, revision_name)
            if not stat.S_ISDIR(os.lstat(revision_dir).st_mode):
                raise InvalidStateError(
                    "the target revisions tree carries an unknown entry",
                    details={"reason": REASON_UNKNOWN_TARGET_CONTENT},
                )
            product_path = os.path.join(revision_dir, PRODUCT_DOC_FILENAME)
            manifest_path = os.path.join(revision_dir, MEDIA_MANIFEST_DOC_FILENAME)
            if not (os.path.isfile(product_path) and os.path.isfile(manifest_path)):
                raise InvalidStateError(
                    "an authoritative revision is incomplete",
                    details={"reason": REASON_REFERENCE_MISSING},
                )
            product_doc = _decode_document_file(product_path)
            manifest_doc = _decode_document_file(manifest_path)
            blobs = tuple(
                sorted(
                    set(_walk_product_media_refs(product_doc)) | set(_media_manifest_blobs(manifest_doc))
                )
            )
            result.append(((product_name, revision_name), blobs))
    result.sort(key=lambda item: item[0])
    return result


# ---------------------------------------------------------------------------
# 逐项 compare（差异清单；零差异才 identical）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SnapshotDifference:
    """单条确定性差异：code + 表/键/字段身份（不回显业务值/正文）。"""

    code: str
    table: str | None = None
    key: tuple[object, ...] = ()
    field: str | None = None

    def to_jsonable(self) -> dict[str, object]:
        payload: dict[str, object] = {"code": self.code}
        if self.table is not None:
            payload["table"] = self.table
        if self.key:
            payload["key"] = list(self.key)
        if self.field is not None:
            payload["field"] = self.field
        return payload

    def __repr__(self) -> str:
        return f"SnapshotDifference({self.code!r}, table={self.table!r}, key={self.key!r}, field={self.field!r})"


@dataclass(frozen=True, slots=True)
class SnapshotCompareResult:
    """快照比较结果：identical 仅在零差异时成立；差异逐项列出。"""

    identical: bool
    differences: tuple[SnapshotDifference, ...]

    def to_jsonable(self) -> dict[str, object]:
        return {
            "identical": self.identical,
            "difference_count": len(self.differences),
            "differences": [difference.to_jsonable() for difference in self.differences],
        }

    def __repr__(self) -> str:
        return (
            f"SnapshotCompareResult(identical={self.identical}, "
            f"differences={len(self.differences)})"
        )


def compare_snapshots(
    baseline: BusinessSnapshot, other: BusinessSnapshot
) -> SnapshotCompareResult:
    """逐项比较两份规范化业务快照（字节级零差异才 identical）。

    - 逐表按排序键对齐：仅一侧存在的行 → ``row_missing`` / ``row_extra``；
      同键行任一投影字段不同 → ``field_drift``（含表/键/字段身份，不含值）。
    - media_references 与 counts 逐项同规则比较。
    - 完全字节一致返回零差异 identical。
    """
    if baseline.canonical_bytes == other.canonical_bytes:
        return SnapshotCompareResult(identical=True, differences=())
    differences: list[SnapshotDifference] = []

    base_tables = baseline.payload["tables"]
    other_tables = other.payload["tables"]
    for table in sorted(set(base_tables) | set(other_tables)):
        if table not in base_tables:
            differences.append(SnapshotDifference(code="table_extra", table=table))
            continue
        if table not in other_tables:
            differences.append(SnapshotDifference(code="table_missing", table=table))
            continue
        _compare_rows(
            differences, table, base_tables[table], other_tables[table]
        )

    _compare_media_refs(differences, baseline.payload, other.payload)
    _compare_counts(differences, baseline.payload, other.payload)
    return SnapshotCompareResult(
        identical=not differences, differences=tuple(differences)
    )


def _compare_rows(
    differences: list[SnapshotDifference],
    table: str,
    base_rows: list[dict[str, object]],
    other_rows: list[dict[str, object]],
) -> None:
    spec = next(item for item in _SNAPSHOT_TABLES if item["table"] == table)
    base_keyed = {_row_key(spec, row): row for row in base_rows}
    other_keyed = {_row_key(spec, row): row for row in other_rows}
    for key in sorted(base_keyed):
        if key not in other_keyed:
            differences.append(
                SnapshotDifference(code="row_missing", table=table, key=list(key))
            )
    for key in sorted(other_keyed):
        if key not in base_keyed:
            differences.append(
                SnapshotDifference(code="row_extra", table=table, key=list(key))
            )
    for key in sorted(set(base_keyed) & set(other_keyed)):
        base_row = base_keyed[key]
        other_row = other_keyed[key]
        for column in spec["columns"]:
            if base_row[column] != other_row[column]:
                differences.append(
                    SnapshotDifference(
                        code="field_drift", table=table, key=list(key), field=column
                    )
                )


def _compare_media_refs(
    differences: list[SnapshotDifference],
    base: dict[str, Any],
    other: dict[str, Any],
) -> None:
    def _keyed(node: list[dict[str, Any]]) -> dict[tuple[str, str], tuple[str, ...]]:
        return {
            (str(entry["product_key"]), str(entry["revision_id"])): tuple(
                str(item) for item in entry["blobs"]
            )
            for entry in node
        }

    base_keyed = _keyed(base["media_references"])
    other_keyed = _keyed(other["media_references"])
    for key in sorted(base_keyed):
        if key not in other_keyed:
            differences.append(
                SnapshotDifference(
                    code="media_revision_missing", table="media_references", key=list(key)
                )
            )
    for key in sorted(other_keyed):
        if key not in base_keyed:
            differences.append(
                SnapshotDifference(
                    code="media_revision_extra", table="media_references", key=list(key)
                )
            )
    for key in sorted(set(base_keyed) & set(other_keyed)):
        if base_keyed[key] != other_keyed[key]:
            differences.append(
                SnapshotDifference(
                    code="media_blob_set_drift", table="media_references", key=list(key)
                )
            )


def _compare_counts(
    differences: list[SnapshotDifference],
    base: dict[str, Any],
    other: dict[str, Any],
) -> None:
    base_counts = base["counts"]
    other_counts = other["counts"]
    for key in sorted(set(base_counts) | set(other_counts)):
        if base_counts.get(key) != other_counts.get(key):
            differences.append(
                SnapshotDifference(code="count_drift", table="counts", key=(str(key),))
            )


__all__ = [
    "BusinessSnapshot",
    "SnapshotDifference",
    "SnapshotCompareResult",
    "extract_business_snapshot",
    "compare_snapshots",
]
