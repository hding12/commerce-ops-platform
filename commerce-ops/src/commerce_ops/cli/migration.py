"""``commerce_ops.cli.migration`` —— S7-02 离线维护 CLI 叶：统一迁移命令族。

角色与接线（不注册 ``main.py``；由最终 registrar 接线）：

- 本模块提供统一 ``commerce-ops`` 的 ``migration`` 命令族（``dry-run`` /
  ``apply`` / ``verify`` / ``report`` 四个子动作）的**参数定义**（``configure``）
  与**分派**（``dispatch``）。registrar 以
  ``functools.partial(dispatch, executor_factory=<工厂>)`` 绑定执行器工厂后注册
  为 ``Command(name=NAME, help=HELP, handler=..., configure=configure)``。
- ``dispatch`` 的可选关键字 ``executor_factory``：``apply``/``report`` 动作需要；
  签名 ``callable(target_data_root: str) -> ApplyTargetExecutor``（绑定单一目标
  数据根的既有 product_v1 apply 执行器，由组合根/registrar 按真实 SQLite/Files/
  guard/锁装配；未接线时对应动作以 ``dependency_unavailable`` 拒绝）。dry-run /
  verify 不需要任何注入依赖（纯只读既有统一迁移编排）。
- 本模块**不读取任何环境变量**（无 RuntimeConfig / ``COMMERCE_OPS_*``）；源根/
  目标根/映射文件全部由调用方显式给出并经词法绝对路径校验；Admin ExecutionContext
  由本模块显式构造（``--actor`` 可覆盖）。目标数据根全程保持
  ``MAINTENANCE_READ_ONLY``（统一迁移编排不改变运行模式、不 enable-writes）。

映射文件（``--mapping-file``，JSON）：

- 顶层 ``schema_version``（必须 == 1）+ 至多八个 ``MappingDocument`` 配置键
  （``product_type_mappings`` / ``status_mappings`` / ``dimension_mappings`` /
  ``style_code_mappings`` / ``field_rules`` / ``supplementary_rules`` /
  ``media_metadata`` / ``name_localized_key``）；缺省键按空解释表/``title``。
- 文件以只读打开，拒绝符号链接/非普通文件/过大/非 UTF-8/任意层级重复键/
  NaN/Infinity/-Infinity/尾随内容与错误 schema；公开错误绝不回显映射路径、正文
  或异常 repr。类型重建镜像既有 ``cli.product_v1_migration`` 的映射项词法
  （枚举按值解析、definition 经 product-core ``definition_from_dict`` 严格重建）。

行为与输出合同（冻结；修改须 Codex 审核）：

- stdout 只输出**一行** UTF-8 canonical JSON（紧凑、键排序、ASCII 转义、尾随
  换行），成功负载不含任何路径/正文（report/dry-run 负载逐字沿用既有
  Application 确定性载荷并追加 ``report_sha256``）。
- 受控失败同样向 stdout 输出一行错误 JSON
  ``{"code":...,"message":<安全公开消息>,"reason":<稳定 token>}``。
- dry-run/verify 只读、重复执行字节一致、零写源/目标；verify 采用迁移严格语义
  （拒绝未引用 blob/未知文件/未解释状态），对 §6.2 双目标归因校验请传
  ``--peer-target``（对端 media-blobs 归因）；restore 语义不属于本模块
  （见 ``cli/restore.py``）。
- 退出码（与统一 CLI 冻结面一致）：``0``=成功（dry-run ready；apply
  completed/already_migrated；verify verified；report clean）；``1``=受控业务/
  运行态结果与错误（dry-run blocked、apply blocked/needs_review/…、report
  not_clean、verify/迁移失败等）；``2``=argparse 用法错误；``3``=配置/参数语义
  错误（路径非绝对、映射文件非法、依赖未接线等）。
"""

from __future__ import annotations

import errno
import json
import math
import os
import stat
import sys
from typing import Any, Final

from commerce_ops.application.contracts import (
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
)

