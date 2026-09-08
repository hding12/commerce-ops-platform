"""统一迁移编排 —— 规范化业务快照抽取与逐项 compare（S7-02 M1）。

角色与边界：

- 从目标 SQLite（只读）与权威 Revision 文档抽取 **canonical 规范化业务快照**
  （§6.3）：保留实体关系、业务值与确定性指纹，排除 wall-clock/运行元数据
  （created_at/updated_at/completed_at/occurred_at 等时间列）与审计事件行；
  journal/intent/evidence 只保留确定性身份/指纹/状态面；审计等纯运行面替换为
  确定性计数（audit_events 条数）纳入快照。同一输入的重复抽取字节一致。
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
# 冻结逐表投影（表名 → 列 / JSON 文本列 / 排序键）
#
# 时间列（created_at/updated_at/completed_at/occurred_at）一律不进入投影；
# audit_events 整表不进入行投影（其行含 occurred_at 等 wall-clock 与审计正文），
# 只把条数纳入快照 ``counts``。migration_run_intents 的 run 头不逐行进入快照
# （其时间/状态面由 verify 读取并汇入报告），逐商品证据行保留确定性指纹面。
# ---------------------------------------------------------------------------

_SNAPSHOT_TABLES: Final[tuple[dict[str, Any], ...]] = (
    {
        "table": "product_revisions",
        "columns": (
            "revision_id",
            "product_key",
            "revision_number",
            "parent_revision_id",
            "product_sha256",
            "media_manifest_sha256",
            "mutation_id",
            "changed_by",
            "change_reason",
            "restored_from_revision_id",
        ),
        "json_columns": (),
        "order": ("product_key", "revision_number"),
    },
    {
        "table": "sku_counters",
        "columns": ("product_type_key", "last_product_number"),
        "json_columns": (),
        "order": ("product_type_key",),
    },
    {
        "table": "sku_product_allocations",
        "columns": (
            "product_id",
            "product_key",
            "product_type_key",
            "category_code",
            "product_number",
            "legacy_key",
        ),
        "json_columns": (),
        "order": ("product_key",),
    },
    {
        "table": "sku_assignments",
        "columns": (
            "internal_sku",
            "product_id",
            "variant_id",
            "variant_key",
            "variant_legacy_key",
            "basis_json",
        ),
        "json_columns": ("basis_json",),
        "order": ("internal_sku",),
    },
    {
        "table": "mutation_journal",
        "columns": (
            "mutation_id",
            "operation",
            "status",
            "idempotency_key",
            "payload_ref",
            "needs_review_reason",
        ),
        "json_columns": (),
        "order": ("mutation_id",),
    },
    {
        "table": "mutation_intents",
        "columns": (
            "mutation_id",
            "operation",
            "actor",
            "source",
            "capabilities_json",
            "request_id",
            "idempotency_key",
            "triggered_by",
            "product_key",
            "revision_id",
            "revision_number",
            "parent_revision_id",
            "product_sha256",
            "media_manifest_sha256",
            "change_reason",
            "restored_from_revision_id",
        ),
        "json_columns": ("capabilities_json",),
        "order": ("mutation_id",),
    },
    {
        "table": "product_apply_intents",
        "columns": ("mutation_id", "sku_request_json"),
        "json_columns": ("sku_request_json",),
        "order": ("mutation_id",),
    },
    {
        "table": "migration_product_evidence",
        "columns": (
            "run_id",
            "product_key",
            "source_sha256",
            "conversion_sha256",
            "mutation_id",
            "revision_id",
            "status",
            "needs_review_reason",
            "product_number",
            "product_sha256",
            "media_manifest_sha256",
            "sku_allocation_sha256",
        ),
        "json_columns": (),
        "order": ("run_id", "product_key"),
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
