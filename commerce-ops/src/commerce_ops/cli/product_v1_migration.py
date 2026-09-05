"""commerce_ops.cli.product_v1_migration —— S2-04C4 非破坏迁移 dry-run CLI。

命令固定：:

    python -m commerce_ops.cli.product_v1_migration dry-run \
        --source-products-root <旧 products 根> \
        --target-data-root <空/不存在目标根> \
        --mapping-file <显式脱敏映射 JSON>

行为合同（只读；零写入、零 Apply、零 enable-writes）：

- 三个路径全部由用户显式提供；**不读取** ``COMMERCE_OPS_DATA_ROOT`` /
  ``COMMERCE_OPS_SECRETS_ROOT``，不自动发现 ``workspace/`` 或任何正式路径。
- source/target 的路径、符号链接、嵌套与目标非空校验完全复用
  ``MigrationRequest`` + ``run_inventory(MigrationRunMode.DRY_RUN)`` 的既有
  fail-closed 语义；本 CLI 与调用链不创建/修改 source、target、SQLite、Revision、
  Blob、evidence 或运行模式。
- 映射 JSON 顶层固定 ``schema_version``（==1）与 ``products`` 对象；每个 READY
  product_key 必须恰有一个配置，且不得出现额外 product_key。每商品配置支持
  ``product_type_mappings`` / ``status_mappings`` / ``dimension_mappings`` /
  ``style_code_mappings`` / ``field_rules`` / ``supplementary_rules`` /
  ``media_metadata`` / ``name_localized_key``，并把每个 READY 快照严格构造成既有
  frozen ``ConversionRequest`` DTO；``definition`` 一律经 product-core
  ``definition_from_dict`` 严格解析。
- 映射文件只读打开并拒绝符号链接、非普通文件、过大文件、非 UTF-8、任意层级重复
  JSON key、NaN/Infinity/-Infinity、尾随内容与错误 schema；公开错误绝不回显映射
  路径、文件正文、异常 repr 或秘密样式字段。
- 执行顺序固定：``run_inventory(DRY_RUN)`` →（校验映射 key 集合 == READY 集合）→
  按 product_key 升序把 READY 快照喂给 ``convert_product``；全部转换完成后、生成
  报告前，用 ``source_inventory.rescan_source_tree`` 对源根做一次只读复核，并经
  ``source_facts_match`` 与初始盘点精确比较。任何受控重扫错误或事实漂移
  fail-closed（exit 64、reason=``source_tree_drift``），绝不把 stale snapshot
  误报为可迁移、也绝不返回 ready。库存即有 blocked/root issue 时仍输出稳定报告、
  绝不伪造 READY。
- stdout 对成功、blocked 与受控输入错误都只输出**一行** UTF-8 canonical JSON
  （紧凑、键排序、ASCII 转义、尾随换行）。成功/blocked 报告只含 schema_version /
  mode / status / product_count / ready_count / blocked_count / root_issues / 按
  product_key 稳定排序的 products 摘要；products 每项只含 product_key/status/
  issues。**不含** source_products_root、target_data_root、source_dir、
  product.json 正文、snapshot、media 相对路径、媒体 bytes、SKU basis 或 traceback。
- 退出码固定：``0``=ready、``2``=blocked、``64``=受控参数/映射/路径/配置错误、
  ``70``=未预期内部错误；``--help`` 正常退出 0。错误 JSON 只含稳定 code/message/
  reason。

仅修改本文件与 ``cli/__init__.py``、``tests/test_product_v1_migration_dry_run_cli.py``；
不触碰 pyproject.toml、不注册统一脚本、不改动既有 Application/Infrastructure/Web/
Worker/渠道任何代码。
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final, NoReturn

from commerce_ops.application.contracts.errors import (
    ErrorCode,
    InvalidArgumentError as CommerceInvalidArgumentError,
)
from commerce_ops.application.migration.product_v1 import (
    ConversionRequest,
    ConversionStatus,
    LegacyDimensionMapping,
    LegacyFieldRule,
    LegacyProductTypeMapping,
    LegacyStatusMapping,
    LegacyStyleCodeMapping,
    LegacySupplementaryRule,
    MediaMetadataFact,
    ProductMigrationStatus,
    MigrationRequest,
    MigrationRunMode,
    ProductConversionReport,
    SourceProductSnapshot,
    convert_product,
    is_safe_legacy_key,
    run_inventory,
)
from commerce_ops.application.migration.product_v1.contracts import SCHEMA_VERSION
from commerce_ops.application.migration.product_v1.source_inventory import (
    rescan_source_tree,
    source_facts_match,
)
from core.product_types import ProductTypeDefinition, definition_from_dict
from core.v2 import DimensionKey, FieldScope, ProductStatus
from core.v2.errors import DomainError

# ── 稳定退出码 ──────────────────────────────────────────────────────────
EXIT_READY: Final[int] = 0
EXIT_BLOCKED: Final[int] = 2
EXIT_USAGE: Final[int] = 64
EXIT_INTERNAL: Final[int] = 70

#: 映射文件大小上限（过大 → 受控拒绝）。
MAPPING_FILE_MAX_BYTES: Final[int] = 16 * 1024 * 1024

#: 映射 JSON 顶层固定 schema 版本。
MAPPING_SCHEMA_VERSION: Final[int] = 1

#: 每商品映射配置允许的键（多余 → 受控错误）。
_CONFIG_KEYS: Final[frozenset[str]] = frozenset({
    "product_type_mappings", "status_mappings", "dimension_mappings",
    "style_code_mappings", "field_rules", "supplementary_rules",
    "media_metadata", "name_localized_key",
})

#: 受控映射 reason 的稳定 token 模式（错误不回显正文/路径/异常）。
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

CODE_INVALID_ARGUMENT: Final[str] = ErrorCode.INVALID_ARGUMENT.value
CODE_INTERNAL: Final[str] = ErrorCode.INTERNAL_ERROR.value

MSG_DRYRUN: Final[str] = "dry-run request failed"
MSG_USAGE: Final[str] = "invalid command line arguments"
MSG_INTERNAL: Final[str] = "unexpected internal error"


def _is_token(value: object) -> bool:
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None


class _UsageError(Exception):
    """argparse 受控用法错误（不含内容；仅作退出 64 分类）。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # type: ignore[override]
        raise _UsageError(message)


