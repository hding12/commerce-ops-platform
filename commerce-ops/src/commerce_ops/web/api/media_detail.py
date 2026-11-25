"""Variant 详情图薄 FastAPI 动作 Router（S4-02E2）。

本模块把「Variant 有序详情图」的四种浏览器写操作映射为既有
``application.media.detail_service``（S4-02A）的 ``DetailMediaCommand``，
**不复制领域、Mutation、Revision 或门禁逻辑**：

- ``POST /api/v1/products/{product_key}/detail-media/actions``：严格 JSON 动作
  请求 → 恰一次 ``service.execute(command)``；成功只返回
  ``DetailMediaResult.to_public()`` 的 ``{data: ...}``。

四动作（``action`` 判别，逐动作独立严格模型，extra forbid）：

- ``set_ordered``：``variant_id`` + ``sha256s``（有序 sha256 数组；数组顺序原样
  保留；空数组 = 显式清空；重复项由既有领域合同处理）。
- ``replace_at``：``variant_id`` + ``index`` + ``sha256``（立即替换该索引一项）。
- ``move``：``variant_id`` + ``from_index`` + ``to_index``（重排；同位/短移动按
  领域语义处理，无变化由服务返回 ``no_change``）。
- ``apply_source_to_all``：只收 ``source_variant_id``；有序列表由服务从 source
  Revision Product 读取，浏览器不得提交任意媒体列表。

公共字段（全部动作）：``action`` / ``source_revision_id`` /
``source_revision_number``（>= 1）/ 可选 ``change_reason``。浏览器当前商品摘要
显式提交 source Revision 身份与编号；本 Router **不查询 latest**。

设计与边界：

- **薄映射**：router 由 ``create_detail_media_router`` 工厂创建，显式注入满足
  ``execute(command)`` 的最小服务 Protocol（``DetailMediaActionService``），构造
  期 fail-closed；组合装配不在此模块、本模块不注册到 ``create_app``、不导入
  Infrastructure / Repository / adapters / pages。
- **SHA → MediaRef**：每个 sha256 构造成 ``core.v2 MediaRef`` 的**唯一必要内容
  引用**（不接受或发明 alt/role/platform/current/default 语义，不带 filename）。
- **确定性身份**：``mutation_id`` 与 ``new_revision_id`` 都由固定且彼此域隔离的
  kind + actor + 非空 Idempotency-Key 单向 SHA-256 派生（kind 互不相同保证域
  隔离）；同请求重试得到同一对 ID，``new_revision_id != source_revision_id``
  （相等即 fail-closed）；原始 Idempotency-Key / actor 不进入任何错误或成功输出。
- **请求严格形状**：未知动作、动作间字段互斥违约、额外字段、缺失字段、非法
  SHA / 索引 / Revision 编号类型、畸形 token 一律在**服务调用前**稳定拒绝（零
  调用），静态脱敏消息，不回显动态非法值 / 异常 repr / 媒体引用 / 路径；客户端
  **不得**提交 ``mutation_id`` / ``new_revision_id`` / Revision 正文 / 媒体 URL。
- **权威判定归属**：身份 / Host / Origin / CSRF / Idempotency-Key 由全局
  SecurityMiddleware 与 ``web_execution_context`` 提供；能力（product.write）、
  维护写门禁、Blob 存在性、Revision CAS、幂等与审计由
  ``DetailMediaService`` / ``MutationExecutor`` 权威判定 —— 本 Router 不复制、
  不绕过、不预判能力（Viewer 拒绝由服务原样透传）。Application 的
  conflict / needs_review / no_change 结果原样安全投影。
- **结果身份核验（公开投影前 fail-closed）**：``service.execute`` 返回
  ``DetailMediaResult`` 后先核验 action / product_key / source_revision_id /
  source_revision_number 与本请求命令一致；状态非 ``NO_CHANGE``（APPLIED /
  NEEDS_REVIEW）还须核验 mutation_id == 派生 mutation_id 且 revision_id ==
  派生 new_revision_id（NO_CHANGE 空身份由 DTO 保证）。任一漂移统一稳定
  ``invalid_state``（reason ``service_result_invalid``），不回显动态身份。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any, Final, Literal, Protocol, Union, runtime_checkable

from fastapi import APIRouter, Body, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from core.v2 import MediaRef

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.detail_service import (
    DetailMediaAction,
    DetailMediaApplyStatus,
    DetailMediaCommand,
    DetailMediaResult,
)

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 路由常量（S4-02E2 合同）
# ---------------------------------------------------------------------------

#: API 前缀（与 Gallery API 共享同一商品资源根；本模块只提供详情图动作端点）。
API_PREFIX: Final[str] = "/api/v1/products"
#: 详情图动作端点相对路径（product_key 来自 URL 路径）。
DETAIL_MEDIA_ACTIONS_PATH: Final[str] = "/{product_key}/detail-media/actions"

#: 确定性派生域 kind（固定、彼此域隔离；改动须 Codex 审核）。
_DERIVE_MUTATION_KIND: Final[str] = "detail-mutation"
_DERIVE_REVISION_KIND: Final[str] = "detail-revision"

#: token 形状（与 Application ``clean_required_token`` 兼容的不透明 token 超集：
#: 字母数字开头、仅 ``[A-Za-z0-9._-]``、最长 256）。
_OPAQUE_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"
#: sha256：严格 64 位小写十六进制（与 core.v2 MediaRef 同一规则）。
_SHA256_PATTERN: Final[str] = r"^[0-9a-f]{64}$"
#: 派生 token 截断位长（48 hex = 192 bit，与 Intake 确定性派生一致）。
_DERIVE_DIGEST_BITS: Final[int] = 48

# ---------------------------------------------------------------------------
# 稳定 reason / message（改动须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_UNKNOWN_ACTION: Final[str] = "unknown_action"
_REASON_MISSING_FIELD: Final[str] = "missing_field"
_REASON_EXTRA_FIELD: Final[str] = "extra_field"
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_OUT_OF_RANGE: Final[str] = "out_of_range"
_REASON_INVALID_SHA256: Final[str] = "invalid_sha256"
_REASON_INVALID_TOKEN: Final[str] = "invalid_token"
_REASON_SAME_AS_SOURCE: Final[str] = "same_as_source"
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_PRODUCT_NOT_FOUND: Final[str] = "product_not_found"

_MSG_ACTION_UNKNOWN: Final[str] = "unknown detail media action"
_MSG_MISSING_FIELD: Final[str] = \
    "a required field is missing for the detail media action"
_MSG_EXTRA_FIELD: Final[str] = \
    "the payload carries a field that is not allowed for this action"
_MSG_INVALID_TYPE: Final[str] = \
    "a detail media action field has an invalid type"
_MSG_OUT_OF_RANGE: Final[str] = \
    "an index or revision number is out of range"
_MSG_INVALID_SHA256: Final[str] = \
    "a media sha256 must be 64 lowercase hex characters"
_MSG_INVALID_TOKEN: Final[str] = \
    "a detail media identity field has an invalid format"
_MSG_PAYLOAD_INVALID: Final[str] = "the detail media action request is invalid"
_MSG_SAME_AS_SOURCE: Final[str] = \
    "new_revision_id must differ from source_revision_id"
_MSG_RESULT_INVALID: Final[str] = \
    "the detail media service returned a result that does not match " \
    "this request"
_MSG_KEY_REQUIRED: Final[str] = \
    "an idempotency-key header is required for deterministic tokens"
_MSG_TOKEN_REQUIRED: Final[str] = "kind must be an opaque token"
_MSG_ACTOR_REQUIRED: Final[str] = "actor must be a non-empty string"
_MSG_PRODUCT_NOT_FOUND: Final[str] = \
    "no product found for the requested product_key"
_MSG_DEPENDENCY_INVALID: Final[str] = \
    "a detail media action service is required to build the router"

#: sha256 请求字段名（单值 / 有序数组）。
_SHA_FIELDS: Final[frozenset[str]] = frozenset({"sha256", "sha256s"})
#: 未知动作错误类型词表（pydantic discriminated union 判别失败）。
_UNKNOWN_ACTION_ERROR_TYPES: Final[frozenset[str]] = \
    frozenset({"union_tag_invalid", "literal_error"})
#: 越界错误类型词表（Field ge/gt/le/lt 违约）。
_RANGE_ERROR_TYPES: Final[frozenset[str]] = \
    frozenset({"greater_than_equal", "greater_than",
               "less_than_equal", "less_than"})
#: 类型错误判定：pydantic ``<type>_type`` 与严格模式解析失败形态。
_TYPE_ERROR_SUFFIX: Final[str] = "_type"
_TYPE_ERROR_EXTRA: Final[frozenset[str]] = frozenset({
    "int_parsing", "int_from_float", "int_from_str",
    "bool_parsing", "str_parsing",
})


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# 确定性派生（mutation_id / new_revision_id；域隔离 kind）
# ---------------------------------------------------------------------------


def derive_detail_token(
    kind: str, *, actor: str, idempotency_key: str | None,
) -> str:
    """从 (kind, actor, Idempotency-Key) **单向确定性**派生内部 token。

    - 相同输入 → 相同输出（同请求重试映射到同一 mutation/revision 身份）；
    - 不可逆（SHA-256），原始 Idempotency-Key / actor 不回显；
    - ``kind`` 域隔离（mutation / revision 互不碰撞）；
    - 输出为 ``<kind>-<48 hex>``，满足不透明 token 形状。

    输入形状非法时抛稳定 ``InvalidArgumentError``（不回显 key / actor 内容）。
    """
    if not isinstance(kind, str) or not kind.strip():
        raise _invalid("kind", _REASON_INVALID_TOKEN, _MSG_TOKEN_REQUIRED)
    cleaned_kind = kind.strip()
    if len(cleaned_kind) > 48 or re.fullmatch(_OPAQUE_PATTERN, cleaned_kind) is None:
        raise _invalid("kind", _REASON_INVALID_TOKEN, _MSG_TOKEN_REQUIRED)
    if not isinstance(actor, str) or not actor.strip():
        raise _invalid("actor", _REASON_INVALID_TOKEN, _MSG_ACTOR_REQUIRED)
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _invalid(
            "idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
    raw_key = idempotency_key.strip()
    if re.fullmatch(_OPAQUE_PATTERN, raw_key) is None:
        raise _invalid("idempotency_key", _REASON_INVALID_TOKEN, _MSG_KEY_REQUIRED)
    digest = hashlib.sha256(
        f"{cleaned_kind}\x00{actor.strip()}\x00{raw_key}".encode("utf-8")
    ).hexdigest()
    return f"{cleaned_kind}-{digest[:_DERIVE_DIGEST_BITS]}"


# ---------------------------------------------------------------------------
# 严格 Pydantic discriminated 请求（extra forbid + strict；逐动作独立模型）
# ---------------------------------------------------------------------------

#: 不透明 token 字段（公共身份 / variant_id / source_variant_id）。
_Opaque = Annotated[str, StringConstraints(pattern=_OPAQUE_PATTERN)]
#: 严格小写 64 位十六进制 sha256（公共媒体内容引用）。
_Sha256 = Annotated[str, StringConstraints(pattern=_SHA256_PATTERN)]
#: 有序 sha256 数组（逐元素严格校验；顺序原样保留）。
_OrderedShas = list[_Sha256]
#: 非负索引（replace_at / move）。
_Index = Annotated[int, Field(ge=0)]
#: source Revision 编号（>= 1；浏览器从商品摘要显式提交）。
_RevisionNumber = Annotated[int, Field(ge=1)]


class _DetailActionBase(BaseModel):
    """公共字段（全部动作）；形状/类型严格，额外字段拒绝。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    source_revision_id: _Opaque
    source_revision_number: _RevisionNumber
    change_reason: str | None = None