#: 统一命令族名（registrar 注册的 Command.name）。
NAME: Final[str] = "migration"
HELP: Final[str] = "旧数据统一迁移（dry-run / apply / verify / report；显式路径，离线维护）"

_SCHEMA_VERSION: Final[int] = 1
_MAPPING_SCHEMA_VERSION: Final[int] = 1

ACTION_DRY_RUN: Final[str] = "dry-run"
ACTION_APPLY: Final[str] = "apply"
ACTION_VERIFY: Final[str] = "verify"
ACTION_REPORT: Final[str] = "report"
_ACTION_DEST: Final[str] = "migration_action"

_KIND_DRY_RUN: Final[str] = "commerce-ops-migration-dry-run"
_KIND_APPLY: Final[str] = "commerce-ops-migration-apply"
_KIND_VERIFY: Final[str] = "commerce-ops-migration-verify"
_KIND_REPORT: Final[str] = "commerce-ops-migration-report"

#: 映射文件大小上限（过大 → 受控拒绝）。
_MAPPING_FILE_MAX_BYTES: Final[int] = 16 * 1024 * 1024

#: 映射文件顶层允许键（schema_version + MappingDocument 配置键）。
_MAPPING_TOP_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "product_type_mappings",
        "status_mappings",
        "dimension_mappings",
        "style_code_mappings",
        "field_rules",
        "supplementary_rules",
        "media_metadata",
        "name_localized_key",
    }
)

EXIT_OK: Final[int] = 0
EXIT_ERROR: Final[int] = 1
EXIT_CONFIGURATION: Final[int] = 3

DEFAULT_ACTOR: Final[str] = "admin:cli"

_CODE_CONFIGURATION: Final[str] = "configuration_error"
_CODE_INTERNAL: Final[str] = "internal_error"

_MSG_INTERNAL: Final[str] = "发生未预期的内部错误。"
_REASON_TOKEN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")

_APPLY_SUCCESS_STATUSES: Final[frozenset[str]] = frozenset({"completed", "already_migrated"})


def _is_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and all(ch in _REASON_TOKEN_CHARS for ch in value)
    )


def _emit_json(payload: object) -> None:
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    sys.stdout.write(text)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _error_payload(code: str, message: str, reason: str) -> dict[str, str]:
    return {"code": code, "message": message, "reason": reason}


def _reason_of(exc: BaseException, fallback: str) -> str:
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        reason = details.get("reason")
        if _is_token(reason):
            return str(reason)
    return fallback


def _public_code_of(exc: BaseException) -> str:
    code = getattr(exc, "public_code", None)
    if isinstance(code, str) and code:
        return code
    return _CODE_INTERNAL


def _exit_for(exc: BaseException) -> int:
    return EXIT_CONFIGURATION if _public_code_of(exc) == _CODE_CONFIGURATION else EXIT_ERROR


