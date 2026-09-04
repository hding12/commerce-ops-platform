"""product_v1 非破坏迁移：只读源清单冻结合同（S2-04A；V2 设计 17.2）。

本模块只定义合同，**不含任何文件系统实现 / IO**（纯 Python 标准库）：不创建目录、
不写文件、不解析符号链接、不读取环境变量。只读盘点执行器见
``source_inventory.run_inventory``（它只消费本模块合同，所有 FS 写入为零）。

冻结对象（不可变，均可确定性 JSON 序列化）：

- ``MigrationRequest``：调用方显式提供的绝对 ``source_products_root`` /
  ``target_data_root`` 与运行 ``mode``。构造只做**词法**校验（字符串、非空、
  绝对、无控制字符），不做存在性/符号链接/空目录等文件系统检查（运行时由
  ``run_inventory`` 执行并 fail-closed）。公开枚举 ``MigrationRunMode`` 至少区分
  ``dry_run``（本阶段实际产出）与 ``apply``（预留后续转换/Apply 编排）。
- ``SourceProductSnapshot``：READY 商品的只读内容快照——``product_key``（逻辑权威，
  与源目录名精确核对且可作 Revision 仓储单路径组件的安全 legacy key）、原样保留的
  ``product.json`` 不可变字节、按相对路径升序去重的 ``SourceMediaEntry``；内容哈希
  一律由字节计算、不接受覆盖；``source_sha256`` 稳定覆盖 product.json 与每个媒体
  文件的相对路径、大小与内容哈希。
- ``MigrationIssue``：受控问题（code + phase + 可选安全字段名），**绝不携带路径、
  JSON 正文、异常 repr 或文件内容**；code 与 phase/字段名的映射冻结于
  ``CODE_SPEC``（新增须 Codex 审核）。
- ``ProductMigrationReport``：单商品盘点结果（状态、受控占位身份 ``source_dir``、
  可解析时的逻辑 ``product_key``、排序去重 issues、READY 时的 snapshot）；状态
  不变量：READY 必带空 issues + snapshot，BLOCKED 必带 ≥1 issue 且无 snapshot，
  ALREADY_MIGRATED 必带空 issues 且无 snapshot。
- ``MigrationReport``：整树盘点结果（schema 版本、mode、清洗后的 canonical
  absolute lexical 源/目标根、root issues、按 ``source_dir`` 唯一排序的商品记录）。
  本 DTO 构造不做任何 IO / realpath——realpath 解析只发生在 ``run_inventory``
  执行期。

公开枚举：

- ``ProductMigrationStatus``：``ready`` / ``blocked`` / ``already_migrated``。
  ``run_inventory`` 只接受空目标数据根，因此**只产出** ``ready``/``blocked``；
  ``already_migrated`` 是冻结状态值，由后续迁移编排（非空目标上下文、重复迁移
  幂等判定）使用，本阶段不产出。
- ``MigrationRunMode``：``dry_run`` / ``apply``。本阶段执行器对所有 mode 都只做
  只读盘点、绝不写目标；``apply`` 的真实写执行属后续编排任务。
- ``MigrationPhase``：``product`` / ``media`` / ``root``（issue 归属层）。

确定性与序列化：

- 所有 ``to_jsonable()`` 返回固定键结构（列表已预排序）；``to_canonical_bytes()``
  的字节定义为 ``json.dumps(payload, ensure_ascii=True, sort_keys=True,
  separators=(",", ":"))`` 的 ASCII 编码，**无尾随换行**；同一语义输入重复盘点
  的 canonical JSON 字节完全一致。
- ``source_sha256`` 的规范化行序：第 1 行为 ``product.json``（relative_path 固定
  ``"product.json"``），其后为按 relative_path 升序的媒体行；每行格式
  ``<relative_path>\\t<size>\\t<sha256>``，行间以 ``\\n`` 连接并保留末尾 ``\\n``；
  对整段 UTF-8 字节取小写 SHA-256。媒体相对路径不含控制字符，行格式无歧义。
- 媒体相对路径为 POSIX 形式且严格限定在商品 ``media/`` 内（以 ``media/`` 开头、
  无 ``.``/``..`` 组件、无空组件、无控制字符、可 UTF-8 编码）。

legacy key 安全规则（``is_safe_legacy_key``）：可作当前 Revision 仓储
（``revisions/<product_key>/<revision_id>/``）**单路径组件**的旧 key 才允许自动
继续：ASCII、以字母/数字开头、只含 ``[A-Za-z0-9._-]``、总长 1–255；空格、非 ASCII、
``/``、``\\``、点段（``.``/``..``）、控制字符、超长一律不安全。不安全 key 以
``unsafe_legacy_key`` 阻断并留给人工迁移，**不 trim / 不 slugify / 不改名**。

公开错误：全部沿用 ``commerce_ops.application.contracts.errors`` 既有错误类型
（不新增全局 ErrorCode）；词法与运行时拒绝都使用稳定 ``details.reason`` token 且
**不回显路径值或输入内容**。本模块只读，不导入任何正式数据根 / runtime / 渠道。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Final

from commerce_ops.application.contracts.errors import InvalidArgumentError

# 冻结 schema 版本（只能向前追加，不允许改写既有含义）。
SCHEMA_VERSION: Final[int] = 1

# ── 公开枚举 ────────────────────────────────────────────────────────────


class MigrationRunMode(StrEnum):
    """迁移运行模式。

    ``dry_run`` 为本阶段唯一实际执行语义（只读盘点、零写入）；
    ``apply`` 为后续转换/Apply 编排预留，**本阶段不执行任何写目标动作**。
    """

    DRY_RUN = "dry_run"
    APPLY = "apply"


class ProductMigrationStatus(StrEnum):
    """单商品盘点结果状态。

    ``run_inventory`` 只接受空目标数据根，故只产出 ``ready`` / ``blocked``；
    ``already_migrated`` 为冻结状态值，由后续迁移编排在非空目标/重复迁移上下文中
    表达「该 legacy 商品已迁移」，本阶段不产出。
    """

    READY = "ready"
    BLOCKED = "blocked"
    ALREADY_MIGRATED = "already_migrated"


class MigrationPhase(StrEnum):
    """issue 归属层：product（product.json/identity）、media（媒体子树）、root（顶层）。"""

    PRODUCT = "product"
    MEDIA = "media"
    ROOT = "root"


class MigrationIssueCode(StrEnum):
    """冻结 issue code 词表（稳定机器码；新增须 Codex 审核）。"""

    # root（顶层产物根异常；报告级，field=None）
    UNSAFE_SOURCE_ENTRY = "unsafe_source_entry"
    SOURCE_ENTRY_SYMLINK = "source_entry_symlink"
    SOURCE_ENTRY_UNREADABLE = "source_entry_unreadable"
    UNEXPECTED_SOURCE_ENTRY = "unexpected_source_entry"
    # product：product.json 文档/读取问题（field="product_json"）
    PRODUCT_JSON_MISSING = "product_json_missing"
    PRODUCT_JSON_NOT_REGULAR_FILE = "product_json_not_regular_file"
    PRODUCT_JSON_UNREADABLE = "product_json_unreadable"
    PRODUCT_JSON_INVALID_UTF8 = "product_json_invalid_utf8"
    PRODUCT_JSON_INVALID_SYNTAX = "product_json_invalid_syntax"
    PRODUCT_JSON_DUPLICATE_KEY = "product_json_duplicate_key"
    PRODUCT_JSON_NON_FINITE_NUMBER = "product_json_non_finite_number"
    PRODUCT_JSON_NOT_OBJECT = "product_json_not_object"
    # product：product_key 身份问题（field="product_key"）
    PRODUCT_KEY_MISSING = "product_key_missing"
    PRODUCT_KEY_INVALID_TYPE = "product_key_invalid_type"
    PRODUCT_KEY_MISMATCH = "product_key_mismatch"
    UNSAFE_LEGACY_KEY = "unsafe_legacy_key"
    # media：media/ 子树结构/读取问题（field="media"）
    MEDIA_INVALID_ENTRY = "media_invalid_entry"
    MEDIA_DIR_UNREADABLE = "media_dir_unreadable"
    MEDIA_ENTRY_SYMLINK = "media_entry_symlink"
    MEDIA_ENTRY_SPECIAL = "media_entry_special"
    MEDIA_ENTRY_UNSAFE_NAME = "media_entry_unsafe_name"
    MEDIA_ENTRY_UNREADABLE = "media_entry_unreadable"
    MEDIA_DUPLICATE_RELATIVE_PATH = "media_duplicate_relative_path"


#: code → (phase, 受控安全字段名)。字段名只来自受控词表，绝不携带路径/正文/值。
CODE_SPEC: Final[dict[MigrationIssueCode, tuple[MigrationPhase, str | None]]] = {
    MigrationIssueCode.UNSAFE_SOURCE_ENTRY: (MigrationPhase.ROOT, None),
    MigrationIssueCode.SOURCE_ENTRY_SYMLINK: (MigrationPhase.ROOT, None),
    MigrationIssueCode.SOURCE_ENTRY_UNREADABLE: (MigrationPhase.ROOT, None),
    MigrationIssueCode.UNEXPECTED_SOURCE_ENTRY: (MigrationPhase.ROOT, None),
    MigrationIssueCode.PRODUCT_JSON_MISSING: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_NOT_REGULAR_FILE: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_UNREADABLE: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_INVALID_UTF8: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT: (MigrationPhase.PRODUCT, "product_json"),
    MigrationIssueCode.PRODUCT_KEY_MISSING: (MigrationPhase.PRODUCT, "product_key"),
    MigrationIssueCode.PRODUCT_KEY_INVALID_TYPE: (MigrationPhase.PRODUCT, "product_key"),
    MigrationIssueCode.PRODUCT_KEY_MISMATCH: (MigrationPhase.PRODUCT, "product_key"),
    MigrationIssueCode.UNSAFE_LEGACY_KEY: (MigrationPhase.PRODUCT, "product_key"),
    MigrationIssueCode.MEDIA_INVALID_ENTRY: (MigrationPhase.MEDIA, "media"),
    MigrationIssueCode.MEDIA_DIR_UNREADABLE: (MigrationPhase.MEDIA, "media"),
    MigrationIssueCode.MEDIA_ENTRY_SYMLINK: (MigrationPhase.MEDIA, "media"),
    MigrationIssueCode.MEDIA_ENTRY_SPECIAL: (MigrationPhase.MEDIA, "media"),
    MigrationIssueCode.MEDIA_ENTRY_UNSAFE_NAME: (MigrationPhase.MEDIA, "media"),
    MigrationIssueCode.MEDIA_ENTRY_UNREADABLE: (MigrationPhase.MEDIA, "media"),
    MigrationIssueCode.MEDIA_DUPLICATE_RELATIVE_PATH: (MigrationPhase.MEDIA, "media"),
}

#: 受控安全字段名词表（issue 可选 field 只能取这些值或 None）。
_CONTROLLED_FIELDS: Final[frozenset[str | None]] = frozenset(
    {None, "product_json", "product_key", "media"}
)

# 词法/运行时拒绝的稳定 reason token（冻结；新增须 Codex 审核）。
REASON_INVALID_TYPE: Final[str] = "invalid_type"
REASON_EMPTY: Final[str] = "empty"
REASON_NOT_ABSOLUTE: Final[str] = "not_absolute"
REASON_CONTROL_CHARACTERS: Final[str] = "control_characters"
REASON_ROOTS_IDENTICAL: Final[str] = "roots_identical"
REASON_ROOTS_NESTED: Final[str] = "roots_nested"
REASON_SOURCE_MISSING: Final[str] = "source_missing"
REASON_SOURCE_SYMLINK: Final[str] = "source_symlink"
REASON_SOURCE_NOT_DIRECTORY: Final[str] = "source_not_directory"
REASON_SOURCE_ROOT_UNREADABLE: Final[str] = "source_root_unreadable"
REASON_TARGET_SYMLINK: Final[str] = "target_symlink"
REASON_TARGET_NOT_DIRECTORY: Final[str] = "target_not_directory"
REASON_TARGET_NOT_EMPTY: Final[str] = "target_not_empty"
REASON_TARGET_UNREADABLE: Final[str] = "target_unreadable"
REASON_PLATFORM_CAPABILITY_MISSING: Final[str] = "platform_capability_missing"
REASON_NOT_CANONICAL_ABSOLUTE: Final[str] = "not_canonical_absolute"

# legacy key 单路径组件规则：ASCII、首字母/数字、只含 [A-Za-z0-9._-]、1–255 字符。
_LEGACY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
# sha256：64 位小写十六进制。
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_CANONICAL_KWARGS: Final[dict[str, Any]] = {
    # ensure_ascii=True：任意 str（含 JSON 转义可能引入的 lone surrogate）都能
    # 确定性地编码为 ASCII 字节，canonical 输出永不在 .encode() 阶段崩溃。
    "ensure_ascii": True,
    # allow_nan=False：NaN/Infinity 不是合法 JSON，确定性序列化必须拒绝而非输出。
    "allow_nan": False,
    "sort_keys": True,
    "separators": (",", ":"),
}


# ── canonical JSON 字节（确定性；无尾随换行） ──────────────────────────


def canonical_json_bytes(payload: object) -> bytes:
    """把给定 JSON 安全结构转成确定性字节（紧凑、键排序、ASCII、无尾随换行）。

    ``allow_nan=False``：任何 NaN/Infinity/-Infinity float 都会在此抛
    ``ValueError``（非法 JSON），保证 canonical 输出永远只含合法 JSON 标量。
    """
    return json.dumps(payload, **_CANONICAL_KWARGS).encode("ascii")


def _issue_sort_key(issue: "MigrationIssue") -> tuple[str, str]:
    return (issue.phase.value, issue.code.value)


# ── 输入清洗（安全、不回显值） ──────────────────────────────────────────


def _has_any_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _raise_invalid(*, field: str, reason: str) -> None:
    raise InvalidArgumentError(
        "invalid migration request",
        details={"field": field, "reason": reason},
    )


def is_safe_path_entry_name(value: object) -> bool:
    """顶层/媒体**单段条目名**是否可安全表示：str、非空、无控制字符、非 ``.``/``..``、
    无 ``/`` 分隔符、可 UTF-8 编码（无 surrogate）。允许空格与非 ASCII（可读性由上层
    决定，如 legacy key 规则更严格）。"""
    if not isinstance(value, str) or not value:
        return False
    if value in {".", ".."}:
        return False
    if "/" in value or "\\" in value:
        return False
    if _has_any_control(value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def is_safe_legacy_key(value: object) -> bool:
    """legacy product_key 是否可作 Revision 仓储单路径组件的安全 key。

    ASCII、以字母/数字开头、只含 ``[A-Za-z0-9._-]``、总长 1–255（字符=字节），因此
    不含空白、分隔符、点段与任意非 ASCII/控制字符；``.``/``..``/空串天然拒绝。
    规则只做**判定**：调用方不得对不安全 key trim/slugify/改名，须以
    ``unsafe_legacy_key`` 阻断并留给人工迁移。
    """
    if not isinstance(value, str):
        return False
    return _LEGACY_KEY_RE.fullmatch(value) is not None


def _normalize_sha256(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        _raise_invalid(field=field, reason=REASON_INVALID_TYPE)
    lowered = value.lower()
    if _SHA256_RE.fullmatch(lowered) is None:
        _raise_invalid(field=field, reason="invalid_sha256")
    return lowered


def _clean_root_path(value: object, *, field: str) -> str:
    """请求根的词法清洗：字符串、非空（strip 后）、无控制字符、绝对路径。

    只做词法检查，**不触碰文件系统**（存在性/符号链接/嵌套由执行器校验）。
    """
    if not isinstance(value, str):
        _raise_invalid(field=field, reason=REASON_INVALID_TYPE)
    stripped = value.strip()
    if not stripped:
        _raise_invalid(field=field, reason=REASON_EMPTY)
    if _has_any_control(stripped):
        _raise_invalid(field=field, reason=REASON_CONTROL_CHARACTERS)
    if not os.path.isabs(stripped):
        _raise_invalid(field=field, reason=REASON_NOT_ABSOLUTE)
    return os.path.normpath(stripped)


def _clean_media_relative_path(value: object) -> str:
    """媒体相对路径（POSIX、product 目录相对、严格位于 ``media/`` 内）。"""
    if not isinstance(value, str) or not value:
        raise InvalidArgumentError(
            "media relative_path must be a non-empty POSIX path under media/",
            details={"field": "relative_path", "reason": "invalid_type"},
        )
    if _has_any_control(value):
        raise InvalidArgumentError(
            "media relative_path must not contain control characters",
            details={"field": "relative_path", "reason": "control_characters"},
        )
    if not value.startswith("media/") or len(value) <= len("media/"):
        raise InvalidArgumentError(
            "media relative_path must stay inside the product media/ directory",
            details={"field": "relative_path", "reason": "not_under_media"},
        )
    components = value.split("/")
    if any(not component or component in {".", ".."} for component in components):
        raise InvalidArgumentError(
            "media relative_path must not contain empty or dot components",
            details={"field": "relative_path", "reason": "unsafe_components"},
        )
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidArgumentError(
            "media relative_path must be UTF-8 encodable",
            details={"field": "relative_path", "reason": "invalid_utf8"},
        ) from None
    return value


# ── 严格 JSON object 文档解析（dup 键 / 非有限数 / 非 object / 坏 UTF-8） ──


class _StrictJsonError(Exception):
    """内部：严格 JSON 校验失败。只携带稳定 reason，不携带文档内容。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reject_json_constant(constant: str) -> Any:
    raise _StrictJsonError("non_finite_number")