class _SetOrderedBody(_DetailActionBase):
    """``set_ordered``：整体有序设置（``sha256s`` 顺序保留；空数组 = 清空）。"""

    action: Literal["set_ordered"]
    variant_id: _Opaque
    sha256s: _OrderedShas


class _SetSharedOrderedBody(_DetailActionBase):
    action: Literal["set_shared_ordered"]
    media_group_id: _Opaque
    sha256s: _OrderedShas


class _ReplaceAtBody(_DetailActionBase):
    """``replace_at``：按索引用单个 sha256 立即替换。"""

    action: Literal["replace_at"]
    variant_id: _Opaque
    index: _Index
    sha256: _Sha256


class _MoveBody(_DetailActionBase):
    """``move``：``from_index`` → ``to_index`` 重排。"""

    action: Literal["move"]
    variant_id: _Opaque
    from_index: _Index
    to_index: _Index


class _ApplyToAllBody(_DetailActionBase):
    """``apply_source_to_all``：只收 source variant；媒体列表服务端读取。"""

    action: Literal["apply_source_to_all"]
    source_variant_id: _Opaque


_DetailActionBody = Annotated[
    Union[_SetOrderedBody, _SetSharedOrderedBody, _ReplaceAtBody, _MoveBody, _ApplyToAllBody],
    Field(discriminator="action"),
]

