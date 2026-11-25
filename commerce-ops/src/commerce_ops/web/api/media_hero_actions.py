"""``commerce_ops.web.api.media_hero_actions``：Hero 主图版本八动作薄 FastAPI
Router（S4-02E4）。

本模块把 V2 主图版本（V2 10.3）的**八个写动作**映射为既有
``application.media.hero_service.HeroMutationService`` 的
``HeroMutationCommand``，**不复制领域、Mutation、Revision、权限、维护门禁、
事务或时钟逻辑**：

- ``POST /api/v1/products/{product_key}/hero-versions/actions``：严格 JSON 动作
  请求 → **恰一次** ``service.execute(command)``；成功只返回
  ``HeroMutationResult.to_public()`` 的 ``{data: ...}``。

八动作（``action`` 判别，逐动作独立严格模型，extra forbid + strict）：

- ``create_draft``：只收 ``version_name``（新建空 DRAFT；**不收** hero_version_id）。
- ``clone_draft``：只收 ``source_version_id`` + ``version_name``（克隆
  READY/ARCHIVED → 新 DRAFT；**不收** hero_version_id）。
- ``rename_draft``：收 ``hero_version_id`` + ``version_name``。
- ``set_binding``：收 ``hero_version_id`` + ``variant_id`` + ``sha256``。
- ``remove_binding``：收 ``hero_version_id`` + ``variant_id``。
- ``promote`` / ``archive`` / ``delete_draft``：只收 ``hero_version_id``。

设计与边界：

- **薄映射**：router 由 ``create_hero_actions_router`` 工厂创建，显式注入满足
  ``execute(command)`` 的最小服务 Protocol（``HeroMutationActionService``），
  构造期 runtime_checkable fail-closed；组合装配不在此模块、本模块不注册到
  ``create_app``、不导入 Infrastructure / Repository / adapters / pages /
  ``core.v2`` / ``application.system`` / mutation 执行器。
- **确定性身份**：``mutation_id`` 对**全部八动作**由固定 mutation 域（kind
  ``hero-mutation``）+ actor + 非空 Idempotency-Key 单向 SHA-256 确定性派生；
  ``CREATE_DRAFT`` / ``CLONE_DRAFT`` 的**新 hero_version_id** 由另一固定域
  （kind ``hero-version``，域隔离互不碰撞）以相同输入派生，**不接受客户端覆盖**
  （请求携带即额外字段拒绝）；其余动作使用请求中已清洗的目标
  ``hero_version_id``。同请求重试得到同一对身份；CLONE 派生新版本身份
  != source_version_id（相等即 fail-closed）。原始 Idempotency-Key / actor
  **不进入任何错误或成功输出**。
- **请求严格形状**：未知动作、动作间字段互斥违约、额外字段、缺失字段、非法
  SHA / token 形状、畸形类型一律在**服务调用前**稳定拒绝（零调用），静态脱敏
  消息，不回显动态非法值 / 异常 repr / 版本名 / 身份 / 路径；客户端**不得**
  提交 ``mutation_id`` / ``hero_version_id``（create/clone）/ 版本正文 / 时间 /
  媒体字节。
- **权威判定归属**：身份 / Host / Origin / CSRF / Idempotency-Key 由全局
  SecurityMiddleware 与 ``web_execution_context`` 提供；能力（product.write）、
  维护写门禁、Product/Variant 上下文、MediaBlob 存在性、状态机、内容 no-op、
  CAS 与幂等/审计提交全部由 ``HeroMutationService`` 及其注入 Port 权威判定 ——
  本 Router 不复制、不绕过、不预判（Viewer/维护只读拒绝由服务原样透传）。
  ``HeroVersionBinding`` 由 router 按 SET_BINDING 载荷构造（``variant_id`` +
  ``sha256``，构造即校验）；其余动作只传自身载荷字段。**本模块不读取时钟**，
  不生成时间/随机身份。
- **结果身份核验（公开投影前 fail-closed）**：``service.execute`` 返回
  ``HeroMutationResult`` 后先核验 ``action`` / ``product_key`` /
  ``hero_version_id`` 与命令一致（create/clone 的目标即本请求派生新版本身份）；
  状态非 ``NO_CHANGE``（APPLIED / NEEDS_REVIEW）还须核验
  ``mutation_id == 派生 mutation_id``；``NO_CHANGE`` 必须无 ``mutation_id`` 且
  ``replayed == False``。任一漂移统一稳定 ``invalid_state``（reason
  ``service_result_invalid``），不回显动态身份。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any, Final, Literal, Protocol, Union, runtime_checkable

from fastapi import APIRouter, Body, Depends, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.hero_service import (
    HeroMutationAction,
    HeroMutationApplyStatus,
    HeroMutationCommand,
    HeroMutationResult,
)
from commerce_ops.application.product.hero import HeroVersionBinding

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 路由常量（S4-02E4 合同）
# ---------------------------------------------------------------------------

#: API 前缀（与 Hero 查询 / Gallery / Detail Media 共享同一商品资源根）。
API_PREFIX: Final[str] = "/api/v1/products"
#: Hero 版本动作端点相对路径（product_key 来自 URL 路径；单 POST 写端点）。
HERO_MUTATION_ACTIONS_PATH: Final[str] = "/{product_key}/hero-versions/actions"

#: 确定性派生域 kind（固定、彼此域隔离；改动须 Codex 审核）。
#: mutation_id 对全部八动作共用同一固定 mutation 域。
_DERIVE_MUTATION_KIND: Final[str] = "hero-mutation"
#: CREATE_DRAFT / CLONE_DRAFT 新 hero_version_id 的另一固定域（域隔离）。
_DERIVE_VERSION_KIND: Final[str] = "hero-version"

#: token 形状（与 Application 身份清洗兼容的不透明 token 超集：
#: 字母数字开头、仅 ``[A-Za-z0-9._-]``、最长 256）。
_OPAQUE_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"
#: sha256：严格 64 位小写十六进制（与 HeroVersionBinding 同一规则）。
_SHA256_PATTERN: Final[str] = r"^[0-9a-f]{64}$"
#: 派生 token 截断位长（48 hex = 192 bit，与既有确定性派生一致）。
_DERIVE_DIGEST_BITS: Final[int] = 48

# ---------------------------------------------------------------------------
# 稳定 reason / message（改动须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_UNKNOWN_ACTION: Final[str] = "unknown_action"
_REASON_MISSING_FIELD: Final[str] = "missing_field"
_REASON_EXTRA_FIELD: Final[str] = "extra_field"
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_INVALID_SHA256: Final[str] = "invalid_sha256"
_REASON_INVALID_TOKEN: Final[str] = "invalid_token"
_REASON_SAME_AS_SOURCE: Final[str] = "same_as_source"
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_PRODUCT_NOT_FOUND: Final[str] = "product_not_found"

_MSG_ACTION_UNKNOWN: Final[str] = "unknown hero version action"
_MSG_MISSING_FIELD: Final[str] = \
    "a required field is missing for the hero version action"
_MSG_EXTRA_FIELD: Final[str] = \
    "the payload carries a field that is not allowed for this action"
_MSG_INVALID_TYPE: Final[str] = \
    "a hero version action field has an invalid type"
_MSG_INVALID_SHA256: Final[str] = \
    "a media sha256 must be 64 lowercase hex characters"
_MSG_INVALID_TOKEN: Final[str] = \
    "a hero version identity field has an invalid format"
_MSG_PAYLOAD_INVALID: Final[str] = "the hero version action request is invalid"
_MSG_SAME_AS_SOURCE: Final[str] = \
    "the new hero version id must differ from the source version id"
_MSG_RESULT_INVALID: Final[str] = \
    "the hero version service returned a result that does not match this " \
    "request"
_MSG_KEY_REQUIRED: Final[str] = \
    "an idempotency-key header is required for deterministic tokens"
_MSG_TOKEN_REQUIRED: Final[str] = "kind must be an opaque token"
_MSG_ACTOR_REQUIRED: Final[str] = "actor must be a non-empty string"
_MSG_PRODUCT_NOT_FOUND: Final[str] = \
    "no product found for the requested product_key"
_MSG_DEPENDENCY_INVALID: Final[str] = \
    "a hero mutation action service is required to build the router"

#: sha256 请求字段名（单值）。
_SHA_FIELDS: Final[frozenset[str]] = frozenset({"sha256"})
#: 未知动作错误类型词表（pydantic discriminated union 判别失败）。
_UNKNOWN_ACTION_ERROR_TYPES: Final[frozenset[str]] = \
    frozenset({"union_tag_invalid", "literal_error"})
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
# 确定性派生（mutation_id / 新 hero_version_id；域隔离 kind）
# ---------------------------------------------------------------------------


def derive_hero_token(
    kind: str, *, actor: str, idempotency_key: str | None,
) -> str:
    """从 (kind, actor, Idempotency-Key) **单向确定性**派生内部 token。

    - 相同输入 → 相同输出（同请求重试映射到同一 mutation / 版本身份）；
    - 不可逆（SHA-256），原始 Idempotency-Key / actor 不回显；
    - ``kind`` 域隔离（mutation / 新版本身份互不碰撞；mutation 域对全部八动作
      共用，新版本身份域只用于 CREATE_DRAFT / CLONE_DRAFT）；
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

