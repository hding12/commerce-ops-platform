"""Intake Session / Proposal 纯数据合同（S3-03A；plans/2026-09-05-v2-s3-03-proposal-review-apply-contract.md §2/§3/§5）。

本模块只冻结**纯 Application 数据合同**（Python 标准库 + 已冻结
``application.contracts``），**不含** SQLite / 文件 IO / Apply / Web / Worker /
AI 编排 / product-ingest 依赖；``IntakeSessionRepository`` 只声明
``typing.Protocol``，由 S3-03B 实现。

公开对象：

- ``IntakeSessionStatus``：固定 7 态（draft / ai_running / review /
  needs_regeneration / applying / applied / abandoned）。
- ``Confidence``：``high`` / ``medium`` / ``low``（低置信度不是 Apply Error）。
- ``MediaRole``（hero / detail / unused）与 ``FieldScope``（product / style /
  variant）：编辑操作参数 token。
- 不可变 DTO：``EvidenceItem`` / ``ControlledValue`` / ``ProposalField`` /
  ``DraftVariant`` / ``DraftStyle`` / ``ProposalDraft`` / ``IntakeSession``。
  全部构造即 fail-closed 校验；``repr`` 只输出 ``名称(<redacted>)``，
  不泄漏任何动态内容。
- ``IntakeSessionRepository``：repository Port（仅 Protocol）。

通用规则（冻结并记录取舍，改动须 Codex 审核）：

- 正式业务文本 es-CL；中文用于 label/explanation/summary（本层只做清洗，
  不校验语言）。
- 任意结构化字段值（``value_json`` / ``original_ai_value_json``）必须是
  **canonical JSON object 文本**：UTF-8、顶层 object、object 键按码点排序、
  无空白、数字只允许 JSON 整数（拒绝任何 float 字面量 = binary float，拒绝
  NaN/Infinity/-Infinity 及溢出）、任意层级拒绝重复键；比较用文本相等即可
  （canonical 形式唯一）。
- ``input_manifest_json`` 为 S3-01 产物的**不透明** bytes（strict JSON
  object：拒绝重复键与非有限数，**不做**键排序要求 —— 对齐 S1-01b
  ``files.py`` 快照语义，可含有限 float）；不解析其内容，只整体保存。
- 受控候选值保存稳定 ``code`` + 西语 ``label_es``。
- 人工编辑：``manually_edited=true`` 时保留 ``original_ai_value_json``；
  ``manually_edited=false`` 时 ``value_json == original_ai_value_json``
  （构造即强制的结构不变量）。
- 结构不变量：至少一个 Style、至少一个 Variant；style_id 全局唯一、
  variant_id 全局唯一、容器内 field_key 唯一、角色内 media_id 唯一；
  已绑定媒体不得同时出现在 unused 列表。
- 会话还保存**临时** ``input_text``（原始自然语言，不进入正式 Revision）与
  至多一份当前/最近 AI Run 的 ``AiRunAudit``（run_id / 冻结 Profile 摘要
  白名单 / 终态 / 起止时间 / errors·warnings / 模型 raw_text；**不含**
  credential/secret）。input_text 与审计 raw_text 均为内部值：不进入正式
  Revision、公开错误或普通日志，`repr` 一律 ``<redacted>``。APPLIED 后可经
  review ``clear_input_text`` 清空 input_text；APPLIED 只保留最终 Apply 对应
  AI Run 的审计（review ``mark_applied`` 归一）。
- 乐观并发 ``version``：每次状态变更/编辑操作（review.py）返回
  ``version+1`` 的新 Session；Repository ``save`` 采用线性化 CAS
  （存储版本 == expected_version 且 session.version == expected_version+1
  才成功，成功后存储版本精确 +1）。
- 任何失败抛 ``InvalidArgumentError``，details 只含固定 ``field`` / ``reason``，
  永不回显输入值、repr、路径或秘密值。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

# ---------------------------------------------------------------------------
# 固定上限与模式
# ---------------------------------------------------------------------------

_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_MACHINE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_VERSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KEBAB_TOKEN_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

MAX_SESSION_ID = 128
MAX_IDENTITY = 200
MAX_NAME_ES = 2000
MAX_REVIEW_NAME = 500
MAX_HERO_VERSION_NAME = 200
MAX_LABEL_ZH = 500
MAX_EXPLANATION_ZH = 4000
MAX_SUMMARY_ZH = 2000
MAX_MACHINE_TOKEN = 128
MAX_INPUT_TEXT = 200_000  # 临时自然语言输入（不入正式 Revision）
MAX_AUDIT_RAW_TEXT = 200_000  # 模型 raw_text（仅审计）
MAX_ISSUE_CODE = 200  # 审计 errors/warnings code 长度上限

DEFAULT_HERO_VERSION_NAME = "首版主图"

#: 通用「AI 新类目（待补适配器）」保留 token（追加须 Codex 审核）。它不是真实
#: 品类名，也**不注册**进 ``ProductTypeRegistry``；用于未登记品类先生成可持久化
#: 的临时审核草稿，基础事实仍写在 ``product_fields``。
PENDING_PRODUCT_TYPE_KEY = "ai-unclassified"
PENDING_ADAPTER_VERSION = "pending"
PENDING_PRODUCT_TYPE_LABEL_ES = "AI 识别新类目（待补适配器）"
#: 通用保留类型缺少 LLM 候选时的稳定 unknown 候选（不是渠道 ID，也不注册进
#: Registry）：保证 generic 草稿总有可持久化的初始品类候选。
UNKNOWN_PRODUCT_TYPE_CANDIDATE = "categoria_desconocida"
#: AI 新类目候选西语标签的长度上限。
MAX_PRODUCT_TYPE_CANDIDATE_LABEL = 200

# AI Run 最小审计的 Profile 摘要白名单键（冻结配置摘要；不含 credential_ref /
# parameters / 任何敏感键 —— 白名单之外的键构造即拒绝，fail-closed）。
PROFILE_SUMMARY_KEYS = frozenset(
    {
        "profile_key",
        "task_type",
        "provider_kind",
        "base_url",
        "model",
        "prompt_version",
        "schema_version",
        "capabilities",
    }
)


def _fail(field: str, reason: str, message: str) -> None:
    """抛出稳定错误（details 只含 field + reason，不回显输入值）。"""
    raise InvalidArgumentError(message, details={"field": field, "reason": reason})


def _has_forbidden_control(value: str, *, allow_line_breaks: bool) -> bool:
    if allow_line_breaks:
        return any((ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r" for ch in value)
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


# ---------------------------------------------------------------------------
# 清洗助手
# ---------------------------------------------------------------------------


def _clean_opaque(value: object, *, field: str, max_length: int = 255) -> str:
    """不透明 token：字母/数字开头，仅 [A-Za-z0-9._-]，无空白/控制/路径分隔符。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        _fail(field, "empty", f"{field} must not be empty")
    if len(stripped) > max_length or _OPAQUE_TOKEN_RE.fullmatch(stripped) is None:
        _fail(field, "invalid_token", f"{field} must be an opaque token without path separators or whitespace")
    return stripped


def _clean_kebab(value: object, *, field: str, max_length: int = 200) -> str:
    """小写 ASCII kebab-case（product key / key 候选）：无空格；大写输入归一为小写。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    lowered = value.strip().lower()
    if not lowered:
        _fail(field, "empty", f"{field} must not be empty")
    if len(lowered) > max_length or _KEBAB_TOKEN_RE.fullmatch(lowered) is None:
        _fail(field, "invalid_token", f"{field} must be lowercase ASCII kebab-case without spaces")
    return lowered


def _clean_sha256(value: object, *, field: str) -> str:
    """canonical Apply 计划哈希（``apply_plan_sha256``）：**只接受**恰好 64 位小写
    十六进制，**绝不归一化/改写输入**。

    与 ``application.contracts.revisions`` 的 sha256（先 strip 再小写归一）不同：
    本值是计划身份的一部分，任何大小写/空白/长度漂移都必须 fail-closed ——
    大写输入不会静默小写后当作同一计划。非 str / 非 64 位小写 hex（含空串、
    大写、带空白、其它字符、长度不符）一律拒绝，reason ``invalid_sha256``，
    details 不回显输入值。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    if _SHA256_HEX_RE.fullmatch(value) is None:
        _fail(field, "invalid_sha256", f"{field} must be 64 lowercase hexadecimal characters")
    return value