#: 动作请求 TypeAdapter（模块级构造；discriminated union 一次编译）。
_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_DetailActionBody)


def _parse_action_body(raw: dict[str, Any]) -> BaseModel:
    """用 discriminated union 严格解析动作请求；失败映射稳定 InvalidArgumentError。

    请求形状违约（未知动作 / 字段互斥 / 额外字段 / 缺失 / 类型 / SHA / token /
    越界）都在这里被转换为 details 只含 ``field`` + ``reason`` 的静态错误，
    pydantic 原文（含动态输入）**永不**进入公开输出。
    """
    try:
        parsed = _ACTION_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        raise _validation_error_to_invalid(exc) from None
    if not isinstance(parsed, (_SetOrderedBody, _SetSharedOrderedBody, _ReplaceAtBody, _MoveBody,
                               _ApplyToAllBody)):
        # 防御：TypeAdapter 返回未知类型（正常不可达）。
        raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)
    return parsed


def _validation_error_to_invalid(exc: ValidationError) -> InvalidArgumentError:
    """把 pydantic ``ValidationError`` 映射为稳定错误（不回显任何输入值）。

    映射按稳定词表（见模块常量）；未知 pydantic 内部类型落到
    ``request_invalid``（防御分支）。只取首条错误（确定性输出）。
    """
    errors = exc.errors(include_url=False)
    if not errors:
        return _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    first = errors[0]
    etype = str(first.get("type") or "")
    loc = [part for part in (first.get("loc") or ()) if isinstance(part, str)]
    # 只展示叶字段名（去掉 discriminated 成员 tag 前缀，保持字段级稳定错误）。
    field = loc[-1] if loc else "payload"
    if etype in _UNKNOWN_ACTION_ERROR_TYPES:
        return _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)
    if etype == "missing":
        return _invalid(field, _REASON_MISSING_FIELD, _MSG_MISSING_FIELD)
    if etype == "extra_forbidden":
        return _invalid(field, _REASON_EXTRA_FIELD, _MSG_EXTRA_FIELD)
    if etype == "string_pattern_mismatch":
        if field in _SHA_FIELDS:
            return _invalid(field, _REASON_INVALID_SHA256, _MSG_INVALID_SHA256)
        return _invalid(field, _REASON_INVALID_TOKEN, _MSG_INVALID_TOKEN)
    if etype in _RANGE_ERROR_TYPES:
        return _invalid(field, _REASON_OUT_OF_RANGE, _MSG_OUT_OF_RANGE)
    if etype.endswith(_TYPE_ERROR_SUFFIX) or etype in _TYPE_ERROR_EXTRA:
        return _invalid(field, _REASON_INVALID_TYPE, _MSG_INVALID_TYPE)
    return _invalid(field or "payload", _REASON_REQUEST_INVALID,
                    _MSG_PAYLOAD_INVALID)