def _unique_key_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_non_finite_values(value: Any) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite_values(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite_values(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _StrictJsonError("non_finite_number")


def parse_product_json_document(
    content: object,
) -> tuple[dict[str, Any] | None, MigrationIssueCode | None]:
    """严格解析 product.json 文档字节。

    要求内容为不可变 bytes 且是**严格** JSON object：拒绝非 bytes（``TypeError``）、
    非 UTF-8、非法 JSON、非有限常量（``NaN``/``Infinity``/``-Infinity``，含
    ``1e999`` 溢出形态）、**任意层级**重复键、顶层非 object；失败返回固定 issue
    code（``product_json_invalid_utf8`` / ``_invalid_syntax`` /
    ``_duplicate_key`` / ``_non_finite_number`` / ``_not_object``），成功返回
    ``(解析对象, None)``。公开面不回显文档正文或输入值。
    """
    if not isinstance(content, bytes):
        raise TypeError("content must be bytes")
    if not content:
        return None, MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return None, MigrationIssueCode.PRODUCT_JSON_INVALID_UTF8
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_key_object,
        )
        _reject_non_finite_values(parsed)
    except _StrictJsonError as exc:
        code = (
            MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY
            if exc.reason == "duplicate_key"
            else MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER
        )
        return None, code
    except json.JSONDecodeError:
        return None, MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX
    if not isinstance(parsed, dict):
        return None, MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT
    return parsed, None


# ── 冻结 DTO ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MigrationRequest:
    """只读盘点请求（不可变；词法校验，零 IO）。

    - ``source_products_root`` / ``target_data_root``：调用方显式提供的**绝对**
      路径字符串（本模块只做词法校验；运行期存在性/符号链接/嵌套/空目标校验由
      ``run_inventory`` 执行并 fail-closed）。
    - ``mode``：默认 ``dry_run``；本阶段执行器对任何 mode 都只做只读盘点。
    """

    source_products_root: str
    target_data_root: str
    mode: MigrationRunMode = MigrationRunMode.DRY_RUN

    def __post_init__(self) -> None:
        if not isinstance(self.mode, MigrationRunMode):
            raise InvalidArgumentError(
                "mode must be a MigrationRunMode member",
                details={"field": "mode", "reason": REASON_INVALID_TYPE},
            )
        object.__setattr__(
            self,
            "source_products_root",
            _clean_root_path(self.source_products_root, field="source_products_root"),
        )
        object.__setattr__(
            self,
            "target_data_root",
            _clean_root_path(self.target_data_root, field="target_data_root"),
        )

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "source_products_root": self.source_products_root,
            "target_data_root": self.target_data_root,
        }

    def to_canonical_bytes(self) -> bytes:
        """确定性 JSON 字节（紧凑、键排序、无尾随换行）。"""
        return canonical_json_bytes(self.to_jsonable())