def _clean_identity(value: object, *, field: str) -> str:
    """身份 token（created_by 等）：去首尾空白、非空、无控制字符、长度上限。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        _fail(field, "empty", f"{field} must not be empty")
    if len(stripped) > MAX_IDENTITY:
        _fail(field, "too_long", f"{field} is too long")
    if _has_forbidden_control(stripped, allow_line_breaks=False):
        _fail(field, "control_characters", f"{field} must not contain control characters")
    return stripped


def _clean_text(value: object, *, field: str, max_length: int) -> str:
    """必填自由文本：去首尾空白、非空、无非法控制字符、长度上限。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        _fail(field, "empty", f"{field} must not be empty")
    if len(stripped) > max_length:
        _fail(field, "too_long", f"{field} is too long")
    if _has_forbidden_control(stripped, allow_line_breaks=True):
        _fail(field, "control_characters", f"{field} must not contain control characters")
    return stripped


def _clean_machine(value: object, *, field: str) -> str:
    """稳定机器 token（field_key / 证据类型 / 问题码 / product_type_key）。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        _fail(field, "empty", f"{field} must not be empty")
    if len(stripped) > MAX_MACHINE_TOKEN or _MACHINE_TOKEN_RE.fullmatch(stripped) is None:
        _fail(field, "invalid_token", f"{field} must be a lowercase machine token without spaces")
    return stripped


def _clean_version_token(value: object, *, field: str) -> str:
    """版本 token（adapter_version 等）。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        _fail(field, "empty", f"{field} must not be empty")
    if _VERSION_TOKEN_RE.fullmatch(stripped) is None:
        _fail(field, "invalid_token", f"{field} must be a version token without spaces")
    return stripped


def _clean_unique_machine_tokens(value: object, *, field: str) -> tuple[str, ...]:
    """有序且唯一的问题码 token 列表（proposal 级 warnings/errors）。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        _fail(field, "invalid_type", f"{field} must be an iterable of machine tokens")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        token = _clean_machine(item, field=field)
        if token in seen:
            _fail(field, "duplicate_token", f"{field} must not contain duplicates")
        seen.add(token)
        result.append(token)
    return tuple(result)


def _coerce_enum(enum_cls: type[StrEnum], value: object, *, field: str) -> StrEnum:
    if isinstance(value, enum_cls):
        return value
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string or enum")
    try:
        return enum_cls(value)
    except ValueError:
        _fail(field, "unknown_enum", f"{field} has an unknown enum value")


def _clean_non_negative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(field, "invalid_type", f"{field} must be an integer")
    if value < 0:
        _fail(field, "invalid_version", f"{field} must not be negative")
    return value


def _normalize_time(value: object | None, *, field: str) -> datetime:
    if value is None:
        return utc_now()
    if not isinstance(value, datetime):
        _fail(field, "invalid_type", f"{field} must be a datetime")
    try:
        ensured = ensure_aware_datetime(value, field=field)
    except (TypeError, ValueError):
        _fail(field, "invalid_datetime", f"{field} must be timezone-aware")
    return ensured.astimezone(timezone.utc)


def _iterable_of(value: object, cls: type, *, field: str) -> tuple:
    """容器成员必须是 cls 实例；None → ()。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        _fail(field, "invalid_type", f"{field} must be an iterable")
    items = tuple(value)
    if not all(isinstance(item, cls) for item in items):
        _fail(field, "invalid_type", f"{field} contains an invalid element")
    return items


def _ensure_unique_strs(values: Iterable[str], *, field: str, reason: str) -> None:
    seen: set[str] = set()
    for item in values:
        if item in seen:
            _fail(field, reason, f"{field} must not contain duplicates")
        seen.add(item)


def _ensure_unique_field_keys(fields: Iterable["ProposalField"], *, field: str) -> None:
    seen: set[str] = set()
    for item in fields:
        if item.field_key in seen:
            _fail(field, "duplicate_field_key", "field keys must be unique within a container")
        seen.add(item.field_key)


def _ensure_unique_controlled_codes(values: Iterable["ControlledValue"], *, field: str) -> None:
    seen: set[str] = set()
    for item in values:
        if item.code in seen:
            _fail(field, "duplicate_code", f"{field} must not contain duplicate codes")
        seen.add(item.code)


def _clean_optional_long_text(value: object, *, field: str, max_length: int) -> str | None:
    """可选长自由文本（input_text / raw_text）：允许 \\t/\\n/\\r，空值归一为 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > max_length:
        _fail(field, "too_long", f"{field} is too long")
    if _has_forbidden_control(stripped, allow_line_breaks=True):
        _fail(field, "control_characters", f"{field} must not contain control characters")
    return stripped


def _clean_issue_codes(value: object, *, field: str) -> tuple[str, ...]:
    """审计 errors/warnings：**稳定 machine code**（拒绝空格/自由文本），保序并允许重复。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        _fail(field, "invalid_type", f"{field} must be an iterable")
    result: list[str] = []
    for item in value:
        result.append(_clean_machine(item, field=field))
    return tuple(result)