def _require_product_key(value: str, *, field: str = "product_key") -> str:
    """URL 路径上的不透明 token：非法形状 → NotFoundError（未知资源语义）。"""
    if isinstance(value, str) and re.fullmatch(_OPAQUE_PATTERN, value) is not None:
        return value
    raise NotFoundError(
        _MSG_PRODUCT_NOT_FOUND,
        details={"field": field, "reason": _REASON_PRODUCT_NOT_FOUND},
    )


# ---------------------------------------------------------------------------
# 服务消费面 / 命令映射
# ---------------------------------------------------------------------------


@runtime_checkable
class DetailMediaActionService(Protocol):
    """详情图写服务最小消费面（真实对象 ``DetailMediaService``）。

    只声明 ``execute(command)``；capability / 维护门禁 / source Revision 读取 /
    Blob 存在性 / 内容对比 / 快照 / Mutation 提交（Revision CAS、幂等重放、审计）
    全部由服务与执行器权威判定，本 Router 不复制或绕过。
    """

    def execute(self, command: DetailMediaCommand) -> DetailMediaResult:
        """执行一次已校验的详情图写命令；返回终态结果或抛稳定错误。"""


def _media_ref(sha256: str) -> MediaRef:
    """把 sha256 构造成公开 ``core.v2 MediaRef`` 的唯一必要内容引用。

    不携带 filename、不接受或发明 alt/role/platform/current/default 语义。
    """
    return MediaRef(sha256=sha256)