@dataclass(frozen=True, slots=True)
class MigrationIssue:
    """受控盘点问题。公开结构只含 code/phase/可选安全字段名；phase/字段名由冻结
    ``CODE_SPEC`` 从 code 派生，杜绝 code 与 phase/字段不一致，也绝不携带路径、
    JSON 正文、异常 repr 或文件内容。"""

    code: MigrationIssueCode

    def __post_init__(self) -> None:
        if not isinstance(self.code, MigrationIssueCode):
            raise TypeError("code must be a MigrationIssueCode member")

    @property
    def phase(self) -> MigrationPhase:
        return CODE_SPEC[self.code][0]

    @property
    def field(self) -> str | None:
        return CODE_SPEC[self.code][1]

    def to_jsonable(self) -> dict[str, str | None]:
        return {"code": self.code.value, "phase": self.phase.value, "field": self.field}


@dataclass(frozen=True, slots=True)
class SourceMediaEntry:
    """单个媒体文件的只读条目：product 目录相对 POSIX 路径（严格在 ``media/`` 内）、
    内容 SHA-256（64 位小写十六进制，由字节计算/校验）与字节大小。"""

    relative_path: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "relative_path", _clean_media_relative_path(self.relative_path))
        object.__setattr__(self, "sha256", _normalize_sha256(self.sha256, field="sha256"))
        if not isinstance(self.size, int) or isinstance(self.size, bool) or self.size < 0:
            raise InvalidArgumentError(
                "media entry size must be a non-negative integer",
                details={"field": "size", "reason": REASON_INVALID_TYPE},
            )

    def to_jsonable(self) -> dict[str, Any]:
        return {"relative_path": self.relative_path, "sha256": self.sha256, "size": self.size}