def _validate_profile_summary_text(value: object, *, field: str) -> str:
    """冻结 Profile 摘要：canonical JSON object 文本，键必须**恰好等于**
    ``PROFILE_SUMMARY_KEYS`` 白名单（拒绝空对象、缺键、多余/敏感键如
    credential_ref / parameters）；``capabilities`` 为 str 列表、其余为 str。
    通过后原样返回（含 canonical 逐字节等价）。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    parsed = _decode_strict_object(value, field=field, reject_float=True)
    if _canonical_dumps(parsed) != value:
        _fail(field, "non_canonical", f"{field} must be canonical JSON text")
    keys = set(parsed.keys())
    extra = keys - PROFILE_SUMMARY_KEYS
    if extra:
        _fail(
            field,
            "unknown_profile_key",
            f"{field} must only carry frozen profile summary keys (no credentials or parameters)",
        )
    missing = PROFILE_SUMMARY_KEYS - keys
    if missing:
        _fail(field, "missing_profile_key", f"{field} must carry every frozen profile summary key")
    for key, item in parsed.items():
        if key == "capabilities":
            if not isinstance(item, list) or not all(isinstance(entry, str) for entry in item):
                _fail(field, "invalid_type", f"{field}.capabilities must be a string array")
        elif not isinstance(item, str):
            _fail(field, "invalid_type", f"{field}.{key} must be a string")
    return value


# ---------------------------------------------------------------------------
# strict / canonical JSON 助手（错误不回显内容）
# ---------------------------------------------------------------------------


class _StrictJsonError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reject_constant(constant: str) -> Any:
    raise _StrictJsonError("non_finite_number")


def _unique_object_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_float_literal(token: str) -> Any:
    raise _StrictJsonError("binary_float")


def _reject_nonfinite_values(value: Any) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _reject_nonfinite_values(item)
    elif isinstance(value, list):
        for item in value:
            _reject_nonfinite_values(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _StrictJsonError("non_finite_number")


def _canonical_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _decode_strict_object(text: str, *, field: str, reject_float: bool) -> dict[str, Any]:
    """解码 strict JSON object 文本。

    ``reject_float=True`` 时任何 float 字面量（binary float）一律拒绝（canonical
    数字只允许整数）；任意层级重复键、NaN/Infinity/-Infinity、溢出为 inf、
    顶层非 object 全部拒绝。错误不含文档内容。
    """
    if not isinstance(text, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_object_hook,
            parse_constant=_reject_constant,
            parse_float=_reject_float_literal if reject_float else float,
        )
        _reject_nonfinite_values(parsed)
    except _StrictJsonError as exc:
        _fail(field, exc.reason, f"{field} violates strict JSON rules")
    except json.JSONDecodeError:
        _fail(field, "invalid_json", f"{field} must contain a valid JSON document")
    if not isinstance(parsed, dict):
        _fail(field, "not_json_object", f"{field} must decode to a JSON object")
    return parsed


def _validate_canonical_object_text(value: object, *, field: str) -> str:
    """要求 ``value`` 为 canonical JSON object 文本；通过则原样返回（含逐字节等价）。"""
    if not isinstance(value, str):
        _fail(field, "invalid_type", f"{field} must be a string")
    parsed = _decode_strict_object(value, field=field, reject_float=True)
    if _canonical_dumps(parsed) != value:
        _fail(field, "non_canonical", f"{field} must be canonical JSON text")
    return value


def _json_safe_structure(value: object, *, field: str, depth: int = 0) -> Any:
    """把 Python 值递归转换为 JSON-safe 结构（None/bool/int/str/dict/list）。"""
    if depth > 64:
        _fail(field, "invalid_type", f"{field} is nested too deeply")
    if value is None or isinstance(value, bool) or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # binary float / NaN / Infinity：canonical JSON 数字只允许整数
        _fail(field, "binary_float", "canonical JSON must not contain float numbers")
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(field, "invalid_type", f"{field} mapping keys must be strings")
            result[key] = _json_safe_structure(item, field=field, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_safe_structure(item, field=field, depth=depth + 1) for item in value]
    _fail(field, "invalid_type", f"{field} must only contain JSON-safe values")


def _manifest_strict_object_bytes(value: object, *, field: str) -> bytes:
    """input manifest：不可变 bytes 且内容为 strict JSON object（非排序要求，可含有限 float）。"""
    if not isinstance(value, bytes):
        _fail(field, "invalid_type", f"{field} must be bytes")
    if not value:
        _fail(field, "empty", f"{field} must not be empty")
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        _fail(field, "invalid_utf8", f"{field} must be UTF-8 encoded JSON")
    _decode_strict_object(text, field=field, reject_float=False)
    return value


def _redacted_repr(name: str) -> str:
    return f"{name}(<redacted>)"


# ---------------------------------------------------------------------------
# 固定枚举
# ---------------------------------------------------------------------------


class IntakeSessionStatus(StrEnum):
    """Intake Session 固定状态机 token（§2）。"""

    DRAFT = "draft"
    AI_RUNNING = "ai_running"
    REVIEW = "review"
    NEEDS_REGENERATION = "needs_regeneration"
    APPLYING = "applying"
    APPLIED = "applied"
    ABANDONED = "abandoned"


class Confidence(StrEnum):
    """字段置信度（低置信度不是 Apply Error）。"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ProductTypeMatchStatus(StrEnum):
    """VLM 初始品类候选的确定性解析状态。"""

    MATCHED = "matched"
    UNKNOWN = "unknown"
    AMBIGUOUS = "ambiguous"
    MANUAL = "manual"


class MediaRole(StrEnum):
    """媒体角色（审核编辑操作参数）。"""

    HERO = "hero"
    DETAIL = "detail"
    UNUSED = "unused"


class FieldScope(StrEnum):
    """字段容器作用域（审核编辑操作参数）。"""

    PRODUCT = "product"
    STYLE = "style"
    VARIANT = "variant"


class AiRunAuditStatus(StrEnum):
    """AI Run 最小审计的终态 token（running 仅在 AI_RUNNING 会话中允许）。"""

    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # 人工接管生成的 Proposal 来源。此状态不代表模型成功，且 profile 摘要
    # 必须明确标记为 manual；失败/取消的原始 AI 审计仍由 Session 保留。
    MANUAL = "manual"


_RUNNABLE_RESUME_STATUSES = frozenset(
    {IntakeSessionStatus.DRAFT, IntakeSessionStatus.REVIEW, IntakeSessionStatus.NEEDS_REGENERATION}
)


# ---------------------------------------------------------------------------
# AI Run 最小审计（会话级内部审计值；不进入正式 Revision）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AiRunAudit:
    """当前/最近一次 AI Run 的最小审计（不可变；构造即校验）。

    成员：``run_id``、冻结 ``profile_summary``（canonical JSON object 文本，
    键为 ``PROFILE_SUMMARY_KEYS`` 白名单 —— **不含** credential/secret/parameters）、
    ``status``（running/success/failed/cancelled）、``started_at``、
    ``finished_at``（running 为 None）、有序 ``errors``/``warnings``（稳定
    code，允许重复以保真 AiRunResult）、模型 ``raw_text``。

    边界（与 plan §9.5「AI Run 留存」一致）：

    - raw_text / profile_summary 属**内部审计值**：不进入正式 Revision、公开
      错误或普通日志；本对象不提供 ``to_public``，``repr`` 只输出
      ``AiRunAudit(<redacted>)``，绝不回显 raw_text / 摘要内容。
    - ``input_text`` 与 ``raw_text`` 一律不参与任何公开序列化。

    构造即校验：RUNNING 不得携带 finished_at/errors/warnings/raw_text；
    终态必须有 finished_at 且不得早于 started_at。
    """

    run_id: str
    profile_summary: str
    status: AiRunAuditStatus
    started_at: datetime
    finished_at: datetime | None
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    raw_text: str | None

    def __init__(
        self,
        *,
        run_id: object,
        profile_summary: object,
        status: object,
        started_at: object,
        finished_at: object = None,
        errors: object = (),
        warnings: object = (),
        raw_text: object = None,
    ) -> None:
        cleaned_status = _coerce_enum(AiRunAuditStatus, status, field="status")
        cleaned_started = _normalize_time(started_at, field="started_at")
        cleaned_finished: datetime | None = None
        if finished_at is not None:
            cleaned_finished = _normalize_time(finished_at, field="finished_at")
        cleaned_errors = _clean_issue_codes(errors, field="errors")
        cleaned_warnings = _clean_issue_codes(warnings, field="warnings")
        cleaned_raw = _clean_optional_long_text(raw_text, field="raw_text", max_length=MAX_AUDIT_RAW_TEXT)
        if cleaned_status is AiRunAuditStatus.RUNNING:
            if (
                cleaned_finished is not None
                or cleaned_errors
                or cleaned_warnings
                or cleaned_raw is not None
            ):
                _fail(
                    "status",
                    "invalid_running_audit",
                    "a running audit must not carry finished_at, errors, warnings or raw_text",
                )
        else:
            if cleaned_finished is None:
                _fail("finished_at", "requires_finished_at", "a finished audit requires finished_at")
            if cleaned_finished < cleaned_started:
                _fail("finished_at", "invalid_time", "finished_at must not be before started_at")
        object.__setattr__(self, "run_id", _clean_opaque(run_id, field="run_id"))
        object.__setattr__(self, "profile_summary", _validate_profile_summary_text(profile_summary, field="profile_summary"))
        object.__setattr__(self, "status", cleaned_status)
        object.__setattr__(self, "started_at", cleaned_started)
        object.__setattr__(self, "finished_at", cleaned_finished)
        object.__setattr__(self, "errors", cleaned_errors)
        object.__setattr__(self, "warnings", cleaned_warnings)
        object.__setattr__(self, "raw_text", cleaned_raw)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# ---------------------------------------------------------------------------