def _identity_kwargs(
    *,
    body: BaseModel,
    ctx: ExecutionContext,
    product_key: str,
    mutation_id: str,
    new_revision_id: str,
) -> dict[str, Any]:
    """命令公共身份字段（全部动作共用；source 身份来自浏览器提交）。"""
    return {
        "context": ctx,
        "product_key": product_key,
        "source_revision_id": body.source_revision_id,
        "source_revision_number": body.source_revision_number,
        "mutation_id": mutation_id,
        "new_revision_id": new_revision_id,
        "change_reason": body.change_reason,
    }


def _to_command(
    body: BaseModel,
    *,
    ctx: ExecutionContext,
    product_key: str,
    mutation_id: str,
    new_revision_id: str,
) -> DetailMediaCommand:
    """严格解析后的动作请求 → 既有 ``DetailMediaCommand``（薄映射，不复制逻辑）。

    逐动作只携带自身载荷字段；不属于该动作的字段在解析层已被拒绝，此处按
    ``DetailMediaAction`` 逐动作构造。构造失败（content 级清洗违约，如
    change_reason 过长 / 控制字符）仍发生在服务调用前，稳定错误零调用。
    """
    identity = _identity_kwargs(
        body=body,
        ctx=ctx,
        product_key=product_key,
        mutation_id=mutation_id,
        new_revision_id=new_revision_id,
    )
    if isinstance(body, _SetSharedOrderedBody):
        return DetailMediaCommand(action=DetailMediaAction.SET_SHARED_ORDERED, **identity,
                                  media_group_id=body.media_group_id,
                                  media_refs=tuple(_media_ref(sha) for sha in body.sha256s))
    if isinstance(body, _SetOrderedBody):
        return DetailMediaCommand(
            action=DetailMediaAction.SET_ORDERED,
            **identity,
            variant_id=body.variant_id,
            media_refs=tuple(_media_ref(sha) for sha in body.sha256s),
        )
    if isinstance(body, _ReplaceAtBody):
        return DetailMediaCommand(
            action=DetailMediaAction.REPLACE_AT,
            **identity,
            variant_id=body.variant_id,
            index=body.index,
            media_ref=_media_ref(body.sha256),
        )
    if isinstance(body, _MoveBody):
        return DetailMediaCommand(
            action=DetailMediaAction.MOVE,
            **identity,
            variant_id=body.variant_id,
            from_index=body.from_index,
            to_index=body.to_index,
        )
    if isinstance(body, _ApplyToAllBody):
        return DetailMediaCommand(
            action=DetailMediaAction.APPLY_SOURCE_TO_ALL,
            **identity,
            source_variant_id=body.source_variant_id,
        )
    # 防御：模型穷尽后不可达。
    raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)