@dataclass(frozen=True, slots=True)
class SourceProductSnapshot:
    """READY 商品的只读内容快照（不可变）。

    - ``product_key``：逻辑权威 legacy key（与源目录名精确核对且安全，可作
      Revision 仓储单路径组件）；绝不接受调用方覆盖哈希。
    - ``product_json``：product.json 的**原始不可变字节**（严格 JSON object
      校验通过后原样保存，不重新序列化）。
    - ``media_entries``：按 ``relative_path`` 严格升序、无重复的媒体条目；每个
      条目只保存相对路径/大小/内容哈希（媒体本体不拷入快照，由后续 Apply 依
      报告源根 + 相对路径读取并校验哈希）。
    - ``product_json_sha256`` / ``source_sha256``：由字节确定性计算的只读属性。
    """

    schema_version: ClassVar[int] = SCHEMA_VERSION
    product_key: str
    product_json: bytes
    media_entries: tuple[SourceMediaEntry, ...]

    def __post_init__(self) -> None:
        if not is_safe_legacy_key(self.product_key):
            raise InvalidArgumentError(
                "product_key must be a safe legacy key",
                details={"field": "product_key", "reason": "unsafe_legacy_key"},
            )
        if not isinstance(self.product_json, bytes):
            raise TypeError("product_json must be bytes")
        parsed, code = parse_product_json_document(self.product_json)
        if code is not None or parsed is None:
            reason = code.value if code is not None else REASON_INVALID_TYPE
            raise InvalidArgumentError(
                "product_json must be a strict JSON object document",
                details={"field": "product_json", "reason": reason},
            )
        if not isinstance(self.media_entries, tuple):
            object.__setattr__(self, "media_entries", tuple(self.media_entries))
        entries = self.media_entries
        if not all(isinstance(entry, SourceMediaEntry) for entry in entries):
            raise TypeError("media_entries must contain SourceMediaEntry instances")
        previous: str | None = None
        for entry in entries:
            if previous is not None and entry.relative_path <= previous:
                raise InvalidArgumentError(
                    "media_entries must be strictly sorted by relative_path without duplicates",
                    details={"field": "media_entries", "reason": "not_sorted_unique"},
                )
            previous = entry.relative_path

    @property
    def product_json_sha256(self) -> str:
        """由 ``product_json`` 原始字节计算的小写 SHA-256（不接受覆盖）。"""
        return hashlib.sha256(self.product_json).hexdigest()

    @property
    def source_sha256(self) -> str:
        """稳定源指纹：product.json 行 + 按 relative_path 升序的媒体行，覆盖每个文件
        的相对路径、大小与内容哈希（行格式见模块 docstring）。"""
        rows: list[tuple[str, int, str]] = [
            ("product.json", len(self.product_json), self.product_json_sha256)
        ]
        rows.extend((entry.relative_path, entry.size, entry.sha256) for entry in self.media_entries)
        lines = [f"{rel}\t{size}\t{sha}" for rel, size, sha in rows]
        canonical = ("\n".join(lines) + "\n").encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def to_jsonable(self) -> dict[str, Any]:
        """公开结构：只含哈希/路径/大小，**不嵌入 product.json 正文**。"""
        return {
            "schema_version": self.schema_version,
            "product_key": self.product_key,
            "product_json_sha256": self.product_json_sha256,
            "source_sha256": self.source_sha256,
            "media": [entry.to_jsonable() for entry in self.media_entries],
        }

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())