class _DryRunError(Exception):
    """受控 dry-run 错误。只携带稳定 reason 与固定静态 message。"""

    def __init__(self, reason: str, *, message: str = MSG_DRYRUN) -> None:
        if not _is_token(reason):
            raise ValueError("reason must be a stable lowercase token")
        super().__init__(reason)
        self.reason = reason
        self.message = message


class _NonFinite(Exception):
    """mapping JSON 中出现 NaN/Infinity/-Infinity。"""


class _DuplicateKey(Exception):
    """mapping JSON 中出现任意层级重复键。"""


# ── canonical 单行输出 ─────────────────────────────────────────────────


def _emit_json(payload: object) -> None:
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"))
    sys.stdout.write(text)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _error_payload(code: str, message: str, reason: str) -> dict[str, str]:
    return {"code": code, "message": message, "reason": reason}


def _reason_of(exc: CommerceInvalidArgumentError, fallback: str) -> str:
    details = getattr(exc, "details", None)
    if isinstance(details, Mapping):
        reason = details.get("reason")
        if _is_token(reason):
            return reason  # type: ignore[return-value]
    return fallback


# ── 入口解析 ───────────────────────────────────────────────────────────


def _make_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m commerce_ops.cli.product_v1_migration",
        description="product_v1 迁移 dry-run（只读；零写、无 Apply/enable-writes）",
    )
    subparsers = parser.add_subparsers(
        dest="command", metavar="COMMAND", parser_class=_Parser)
    dry = subparsers.add_parser("dry-run", help="只读盘点 + 映射转换，输出稳定报告")
    dry.add_argument("--source-products-root", required=True,
                     help="显式旧 products 根（绝对路径）")
    dry.add_argument("--target-data-root", required=True,
                     help="空/不存在目标根（dry-run 不创建/不写入）")
    dry.add_argument("--mapping-file", required=True,
                     help="显式脱敏映射 JSON")
    return parser