# 叶子 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class EvidenceItem:
    """单条字段证据（不可变）：稳定 evidence_type + 不透明 source_id + 中文摘要。"""

    evidence_type: str
    source_id: str
    summary_zh: str

    def __init__(self, evidence_type: object, source_id: object, summary_zh: object) -> None:
        object.__setattr__(self, "evidence_type", _clean_machine(evidence_type, field="evidence_type"))
        object.__setattr__(self, "source_id", _clean_opaque(source_id, field="source_id"))
        object.__setattr__(self, "summary_zh", _clean_text(summary_zh, field="summary_zh", max_length=MAX_SUMMARY_ZH))

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ControlledValue:
    """受控候选值（不可变）：稳定 code + 西语显示值 label_es。"""

    code: str
    label_es: str

    def __init__(self, code: object, label_es: object) -> None:
        object.__setattr__(self, "code", _clean_opaque(code, field="code"))
        object.__setattr__(self, "label_es", _clean_text(label_es, field="label_es", max_length=MAX_NAME_ES))

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ProposalField:
    """一条字段建议（不可变；§3.2）。

    - 稳定 ``field_key``；作用域由所在容器（Product/Style/Variant）决定，
      不在字段内重复保存 owner。
    - ``value_json`` 当前值；``original_ai_value_json`` AI 原始建议
      （canonical JSON object 文本）。
    - 人工编辑只改 ``value_json`` 并置 ``manually_edited=true``，保留原始建议；
      ``manually_edited=false`` 时值必须与原始建议一致（结构不变量）。
    - 有序 ``evidence``、有序唯一 ``warning_codes``、``confidence``。
    - ``label_zh`` / ``explanation_zh`` 为中文审核文案。
    """

    field_key: str
    value_json: str
    original_ai_value_json: str
    label_zh: str
    explanation_zh: str
    confidence: Confidence
    evidence: tuple[EvidenceItem, ...]
    warning_codes: tuple[str, ...]
    manually_edited: bool

    def __init__(
        self,
        field_key: object,
        value_json: object,
        original_ai_value_json: object,
        label_zh: object,
        explanation_zh: object,
        confidence: object,
        evidence: object = (),
        warning_codes: object = (),
        manually_edited: object = False,
    ) -> None:
        if not isinstance(manually_edited, bool):
            _fail("manually_edited", "invalid_type", "manually_edited must be a bool")
        cleaned_value = _validate_canonical_object_text(value_json, field="value_json")
        cleaned_original = _validate_canonical_object_text(original_ai_value_json, field="original_ai_value_json")
        if not manually_edited and cleaned_value != cleaned_original:
            _fail("manually_edited", "manually_edited_invariant", "unedited values must equal the AI original suggestion")
        cleaned_evidence = _iterable_of(evidence, EvidenceItem, field="evidence")
        cleaned_warnings = _clean_unique_machine_tokens(warning_codes, field="warning_codes")
        object.__setattr__(self, "field_key", _clean_machine(field_key, field="field_key"))
        object.__setattr__(self, "value_json", cleaned_value)
        object.__setattr__(self, "original_ai_value_json", cleaned_original)
        object.__setattr__(self, "label_zh", _clean_text(label_zh, field="label_zh", max_length=MAX_LABEL_ZH))
        object.__setattr__(
            self, "explanation_zh", _clean_text(explanation_zh, field="explanation_zh", max_length=MAX_EXPLANATION_ZH)
        )
        object.__setattr__(self, "confidence", _coerce_enum(Confidence, confidence, field="confidence"))
        object.__setattr__(self, "evidence", cleaned_evidence)
        object.__setattr__(self, "warning_codes", cleaned_warnings)
        object.__setattr__(self, "manually_edited", manually_edited)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# ---------------------------------------------------------------------------
# ProposalDimension（唯一 color/size 选择；不可变）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ProposalDimension:
    """Variant 的单个 color/size 维度建议（不可变；构造即校验，Codex follow-up #3）。

    每个维度只有**一个**当前选择：``current``（ControlledValue | None；None =
    维度不适用）与 AI 原始建议 ``original_ai_value``（ControlledValue | None）
    分开保存，可人工调整名称/值并标记 ``manually_edited``；未人工编辑时
    ``current == original_ai_value``（含双双 None）的结构不变量在构造时强制。
    ``confidence`` 可为 None（人工从无到有设置时无 AI 置信度）；有序
    ``evidence`` 与有序唯一 ``warning_codes`` 沿用字段规则。
    维度不存在时 DraftVariant 对应字段为 None（不适用）。
    """

    current: ControlledValue | None
    original_ai_value: ControlledValue | None
    confidence: Confidence | None
    evidence: tuple[EvidenceItem, ...]
    warning_codes: tuple[str, ...]
    manually_edited: bool

    def __init__(
        self,
        current: object = None,
        original_ai_value: object = None,
        confidence: object = None,
        evidence: object = (),
        warning_codes: object = (),
        manually_edited: object = False,
    ) -> None:
        cleaned_current: ControlledValue | None = None
        if current is not None:
            if not isinstance(current, ControlledValue):
                _fail("current", "invalid_type", "current must be a ControlledValue or None")
            cleaned_current = current
        cleaned_original: ControlledValue | None = None
        if original_ai_value is not None:
            if not isinstance(original_ai_value, ControlledValue):
                _fail("original_ai_value", "invalid_type", "original_ai_value must be a ControlledValue or None")
            cleaned_original = original_ai_value
        cleaned_confidence: Confidence | None = None
        if confidence is not None:
            cleaned_confidence = _coerce_enum(Confidence, confidence, field="confidence")
        if not isinstance(manually_edited, bool):
            _fail("manually_edited", "invalid_type", "manually_edited must be a bool")
        if not manually_edited and cleaned_current != cleaned_original:
            _fail("manually_edited", "manually_edited_invariant", "unedited dimensions must equal the AI original suggestion")
        cleaned_evidence = _iterable_of(evidence, EvidenceItem, field="evidence")
        cleaned_warnings = _clean_unique_machine_tokens(warning_codes, field="warning_codes")
        object.__setattr__(self, "current", cleaned_current)
        object.__setattr__(self, "original_ai_value", cleaned_original)
        object.__setattr__(self, "confidence", cleaned_confidence)
        object.__setattr__(self, "evidence", cleaned_evidence)
        object.__setattr__(self, "warning_codes", cleaned_warnings)
        object.__setattr__(self, "manually_edited", manually_edited)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


def _clean_optional_dimension(value: object, *, field: str) -> ProposalDimension | None:
    """DraftVariant 维度字段：None 或 ProposalDimension 实例。"""
    if value is None:
        return None
    if not isinstance(value, ProposalDimension):
        _fail(field, "invalid_type", f"{field} must be a ProposalDimension or None")
    return value


# ---------------------------------------------------------------------------
# Variant / Style DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class DraftVariant:
    """审核稿 Variant（不可变；§3.3 + Codex follow-up #3）。

    临时 ``variant_id`` 只在 Intake Session 内稳定；正式 ID / key / SKU 由
    Apply 编译阶段确定性生成。``color_dimension`` / ``size_dimension`` 为**唯一**
    color/size 维度建议（``ProposalDimension``；Product Type 切换时清空，
    维度不适用时为 None），不再保留 0..N 无选择候选。``hero_media_ids`` /
    ``detail_media_ids`` 为有序媒体绑定：同角色内不重复；跨角色 / 跨
    Variant 允许复用同一媒体。
    """

    variant_id: str
    review_name: str
    color_dimension: ProposalDimension | None
    size_dimension: ProposalDimension | None
    fields: tuple[ProposalField, ...]
    hero_media_ids: tuple[str, ...]
    detail_media_ids: tuple[str, ...]

    def __init__(
        self,
        variant_id: object,
        review_name: object,
        color_dimension: object = None,
        size_dimension: object = None,
        fields: object = (),
        hero_media_ids: object = (),
        detail_media_ids: object = (),
    ) -> None:
        cleaned_color = _clean_optional_dimension(color_dimension, field="color_dimension")
        cleaned_size = _clean_optional_dimension(size_dimension, field="size_dimension")
        cleaned_fields = _iterable_of(fields, ProposalField, field="fields")
        _ensure_unique_field_keys(cleaned_fields, field="fields")
        cleaned_hero = _clean_media_ids(hero_media_ids, field="hero_media_ids")
        cleaned_detail = _clean_media_ids(detail_media_ids, field="detail_media_ids")
        object.__setattr__(self, "variant_id", _clean_opaque(variant_id, field="variant_id"))
        object.__setattr__(self, "review_name", _clean_text(review_name, field="review_name", max_length=MAX_REVIEW_NAME))
        object.__setattr__(self, "color_dimension", cleaned_color)
        object.__setattr__(self, "size_dimension", cleaned_size)
        object.__setattr__(self, "fields", cleaned_fields)
        object.__setattr__(self, "hero_media_ids", cleaned_hero)
        object.__setattr__(self, "detail_media_ids", cleaned_detail)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