@dataclass(frozen=True, slots=True)
class ProductMigrationReport:
    """单商品盘点结果（不可变）。

    - ``status``：``ready`` / ``blocked`` / ``already_migrated``。
    - ``source_dir``：源根下目录条目名 = 受控占位身份（顶层唯一；名称安全可表示）。
    - ``product_key``：product.json 顶层 ``product_key`` 值（当它解析为字符串时），
      与 ``source_dir`` 精确核对；不一致/缺失/类型错时为 None 或保留原值供人工。
    - ``issues``：排序（phase, code）且去重的问题。
    - ``snapshot``：仅 READY 商品携带（其 ``product_key`` 与 ``source_dir`` 严格
      相等）。

    允许形态（不变量）：

    - READY：issues 为空、snapshot 非空、``product_key == source_dir ==
      snapshot.product_key``。
    - BLOCKED：**至少一个 issue**、snapshot 恒为 None（``product_key`` 可空）。
    - ALREADY_MIGRATED：issues 恒为空、snapshot 恒为 None；``product_key`` 可为
      字符串（已迁移的 legacy key）或 None（后续编排仅在已确认迁移的上下文中构造
      本状态，本阶段 ``run_inventory`` 不产出）。
    """

    status: ProductMigrationStatus
    source_dir: str
    product_key: str | None = None
    issues: tuple[MigrationIssue, ...] = ()
    snapshot: SourceProductSnapshot | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, ProductMigrationStatus):
            raise TypeError("status must be a ProductMigrationStatus member")
        if not is_safe_path_entry_name(self.source_dir):
            raise InvalidArgumentError(
                "source_dir must be a safe single-segment entry name",
                details={"field": "source_dir", "reason": "unsafe_source_dir"},
            )
        if self.product_key is not None and not isinstance(self.product_key, str):
            raise InvalidArgumentError(
                "product_key must be a string or None",
                details={"field": "product_key", "reason": REASON_INVALID_TYPE},
            )
        if not isinstance(self.issues, tuple):
            object.__setattr__(self, "issues", tuple(self.issues))
        issues = self.issues
        if not all(isinstance(issue, MigrationIssue) for issue in issues):
            raise TypeError("issues must contain MigrationIssue instances")
        previous: tuple[str, str] | None = None
        for issue in issues:
            key = _issue_sort_key(issue)
            if previous is not None and key <= previous:
                raise InvalidArgumentError(
                    "issues must be strictly sorted by (phase, code) without duplicates",
                    details={"field": "issues", "reason": "not_sorted_unique"},
                )
            previous = key
        if self.snapshot is not None and not isinstance(self.snapshot, SourceProductSnapshot):
            raise TypeError("snapshot must be a SourceProductSnapshot or None")
        if self.status is ProductMigrationStatus.READY:
            if self.snapshot is None or issues:
                raise InvalidArgumentError(
                    "ready records must carry an empty issue list and a snapshot",
                    details={"field": "status", "reason": "invalid_ready"},
                )
            if self.product_key != self.source_dir or self.snapshot.product_key != self.source_dir:
                raise InvalidArgumentError(
                    "ready product_key/snapshot must equal source_dir",
                    details={"field": "product_key", "reason": "key_mismatch"},
                )
        elif self.status is ProductMigrationStatus.BLOCKED:
            if not issues:
                raise InvalidArgumentError(
                    "blocked records must carry at least one issue",
                    details={"field": "issues", "reason": "blocked_without_issue"},
                )
        elif issues:
            raise InvalidArgumentError(
                "already_migrated records must carry an empty issue list",
                details={"field": "issues", "reason": "already_migrated_with_issue"},
            )
        if self.status is not ProductMigrationStatus.READY and self.snapshot is not None:
            raise InvalidArgumentError(
                "only ready records may carry a snapshot",
                details={"field": "snapshot", "reason": "snapshot_on_non_ready"},
            )

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "source_dir": self.source_dir,
            "product_key": self.product_key,
            "issues": [issue.to_jsonable() for issue in self.issues],
            "snapshot": self.snapshot.to_jsonable() if self.snapshot is not None else None,
        }

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())


