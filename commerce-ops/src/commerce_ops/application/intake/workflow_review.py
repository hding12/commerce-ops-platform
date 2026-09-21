"""Intake 审核动作白名单与 CAS 组合服务（S3-04；Web/审核工作流入口）。

本模块在已冻结 S3-03A ``review`` 状态机之上提供**受控的 Application 侧审核
动作服务**：把 Review / NEEDS_REGENERATION 状态下允许的人工编辑暴露为显式
``ReviewAction`` 白名单 + 严格 ``ReviewCommand``，由 ``IntakeReviewService``
做 capability（``product.write``）判定、乐观并发核对与**单次 CAS**持久化。
Apply 不经过本模块，继续直接使用既有 ``IntakeApplyService``（S3-03D）。

职责边界与纪律：

- **不复制状态机**：本模块不重写任何 Review 编辑逻辑；每个 ``ReviewAction``
  通过静态白名单表映射到 ``review`` 包内**恰好一个**公开状态机函数（``review``
  / ``contracts`` 的语义：状态/结构/冲突/未知 Style·Variant·媒体·字段、合并
  维度冲突等全部由状态机判定并抛稳定错误，本层零保存转发）。
- **无反射、无任意函数名**：动作→过渡函数、动作→参数 schema 都是**模块级静态
  表**（``_TRANSITIONS`` / ``_ACTION_SPECS``），不允许通过字符串动态拼函数名。
- **严格 fail-closed 解析**：每个 ``ReviewAction`` 只接受白名单内声明的参数；
  未知/多余参数、缺必填参数、错误类型一律在**调用过渡函数前**抛稳定
  ``InvalidArgumentError``；错误 details 只含 ``field`` / ``reason``，绝不回显
  业务值、正文、repr 或路径。
- **一次 CAS**：``execute`` 在 Session IO 之前判定 ``product.write`` 能力
  （Viewer 拒绝），读取 Session 并核对 ``expected_version``，调用唯一白名单
  过渡函数得到 ``version+1`` 的新 Session，随后**只调用一次**
  ``IntakeSessionRepository.save``（线性化 CAS）。过渡抛错、版本漂移、Session
  缺失、能力不足或未知动作时零保存；并发 CAS 冲突原样抛回（不覆盖并发状态、
  无重试猜测）。

覆盖的审核动作（= ``ReviewAction`` 白名单，增删须 Codex 审核）：

- 字段 / 商品名 / key 候选 / 初始主图版本名编辑
  （``edit_field`` / ``edit_product_name`` / ``edit_product_key_candidate`` /
  ``edit_initial_hero_version_name``）。
- Style / Variant 结构编辑：创建 / 重命名 / 删除 / 移动 / 显式合并 / 拆分。
- Variant color / size 维度人工编辑（``edit_variant_color`` /
  ``edit_variant_size``）：``params`` 严格为 ``variant_id`` + ``current``，
  其中 ``current`` 只能是 ``null``（清空为不适用）或**恰含** ``code`` /
  ``label_es`` 的对象（解析为 ``ControlledValue``）；AI 原始建议 / 依据 /
  置信度 / 警告 / ``manually_edited`` 由 ``review`` 领域函数保留。
- 媒体编辑：主图 / 详情图分配（assign）、解绑（unassign）、角色内排序
  （reorder）、未采用素材排序（reorder_unused）。
- ``switch_product_type``（进入 NEEDS_REGENERATION，禁止 Apply）与
  ``refresh_validation``（由确定性校验器刷新 Proposal 级问题码）。

本模块只用 Python 标准库 + 已冻结 ``application.contracts``（能力 / 错误 /
ExecutionContext）+ 同包 ``contracts`` / ``review`` public API；**不导入**
infrastructure / web / worker / SQLite / 渠道实现，不读取环境变量与数据根。
``repr`` 一律 ``<redacted>``，不泄漏任何动态内容。

冻结取舍（Codex 验收时可复核）：

- Variant color / size 维度编辑（``edit_variant_color`` /
  ``edit_variant_size``，Codex follow-up #3）已由 Codex 显式授权加入白名单；
  ``current`` 只表达「当前唯一受控选择或清空为不适用」，证据 / 置信度 /
  警告码不随本动作改写，由 ``review`` 领域函数保留。
- 本模块**不暴露** AI Run / Apply / abandon / clear_input_text 等生命周期
  动作 —— 生命周期与 Apply 分别由既有 AI 编排与 ``IntakeApplyService``
  承担。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)

from . import review
from .codec import canonical_object_text
from .contracts import (
    ControlledValue,
    IntakeSession,
    IntakeSessionRepository,
    _clean_non_negative_int,
    _clean_opaque,
)

__all__ = [
    "ReviewAction",
    "ReviewCommand",
    "IntakeReviewService",
]

# ---------------------------------------------------------------------------
# 稳定 reason（本模块私有；追加须 Codex 审核，错误不回显业务值）
# ---------------------------------------------------------------------------

#: 命令类型 / 字段形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 缺少 product.write 能力（Viewer）
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: Session 不存在
_REASON_SESSION_NOT_FOUND = "session_not_found"
#: 乐观版本漂移（expected_version 与当前存储版本不一致）
_REASON_VERSION_MISMATCH = "version_mismatch"
#: 白名单不含该动作
_REASON_UNKNOWN_ACTION = "unknown_action"
#: 动作收到未声明参数
_REASON_UNKNOWN_PARAM = "unknown_param"
#: 缺少必填参数
_REASON_MISSING_PARAM = "missing_param"
#: 参数类型错误
_REASON_INVALID_TYPE = "invalid_type"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


# ---------------------------------------------------------------------------
# ReviewAction 白名单枚举
# ---------------------------------------------------------------------------


class ReviewAction(StrEnum):
    """Intake 审核动作白名单（Web/工作流可请求的**全部**编辑动作）。

    每个成员对应 ``review`` 包一个公开过渡函数（见 ``_TRANSITIONS`` 静态表）；
    字符串值为稳定机器码，非法/未知值在 ``ReviewCommand`` 构造即拒绝。
    """

    # 字段 / 商品名 / key / 初始主图版本名编辑
    EDIT_FIELD = "edit_field"
    EDIT_PRODUCT_NAME = "edit_product_name"
    EDIT_PRODUCT_KEY_CANDIDATE = "edit_product_key_candidate"
    EDIT_HERO_VERSION_NAME = "edit_initial_hero_version_name"
    # Style / Variant 结构编辑
    CREATE_STYLE = "create_style"
    RENAME_STYLE = "rename_style"
    DELETE_STYLE = "delete_style"
    CREATE_VARIANT = "create_variant"
    RENAME_VARIANT = "rename_variant"
    DELETE_VARIANT = "delete_variant"
    MOVE_VARIANT = "move_variant"
    MERGE_VARIANTS = "merge_variants"
    SPLIT_VARIANT = "split_variant"
    # Variant color / size 维度人工编辑（唯一受控选择；Codex follow-up #3）
    EDIT_VARIANT_COLOR = "edit_variant_color"
    EDIT_VARIANT_SIZE = "edit_variant_size"
    # 媒体编辑
    ASSIGN_MEDIA = "assign_media"
    UNASSIGN_MEDIA = "unassign_media"
    REORDER_MEDIA = "reorder_media"
    REORDER_UNUSED_MEDIA = "reorder_unused_media"
    # Product Type 切换 / 校验刷新
    SWITCH_PRODUCT_TYPE = "switch_product_type"
    REFRESH_VALIDATION = "refresh_validation"
    RECOVER_PROPOSAL = "recover_proposal"
    CREATE_MANUAL_PROPOSAL = "create_manual_proposal"


def _coerce_action(value: object) -> ReviewAction:
    """把 token 解析为 ``ReviewAction`` 成员；未知/非法动作 fail-closed。"""
    if isinstance(value, ReviewAction):
        return value
    if not isinstance(value, str):
        raise _invalid("action", _REASON_INVALID_TYPE, "action must be a string")
    try:
        return ReviewAction(value)
    except ValueError:
        raise _invalid("action", _REASON_UNKNOWN_ACTION, "unknown review action") from None


# ---------------------------------------------------------------------------
# 动作参数 schema 与解析（静态表；未知/多余/缺参/类型错误一律拒绝）
# ---------------------------------------------------------------------------

#: 参数类型标注：单值字符串 / 非负整数 / 字符串列表 / null 或 {code,label_es} 受控对象
_STR = "str"
_INT = "int"
_STR_LIST = "str_list"
_CVALUE = "cvalue"

#: ``current`` 受控对象的允许键（**恰含** code + label_es；额外键一律拒绝）。
_CONTROLLED_CURRENT_KEYS = frozenset({"code", "label_es"})

#: ``_ACTION_SPECS``：action -> {参数名 -> (必填, 类型)}。只允许这里声明的参数；
#: 参数名与 ``review`` 过渡函数关键字一致，解析后原样（或轻量类型校验后）转发。
#: 深度内容/格式/结构/状态合法性由 ``review`` 过渡函数判定（fail-closed）。
_ACTION_SPECS: Mapping[ReviewAction, Mapping[str, tuple[bool, str]]] = {
    ReviewAction.EDIT_FIELD: {
        "field_key": (True, _STR),
        "value_json": (True, _STR),
        "scope": (True, _STR),
        "style_id": (False, _STR),
        "variant_id": (False, _STR),
    },
    ReviewAction.EDIT_PRODUCT_NAME: {"name_es": (True, _STR)},
    ReviewAction.EDIT_PRODUCT_KEY_CANDIDATE: {"product_key_candidate": (True, _STR)},
    ReviewAction.EDIT_HERO_VERSION_NAME: {"initial_hero_version_name": (True, _STR)},
    ReviewAction.CREATE_STYLE: {"style_id": (True, _STR), "name_es": (True, _STR)},
    ReviewAction.RENAME_STYLE: {"style_id": (True, _STR), "name_es": (True, _STR)},
    ReviewAction.DELETE_STYLE: {"style_id": (True, _STR)},
    ReviewAction.CREATE_VARIANT: {
        "style_id": (True, _STR),
        "variant_id": (True, _STR),
        "review_name": (True, _STR),
        "media_ids": (False, _STR_LIST),
    },
    ReviewAction.RENAME_VARIANT: {"variant_id": (True, _STR), "review_name": (True, _STR)},
    ReviewAction.DELETE_VARIANT: {"variant_id": (True, _STR)},
    ReviewAction.MOVE_VARIANT: {"variant_id": (True, _STR), "to_style_id": (True, _STR)},
    ReviewAction.MERGE_VARIANTS: {
        "target_variant_id": (True, _STR),
        "source_variant_id": (True, _STR),
    },
    ReviewAction.SPLIT_VARIANT: {
        "variant_id": (True, _STR),
        "new_variant_id": (True, _STR),
        "new_review_name": (True, _STR),
        "move_hero_media": (False, _STR_LIST),
        "move_detail_media": (False, _STR_LIST),
    },
    ReviewAction.EDIT_VARIANT_COLOR: {
        "variant_id": (True, _STR),
        "current": (True, _CVALUE),
    },
    ReviewAction.EDIT_VARIANT_SIZE: {
        "variant_id": (True, _STR),
        "current": (True, _CVALUE),
    },
    ReviewAction.ASSIGN_MEDIA: {
        "media_id": (True, _STR),
        "variant_id": (True, _STR),
        "role": (True, _STR),
    },
    ReviewAction.UNASSIGN_MEDIA: {
        "media_id": (True, _STR),
        "variant_id": (True, _STR),
        "role": (True, _STR),
    },
    ReviewAction.REORDER_MEDIA: {
        "media_id": (True, _STR),
        "variant_id": (True, _STR),
        "role": (True, _STR),
        "position": (True, _INT),
    },
    ReviewAction.REORDER_UNUSED_MEDIA: {
        "media_id": (True, _STR),
        "position": (True, _INT),
    },
    ReviewAction.SWITCH_PRODUCT_TYPE: {
        "product_type_key": (True, _STR),
        "adapter_version": (True, _STR),
    },
    ReviewAction.REFRESH_VALIDATION: {
        "errors": (False, _STR_LIST),
        "warnings": (False, _STR_LIST),
    },
    ReviewAction.RECOVER_PROPOSAL: {},
    # adapter_version 由 Web/组合层从服务端 Registry 补齐；浏览器不得提交。
    ReviewAction.CREATE_MANUAL_PROPOSAL: {
        "name_es": (True, _STR),
        "product_key_candidate": (True, _STR),
        "style_name": (True, _STR),
        "variant_name": (True, _STR),
        "product_type_key": (True, _STR),
        "adapter_version": (True, _STR),
    },
}


def _require_string(value: object, field: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a string")
    return value


def _require_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be an integer")
    return value


def _require_str_list(value: object, field: str) -> list[str]:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, (list, tuple)):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a list of strings")
    items = list(value)
    for item in items:
        if isinstance(item, bool) or not isinstance(item, str):
            raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must contain only strings")
    return items


def _require_controlled_or_null(value: object, field: str) -> ControlledValue | None:
    """``current`` 参数：``null``（= 清空为不适用）或恰含 ``code``/``label_es`` 的对象。

    对象形状严格（fail-closed，不回显值）：非 null 非对象（str/bytes/列表/数字 /
    布尔）→ ``invalid_type``；对象内额外键 → ``unknown_param``；缺 ``code`` 或
    ``label_es`` → ``missing_param``；``code``/``label_es`` 的字符串 token /
    文本合法性由 ``ControlledValue`` 构造器校验（``invalid_token`` / ``empty`` /
    ``control_characters`` 等）。解析成功返回不可变 ``ControlledValue``（供
    ``review.edit_variant_color`` / ``edit_variant_size`` 使用），``null`` 返回
    ``None``。
    """
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Mapping):
        raise _invalid(
            field, _REASON_INVALID_TYPE, f"{field} must be null or an object with code and label_es"
        )
    for key in value:
        if key not in _CONTROLLED_CURRENT_KEYS:
            raise _invalid(field, _REASON_UNKNOWN_PARAM, f"{field} accepts only the code and label_es keys")
    if "code" not in value or "label_es" not in value:
        raise _invalid(field, _REASON_MISSING_PARAM, f"{field} requires both the code and label_es keys")
    return ControlledValue(code=value["code"], label_es=value["label_es"])


def _parse_params(action: ReviewAction, params: Mapping[str, object]) -> dict[str, object]:
    """按 ``_ACTION_SPECS`` 严格校验并返回可传给过渡函数的参数字典。

    白名单外的任何键 → ``unknown_param``；缺必填键 → ``missing_param``；
    类型不符 → ``invalid_type``；``current`` 受控对象形状/内容非法同样在调用
    过渡函数前拒绝（``_require_controlled_or_null``）。一律不回显值。
    """
    spec = _ACTION_SPECS.get(action)
    if spec is None:  # pragma: no cover - ReviewAction 与 schema 必须同步；防御
        raise _invalid("action", _REASON_UNKNOWN_ACTION, "unknown review action")

    for key in params:
        if key not in spec:
            raise _invalid(key, _REASON_UNKNOWN_PARAM, f"{key} is not accepted by this action")

    cleaned: dict[str, object] = {}
    for name, (required, kind) in spec.items():
        if name not in params:
            if required:
                raise _invalid(name, _REASON_MISSING_PARAM, f"{name} is required by this action")
            continue
        value = params[name]
        if kind is _STR:
            cleaned[name] = _require_string(value, name)
        elif kind is _INT:
            cleaned[name] = _require_int(value, name)
        elif kind is _CVALUE:
            cleaned[name] = _require_controlled_or_null(value, name)
        else:  # _STR_LIST
            cleaned[name] = _require_str_list(value, name)
    return cleaned


def _coerce_manual_text_field(
    session: IntakeSession,
    params: dict[str, object],
    product_types: object,
) -> dict[str, object]:
    """把人工文本编辑器的窄 wrapper 转成 canonical TEXT FieldValue。

    按 Definition 的真实类型校验，不猜测枚举或测量单位。
    已是 canonical JSON 的 AI 编辑原样通过。
    """
    raw_value = params.get("value_json")
    if not isinstance(raw_value, str) or product_types is None or session.proposal is None:
        return params
    try:
        value = json.loads(raw_value)
    except (TypeError, ValueError):
        return params
    if not isinstance(value, dict) or set(value) not in ({"manual_text"}, {"es"}):
        return params
    text = value.get("manual_text", value.get("es"))
    if not isinstance(text, str):
        raise _invalid("value_json", _REASON_INVALID_TYPE, "manual text must be a string")
    try:
        definition = product_types.require(
            session.proposal.product_type_key, session.proposal.adapter_version
        )
    except Exception:
        return params
    field_key = params.get("field_key")
    scope = params.get("scope")
    if not isinstance(field_key, str) or not isinstance(scope, str):
        return params
    if not any(
        field.field_key == field_key
        and any(policy.scope.value == scope for policy in field.scope_policies)
        for field in getattr(definition, "fields", ())
    ):
        return params
    field_definition = next(
        field for field in definition.fields if field.field_key == field_key
    )
    from commerce_ops.application.product.structure import _typed_field_value
    from core.v2.serialization import field_value_to_dict
    kind = field_definition.field_type.value
    updated = dict(params)
    if not text.strip():
        canonical = {"state": "unset", "value": None}
    else:
        raw = text
        if kind in {"multi_enum", "measurement", "duration", "range"}:
            try:
                raw = json.loads(text)
            except (TypeError, ValueError):
                raise _invalid("value_json", _REASON_INVALID_TYPE, "this field requires a structured value") from None
        canonical = field_value_to_dict(_typed_field_value(raw, field_definition))
    updated["value_json"] = canonical_object_text(canonical)
    return updated


# ---------------------------------------------------------------------------
# 动作白名单表：action -> 唯一 review 过渡函数（静态绑定，非反射）
# ---------------------------------------------------------------------------

#: ``_TRANSITIONS``：每个 ``ReviewAction`` 恰好一个 ``review`` 公开过渡函数。
#: 这是动作白名单的执行入口；Service 只允许查这张表调用过渡函数。
_TRANSITIONS: Mapping[ReviewAction, Callable[..., IntakeSession]] = {
    ReviewAction.EDIT_FIELD: review.edit_field,
    ReviewAction.EDIT_PRODUCT_NAME: review.edit_product_name,
    ReviewAction.EDIT_PRODUCT_KEY_CANDIDATE: review.edit_product_key_candidate,
    ReviewAction.EDIT_HERO_VERSION_NAME: review.edit_initial_hero_version_name,
    ReviewAction.CREATE_STYLE: review.create_style,
    ReviewAction.RENAME_STYLE: review.rename_style,
    ReviewAction.DELETE_STYLE: review.delete_style,
    ReviewAction.CREATE_VARIANT: review.create_variant,
    ReviewAction.RENAME_VARIANT: review.rename_variant,
    ReviewAction.DELETE_VARIANT: review.delete_variant,
    ReviewAction.MOVE_VARIANT: review.move_variant,
    ReviewAction.MERGE_VARIANTS: review.merge_variants,
    ReviewAction.SPLIT_VARIANT: review.split_variant,
    ReviewAction.EDIT_VARIANT_COLOR: review.edit_variant_color,
    ReviewAction.EDIT_VARIANT_SIZE: review.edit_variant_size,
    ReviewAction.ASSIGN_MEDIA: review.assign_media,
    ReviewAction.UNASSIGN_MEDIA: review.unassign_media,
    ReviewAction.REORDER_MEDIA: review.reorder_media,
    ReviewAction.REORDER_UNUSED_MEDIA: review.reorder_unused_media,
    ReviewAction.SWITCH_PRODUCT_TYPE: review.switch_product_type,
    ReviewAction.REFRESH_VALIDATION: review.refresh_validation,
}


# ---------------------------------------------------------------------------
# ReviewCommand
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ReviewCommand:
    """一次审核编辑命令（不可变；构造即校验，fail-closed）。

    承载：``session_id``（不透明 token）、``expected_version``（调用方读取到的
    乐观版本，非负整数）、``action``（``ReviewAction`` 白名单成员）、
    ``params``（该 action 声明接受的参数字典；**不在白名单内的键在解析时拒绝**）
    与 ``context``（``ExecutionContext``，能力判定依据）。

    构造只校验形状与 action/枚举合法性；per-action 参数 schema / 类型 / 缺省
    校验在服务流程内 ``_parse_params`` 完成（依赖 action，故不在构造中展开）。
    ``params`` 值不进入本对象 repr；repr 恒为 ``<redacted>``。
    """

    session_id: str
    expected_version: int
    action: ReviewAction
    params: Mapping[str, object]
    context: ExecutionContext

    def __init__(
        self,
        *,
        session_id: object,
        expected_version: object,
        action: object,
        params: object,
        context: object,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, "context must be an ExecutionContext")
        if isinstance(params, (str, bytes)) or not isinstance(params, Mapping):
            raise _invalid("params", _REASON_REQUEST_INVALID, "params must be a mapping")
        for key in params:
            if not isinstance(key, str):
                raise _invalid("params", _REASON_REQUEST_INVALID, "params keys must be strings")
        object.__setattr__(self, "session_id", _clean_opaque(session_id, field="session_id"))
        object.__setattr__(
            self, "expected_version", _clean_non_negative_int(expected_version, field="expected_version")
        )
        object.__setattr__(self, "action", _coerce_action(action))
        object.__setattr__(self, "params", dict(params))
        object.__setattr__(self, "context", context)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# IntakeReviewService
# ---------------------------------------------------------------------------


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期依赖契约检查（与既有 apply/compile 服务一致）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"{field} does not satisfy the required contract",
            details={"field": field, "reason": _REASON_REQUEST_INVALID},
        )


class IntakeReviewService:
    """Intake 审核动作白名单 CAS 组合服务。

    依赖：``sessions``（``IntakeSessionRepository``，唯一持久化 Port）。

    流程（顺序固定，见模块 docstring）：

    1. 命令类型与 ``ReviewCommand`` 构造校验；
    2. capability ``PRODUCT_WRITE`` 在任何 Session IO 前判定（Viewer 拒绝）；
    3. per-action 参数 schema 校验（未知 / 缺参 / 类型错误 fail-closed）；
    4. 读取 Session；不存在 → ``NotFoundError``；
    5. 核对 ``expected_version``（漂移 → ``ConflictError``）；
    6. 查白名单过渡函数并调用，得到 ``version+1`` 的新 Session（状态 / 结构 /
       内容错误由 ``review`` 状态机抛稳定错误，零保存）；
    7. **单次** ``IntakeSessionRepository.save``（线性化 CAS；并发冲突原样抛回）。

    返回 CAS 持久化后的新 ``IntakeSession``（``version == expected_version+1``），
    供调用方编码 / 渲染更新后的审核稿。
    """

    __slots__ = ("_sessions", "_product_types", "_type_resolver")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        product_types: object = None,
        type_resolver: object = None,
    ) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        self._sessions = sessions
        self._product_types = product_types
        self._type_resolver = type_resolver if type_resolver is not None else product_types

    def execute(self, command: ReviewCommand) -> IntakeSession:
        if not isinstance(command, ReviewCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID, "command must be a ReviewCommand")
        self._require_product_write(command.context)
        # per-action 参数校验不依赖 Session，先行 fail-closed。
        cleaned = _parse_params(command.action, command.params)

        session = self._sessions.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": _REASON_SESSION_NOT_FOUND},
            )
        self._require_version(session, command.expected_version)
        if command.action is ReviewAction.EDIT_FIELD:
            cleaned = _coerce_manual_text_field(session, cleaned, self._product_types)

        transition = _TRANSITIONS.get(command.action)
        if transition is None and command.action not in (
            ReviewAction.RECOVER_PROPOSAL,
            ReviewAction.CREATE_MANUAL_PROPOSAL,
        ):  # pragma: no cover - ReviewAction 与白名单表须同步
            raise _invalid("action", _REASON_UNKNOWN_ACTION, "unknown review action")

        # 人工接管动作需要组合层注入的 Registry，但仍经过同一白名单、单次
        # CAS 与状态机；浏览器提交的 params 不含 adapter_version/run id。
        if command.action in (ReviewAction.RECOVER_PROPOSAL, ReviewAction.CREATE_MANUAL_PROPOSAL):
            if self._product_types is None:
                raise InvalidArgumentError(
                    "manual proposal actions require a product type registry",
                    details={"field": "product_types", "reason": _REASON_REQUEST_INVALID},
                )
            manual_id = _manual_run_id(session.session_id, command.context)
            if command.action is ReviewAction.RECOVER_PROPOSAL:
                updated = review.recover_manual_proposal(
                    session,
                    manual_run_id=manual_id,
                    product_types=self._product_types,
                    type_resolver=self._type_resolver,
                )
            else:
                updated = review.create_manual_proposal(
                    session,
                    manual_run_id=manual_id,
                    product_types=self._product_types,
                    **cleaned,
                )
        else:
            # 调用唯一白名单过渡函数（纯状态机；任何失败在此抛出 → 零保存）。
            updated = transition(session, **cleaned)

        # 恰好一次线性化 CAS；冲突（并发版本漂移）原样抛回，不覆盖并发状态。
        self._sessions.save(updated, expected_version=session.version)
        return updated

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """capability PRODUCT_WRITE 在任何 Session IO 前判定（Viewer 不得编辑）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    @staticmethod
    def _require_version(session: IntakeSession, expected_version: int) -> None:
        """读取即核对 expected_version（漂移即冲突，零保存）。"""
        if session.version != expected_version:
            raise ConflictError(
                "the intake session version drifted from the expected version",
                details={"reason": _REASON_VERSION_MISMATCH},
            )


def _manual_run_id(session_id: str, context: ExecutionContext) -> str:
    """从现有幂等身份确定性派生人工 Proposal 审计 ID。"""
    idem = context.idempotency_key or ""
    digest = hashlib.sha256(
        f"commerce-ops/v2/intake/manual/{session_id}\x1f{idem}".encode("utf-8")
    ).hexdigest()
    return f"manual-{digest}"