def _clean_media_ids(value: object, *, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        _fail(field, "invalid_type", f"{field} must be an iterable of media tokens")
    cleaned = tuple(_clean_opaque(item, field=field) for item in value)
    _ensure_unique_strs(cleaned, field=field, reason="duplicate_media_id")
    return cleaned


@dataclass(frozen=True, slots=True, init=False, repr=False)
class DraftStyle:
    """审核稿 Style（不可变；§3.3）。``name_es`` 可编辑；含有序 Variant 列表。"""

    style_id: str
    name_es: str
    fields: tuple[ProposalField, ...]
    variants: tuple[DraftVariant, ...]

    def __init__(
        self,
        style_id: object,
        name_es: object,
        fields: object = (),
        variants: object = (),
    ) -> None:
        cleaned_fields = _iterable_of(fields, ProposalField, field="fields")
        _ensure_unique_field_keys(cleaned_fields, field="fields")
        cleaned_variants = _iterable_of(variants, DraftVariant, field="variants")
        object.__setattr__(self, "style_id", _clean_opaque(style_id, field="style_id"))
        object.__setattr__(self, "name_es", _clean_text(name_es, field="name_es", max_length=MAX_NAME_ES))
        object.__setattr__(self, "fields", cleaned_fields)
        object.__setattr__(self, "variants", cleaned_variants)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# ---------------------------------------------------------------------------
# ProposalDraft
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ProposalDraft:
    """完整审核稿（不可变；§3.3）。

    表达 AI run 产出的结构化内容：``ai_run_id`` / ``product_type_key`` /
    ``adapter_version`` / ``product_key_candidate`` / ``name_es`` /
    ``initial_hero_version_name``（默认“首版主图”）/ Product 字段 / 至少一个
    Style（含 Variant）/ 有序未采用媒体 / Proposal 级 warnings·errors / 生成时间。

    结构不变量（构造即强制）：

    - 至少一个 Style 与一个 Variant；
    - style_id / variant_id 全局唯一；unused 内唯一；角色内唯一；
    - 已绑定媒体不得同时出现在 unused；
    - 同一容器内 field_key 唯一。

    AI 生成 price/cost/stock/publish 决定不得出现在本结构（S3-02 过滤 + 本层
    无对应字段，双层防护）。``warnings`` / ``errors`` 为**有序唯一**问题码
    token（由 AI 管道 / 确定性校验器刷新，见 review.refresh_validation）。
    """

    ai_run_id: str
    product_type_key: str
    adapter_version: str
    product_key_candidate: str
    name_es: str
    initial_hero_version_name: str
    # 可选 AI 新类目候选（与 __init__ 参数顺序一致）。
    product_type_candidate: str | None
    product_type_candidate_label_es: str | None
    product_type_confidence: Confidence | None
    product_type_reason: str | None
    product_type_match_status: ProductTypeMatchStatus | None
    product_fields: tuple[ProposalField, ...]
    styles: tuple[DraftStyle, ...]
    unused_media_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    errors: tuple[str, ...]
    field_repair_history_json: str | None
    generated_at: datetime

    def __init__(
        self,
        *,
        ai_run_id: object,
        product_type_key: object,
        adapter_version: object,
        product_key_candidate: object,
        name_es: object,
        initial_hero_version_name: object = DEFAULT_HERO_VERSION_NAME,
        # 可选 AI 新类目候选：放在必填参数之后（keyword-only；仅风格顺序约定）。
        product_type_candidate: object = None,
        product_type_candidate_label_es: object = None,
        product_type_confidence: object = None,
        product_type_reason: object = None,
        product_type_match_status: object = None,
        product_fields: object = (),
        styles: object = (),
        unused_media_ids: object = (),
        warnings: object = (),
        errors: object = (),
        field_repair_history_json: object = None,
        generated_at: object = None,
    ) -> None:
        cleaned_product_fields = _iterable_of(product_fields, ProposalField, field="product_fields")
        _ensure_unique_field_keys(cleaned_product_fields, field="product_fields")
        cleaned_styles = _iterable_of(styles, DraftStyle, field="styles")
        if not cleaned_styles:
            _fail("styles", "requires_style", "a proposal requires at least one style")
        cleaned_unused = _clean_media_ids(unused_media_ids, field="unused_media_ids")
        cleaned_warnings = _clean_unique_machine_tokens(warnings, field="warnings")
        cleaned_errors = _clean_unique_machine_tokens(errors, field="errors")
        cleaned_repair_history: str | None = None
        if field_repair_history_json is not None:
            if not isinstance(field_repair_history_json, str):
                _fail("field_repair_history_json", "invalid_type",
                      "field_repair_history_json must be a canonical JSON object")
            parsed_history = _decode_strict_object(
                field_repair_history_json,
                field="field_repair_history_json",
                reject_float=True,
            )
            if set(parsed_history) != {"entries"} \
                    or not isinstance(parsed_history["entries"], list):
                _fail("field_repair_history_json", "invalid_shape",
                      "field_repair_history_json must contain an entries array")
            if _canonical_dumps(parsed_history) != field_repair_history_json:
                _fail("field_repair_history_json", "non_canonical",
                      "field_repair_history_json must be canonical JSON")
            # Empty history carries no semantic state and must stay omitted by
            # the codec so old Proposal bytes remain byte-for-byte compatible.
            if parsed_history["entries"]:
                cleaned_repair_history = field_repair_history_json

        # AI 新类目候选（可选）：machine token + 可选西语 label；两者均安全校验，
        # 绝不允许渠道 category ID（只接受小写 token 形状）。有 label 必须有候选。
        cleaned_candidate: str | None = None
        if product_type_candidate is not None:
            cleaned_candidate = _clean_machine(
                product_type_candidate, field="product_type_candidate")
        cleaned_candidate_label: str | None = None
        if product_type_candidate_label_es is not None:
            cleaned_candidate_label = _clean_text(
                product_type_candidate_label_es,
                field="product_type_candidate_label_es",
                max_length=MAX_PRODUCT_TYPE_CANDIDATE_LABEL)
            if cleaned_candidate is None:
                _fail("product_type_candidate_label_es",
                      "label_without_candidate",
                      "a candidate label requires a product type candidate")
        cleaned_confidence: Confidence | None = None
        if product_type_confidence is not None:
            cleaned_confidence = _coerce_enum(
                Confidence, product_type_confidence, field="product_type_confidence")
        cleaned_reason: str | None = None
        if product_type_reason is not None:
            cleaned_reason = _clean_text(
                product_type_reason, field="product_type_reason", max_length=400)
        cleaned_match_status: ProductTypeMatchStatus | None = None
        if product_type_match_status is not None:
            cleaned_match_status = _coerce_enum(
                ProductTypeMatchStatus,
                product_type_match_status,
                field="product_type_match_status",
            )

        style_ids: list[str] = []
        variant_ids: list[str] = []
        for style in cleaned_styles:
            style_ids.append(style.style_id)
            for variant in style.variants:
                variant_ids.append(variant.variant_id)
        _ensure_unique_strs(style_ids, field="styles", reason="duplicate_style_id")
        _ensure_unique_strs(variant_ids, field="variants", reason="duplicate_variant_id")
        if not variant_ids:
            _fail("variants", "requires_variant", "a proposal requires at least one variant")

        bound_ids = _bound_media_ids(cleaned_styles)
        overlap = [media_id for media_id in cleaned_unused if media_id in bound_ids]
        if overlap:
            _fail("unused_media_ids", "bound_media_in_unused", "a bound media id must not appear in unused_media_ids")

        object.__setattr__(self, "ai_run_id", _clean_opaque(ai_run_id, field="ai_run_id"))
        object.__setattr__(self, "product_type_key", _clean_machine(product_type_key, field="product_type_key"))
        object.__setattr__(self, "adapter_version", _clean_version_token(adapter_version, field="adapter_version"))
        object.__setattr__(self, "product_type_candidate", cleaned_candidate)
        object.__setattr__(self, "product_type_candidate_label_es",
                           cleaned_candidate_label)
        object.__setattr__(self, "product_type_confidence", cleaned_confidence)
        object.__setattr__(self, "product_type_reason", cleaned_reason)
        object.__setattr__(self, "product_type_match_status", cleaned_match_status)
        object.__setattr__(self, "product_key_candidate", _clean_kebab(product_key_candidate, field="product_key_candidate"))
        object.__setattr__(self, "name_es", _clean_text(name_es, field="name_es", max_length=MAX_NAME_ES))
        object.__setattr__(
            self,
            "initial_hero_version_name",
            _clean_text(initial_hero_version_name, field="initial_hero_version_name", max_length=MAX_HERO_VERSION_NAME),
        )
        object.__setattr__(self, "product_fields", cleaned_product_fields)
        object.__setattr__(self, "styles", cleaned_styles)
        object.__setattr__(self, "unused_media_ids", cleaned_unused)
        object.__setattr__(self, "warnings", cleaned_warnings)
        object.__setattr__(self, "errors", cleaned_errors)
        object.__setattr__(self, "field_repair_history_json", cleaned_repair_history)
        object.__setattr__(self, "generated_at", _normalize_time(generated_at, field="generated_at"))

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


def collapse_ai_singleton_styles(proposal: ProposalDraft) -> ProposalDraft:
    """把 AI 误拆出的“每个 Style 只有一个 Variant”折叠为单 Style。

    Intake 的正式身份编译目前只需要一个默认 Style；视觉模型经常把同一
    商品的不同图案误表达成多个 Style。该兼容只对通用待适配类型启用，并且
    仅在所有 Style 都没有 Style 级字段、且 Variant 没有人工编辑痕迹、各
    Variant 的 color/size 身份组合互不重复时执行：Variant 身份、维度、字段与
    全部媒体绑定按原顺序保留。不同图案若共享同一 color/size 组合，必须保留
    为多个 Style（由通用适配器派生稳定 Style 身份），否则 Product core 会把
    它们判定为重复可售身份。包含真正 Style 级事实、人工编辑或已登记类型的
    结构原样返回，继续交由显式 Style code 接缝处理。

    该函数是纯函数，供 AI 映射和 Apply 编译共同使用；因此旧会话也能在不重新
    运行模型的情况下获得与新会话一致的归一结果。
    """
    if proposal.product_type_key != PENDING_PRODUCT_TYPE_KEY \
            or len(proposal.styles) <= 1:
        return proposal
    if any(style.fields or len(style.variants) != 1
           for style in proposal.styles):
        return proposal
    variants: list[DraftVariant] = []
    dimension_combos: set[tuple[str | None, str | None]] = set()
    for style in proposal.styles:
        variant = style.variants[0]
        if any(field.manually_edited for field in variant.fields):
            return proposal
        for dimension in (variant.color_dimension, variant.size_dimension):
            if dimension is not None and dimension.manually_edited:
                return proposal
        combo = tuple(
            None if dimension is None or dimension.current is None
            else dimension.current.code
            for dimension in (variant.color_dimension, variant.size_dimension)
        )
        if combo in dimension_combos:
            # 同一 color/size 身份不能在折叠后的单 Style 内重复；这类
            # 多图案结构应保留为多个 Style，由提交准备阶段生成稳定 style
            # code/key，而不是伪造第三个维度或覆盖事实。
            return proposal
        dimension_combos.add(combo)
        variants.append(variant)
    first = proposal.styles[0]
    merged_style = DraftStyle(
        style_id=first.style_id,
        name_es=first.name_es,
        fields=(),
        variants=tuple(variants),
    )
    return replace(proposal, styles=(merged_style,))


def _bound_media_ids(styles: Iterable[DraftStyle]) -> set[str]:
    bound: set[str] = set()
    for style in styles:
        for variant in style.variants:
            bound.update(variant.hero_media_ids)
            bound.update(variant.detail_media_ids)
    return bound


# ---------------------------------------------------------------------------
# IntakeSession
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeSession:
    """一个 Intake Session = 一个待创建 Product（不可变；§2）。

    ``session_id`` / ``created_by`` / ``status`` / ``version`` /
    ``input_manifest_json``（bytes，strict JSON object）／可选当前
    ``proposal``／可选 ``source_revision_id``／可选临时 ``input_text``（原始
    自然语言，不进入正式 Revision）／运行中的 ``ai_run_id`` /
    ``resume_status``（AI_RUNNING 期间记录回到的状态）／可选
    ``ai_run_audit``（当前/最近一次 AI Run 的最小审计，见 ``AiRunAudit``）／
    可选 ``proposal_ai_run_audit``（当前 Proposal 来源 SUCCESS 审计，随
    Proposal 一起整体替换，失败/取消不覆盖）／Apply 恢复身份
    Apply 计划身份 ``product_key`` / ``revision_id`` / ``hero_version_id`` /
    ``apply_plan_sha256`` 与恢复身份 ``mutation_id`` +
    ``apply_idempotency_key``（均在 begin_apply 时一次性固定；仅
    APPLYING/APPLIED 允许；get_by_mutation_id 在 APPLYING 即可命中）／创建与
    更新时间。

    ``input_text`` 与审计 ``raw_text`` 是**内部临时值**：不进入正式 Revision、
    公开错误或普通日志；本对象不提供 ``to_public``，``repr`` 只输出
    ``IntakeSession(<redacted>)``。APPLIED 后可经 review ``clear_input_text``
    清空 input_text；APPLIED 时只保留最终 Apply 对应 AI Run 的来源审计（见
    review ``mark_applied``）。时间单调：``updated_at >= created_at``。

    状态机不变量（构造即强制，非法组合 fail-closed）：

    - DRAFT ⇔ proposal 为 None；
    - AI_RUNNING ⇔ ai_run_id 与 resume_status 存在，且
      resume_status ∈ {DRAFT, REVIEW, NEEDS_REGENERATION}；proposal 是否为
      None 与 resume_status == DRAFT 严格一致；并且存在 RUNNING 审计且
      audit.run_id == ai_run_id；
    - REVIEW / NEEDS_REGENERATION / APPLYING / APPLIED ⇒ proposal 存在，
      且 proposal 必须携带与其 ai_run_id 匹配的 SUCCESS ``proposal_ai_run_audit``
      （proposal None ⇔ proposal_ai_run_audit None）；
    - 非 AI_RUNNING ⇒ ai_run_id / resume_status 为 None，且 ai_run_audit 若
      存在必须为终态（非 running）；RUNNING 审计只允许在 AI_RUNNING；
    - Apply 计划身份四项（product_key / revision_id / hero_version_id /
      apply_plan_sha256）成套出现（不允许半套）；恢复身份 mutation_id 与
      apply_idempotency_key 成对出现（不允许半套）；两者都只允许
      APPLYING / APPLIED；其余状态全部必须为 None。APPLYING 与 APPLIED
      均要求计划身份四项 + 恢复身份成对全部存在（APPLYING 崩溃检查点保留
      到 APPLIED，mark_applied 不得替换计划身份）；
    - APPLIED 额外要求 ``ai_run_audit`` 必须等于 ``proposal_ai_run_audit``
      （只永久保留最终 Apply 对应审计，不允许 None）；
    - ``updated_at >= created_at``（单调）。

    所有变更（review.py）都返回 ``version+1`` 的新对象，永不原地修改。
    """

    session_id: str
    created_by: str
    status: IntakeSessionStatus
    version: int
    input_manifest_json: bytes
    proposal: ProposalDraft | None
    source_revision_id: str | None
    ai_run_id: str | None
    resume_status: IntakeSessionStatus | None
    ai_run_audit: AiRunAudit | None
    proposal_ai_run_audit: AiRunAudit | None
    input_text: str | None
    product_key: str | None
    revision_id: str | None
    hero_version_id: str | None
    apply_plan_sha256: str | None
    mutation_id: str | None
    apply_idempotency_key: str | None
    recovery_of_session_id: str | None
    recovery_of_mutation_id: str | None
    recovery_of_apply_plan_sha256: str | None
    created_at: datetime
    updated_at: datetime

    def __init__(
        self,
        *,
        session_id: object,
        created_by: object,
        input_manifest_json: object,
        status: object = IntakeSessionStatus.DRAFT,
        version: object = 0,
        proposal: object = None,
        source_revision_id: object = None,
        ai_run_id: object = None,
        resume_status: object = None,
        ai_run_audit: object = None,
        proposal_ai_run_audit: object = None,
        input_text: object = None,
        product_key: object = None,
        revision_id: object = None,
        hero_version_id: object = None,
        apply_plan_sha256: object = None,
        mutation_id: object = None,
        apply_idempotency_key: object = None,
        recovery_of_session_id: object = None,
        recovery_of_mutation_id: object = None,
        recovery_of_apply_plan_sha256: object = None,
        created_at: object = None,
        updated_at: object = None,
    ) -> None:
        cleaned_status = _coerce_enum(IntakeSessionStatus, status, field="status")
        cleaned_version = _clean_non_negative_int(version, field="version")
        cleaned_session_id = _clean_opaque(
            session_id, field="session_id", max_length=MAX_SESSION_ID
        )
        cleaned_manifest = _manifest_strict_object_bytes(input_manifest_json, field="input_manifest_json")
        cleaned_proposal: ProposalDraft | None
        if proposal is None:
            cleaned_proposal = None
        else:
            if not isinstance(proposal, ProposalDraft):
                _fail("proposal", "invalid_type", "proposal must be a ProposalDraft")
            cleaned_proposal = proposal
        cleaned_source = None if source_revision_id is None else _clean_opaque(source_revision_id, field="source_revision_id")
        cleaned_run = None if ai_run_id is None else _clean_opaque(ai_run_id, field="ai_run_id")
        cleaned_resume: IntakeSessionStatus | None = None
        if resume_status is not None:
            cleaned_resume = _coerce_enum(IntakeSessionStatus, resume_status, field="resume_status")
        cleaned_audit: AiRunAudit | None = None
        if ai_run_audit is not None:
            if not isinstance(ai_run_audit, AiRunAudit):
                _fail("ai_run_audit", "invalid_type", "ai_run_audit must be an AiRunAudit")
            cleaned_audit = ai_run_audit
        cleaned_input_text = _clean_optional_long_text(input_text, field="input_text", max_length=MAX_INPUT_TEXT)
        cleaned_product_key = None if product_key is None else _clean_kebab(product_key, field="product_key")
        cleaned_revision_id = None if revision_id is None else _clean_opaque(revision_id, field="revision_id")
        cleaned_hero_version_id = None if hero_version_id is None else _clean_opaque(hero_version_id, field="hero_version_id")
        cleaned_apply_plan_sha256 = None if apply_plan_sha256 is None else _clean_sha256(apply_plan_sha256, field="apply_plan_sha256")
        cleaned_mutation_id = None if mutation_id is None else _clean_opaque(mutation_id, field="mutation_id")
        cleaned_apply_idem = None if apply_idempotency_key is None else _clean_opaque(apply_idempotency_key, field="apply_idempotency_key")
        cleaned_recovery_session = (
            None if recovery_of_session_id is None
            else _clean_opaque(recovery_of_session_id, field="recovery_of_session_id")
        )
        cleaned_recovery_mutation = (
            None if recovery_of_mutation_id is None
            else _clean_opaque(recovery_of_mutation_id, field="recovery_of_mutation_id")
        )
        cleaned_recovery_plan = (
            None if recovery_of_apply_plan_sha256 is None
            else _clean_sha256(
                recovery_of_apply_plan_sha256,
                field="recovery_of_apply_plan_sha256",
            )
        )
        cleaned_proposal_audit: AiRunAudit | None = None
        if proposal_ai_run_audit is not None:
            if not isinstance(proposal_ai_run_audit, AiRunAudit):
                _fail("proposal_ai_run_audit", "invalid_type", "proposal_ai_run_audit must be an AiRunAudit")
            cleaned_proposal_audit = proposal_ai_run_audit

        self._validate_status_invariants(
            cleaned_status,
            cleaned_proposal,
            cleaned_run,
            cleaned_resume,
            cleaned_audit,
            cleaned_proposal_audit,
            cleaned_product_key,
            cleaned_revision_id,
            cleaned_hero_version_id,
            cleaned_apply_plan_sha256,
            cleaned_mutation_id,
            cleaned_apply_idem,
            cleaned_recovery_session,
            cleaned_recovery_mutation,
            cleaned_recovery_plan,
        )
        if cleaned_recovery_session == cleaned_session_id:
            _fail(
                "recovery_of_session_id",
                "self_reference",
                "a recovery session must refer to a different source session",
            )

        normalized_created = _normalize_time(created_at, field="created_at")
        normalized_updated = _normalize_time(updated_at if updated_at is not None else normalized_created, field="updated_at")
        if normalized_updated < normalized_created:
            _fail("updated_at", "invalid_time", "updated_at must not be before created_at")

        object.__setattr__(self, "session_id", cleaned_session_id)
        object.__setattr__(self, "created_by", _clean_identity(created_by, field="created_by"))
        object.__setattr__(self, "status", cleaned_status)
        object.__setattr__(self, "version", cleaned_version)
        object.__setattr__(self, "input_manifest_json", cleaned_manifest)
        object.__setattr__(self, "proposal", cleaned_proposal)
        object.__setattr__(self, "source_revision_id", cleaned_source)
        object.__setattr__(self, "ai_run_id", cleaned_run)
        object.__setattr__(self, "resume_status", cleaned_resume)
        object.__setattr__(self, "ai_run_audit", cleaned_audit)
        object.__setattr__(self, "proposal_ai_run_audit", cleaned_proposal_audit)
        object.__setattr__(self, "input_text", cleaned_input_text)
        object.__setattr__(self, "product_key", cleaned_product_key)
        object.__setattr__(self, "revision_id", cleaned_revision_id)
        object.__setattr__(self, "hero_version_id", cleaned_hero_version_id)
        object.__setattr__(self, "apply_plan_sha256", cleaned_apply_plan_sha256)
        object.__setattr__(self, "mutation_id", cleaned_mutation_id)
        object.__setattr__(self, "apply_idempotency_key", cleaned_apply_idem)
        object.__setattr__(self, "recovery_of_session_id", cleaned_recovery_session)
        object.__setattr__(self, "recovery_of_mutation_id", cleaned_recovery_mutation)
        object.__setattr__(self, "recovery_of_apply_plan_sha256", cleaned_recovery_plan)
        object.__setattr__(self, "created_at", normalized_created)
        object.__setattr__(self, "updated_at", normalized_updated)

    @staticmethod
    def _validate_status_invariants(
        status: IntakeSessionStatus,
        proposal: ProposalDraft | None,
        ai_run_id: str | None,
        resume_status: IntakeSessionStatus | None,
        ai_run_audit: "AiRunAudit | None",
        proposal_ai_run_audit: "AiRunAudit | None",
        product_key: str | None,
        revision_id: str | None,
        hero_version_id: str | None,
        apply_plan_sha256: str | None,
        mutation_id: str | None,
        apply_idempotency_key: str | None,
        recovery_of_session_id: str | None,
        recovery_of_mutation_id: str | None,
        recovery_of_apply_plan_sha256: str | None,
    ) -> None:
        identity_partial = (mutation_id is None) != (apply_idempotency_key is None)
        if identity_partial:
            _fail(
                "status",
                "invalid_status_invariants",
                "mutation_id and apply_idempotency_key must be provided together",
            )
        has_identity = mutation_id is not None
        plan_identity = (product_key, revision_id, hero_version_id, apply_plan_sha256)
        plan_partial = any(item is not None for item in plan_identity) and not all(
            item is not None for item in plan_identity
        )
        if plan_partial:
            _fail(
                "status",
                "invalid_status_invariants",
                "apply plan identity fields must be provided as a complete set",
            )
        has_plan = all(item is not None for item in plan_identity)
        recovery_identity = (
            recovery_of_session_id,
            recovery_of_mutation_id,
            recovery_of_apply_plan_sha256,
        )
        recovery_partial = any(item is not None for item in recovery_identity) and not all(
            item is not None for item in recovery_identity
        )
        if recovery_partial:
            _fail(
                "status",
                "invalid_status_invariants",
                "recovery association fields must be provided as a complete set",
            )
        has_recovery = all(item is not None for item in recovery_identity)
        if has_recovery and status not in (
            IntakeSessionStatus.REVIEW,
            IntakeSessionStatus.NEEDS_REGENERATION,
            IntakeSessionStatus.AI_RUNNING,
            IntakeSessionStatus.APPLYING,
            IntakeSessionStatus.APPLIED,
            IntakeSessionStatus.ABANDONED,
        ):
            _fail(
                "status",
                "invalid_status_invariants",
                "recovery association is only allowed on a review/apply session",
            )
        if has_identity and status not in (
            IntakeSessionStatus.APPLYING,
            IntakeSessionStatus.APPLIED,
        ):
            _fail(
                "status",
                "invalid_status_invariants",
                "apply identity is only allowed while applying or applied",
            )
        if has_plan and status not in (
            IntakeSessionStatus.APPLYING,
            IntakeSessionStatus.APPLIED,
        ):
            _fail(
                "status",
                "invalid_status_invariants",
                "apply plan identity is only allowed while applying or applied",
            )
        if proposal is None:
            if proposal_ai_run_audit is not None:
                _fail("status", "invalid_status_invariants", "proposal audit requires a proposal")
        else:
            pa = proposal_ai_run_audit
            if (
                pa is None
                or pa.status not in (AiRunAuditStatus.SUCCESS, AiRunAuditStatus.MANUAL)
                or pa.run_id != proposal.ai_run_id
            ):
                _fail(
                    "status",
                    "invalid_status_invariants",
                    "the proposal must carry the matching SUCCESS or MANUAL audit of its source run",
                )
        if status is IntakeSessionStatus.DRAFT:
            if proposal is not None:
                _fail("proposal", "proposal_not_allowed_in_draft", "a draft session must not carry a proposal")
        elif status is IntakeSessionStatus.AI_RUNNING:
            if ai_run_id is None or resume_status is None:
                _fail("status", "invalid_status_invariants", "ai_running requires ai_run_id and resume_status")
            if resume_status not in _RUNNABLE_RESUME_STATUSES or resume_status is IntakeSessionStatus.AI_RUNNING:
                _fail("status", "invalid_status_invariants", "resume_status must be a recoverable pre-run status")
            if (proposal is None) != (resume_status is IntakeSessionStatus.DRAFT):
                _fail("status", "invalid_status_invariants", "proposal presence must match the pre-run status")
            if ai_run_audit is None or ai_run_audit.status is not AiRunAuditStatus.RUNNING:
                _fail("status", "invalid_status_invariants", "ai_running requires a running ai run audit")
            if ai_run_audit.run_id != ai_run_id:
                _fail("status", "invalid_status_invariants", "the running audit must match the current ai_run_id")
        elif status in (
            IntakeSessionStatus.REVIEW,
            IntakeSessionStatus.NEEDS_REGENERATION,
            IntakeSessionStatus.APPLYING,
            IntakeSessionStatus.APPLIED,
        ):
            if proposal is None:
                _fail("proposal", "invalid_status_invariants", "this status requires a proposal")
        if status is not IntakeSessionStatus.AI_RUNNING and (ai_run_id is not None or resume_status is not None):
            _fail("status", "invalid_status_invariants", "ai_run fields are only allowed while ai_running")
        if (
            ai_run_audit is not None
            and status is not IntakeSessionStatus.AI_RUNNING
            and ai_run_audit.status is AiRunAuditStatus.RUNNING
        ):
            _fail("status", "invalid_status_invariants", "a running audit is only allowed while ai_running")
        if status is IntakeSessionStatus.APPLYING:
            if not has_identity:
                _fail(
                    "status",
                    "invalid_status_invariants",
                    "applying requires mutation_id and apply_idempotency_key",
                )
            if not has_plan:
                _fail(
                    "status",
                    "invalid_status_invariants",
                    "applying requires the frozen apply plan identity",
                )
        if status is IntakeSessionStatus.APPLIED:
            if not has_identity:
                _fail(
                    "status",
                    "invalid_status_invariants",
                    "applied requires mutation_id and apply_idempotency_key",
                )
            if not has_plan:
                _fail(
                    "status",
                    "invalid_status_invariants",
                    "applied requires the frozen apply plan identity",
                )
            pa = proposal_ai_run_audit
            if pa is None or ai_run_audit is None or ai_run_audit != pa:
                _fail(
                    "status",
                    "invalid_status_invariants",
                    "applied must keep only the SUCCESS or MANUAL audit of the final applied run",
                )

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# ---------------------------------------------------------------------------
# Repository Port（仅 Protocol，S3-03B 实现）
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeSessionRepository(Protocol):
    """Intake Session 存储 Port（S3-03B 用 SQLite 实现；本层无任何实现）。

    SQLite 只保存 canonical JSON（``codec.encode_session`` 产物）；坏行、非
    canonical JSON、未知 enum 或不变量破坏一律 fail-closed，不得修复或猜测。

    错误约定（实现抛出；码见 ``application.contracts.errors``）：

    - ``create``：``session_id`` 已存在 → ``ConflictError``。
    - ``save``：线性化 CAS —— 存储版本必须等于 ``expected_version`` **且**
      ``session.version == expected_version + 1``（自调用方上次读取以来恰发生
      一次状态变更）；否则 ``ConflictError``。成功后存储版本精确 +1（==
      session.version）。不支持一次 save 携带多次未持久化变更。
    - ``get`` / ``get_by_mutation_id``：不存在返回 None。
      ``get_by_mutation_id`` 在 begin_apply（APPLYING，mutation_id 已保存）即可
      命中，供同幂等重放检查；相同 identity 才允许重放，错误 identity fail-closed。
    """

    def create(self, session: IntakeSession) -> None:
        """持久化新 Session（version 0，DRAFT）；``session_id`` 冲突抛 ConflictError。"""
        ...

    def get(self, session_id: str) -> IntakeSession | None:
        """按 ``session_id`` 读取；不存在返回 None。"""
        ...

    def save(self, session: IntakeSession, expected_version: int) -> None:
        """CAS 保存：见类 docstring；冲突抛 ConflictError，绝不部分写入。"""
        ...

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        """按 Apply mutation_id 读取（重放检查用）；不存在返回 None。"""
        ...


__all__ = [
    "IntakeSessionStatus",
    "Confidence",
    "ProductTypeMatchStatus",
    "MediaRole",
    "FieldScope",
    "AiRunAuditStatus",
    "AiRunAudit",
    "EvidenceItem",
    "ControlledValue",
    "ProposalField",
    "ProposalDimension",
    "DraftVariant",
    "DraftStyle",
    "ProposalDraft",
    "collapse_ai_singleton_styles",
    "IntakeSession",
    "IntakeSessionRepository",
    "DEFAULT_HERO_VERSION_NAME",
    "PENDING_PRODUCT_TYPE_KEY",
    "PENDING_ADAPTER_VERSION",
    "PENDING_PRODUCT_TYPE_LABEL_ES",
    "UNKNOWN_PRODUCT_TYPE_CANDIDATE",
    "MAX_PRODUCT_TYPE_CANDIDATE_LABEL",
    "PROFILE_SUMMARY_KEYS",
]