def _require_absolute(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(
            "参数缺失或为空", details={"field": field, "reason": "invalid_value"}
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ConfigurationError(
            "参数含非法控制字符", details={"field": field, "reason": "invalid_value"}
        )
    if not os.path.isabs(value):
        raise ConfigurationError(
            "路径参数必须是绝对路径", details={"field": field, "reason": "not_absolute"}
        )
    return os.path.normpath(value)


def _admin_context(actor: str) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )


def _bound_executor(executor_factory: Any, target_data_root: str, *, field: str) -> Any:
    """经工厂解析绑定目标的执行器，并核对 realpath 一致性（防接线/注入越界）。"""
    if executor_factory is None:
        raise ConfigurationError(
            "迁移执行器工厂未接线", details={"reason": "dependency_unavailable"}
        )
    executor = executor_factory(target_data_root)
    bound = getattr(executor, "data_root", None)
    if not isinstance(bound, str) or os.path.realpath(bound) != os.path.realpath(target_data_root):
        raise ConfigurationError(
            "迁移执行器与请求的目标根不一致",
            details={"field": field, "reason": "target_mismatch"},
        )
    return executor


# ---------------------------------------------------------------------------
# 参数定义（registrar 在 Command.configure 中调用）
# ---------------------------------------------------------------------------


def configure(subparser: Any) -> None:
    """为 ``migration`` 命令添加 dry-run/apply/verify/report 子动作与参数。"""
    actions = subparser.add_subparsers(
        dest=_ACTION_DEST, required=True, metavar="ACTION"
    )

    dry = actions.add_parser(ACTION_DRY_RUN,
                             help="只读盘点 + 全量转换 + 源复核（零写；确定性报告）")
    dry.add_argument("--source-products-root", required=True,
                     help="旧商品源根（绝对路径；全程只读）")
    dry.add_argument("--target-data-root", required=True,
                     help="目标数据根提示（绝对路径；dry-run 不创建/不写入）")
    dry.add_argument("--mapping-file", required=True,
                     help="显式（脱敏）映射 JSON（绝对路径；只读）")

    apply_p = actions.add_parser(ACTION_APPLY,
                                 help="对单一独立目标执行一次 apply（三时刻源复核）")
    apply_p.add_argument("--source-products-root", required=True,
                         help="旧商品源根（绝对路径；全程只读）")
    apply_p.add_argument("--target-data-root", required=True,
                         help="目标数据根（绝对路径；须为新的空目标）")
    apply_p.add_argument("--mapping-file", required=True,
                         help="显式（脱敏）映射 JSON（绝对路径；只读）")
    apply_p.add_argument("--actor", default=DEFAULT_ACTOR, help="执行身份（默认 admin:cli）")

    verify_p = actions.add_parser(ACTION_VERIFY,
                                  help="对单一已 apply 目标执行只读 verify（零写、幂等）")
    verify_p.add_argument("--target-data-root", required=True,
                          help="目标数据根（绝对路径；只读）")
    verify_p.add_argument("--peer-target", default=None,
                          help="对端目标数据根（绝对路径；可选项：把对端 media-blobs 归因"
                               "到本目标，语义为 §6.2 双目标对端归因校验）")

    report_p = actions.add_parser(ACTION_REPORT,
                                  help="§6.2 双目标独立跑：T1/T2 各自 apply + 对端归因"
                                       " verify + 逐项 compare + 确定性统一报告")
    report_p.add_argument("--source-products-root", required=True,
                          help="旧商品源根（绝对路径；全程只读）")
    report_p.add_argument("--mapping-file", required=True,
                          help="显式（脱敏）映射 JSON（绝对路径；只读）")
    report_p.add_argument("--target-a", required=True,
                          help="目标 T1 数据根（绝对路径；apply 幂等收敛）")
    report_p.add_argument("--target-b", required=True,
                          help="目标 T2 数据根（绝对路径；apply 幂等收敛）")
    report_p.add_argument("--actor", default=DEFAULT_ACTOR, help="执行身份（默认 admin:cli）")


# ---------------------------------------------------------------------------
# 映射文件严格只读加载 → MappingDocument（公开错误不回显路径/正文）
# ---------------------------------------------------------------------------


class _NonFinite(Exception):
    """mapping JSON 中出现 NaN/Infinity/-Infinity。"""


class _DuplicateKey(Exception):
    """mapping JSON 中出现任意层级重复键。"""


def _parse_constant(_token: str) -> None:
    raise _NonFinite


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _reject_non_finite(node: object) -> None:
    if isinstance(node, dict):
        for value in node.values():
            _reject_non_finite(value)
    elif isinstance(node, list):
        for value in node:
            _reject_non_finite(value)
    elif isinstance(node, float) and not math.isfinite(node):
        raise _NonFinite


def _parse_mapping_text(text: str) -> dict[str, Any]:
    try:
        document = json.loads(
            text, parse_constant=_parse_constant, object_pairs_hook=_unique_object
        )
    except _NonFinite:
        raise ConfigurationError(
            "迁移映射含非有限数字", details={"reason": "mapping_non_finite"}
        ) from None
    except _DuplicateKey:
        raise ConfigurationError(
            "迁移映射含重复键", details={"reason": "mapping_duplicate_key"}
        ) from None
    except RecursionError:
        raise ConfigurationError(
            "迁移映射嵌套过深", details={"reason": "mapping_nesting_too_deep"}
        ) from None
    except json.JSONDecodeError:
        raise ConfigurationError(
            "迁移映射不是合法 JSON", details={"reason": "mapping_invalid_json"}
        ) from None
    _reject_non_finite(document)
    if not isinstance(document, dict):
        raise ConfigurationError(
            "迁移映射结构非法", details={"reason": "mapping_schema_unsupported"}
        )
    unknown = set(document) - _MAPPING_TOP_KEYS
    if unknown:
        raise ConfigurationError(
            "迁移映射含未知顶层键", details={"reason": "mapping_top_level_unknown"}
        )
    version = document.get("schema_version")
    if type(version) is not int or version != _MAPPING_SCHEMA_VERSION:
        raise ConfigurationError(
            "迁移映射 schema 版本不受支持", details={"reason": "mapping_schema_unsupported"}
        )
    return document


def _read_mapping_document(path: str) -> dict[str, Any]:
    """只读打开映射 JSON 顶层文档（词法校验；任何问题 fail-closed）。"""
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        raise ConfigurationError(
            "迁移映射文件不存在", details={"reason": "mapping_file_missing"}
        ) from None
    except OSError:
        raise ConfigurationError(
            "迁移映射文件不可访问", details={"reason": "mapping_file_unreadable"}
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise ConfigurationError(
            "迁移映射文件不能是符号链接", details={"reason": "mapping_file_symlink"}
        )
    if not stat.S_ISREG(info.st_mode):
        raise ConfigurationError(
            "迁移映射文件必须为普通文件", details={"reason": "mapping_file_not_regular_file"}
        )
    if info.st_size > _MAPPING_FILE_MAX_BYTES:
        raise ConfigurationError(
            "迁移映射文件过大", details={"reason": "mapping_file_too_large"}
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise ConfigurationError(
            "迁移映射文件不存在", details={"reason": "mapping_file_missing"}
        ) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfigurationError(
                "迁移映射文件不能是符号链接", details={"reason": "mapping_file_symlink"}
            ) from None
        raise ConfigurationError(
            "迁移映射文件不可访问", details={"reason": "mapping_file_unreadable"}
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ConfigurationError(
                "迁移映射文件必须为普通文件",
                details={"reason": "mapping_file_not_regular_file"},
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAPPING_FILE_MAX_BYTES:
                raise ConfigurationError(
                    "迁移映射文件过大", details={"reason": "mapping_file_too_large"}
                )
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigurationError(
            "迁移映射文件不是合法 UTF-8", details={"reason": "mapping_invalid_utf8"}
        ) from None
    return _parse_mapping_text(text)


# ---- 类型重建（镜像 cli.product_v1_migration 的映射项词法） ----


def _obj(value: object, *, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigurationError(
            "迁移映射项结构非法", details={"field": what, "reason": "mapping_config_invalid"}
        )
    return value


def _as_enum(enum_type: type, value: object) -> object:
    if not isinstance(value, str):
        raise ConfigurationError(
            "迁移映射项值非法", details={"reason": "mapping_config_invalid"}
        )
    try:
        return enum_type(value)
    except ValueError:
        raise ConfigurationError(
            "迁移映射项值非法", details={"reason": "mapping_config_invalid"}
        ) from None


def _type_mappings(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    items = raw if isinstance(raw, list) else []
    out: list[Any] = []
    for item in items:
        entry = _obj(item, what="product_type_mappings")
        unknown = set(entry) - {"legacy_product_type", "definition"}
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        definition_node = entry.get("definition")
        if not isinstance(definition_node, dict):
            raise ConfigurationError(
                "迁移映射 definition 缺失或非法",
                details={"reason": "mapping_definition_invalid"},
            )
        from core.product_types import definition_from_dict

        try:
            definition = definition_from_dict(definition_node)
        except Exception:  # noqa: BLE001 - 域解析失败只回退稳定错误
            raise ConfigurationError(
                "迁移映射 definition 缺失或非法",
                details={"reason": "mapping_definition_invalid"},
            ) from None
        out.append(
            product_v1.LegacyProductTypeMapping(
                legacy_product_type=entry.get("legacy_product_type"),
                definition=definition,
            )
        )
    return tuple(out)


def _status_mappings(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    from core.v2 import ProductStatus

    out: list[Any] = []
    for item in (raw if isinstance(raw, list) else []):
        entry = _obj(item, what="status_mappings")
        unknown = set(entry) - {"legacy_status", "product_status"}
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        out.append(
            product_v1.LegacyStatusMapping(
                legacy_status=entry.get("legacy_status"),
                product_status=_as_enum(ProductStatus, entry.get("product_status")),
            )
        )
    return tuple(out)


def _dimension_mappings(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    from core.v2 import DimensionKey

    out: list[Any] = []
    for item in (raw if isinstance(raw, list) else []):
        entry = _obj(item, what="dimension_mappings")
        unknown = set(entry) - {"legacy_label", "dimension", "fact", "code"}
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        out.append(
            product_v1.LegacyDimensionMapping(
                legacy_label=entry.get("legacy_label"),
                dimension=_as_enum(DimensionKey, entry.get("dimension")),
                fact=entry.get("fact"),
                code=entry.get("code"),
            )
        )
    return tuple(out)


def _style_code_mappings(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    out: list[Any] = []
    for item in (raw if isinstance(raw, list) else []):
        entry = _obj(item, what="style_code_mappings")
        unknown = set(entry) - {"style_key", "code"}
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        out.append(
            product_v1.LegacyStyleCodeMapping(
                style_key=entry.get("style_key"), code=entry.get("code")
            )
        )
    return tuple(out)


def _field_rules(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    from core.v2 import FieldScope

    out: list[Any] = []
    for item in (raw if isinstance(raw, list) else []):
        entry = _obj(item, what="field_rules")
        unknown = set(entry) - {
            "legacy_key", "field_key", "scope", "owner", "unwrap_value",
            "unit_code", "identifier_scheme",
        }
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        scope_raw = entry.get("scope")
        scope = FieldScope.PRODUCT if scope_raw is None else _as_enum(FieldScope, scope_raw)
        out.append(
            product_v1.LegacyFieldRule(
                legacy_key=entry.get("legacy_key"),
                field_key=entry.get("field_key"),
                scope=scope,  # type: ignore[arg-type]
                owner=entry.get("owner"),
                unwrap_value=entry.get("unwrap_value", True),
                unit_code=entry.get("unit_code"),
                identifier_scheme=entry.get("identifier_scheme"),
            )
        )
    return tuple(out)


def _supplementary_rules(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    out: list[Any] = []
    for item in (raw if isinstance(raw, list) else []):
        entry = _obj(item, what="supplementary_rules")
        unknown = set(entry) - {
            "legacy_key", "key", "name_es", "value_unwrap", "explanation_zh",
            "source", "confidence",
        }
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        out.append(
            product_v1.LegacySupplementaryRule(
                legacy_key=entry.get("legacy_key"),
                key=entry.get("key"),
                name_es=entry.get("name_es"),
                value_unwrap=entry.get("value_unwrap", True),
                explanation_zh=entry.get("explanation_zh"),
                source=entry.get("source", "migration"),
                confidence=entry.get("confidence", "high"),
            )
        )
    return tuple(out)


def _media_metadata(raw: object, *, product_v1: Any) -> tuple[Any, ...]:
    out: list[Any] = []
    for item in (raw if isinstance(raw, list) else []):
        entry = _obj(item, what="media_metadata")
        unknown = set(entry) - {"sha256", "image_format", "width", "height", "decode_failed"}
        if unknown:
            raise ConfigurationError(
                "迁移映射项含未知键", details={"reason": "mapping_config_unknown_key"}
            )
        out.append(
            product_v1.MediaMetadataFact(
                sha256=entry.get("sha256"),
                image_format=entry.get("image_format"),
                width=entry.get("width"),
                height=entry.get("height"),
                decode_failed=entry.get("decode_failed", False),
            )
        )
    return tuple(out)


def load_mapping_document(mapping_file: str) -> Any:
    """严格只读解析映射文件 → 不可变 ``MappingDocument``（构造校验委托既有冻结路径）。"""
    # 惰性导入：产品域/迁移 DTO 较重，仅在实际加载映射时引入。
    from commerce_ops.application.migration.product_v1 import (
        LegacyDimensionMapping,
        LegacyFieldRule,
        LegacyProductTypeMapping,
        LegacyStatusMapping,
        LegacyStyleCodeMapping,
        LegacySupplementaryRule,
        MediaMetadataFact,
    )
    from commerce_ops.application.migration.unified import MappingDocument
    from types import SimpleNamespace

    names = SimpleNamespace(
        LegacyProductTypeMapping=LegacyProductTypeMapping,
        LegacyStatusMapping=LegacyStatusMapping,
        LegacyDimensionMapping=LegacyDimensionMapping,
        LegacyStyleCodeMapping=LegacyStyleCodeMapping,
        LegacyFieldRule=LegacyFieldRule,
        LegacySupplementaryRule=LegacySupplementaryRule,
        MediaMetadataFact=MediaMetadataFact,
    )
    path = _require_absolute(mapping_file, field="mapping_file")
    document = _read_mapping_document(path)
    try:
        return MappingDocument(
            product_type_mappings=_type_mappings(
                document.get("product_type_mappings", []), product_v1=names
            ),
            status_mappings=_status_mappings(
                document.get("status_mappings", []), product_v1=names
            ),
            dimension_mappings=_dimension_mappings(
                document.get("dimension_mappings", []), product_v1=names
            ),
            style_code_mappings=_style_code_mappings(
                document.get("style_code_mappings", []), product_v1=names
            ),
            field_rules=_field_rules(document.get("field_rules", []), product_v1=names),
            supplementary_rules=_supplementary_rules(
                document.get("supplementary_rules", []), product_v1=names
            ),
            media_metadata=_media_metadata(
                document.get("media_metadata", []), product_v1=names
            ),
            name_localized_key=document.get("name_localized_key", "title"),
        )
    except InvalidArgumentError:
        raise ConfigurationError(
            "迁移映射解释表非法", details={"reason": "mapping_config_invalid"}
        ) from None


# ---------------------------------------------------------------------------
# 各动作实现
# ---------------------------------------------------------------------------


def _handle_dry_run(ns: Any) -> int:
    from commerce_ops.application.migration.unified import run_dry_run

    source_root = _require_absolute(ns.source_products_root, field="source_products_root")
    target_root = _require_absolute(ns.target_data_root, field="target_data_root")
    mapping = load_mapping_document(ns.mapping_file)
    report = run_dry_run(
        source_products_root=source_root,
        target_data_root=target_root,
        mapping=mapping,
    )
    payload = dict(report.payload)
    payload["report_sha256"] = _sha256_hex(report.canonical_bytes)
    _emit_json(payload)
    return EXIT_OK if report.is_ready else EXIT_ERROR


def _handle_apply(ns: Any, *, executor_factory: Any) -> int:
    from commerce_ops.application.migration.unified import apply_one_target

    if executor_factory is None:
        raise ConfigurationError(
            "迁移执行器工厂未接线", details={"reason": "dependency_unavailable"}
        )
    source_root = _require_absolute(ns.source_products_root, field="source_products_root")
    target_root = _require_absolute(ns.target_data_root, field="target_data_root")
    mapping = load_mapping_document(ns.mapping_file)
    executor = _bound_executor(executor_factory, target_root, field="target_data_root")
    outcome = apply_one_target(
        executor=executor,
        source_products_root=source_root,
        mapping=mapping,
        context=_admin_context(ns.actor),
    )
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_APPLY,
            "status": outcome.status,
            "run_id": outcome.run_id,
            "product_count": outcome.product_count,
            "completed_products": outcome.completed_products,
            "facts_sha256": outcome.facts_before.sha256,
        }
    )
    return EXIT_OK if outcome.status in _APPLY_SUCCESS_STATUSES else EXIT_ERROR


def _handle_verify(ns: Any) -> int:
    from commerce_ops.application.migration.unified import disk_blob_set, verify_one_target

    target_root = _require_absolute(ns.target_data_root, field="target_data_root")
    peer_root = _require_absolute(ns.peer_target, field="peer_target") if getattr(ns, "peer_target", None) else None
    extra_attributed = frozenset(disk_blob_set(peer_root)) if peer_root is not None else None
    report = verify_one_target(target_root, extra_attributed=extra_attributed)
    payload = report.payload
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_VERIFY,
            "status": payload.get("status"),
            "run_id": report.run.run_id,
            "sqlite": {
                "integrity": payload["sqlite"].get("integrity"),
                "schema_version": payload["sqlite"].get("schema_version"),
            },
            "media": {
                "blobs_checked": payload["media"].get("blobs_checked"),
            },
            "counts": dict(payload.get("counts", {})),
            "business_snapshot_sha256": payload.get("business_snapshot_sha256"),
        }
    )
    return EXIT_OK if payload.get("status") == "verified" else EXIT_ERROR


def _handle_report(ns: Any, *, executor_factory: Any) -> int:
    from commerce_ops.application.migration.unified import migrate_pair

    if executor_factory is None:
        raise ConfigurationError(
            "迁移执行器工厂未接线", details={"reason": "dependency_unavailable"}
        )
    source_root = _require_absolute(ns.source_products_root, field="source_products_root")
    target_a = _require_absolute(ns.target_a, field="target_a")
    target_b = _require_absolute(ns.target_b, field="target_b")
    mapping = load_mapping_document(ns.mapping_file)
    pair = migrate_pair(
        source_products_root=source_root,
        mapping=mapping,
        context=_admin_context(ns.actor),
        executor_a=_bound_executor(executor_factory, target_a, field="target_a"),
        executor_b=_bound_executor(executor_factory, target_b, field="target_b"),
    )
    report = pair.report
    differences = [
        {"code": difference.code, "table": difference.table}
        for difference in pair.compare.differences
    ]
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_REPORT,
            "status": "clean" if report.is_clean else "not_clean",
            "identical": pair.compare.identical,
            "difference_count": len(differences),
            "differences": differences,
            "run_ids": list(report.payload.get("run_ids", [])),
            "counts": dict(report.payload.get("counts", {})),
            "business_snapshot_sha256": {
                label: report.payload["targets"][label].get("business_snapshot_sha256")
                for label in ("T1", "T2")
            },
            "report_sha256": report.sha256,
        }
    )
    return EXIT_OK if report.is_clean else EXIT_ERROR


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 公开分派入口
# ---------------------------------------------------------------------------


def dispatch(ns: Any, *, executor_factory: Any = None) -> int:
    """``migration`` 命令分派：按 ``ns.migration_action`` 调用对应动作。

    ``executor_factory``（可选注入，见模块 docstring）只对 ``apply``/``report``
    动作必需。任何受控错误输出单行错误 JSON（stdout）并返回冻结退出码，不外抛。
    """
    try:
        action = getattr(ns, _ACTION_DEST, None)
        if action == ACTION_DRY_RUN:
            return _handle_dry_run(ns)
        if action == ACTION_APPLY:
            return _handle_apply(ns, executor_factory=executor_factory)
        if action == ACTION_VERIFY:
            return _handle_verify(ns)
        if action == ACTION_REPORT:
            return _handle_report(ns, executor_factory=executor_factory)
        raise ConfigurationError(
            "不支持的迁移动作", details={"reason": "unsupported_action"}
        )
    except CommerceOpsError as exc:
        _emit_json(
            _error_payload(_public_code_of(exc), str(exc), _reason_of(exc, _CODE_INTERNAL))
        )
        return _exit_for(exc)
    except Exception:  # noqa: BLE001 - 未预期内部错误：只输出固定安全文案
        _emit_json(_error_payload(_CODE_INTERNAL, _MSG_INTERNAL, _CODE_INTERNAL))
        return EXIT_ERROR