def _verify_result_identity(
    result: DetailMediaResult, *, command: DetailMediaCommand,
) -> None:
    """fail-closed 核验服务返回结果与本请求/命令身份一致（公开投影前）。

    固定核验：``action`` / ``product_key`` / ``source_revision_id`` /
    ``source_revision_number`` 必须与命令一致；若状态非 ``NO_CHANGE``（即
    APPLIED / NEEDS_REVIEW）还必须 ``mutation_id == command.mutation_id`` 且
    ``revision_id == command.new_revision_id``（均为本请求确定性派生身份）。
    ``NO_CHANGE`` 的空身份已由 ``DetailMediaResult`` DTO 构造期保证，不在此
    重复要求相等。

    任一漂移抛稳定 ``InvalidStateError``（reason ``service_result_invalid``），
    动态身份（action / product_key / revision / mutation 文本）**不回显**。
    """
    if result.action is not command.action \
            or result.product_key != command.product_key \
            or result.source_revision_id != command.source_revision_id \
            or result.source_revision_number != command.source_revision_number:
        raise InvalidStateError(
            _MSG_RESULT_INVALID,
            details={"reason": _REASON_SERVICE_RESULT_INVALID},
        )
    if result.status is not DetailMediaApplyStatus.NO_CHANGE:
        if result.mutation_id != command.mutation_id \
                or result.revision_id != command.new_revision_id:
            raise InvalidStateError(
                _MSG_RESULT_INVALID,
                details={"reason": _REASON_SERVICE_RESULT_INVALID},
            )


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_detail_media_router(service: object) -> APIRouter:
    """构造详情图动作 Router（显式注入最小服务 Protocol；构造期 fail-closed）。

    不读取环境变量 / 数据根 / 文件；不注册到 ``create_app``（组合装配由调用方
    显式 ``include_router``）；身份 / CSRF / Host / Idempotency-Key 由全局安全
    中间件提供，能力与全部业务判定由注入服务权威执行。
    """
    if not isinstance(service, DetailMediaActionService):
        raise InvalidArgumentError(
            _MSG_DEPENDENCY_INVALID,
            details={"field": "service", "reason": _REASON_DEPENDENCY_INVALID},
        )

    router = APIRouter(prefix=API_PREFIX)

    @router.post(DETAIL_MEDIA_ACTIONS_PATH, name="detail_media:actions")
    def run_detail_media_action(
        product_key: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_action(
            service,
            product_key=product_key,
            payload=payload,
            ctx=ctx,
        )

    return router


def _execute_action(
    service: DetailMediaActionService,
    *,
    product_key: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    """执行一次详情图动作：严格解析 → 确定性派生 → 命令 → 恰一次服务调用。

    顺序（任何一步失败都在服务调用前停止）：

    1. ``product_key`` 路径 token 形状校验（非法 → NotFoundError）。
    2. 动作请求 discriminated union 严格解析（未知动作 / 额外字段 / 缺失 /
       类型 / SHA / token / 越界 → 稳定 InvalidArgumentError，零调用）。
    3. ``mutation_id`` / ``new_revision_id`` 由 (kind, actor, Idempotency-Key)
       确定性派生；``new_revision_id == source_revision_id`` fail-closed。
    4. 构造 ``DetailMediaCommand``（构造即校验；content 级清洗违约同样零调用）。
    5. **恰一次** ``service.execute(command)``；返回类型非 ``DetailMediaResult``
       或结果与本请求/命令身份不一致（action / product_key / source 身份 /
       派生 mutation/revision）时 fail-closed 抛稳定 ``invalid_state``
       （reason ``service_result_invalid``），不投影错误数据。
    6. 通过核验后只经 ``result.to_public()`` 投影为 ``{data: ...}``。服务抛出的
       稳定错误原样透传（不包装、不捕获 repr）。
    """
    cleaned_key = _require_product_key(product_key)
    body = _parse_action_body(payload)
    mutation_id = derive_detail_token(
        _DERIVE_MUTATION_KIND, actor=ctx.actor, idempotency_key=ctx.idempotency_key)
    new_revision_id = derive_detail_token(
        _DERIVE_REVISION_KIND, actor=ctx.actor, idempotency_key=ctx.idempotency_key)
    if new_revision_id == body.source_revision_id:
        raise _invalid("new_revision_id", _REASON_SAME_AS_SOURCE,
                       _MSG_SAME_AS_SOURCE)
    command = _to_command(
        body,
        ctx=ctx,
        product_key=cleaned_key,
        mutation_id=mutation_id,
        new_revision_id=new_revision_id,
    )
    result = service.execute(command)
    if not isinstance(result, DetailMediaResult):
        raise InvalidStateError(
            _MSG_RESULT_INVALID,
            details={"reason": _REASON_SERVICE_RESULT_INVALID},
        )
    _verify_result_identity(result, command=command)
    return Response(
        content=json.dumps({"data": result.to_public()}, ensure_ascii=False),
        media_type="application/json",
    )


__all__ = [
    "API_PREFIX",
    "DETAIL_MEDIA_ACTIONS_PATH",
    "create_detail_media_router",
    "DetailMediaActionService",
    "derive_detail_token",
]