def _parse_argv(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _make_parser()
    return parser.parse_args(argv)


# ── 映射文件只读解析（严格；公开错误不回显路径/正文） ─────────────────


def _parse_constant(_token: str) -> NoReturn:
    raise _NonFinite


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _reject_non_finite(node: object) -> None:
    """递归拒绝 NaN/Infinity/-Infinity（含 1e999 溢出形态的 inf float）。"""
    if isinstance(node, dict):
        for value in node.values():
            _reject_non_finite(value)
    elif isinstance(node, list):
        for value in node:
            _reject_non_finite(value)
    elif isinstance(node, float) and not math.isfinite(node):
        raise _NonFinite


def _parse_mapping_json(text: str) -> dict[str, Any]:
    try:
        document = json.loads(
            text, parse_constant=_parse_constant,
            object_pairs_hook=_unique_object)
    except _NonFinite:
        raise _DryRunError("mapping_non_finite_number") from None
    except _DuplicateKey:
        raise _DryRunError("mapping_duplicate_key") from None
    except RecursionError:
        raise _DryRunError("mapping_nesting_too_deep") from None
    except json.JSONDecodeError:
        raise _DryRunError("mapping_invalid_json") from None
    _reject_non_finite(document)
    if not isinstance(document, dict):
        raise _DryRunError("mapping_schema_unsupported")
    unknown = set(document) - {"schema_version", "products"}
    if unknown:
        raise _DryRunError("mapping_top_level_unknown")
    version = document.get("schema_version")
    if type(version) is not int or version != MAPPING_SCHEMA_VERSION:
        raise _DryRunError("mapping_schema_unsupported")
    products = document.get("products")
    if not isinstance(products, dict):
        raise _DryRunError("mapping_products_invalid")
    return products


def _read_mapping_file(path: str) -> dict[str, Any]:
    """只读打开映射 JSON → ``{product_key: config}``；任何问题 fail-closed。"""
    try:
        st = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        raise _DryRunError("mapping_file_missing") from None
    except OSError:
        raise _DryRunError("mapping_file_unreadable") from None
    if stat.S_ISLNK(st.st_mode):
        raise _DryRunError("mapping_file_symlink")
    if not stat.S_ISREG(st.st_mode):
        raise _DryRunError("mapping_file_not_regular_file")
    if st.st_size > MAPPING_FILE_MAX_BYTES:
        raise _DryRunError("mapping_file_too_large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise _DryRunError("mapping_file_missing") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _DryRunError("mapping_file_symlink") from None
        raise _DryRunError("mapping_file_unreadable") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _DryRunError("mapping_file_not_regular_file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAPPING_FILE_MAX_BYTES:
                raise _DryRunError("mapping_file_too_large")
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _DryRunError("mapping_invalid_utf8") from None
    return _parse_mapping_json(text)


# ── 逐商品映射配置 → frozen ConversionRequest DTO ───────────────────


def _as_enum(enum_type: type, value: object) -> object:
    if not isinstance(value, str):
        raise _DryRunError("mapping_config_invalid")
    try:
        return enum_type(value)
    except ValueError:
        raise _DryRunError("mapping_config_invalid") from None


def _list_node(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise _DryRunError("mapping_config_invalid")
    return value


def _obj_node(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _DryRunError("mapping_config_invalid")
    return value


def _parse_definition(node: object) -> ProductTypeDefinition:
    if not isinstance(node, Mapping):
        raise _DryRunError("mapping_definition_invalid")
    try:
        return definition_from_dict(node)
    except (DomainError, RecursionError):
        raise _DryRunError("mapping_definition_invalid") from None


def _type_mappings(raw: object) -> tuple[LegacyProductTypeMapping, ...]:
    out: list[LegacyProductTypeMapping] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"legacy_product_type", "definition"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        definition = _parse_definition(entry.get("definition"))
        out.append(LegacyProductTypeMapping(
            legacy_product_type=entry.get("legacy_product_type"),
            definition=definition))
    return tuple(out)


def _status_mappings(raw: object) -> tuple[LegacyStatusMapping, ...]:
    out: list[LegacyStatusMapping] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"legacy_status", "product_status"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        status = _as_enum(ProductStatus, entry.get("product_status"))
        out.append(LegacyStatusMapping(
            legacy_status=entry.get("legacy_status"),
            product_status=status))  # type: ignore[arg-type]
    return tuple(out)


def _dimension_mappings(raw: object) -> tuple[LegacyDimensionMapping, ...]:
    out: list[LegacyDimensionMapping] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"legacy_label", "dimension", "fact", "code"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        dim = _as_enum(DimensionKey, entry.get("dimension"))
        out.append(LegacyDimensionMapping(
            legacy_label=entry.get("legacy_label"),
            dimension=dim,  # type: ignore[arg-type]
            fact=entry.get("fact"),
            code=entry.get("code")))
    return tuple(out)


def _style_code_mappings(raw: object) -> tuple[LegacyStyleCodeMapping, ...]:
    out: list[LegacyStyleCodeMapping] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"style_key", "code"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        out.append(LegacyStyleCodeMapping(
            style_key=entry.get("style_key"), code=entry.get("code")))
    return tuple(out)


def _field_rules(raw: object) -> tuple[LegacyFieldRule, ...]:
    out: list[LegacyFieldRule] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"legacy_key", "field_key", "scope", "owner",
                                "unwrap_value", "unit_code",
                                "identifier_scheme"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        scope_raw = entry.get("scope")
        scope = (FieldScope.PRODUCT if scope_raw is None
                 else _as_enum(FieldScope, scope_raw))
        out.append(LegacyFieldRule(
            legacy_key=entry.get("legacy_key"),
            field_key=entry.get("field_key"),
            scope=scope,  # type: ignore[arg-type]
            owner=entry.get("owner"),
            unwrap_value=entry.get("unwrap_value", True),
            unit_code=entry.get("unit_code"),
            identifier_scheme=entry.get("identifier_scheme")))
    return tuple(out)


def _supplementary_rules(raw: object) -> tuple[LegacySupplementaryRule, ...]:
    out: list[LegacySupplementaryRule] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"legacy_key", "key", "name_es", "value_unwrap",
                                "explanation_zh", "source", "confidence"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        out.append(LegacySupplementaryRule(
            legacy_key=entry.get("legacy_key"),
            key=entry.get("key"),
            name_es=entry.get("name_es"),
            value_unwrap=entry.get("value_unwrap", True),
            explanation_zh=entry.get("explanation_zh"),
            source=entry.get("source", "migration"),
            confidence=entry.get("confidence", "high")))
    return tuple(out)


def _media_metadata(raw: object) -> tuple[MediaMetadataFact, ...]:
    out: list[MediaMetadataFact] = []
    for item in _list_node(raw):
        entry = _obj_node(item)
        unknown = set(entry) - {"sha256", "image_format", "width", "height",
                                "decode_failed"}
        if unknown:
            raise _DryRunError("mapping_config_unknown_key")
        out.append(MediaMetadataFact(
            sha256=entry.get("sha256"),
            image_format=entry.get("image_format"),
            width=entry.get("width"),
            height=entry.get("height"),
            decode_failed=entry.get("decode_failed", False)))
    return tuple(out)


def _build_conversion_request(
        snapshot: SourceProductSnapshot, spec: object) -> ConversionRequest:
    if not isinstance(spec, dict):
        raise _DryRunError("mapping_product_config_invalid")
    unknown = set(spec) - _CONFIG_KEYS
    if unknown:
        raise _DryRunError("mapping_config_unknown_key")
    try:
        return ConversionRequest(
            snapshot=snapshot,
            product_type_mappings=_type_mappings(
                spec.get("product_type_mappings", [])),
            status_mappings=_status_mappings(spec.get("status_mappings", [])),
            dimension_mappings=_dimension_mappings(
                spec.get("dimension_mappings", [])),
            style_code_mappings=_style_code_mappings(
                spec.get("style_code_mappings", [])),
            field_rules=_field_rules(spec.get("field_rules", [])),
            supplementary_rules=_supplementary_rules(
                spec.get("supplementary_rules", [])),
            media_metadata=_media_metadata(spec.get("media_metadata", [])),
            name_localized_key=spec.get("name_localized_key", "title"),
        )
    except _DryRunError:
        raise
    except CommerceInvalidArgumentError:
        raise _DryRunError("mapping_config_invalid") from None


# ── 报告组装（稳定 canonical；无路径/正文/SKU basis） ──────────────────


def _issue_list(issues: Sequence[object]) -> list[dict[str, Any]]:
    return [issue.to_jsonable() for issue in issues]  # type: ignore[attr-defined]


def _assemble_report(
        migration_report: object,
        converted: dict[str, ProductConversionReport]) -> tuple[dict[str, Any], bool]:
    rows_raw: list[dict[str, Any]] = []
    for index, record in enumerate(migration_report.products):  # type: ignore[attr-defined]
        if record.status is ProductMigrationStatus.READY:
            conv = converted[record.product_key]
            pk: object = record.product_key
            if conv.status is ConversionStatus.READY:
                status = "ready"
                issues: list[dict[str, Any]] = []
            else:
                status = "blocked"
                issues = _issue_list(conv.issues)
        else:
            status = "blocked"
            issues = _issue_list(record.issues)
            pk = record.product_key if is_safe_legacy_key(record.product_key) else None
        rows_raw.append({"product_key": pk, "status": status,
                         "issues": issues, "_index": index})

    rows_raw.sort(key=lambda row: (
        0 if row["product_key"] is not None else 1,
        row["product_key"] if row["product_key"] is not None else "",
        row["_index"]))
    products = [{"product_key": row["product_key"], "status": row["status"],
                 "issues": row["issues"]} for row in rows_raw]

    ready_count = sum(1 for row in products if row["status"] == "ready")
    product_count = len(products)
    blocked_count = product_count - ready_count
    root_issues = _issue_list(migration_report.root_issues)  # type: ignore[attr-defined]
    overall_blocked = bool(root_issues) or blocked_count > 0
    payload = {
        "schema_version": SCHEMA_VERSION,
        "mode": MigrationRunMode.DRY_RUN.value,
        "status": "blocked" if overall_blocked else "ready",
        "product_count": product_count,
        "ready_count": ready_count,
        "blocked_count": blocked_count,
        "root_issues": root_issues,
        "products": products,
    }
    return payload, overall_blocked


# ── dry-run 主流程（零写；只读） ───────────────────────────────────────


def _run_dry_run(source_products_root: str, target_data_root: str,
                 mapping_file: str) -> tuple[dict[str, Any], bool]:
    try:
        request = MigrationRequest(
            source_products_root=source_products_root,
            target_data_root=target_data_root,
            mode=MigrationRunMode.DRY_RUN,
        )
        migration_report = run_inventory(request)
    except CommerceInvalidArgumentError as exc:
        reason = _reason_of(exc, "invalid_dry_run_request")
        raise _DryRunError(reason) from None

    mapping_products = _read_mapping_file(mapping_file)

    # 集合校验：mapping key 必须恰等于 READY product_key（无缺无多）。
    ready_keys: list[str] = []
    snapshots: dict[str, SourceProductSnapshot] = {}
    for record in migration_report.products:  # type: ignore[attr-defined]
        if record.status is ProductMigrationStatus.READY:
            ready_keys.append(record.product_key)
            snapshots[record.product_key] = record.snapshot  # type: ignore[assignment]
    ready_set = set(ready_keys)
    mapping_set = set(mapping_products)
    if ready_set - mapping_set:
        raise _DryRunError("mapping_product_missing")
    if mapping_set - ready_set:
        raise _DryRunError("mapping_product_extra")

    # 按 product_key 升序严格构造每个 READY 的 ConversionRequest（配置错 → 64）。
    configs: dict[str, ConversionRequest] = {}
    for key in sorted(ready_keys):
        configs[key] = _build_conversion_request(
            snapshots[key], mapping_products[key])

    # 转换阶段：convert_product 对域内问题返回 blocked，不抛；意外异常 → 70。
    converted: dict[str, ProductConversionReport] = {}
    for key in sorted(ready_keys):
        converted[key] = convert_product(configs[key])

    # 源复核（S2-04C fail-closed）：全部转换完成后、出报告前，对源根做一次
    # target-independent 只读重扫，并与初始盘点的事实精确比较；任何受控
    # CommerceOpsError 或事实不一致都视为源漂移 → 稳定受控错误，绝不把 stale
    # snapshot 误报为可迁移，也不返回 ready。
    try:
        current_facts = rescan_source_tree(source_products_root)
    except CommerceInvalidArgumentError:
        raise _DryRunError("source_tree_drift") from None
    if not source_facts_match(current_facts, migration_report):
        raise _DryRunError("source_tree_drift")

    payload, overall_blocked = _assemble_report(migration_report, converted)
    return payload, overall_blocked


# ── 公开入口 ───────────────────────────────────────────────────────────


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口。返回稳定退出码，stdout 只输出一行 canonical JSON。"""
    try:
        namespace = _parse_argv(argv)
        if namespace.command != "dry-run":
            raise _UsageError("unknown command")
        payload, _blocked = _run_dry_run(
            namespace.source_products_root,
            namespace.target_data_root,
            namespace.mapping_file)
    except _UsageError:
        _emit_json(_error_payload(CODE_INVALID_ARGUMENT, MSG_USAGE,
                                  "invalid_arguments"))
        return EXIT_USAGE
    except _DryRunError as exc:
        _emit_json(_error_payload(CODE_INVALID_ARGUMENT, exc.message,
                                  exc.reason))
        return EXIT_USAGE
    except Exception:  # noqa: BLE001 - 未预期内部错误，不回显 traceback
        _emit_json(_error_payload(CODE_INTERNAL, MSG_INTERNAL,
                                  "internal_error"))
        return EXIT_INTERNAL
    _emit_json(payload)
    return EXIT_READY if payload["status"] == "ready" else EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