@dataclass(frozen=True, slots=True)
class MigrationReport:
    """整树只读盘点结果（不可变）。

    - ``schema_version`` 固定为 ``SCHEMA_VERSION``。
    - ``source_products_root`` / ``target_data_root``：**调用方显式提供的清洗后
      canonical absolute lexical 路径**（非空、绝对、无控制字符、normpath 后等于
      自身）；本 DTO 构造**不做任何 IO / realpath**（不检查存在性、不解析符号链接）
      ——``run_inventory`` 在执行时产出其 realpath 结果填入本 DTO。
    - ``root_issues``：顶层非候选条目问题（phase 恒为 root，排序去重）。
    - ``products``：按 ``source_dir`` 严格升序且无重复的单商品记录。
    """

    schema_version: ClassVar[int] = SCHEMA_VERSION
    source_products_root: str
    target_data_root: str
    mode: MigrationRunMode
    root_issues: tuple[MigrationIssue, ...]
    products: tuple[ProductMigrationReport, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.mode, MigrationRunMode):
            raise TypeError("mode must be a MigrationRunMode member")
        for field in ("source_products_root", "target_data_root"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value:
                raise InvalidArgumentError(
                    "report roots must be absolute non-empty path strings",
                    details={"field": field, "reason": REASON_INVALID_TYPE},
                )
            if not os.path.isabs(value) or _has_any_control(value):
                raise InvalidArgumentError(
                    "report roots must be clean canonical absolute lexical paths",
                    details={"field": field, "reason": REASON_NOT_CANONICAL_ABSOLUTE},
                )
            if os.path.normpath(value) != value:
                raise InvalidArgumentError(
                    "report roots must equal their own normpath",
                    details={"field": field, "reason": REASON_NOT_CANONICAL_ABSOLUTE},
                )
        if not isinstance(self.root_issues, tuple):
            object.__setattr__(self, "root_issues", tuple(self.root_issues))
        if not isinstance(self.products, tuple):
            object.__setattr__(self, "products", tuple(self.products))
        previous_issue: tuple[str, str] | None = None
        for issue in self.root_issues:
            if not isinstance(issue, MigrationIssue) or issue.phase is not MigrationPhase.ROOT:
                raise InvalidArgumentError(
                    "root_issues must only contain root-phase issues",
                    details={"field": "root_issues", "reason": "invalid_phase"},
                )
            key = _issue_sort_key(issue)
            if previous_issue is not None and key <= previous_issue:
                raise InvalidArgumentError(
                    "root_issues must be strictly sorted without duplicates",
                    details={"field": "root_issues", "reason": "not_sorted_unique"},
                )
            previous_issue = key
        if not all(isinstance(record, ProductMigrationReport) for record in self.products):
            raise TypeError("products must contain ProductMigrationReport instances")
        previous_dir: str | None = None
        for record in self.products:
            if previous_dir is not None and record.source_dir <= previous_dir:
                raise InvalidArgumentError(
                    "products must be strictly sorted by source_dir without duplicates",
                    details={"field": "products", "reason": "not_sorted_unique"},
                )
            previous_dir = record.source_dir

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode.value,
            "source_products_root": self.source_products_root,
            "target_data_root": self.target_data_root,
            "root_issues": [issue.to_jsonable() for issue in self.root_issues],
            "products": [record.to_jsonable() for record in self.products],
        }

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())