#: 不透明 token 字段（公共身份 / hero_version_id / source_version_id /
#: variant_id）。
_Opaque = Annotated[str, StringConstraints(pattern=_OPAQUE_PATTERN)]
#: 严格小写 64 位十六进制 sha256（内容寻址媒体引用）。
_Sha256 = Annotated[str, StringConstraints(pattern=_SHA256_PATTERN)]


class _HeroActionBase(BaseModel):
    """公共配置：严格类型 + 拒绝额外字段（所有动作继承）。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class _CreateDraftBody(_HeroActionBase):
    """``create_draft``：新建空 DRAFT；只收 version_name，不收 hero_version_id。"""

    action: Literal["create_draft"]
    version_name: str


class _CloneDraftBody(_HeroActionBase):
    """``clone_draft``：克隆 READY/ARCHIVED → 新 DRAFT；收来源 id + 新名称。"""

    action: Literal["clone_draft"]
    source_version_id: _Opaque
    version_name: str


class _RenameDraftBody(_HeroActionBase):
    """``rename_draft``：目标 DRAFT 改名。"""

    action: Literal["rename_draft"]
    hero_version_id: _Opaque
    version_name: str


class _SetBindingBody(_HeroActionBase):
    """``set_binding``：目标 DRAFT 的单个 Variant 设置内容寻址绑定。"""

    action: Literal["set_binding"]
    hero_version_id: _Opaque
    variant_id: _Opaque
    sha256: _Sha256


class _SetGroupBindingBody(_HeroActionBase):
    action: Literal["set_group_binding"]
    hero_version_id: _Opaque
    media_group_id: _Opaque
    sha256: _Sha256


class _RemoveGroupBindingBody(_HeroActionBase):
    action: Literal["remove_group_binding"]
    hero_version_id: _Opaque
    media_group_id: _Opaque


class _RemoveBindingBody(_HeroActionBase):
    """``remove_binding``：目标 DRAFT 移除单个 Variant 绑定。"""

    action: Literal["remove_binding"]
    hero_version_id: _Opaque
    variant_id: _Opaque


class _PromoteBody(_HeroActionBase):
    """``promote``：DRAFT → READY；只收目标 hero_version_id。"""

    action: Literal["promote"]
    hero_version_id: _Opaque


class _ArchiveBody(_HeroActionBase):
    """``archive``：READY → ARCHIVED；只收目标 hero_version_id。"""

    action: Literal["archive"]
    hero_version_id: _Opaque


class _DeleteDraftBody(_HeroActionBase):
    """``delete_draft``：只删 DRAFT；只收目标 hero_version_id。"""

    action: Literal["delete_draft"]
    hero_version_id: _Opaque


_HeroActionBody = Annotated[
    Union[
        _CreateDraftBody,
        _CloneDraftBody,
        _RenameDraftBody,
        _SetBindingBody,
        _SetGroupBindingBody,
        _RemoveGroupBindingBody,
        _RemoveBindingBody,
        _PromoteBody,
        _ArchiveBody,
        _DeleteDraftBody,
    ],
    Field(discriminator="action"),
]

#: 动作请求 TypeAdapter（模块级构造；discriminated union 一次编译）。
_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_HeroActionBody)


def _parse_action_body(raw: dict[str, Any]) -> BaseModel:
    """用 discriminated union 严格解析动作请求；失败映射稳定 InvalidArgumentError。

    请求形状违约（未知动作 / 字段互斥 / 额外字段 / 缺失 / 类型 / SHA / token）
    都在这里被转换为 details 只含 ``field`` + ``reason`` 的静态错误，pydantic
    原文（含动态输入）**永不**进入公开输出。
    """
    try:
        parsed = _ACTION_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        raise _validation_error_to_invalid(exc) from None
    if not isinstance(parsed, (
            _CreateDraftBody, _CloneDraftBody, _RenameDraftBody,
            _SetBindingBody, _SetGroupBindingBody, _RemoveGroupBindingBody, _RemoveBindingBody, _PromoteBody, _ArchiveBody,
            _DeleteDraftBody)):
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
class HeroMutationActionService(Protocol):
    """Hero 版本写服务最小消费面（真实对象 ``HeroMutationService``）。

    只声明 ``execute(command)``；capability（product.write）、维护写门禁、
    Product/Variant 上下文、MediaBlob 存在性、状态机、内容 no-op 与原子提交
    （CAS、幂等重放、审计）全部由服务权威判定，本 Router 不复制或绕过。
    """

    def execute(self, command: HeroMutationCommand) -> HeroMutationResult:
        """执行一次已校验的 Hero 写命令；返回终态结果或抛稳定错误。"""


def _identity_kwargs(
    *,
    ctx: ExecutionContext,
    product_key: str,
    mutation_id: str,
    hero_version_id: str,
) -> dict[str, Any]:
    """命令公共身份字段（全部动作共用）。"""
    return {
        "context": ctx,
        "product_key": product_key,
        "mutation_id": mutation_id,
        "hero_version_id": hero_version_id,
    }


def _to_command(
    body: BaseModel,
    *,
    ctx: ExecutionContext,
    product_key: str,
    mutation_id: str,
    new_version_id: str,
) -> HeroMutationCommand:
    """严格解析后的动作请求 → 既有 ``HeroMutationCommand``（薄映射，不复制逻辑）。

    - ``CREATE_DRAFT`` / ``CLONE_DRAFT``：``hero_version_id`` 一律为确定性派生
      的 ``new_version_id``（客户端**不可**覆盖）；CLONE 再带 ``source_version_id``
      与 ``version_name``。
    - ``RENAME_DRAFT`` / ``SET_BINDING`` / ``REMOVE_BINDING`` / ``PROMOTE`` /
      ``ARCHIVE`` / ``DELETE_DRAFT``：``hero_version_id`` 为请求中已清洗的目标
      版本身份。
    - ``SET_BINDING`` 把 ``variant_id`` + ``sha256`` 构造成
      ``HeroVersionBinding``（构造即校验）；其余动作只传自身载荷字段。

    命令构造失败（content 级清洗违约）仍发生在服务调用前，稳定错误零调用。
    """
    common = _identity_kwargs
    if isinstance(body, _CreateDraftBody):
        return HeroMutationCommand(
            action=HeroMutationAction.CREATE_DRAFT,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id, hero_version_id=new_version_id),
            version_name=body.version_name,
        )
    if isinstance(body, _CloneDraftBody):
        return HeroMutationCommand(
            action=HeroMutationAction.CLONE_DRAFT,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id, hero_version_id=new_version_id),
            source_version_id=body.source_version_id,
            version_name=body.version_name,
        )
    if isinstance(body, _RenameDraftBody):
        return HeroMutationCommand(
            action=HeroMutationAction.RENAME_DRAFT,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id,
                     hero_version_id=body.hero_version_id),
            version_name=body.version_name,
        )
    if isinstance(body, (_SetGroupBindingBody, _RemoveGroupBindingBody)):
        return HeroMutationCommand(
            action=HeroMutationAction.SET_GROUP_BINDING if isinstance(body, _SetGroupBindingBody) else HeroMutationAction.REMOVE_GROUP_BINDING,
            **common(ctx=ctx, product_key=product_key, mutation_id=mutation_id, hero_version_id=body.hero_version_id),
            media_group_id=body.media_group_id,
            group_sha256=body.sha256 if isinstance(body, _SetGroupBindingBody) else None,
        )
    if isinstance(body, _SetBindingBody):
        return HeroMutationCommand(
            action=HeroMutationAction.SET_BINDING,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id,
                     hero_version_id=body.hero_version_id),
            binding=HeroVersionBinding(
                variant_id=body.variant_id, sha256=body.sha256),
        )
    if isinstance(body, _RemoveBindingBody):
        return HeroMutationCommand(
            action=HeroMutationAction.REMOVE_BINDING,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id,
                     hero_version_id=body.hero_version_id),
            variant_id=body.variant_id,
        )
    if isinstance(body, _PromoteBody):
        return HeroMutationCommand(
            action=HeroMutationAction.PROMOTE,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id,
                     hero_version_id=body.hero_version_id),
        )
    if isinstance(body, _ArchiveBody):
        return HeroMutationCommand(
            action=HeroMutationAction.ARCHIVE,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id,
                     hero_version_id=body.hero_version_id),
        )
    if isinstance(body, _DeleteDraftBody):
        return HeroMutationCommand(
            action=HeroMutationAction.DELETE_DRAFT,
            **common(ctx=ctx, product_key=product_key,
                     mutation_id=mutation_id,
                     hero_version_id=body.hero_version_id),
        )
    # 防御：模型穷尽后不可达。
    raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)


def _verify_result_identity(
    result: HeroMutationResult, *, command: HeroMutationCommand,
) -> None:
    """fail-closed 核验服务返回结果与本请求/命令身份一致（公开投影前）。

    固定核验：``action`` / ``product_key`` / ``hero_version_id`` 必须与命令一致
    （CREATE_DRAFT / CLONE_DRAFT 的版本身份即本请求确定性派生值；其余动作即
    请求中已清洗的目标身份）；若状态非 ``NO_CHANGE``（APPLIED / NEEDS_REVIEW）
    还必须 ``mutation_id == command.mutation_id``（本请求确定性派生身份）。
    ``NO_CHANGE`` 必须无 ``mutation_id`` 且 ``replayed == False``（不携带派生
    身份）。

    任一漂移抛稳定 ``InvalidStateError``（reason ``service_result_invalid``），
    动态身份（action / product_key / 版本 / mutation 文本）**不回显**。
    """
    if result.action is not command.action \
            or result.product_key != command.product_key \
            or result.hero_version_id != command.hero_version_id:
        raise InvalidStateError(
            _MSG_RESULT_INVALID,
            details={"reason": _REASON_SERVICE_RESULT_INVALID},
        )
    if result.status is HeroMutationApplyStatus.NO_CHANGE:
        if result.mutation_id is not None or result.replayed:
            raise InvalidStateError(
                _MSG_RESULT_INVALID,
                details={"reason": _REASON_SERVICE_RESULT_INVALID},
            )
        return
    if result.mutation_id != command.mutation_id:
        raise InvalidStateError(
            _MSG_RESULT_INVALID,
            details={"reason": _REASON_SERVICE_RESULT_INVALID},
        )


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_hero_actions_router(service: object) -> APIRouter:
    """构造 Hero 版本动作 Router（显式注入最小服务 Protocol；构造期 fail-closed）。

    不读取环境变量 / 数据根 / 文件 / 时钟；不注册到 ``create_app``（组合装配由
    调用方显式 ``include_router``）；身份 / CSRF / Host / Idempotency-Key 由
    全局安全中间件提供，能力与全部业务判定由注入服务权威执行。只注册一个 POST
    动作端点。
    """
    if not isinstance(service, HeroMutationActionService):
        raise InvalidArgumentError(
            _MSG_DEPENDENCY_INVALID,
            details={"field": "service", "reason": _REASON_DEPENDENCY_INVALID},
        )

    router = APIRouter(prefix=API_PREFIX)

    @router.post(
        HERO_MUTATION_ACTIONS_PATH, name="hero_mutation:actions")
    def run_hero_mutation_action(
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
    service: HeroMutationActionService,
    *,
    product_key: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    """执行一次 Hero 版本动作：严格解析 → 确定性派生 → 命令 → 恰一次服务调用。

    顺序（任何一步失败都在服务调用前停止）：

    1. ``product_key`` 路径 token 形状校验（非法 → NotFoundError）。
    2. 动作请求 discriminated union 严格解析（未知动作 / 额外字段 / 缺失 /
       类型 / SHA / token → 稳定 InvalidArgumentError，零调用）。
    3. ``mutation_id`` 由固定 mutation 域 + (actor, Idempotency-Key) 确定性
       派生；``CREATE_DRAFT`` / ``CLONE_DRAFT`` 的 ``new_version_id`` 由另一
       固定域派生（CLONE 时 ``new_version_id == source_version_id`` fail-closed）；
       其余动作目标版本身份来自请求（已被解析层清洗）。
    4. 构造 ``HeroMutationCommand``（构造即校验；content 级清洗违约同样零调用）。
    5. **恰一次** ``service.execute(command)``；返回类型非 ``HeroMutationResult``
       或结果与命令身份不一致（action / product_key / hero_version_id / 派生
       mutation_id；NO_CHANGE 的派生身份缺失或 replayed）时 fail-closed 抛稳定
       ``invalid_state``（reason ``service_result_invalid``），不投影错误数据。
    6. 通过核验后只经 ``result.to_public()`` 投影为 ``{data: ...}``。服务抛出的
       稳定错误原样透传（不包装、不捕获 repr）。
    """
    cleaned_key = _require_product_key(product_key)
    body = _parse_action_body(payload)
    mutation_id = derive_hero_token(
        _DERIVE_MUTATION_KIND, actor=ctx.actor,
        idempotency_key=ctx.idempotency_key)
    if isinstance(body, (_CreateDraftBody, _CloneDraftBody)):
        new_version_id = derive_hero_token(
            _DERIVE_VERSION_KIND, actor=ctx.actor,
            idempotency_key=ctx.idempotency_key)
        if isinstance(body, _CloneDraftBody) \
                and new_version_id == body.source_version_id:
            raise _invalid("hero_version_id", _REASON_SAME_AS_SOURCE,
                           _MSG_SAME_AS_SOURCE)
    else:
        new_version_id = ""  # 其余动作不使用派生新版本身份
    command = _to_command(
        body,
        ctx=ctx,
        product_key=cleaned_key,
        mutation_id=mutation_id,
        new_version_id=new_version_id,
    )
    result = service.execute(command)
    if not isinstance(result, HeroMutationResult):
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
    "HERO_MUTATION_ACTIONS_PATH",
    "create_hero_actions_router",
    "HeroMutationActionService",
    "derive_hero_token",
]
