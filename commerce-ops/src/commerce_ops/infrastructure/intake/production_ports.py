"""Intake 生产 Port 收敛模块（S7-01e）。

本模块是 Stage 7 Intake **生产 Port** 的独立基础设施层：只做「盘点复用 +
最小新增适配」，**不**实现 Web/CLI 组合、**不**接真实模型、**不**修改共享
bootstrap。消费面见 ``application.intake``：

- ``compile.ProductTypeResolver`` / ``ProductKeyAllocator`` / ``SnapshotFactory``
  （REVIEW → ``PreparedIntakeApply`` 纯编译注入面）；
- ``workflow_validation.IntakeProposalValidationPort``（REVIEW/NEEDS_REGENERATION
  确定性校验注入面）；
- ``apply.IntakeApplyService`` 的 Apply/Recovery 消费面（executor / recovery /
  维护门禁 / 临时存储全部复用既有生产对象，本模块**不复制**第二套提交内核）。

盘点与复用结论（先证明缺口再新增；结构已满足 Protocol 的直接复用，不制造
无价值 wrapper）：

- **ProductTypeResolver**：``core.product_types.ProductTypeRegistry`` 实例本身
  就按 ``(product_type_key, adapter_version)`` **精确** ``require``（未知类型/
  版本抛 product-core ``InvalidArgumentError``，不回退 latest/current），方法面
  与 Protocol 一致且 ``isinstance`` 通过 —— **直接复用 registry 实例**，本模块
  不新增类（测试固化这一事实）。
- **SnapshotFactory**：``ProductCoreRevisionAdapter.make_snapshot`` 绑定方法
  （product → canonical ``RevisionSnapshot``，无 IO）方法面一致且
  ``isinstance`` 通过 —— 直接复用；``build_snapshot_factory(repository)`` 只做
  最小装配：构造 adapter 并返回其 ``make_snapshot`` 绑定方法（adapter 需要
  注入 ``RevisionSnapshotRepository``，生产组合无法凭空持有），不复制 codec。
- **Apply/Recovery**：真实 ``ProductApplyExecutor``（application.product.apply）
  与 ``MutationRecoveryService``（application.mutation.recovery_service）分别与
  ``IntakeApplyService`` 消费的 ``IntakeProductApplyExecutor`` /
  ``IntakeRecoveryService`` 最小 Protocol 方法面一致；维护只读门禁继续由既有
  ``MutationWriteGate`` / ``MaintenanceWriteGate``（operation ``product.apply``，
  不在维护只读 allowlist）实时判定；全局锁、Revision/Files/SKU/Audit/journal 与
  定向恢复全部由既有执行器与恢复服务承担 —— **本模块不新增任何执行/恢复/门禁
  类**（``application.intake`` 层已把这些声明为结构 conform 的注入 Port）。
- **会话/上传/AI 输入**：``SQLiteIntakeSessionRepository``、
  ``IntakeUploadAdapter``（= ``IntakeTemporaryStorage`` + ``IntakeUploadPort``）
  与 ``IntakeAiInputAdapter``（= ``IntakeAiInputPort``）均已存在并被既有组合
  测试消费，本模块不重复导出（infrastructure.sqlite 与 infrastructure.intake
  各自的权威位置）。

本模块新增的两个最小生产适配器都有明确缺口（全仓库 ``src`` 无生产实现）：

- ``IntakeProductKeyAllocator``：``ProductKeyAllocator`` 的生产实现 —— 基于
  权威 ``RevisionMetadataRepository`` 只读面（``latest(product_key)``，与
  ``ProductApplyExecutor`` 首版存在性判定同一语义）对重复 candidate 确定性追加
  最小可用后缀；不依赖 AI / 随机 / 时钟；绝不写任何存储。
- ``IntakeProposalValidationAdapter``：``IntakeProposalValidationPort`` 的
  生产实现 —— REVIEW 期的 Product Type 感知确定性校验：按 Definition 判定
  字段声明（未知字段 / 越作用域 / 非法 state）、可确定解码的 TEXT/ENUM 取值与
  Variant 维度用法问题，问题码与 ``ProductValidator`` 对应问题码对齐；无法由
  Proposal + Definition 单独判定的内容（正式身份/媒体字节事实/SKU/必填继承
  解析等）**不猜测**、不产生 findings，留给 Apply 编译期的权威
  ``ProductValidator`` 全量校验。低置信度只是字段元数据，绝不自动成为 error；
  Proposal 结构不含价格/库存/成本/发布决定，本适配器也只校验 Definition 声明
  的字段，任何试图携带此类决定的字段都会命中 ``unknown_field`` 而阻断 —— 双
  层防护，AI 永远不能决定这些正式值。

依赖纪律：本模块只 import Python 标准库 + product-core public API + 已冻结
``application.contracts`` / ``application.product`` / ``application.mutation`` /
``application.intake`` public 面与既有 ``adapters.product_core`` 适配器；不导入
infrastructure.sqlite / infrastructure.files / product-ingest / web / worker /
渠道 / AI Provider 实现，不读取环境变量、路径、媒体或数据根。公开错误 details
只含稳定 field / reason；消息静态；不包含任何输入正文、candidate key、字段值、
路径或 repr（``repr`` 恒为 ``<redacted>``）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Final

from core.product_types import (
    DimensionUsage,
    FieldType,
    ProductTypeDefinition,
)
from core.v2.enums import FieldScope, FieldState
from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import RevisionMetadataRepository
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.intake.compile import (
    ProductTypeResolver,
    SnapshotFactory,
)
from commerce_ops.application.intake.contracts import (
    DraftVariant,
    IntakeSession,
    ProposalDraft,
    ProposalField,
)
from commerce_ops.application.intake.workflow_validation import (
    IntakeProposalValidationPort,
    ValidationFindings,
)

__all__ = [
    "IntakeProductKeyAllocator",
    "IntakeProposalValidationAdapter",
    "build_snapshot_factory",
    # 稳定 reason / issue token（追加须 Codex 审核）
    "REASON_DEPENDENCY_INVALID",
    "REASON_SESSION_INVALID",
    "REASON_INVALID_CANDIDATE",
    "REASON_METADATA_READ_FAILURE",
    "REASON_KEY_EXHAUSTED",
    "ISSUE_PRODUCT_TYPE_NOT_REGISTERED",
    "ISSUE_UNKNOWN_FIELD",
    "ISSUE_MISSING_SCOPE_POLICY",
    "ISSUE_STATE_NOT_ALLOWED",
    "ISSUE_FIELD_DOCUMENT_INVALID",
    "ISSUE_ENUM_CODE_NOT_ALLOWED",
    "ISSUE_ENUM_LABEL_MISMATCH",
    "ISSUE_TEXT_TOO_LONG",
    "ISSUE_DIMENSION_REQUIRED",
    "ISSUE_DIMENSION_NOT_ALLOWED",
]

# ---------------------------------------------------------------------------
# 稳定 reason token（本模块冻结；追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 注入依赖不满足 Port 合同。
REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: validate 入参不是 IntakeSession。
REASON_SESSION_INVALID: Final[str] = "session_invalid"
#: allocator candidate 不是合法小写 ASCII kebab（≤200）。
REASON_INVALID_CANDIDATE: Final[str] = "invalid_candidate"
#: 权威 metadata 只读面抛未知异常（不透传）。
REASON_METADATA_READ_FAILURE: Final[str] = "metadata_read_failure"
#: 无可分配后缀（长度合同内不存在空闲 key；权威面异常防御）。
REASON_KEY_EXHAUSTED: Final[str] = "product_key_exhausted"

# ---------------------------------------------------------------------------
# Proposal 级稳定 issue code（与 ProductValidator 对齐；追加须 Codex 审核）
# ---------------------------------------------------------------------------

#: (product_type_key, adapter_version) 无精确 Definition。
ISSUE_PRODUCT_TYPE_NOT_REGISTERED: Final[str] = "product_type_not_registered"
#: 声明了 Definition 未定义的字段（含试图携带 Definition 外的任何决定性字段）。
ISSUE_UNKNOWN_FIELD: Final[str] = "unknown_field"
#: 字段在 Definition 定义但未声明于所在实体作用域。
ISSUE_MISSING_SCOPE_POLICY: Final[str] = "missing_scope_policy"
#: 字段文档 state 不被该作用域策略允许。
ISSUE_STATE_NOT_ALLOWED: Final[str] = "state_not_allowed"
#: 字段文档不是可解释的 FieldValue 文档（顶层非 object / 无合法 state）。
ISSUE_FIELD_DOCUMENT_INVALID: Final[str] = "field_document_invalid"
#: ENUM 取值 code 不在 Definition 选项内。
ISSUE_ENUM_CODE_NOT_ALLOWED: Final[str] = "enum_code_not_allowed"
#: ENUM 取值 label 与 Definition 选项标签不一致。
ISSUE_ENUM_LABEL_MISMATCH: Final[str] = "enum_label_mismatch"
#: TEXT 取值超过 Definition 声明最大长度。
ISSUE_TEXT_TOO_LONG: Final[str] = "text_too_long"
#: Definition 要求该维度但 Variant 未带维度。
ISSUE_DIMENSION_REQUIRED: Final[str] = "dimension_required"
#: Definition 不使用该维度但 Variant 带了维度。
ISSUE_DIMENSION_NOT_ALLOWED: Final[str] = "dimension_not_allowed"

#: 小写 ASCII kebab-case（product_key 权威形态；与 compile 同形）。
_KEBAB_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
)
#: product_key 合同长度上限（compile ``_resolve_product_key`` 同值）。
_MAX_PRODUCT_KEY_LENGTH: Final[int] = 200
#: 权威面探测上限（确定性防御；正常数据不可能触及）。
_MAX_SUFFIX_PROBES: Final[int] = 100_000

#: 容器（product / style / variant）到 Definition 实体作用域的映射。
_SCOPE_OF: Final[dict[str, FieldScope]] = {
    "product": FieldScope.PRODUCT,
    "style": FieldScope.STYLE,
    "variant": FieldScope.VARIANT,
}


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# SnapshotFactory 直接复用装配
# ---------------------------------------------------------------------------


def build_snapshot_factory(repository: object) -> SnapshotFactory:
    """最小装配：注入 ``RevisionSnapshotRepository`` → ``make_snapshot`` 绑定方法。

    直接复用 ``ProductCoreRevisionAdapter.make_snapshot``（product →
    canonical ``RevisionSnapshot``，纯内存无 IO），不复制 revision codec、不新增
    wrapper 类。返回值通过 ``ProductCoreRevisionAdapter`` 构造期的 Protocol 窄
    校验；若 repository 不满足 ``RevisionSnapshotRepository`` 则抛稳定
    ``InvalidArgumentError``（details 只含 field + ``dependency_invalid``）。
    """
    adapter = ProductCoreRevisionAdapter(repository)  # 构造期做 Protocol 校验
    return adapter.make_snapshot


# ---------------------------------------------------------------------------
# ProductKeyAllocator 生产实现
# ---------------------------------------------------------------------------


class IntakeProductKeyAllocator:
    """确定性 product_key allocator（``ProductKeyAllocator`` 生产实现）。

    构造注入权威 Revision/metadata 只读面 ``RevisionMetadataRepository``；判定
    规则与 ``ProductApplyExecutor`` 的「商品已存在」检查同一语义：
    ``latest(product_key) is not None`` ⇒ key 已占用。

    ``resolve(candidate)`` 行为（全部确定性，无 AI / 随机 / 时钟）：

    - candidate 必须是合法小写 ASCII kebab-case 且长度 ≤200（越界抛稳定
      ``InvalidArgumentError``，reason ``invalid_candidate``，不回显 candidate）；
    - candidate 未占用 → 原样返回（最小可用）；
    - candidate 已占用 → 依序探测 ``<candidate>-2``、``<candidate>-3`` …，返回
      **最小可用后缀**；被占用条目既可能是真实商品 key，也可能是历史分配结果
      （如 ``x-2`` 本身已存在），探测顺序固定，重复调用结果相等；
    - 长度合同防护：探测 key 超过 200 字符（或探测次数超过确定上限）→ 稳定
      ``ConflictError``（reason ``product_key_exhausted``），绝不死循环、绝不
      返回超长/非法 key；
    - metadata 只读面抛未知异常 → 包装为稳定 ``CommerceOpsError``（code
      ``internal_error``，reason ``metadata_read_failure``），不透传异常正文；
      已冻结 ``CommerceOpsError`` 原样透传。

    本 allocator 是**只读**对象：不写 Repository、不预留 key、不做任何持久化。
    并发下两个请求可能解析到同一 key —— 由既有 ``ProductApplyExecutor`` 首版
    冲突（``ConflictError``）以 fail-closed 语义兜底，allocator 不猜测、不
    抢占。
    """

    __slots__ = ("_metadata",)

    def __init__(self, metadata: object) -> None:
        if not isinstance(metadata, RevisionMetadataRepository):
            raise _invalid("metadata", REASON_DEPENDENCY_INVALID,
                           "the allocator requires a revision metadata "
                           "repository read surface")
        self._metadata = metadata

    def resolve(self, candidate: str) -> str:
        if not isinstance(candidate, str) \
                or len(candidate) > _MAX_PRODUCT_KEY_LENGTH \
                or _KEBAB_TOKEN_RE.fullmatch(candidate) is None:
            raise _invalid("candidate", REASON_INVALID_CANDIDATE,
                           "candidate must be a lowercase ASCII kebab-case "
                           "product_key (max 200 characters)")
        if not self._exists(candidate):
            return candidate
        for suffix in range(2, _MAX_SUFFIX_PROBES + 2):
            resolved = f"{candidate}-{suffix}"
            if len(resolved) > _MAX_PRODUCT_KEY_LENGTH:
                # 合同内已无更大后缀可表达；防御性 fail-closed（正常数据不可达）。
                raise ConflictError(
                    "no free product key suffix fits the product key contract",
                    details={"reason": REASON_KEY_EXHAUSTED},
                )
            if not self._exists(resolved):
                return resolved
        raise ConflictError(
            "no free product key suffix is available",
            details={"reason": REASON_KEY_EXHAUSTED},
        )

    def _exists(self, product_key: str) -> bool:
        """权威存在性只读判定（latest 非 None = 已存在）。"""
        try:
            return self._metadata.latest(product_key) is not None
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise CommerceOpsError(
                "the authoritative product metadata read failed",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": REASON_METADATA_READ_FAILURE},
            ) from exc

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# IntakeProposalValidationPort 生产实现
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class _Container:
    """一次校验遍历中的一个实体容器（product / style / variant）。"""

    kind: str  # "product" | "style" | "variant"
    fields: tuple[ProposalField, ...]
    variant: DraftVariant | None  # 仅 kind == "variant"

    def __init__(self, kind: object, fields: object,
                 variant: object = None) -> None:
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "fields", fields)
        object.__setattr__(self, "variant", variant)

    def __repr__(self) -> str:
        return _redacted_repr(self)


class IntakeProposalValidationAdapter:
    """``IntakeProposalValidationPort`` 生产实现（REVIEW 期确定性校验）。

    构造注入一个满足 ``ProductTypeResolver`` 的 product type 解析面（生产组合
    直接复用 ``ProductTypeRegistry`` 实例，见模块 docstring）。

    ``validate(session)`` 对 Session 当前 Proposal 做 **Product Type 感知**的
    确定性校验并返回 ``ValidationFindings``（errors/warnings 为有序唯一机器
    issue code；errors 阻断 Apply，warnings 只是警示）。判定规则：

    - Proposal 缺失 → 空 findings（校验服务自身已做状态门禁，本适配器不复制
      状态机）；
    - ``(product_type_key, adapter_version)`` 无**精确** Definition → 单一
      ``product_type_not_registered`` error（不自动回退其它版本）；
    - 字段声明面（与 ``ProductValidator._check_declarations`` 同一判定语义与
      问题码，只读 Definition）：容器内字段 key 未在 Definition 定义 →
      ``unknown_field``；字段有 Definition 但无该作用域策略 →
      ``missing_scope_policy``；字段文档 ``state`` 不是合法 FieldState →
      ``field_document_invalid``；state 非 VALUE 且不在策略 ``allowed_states``
      → ``state_not_allowed``；
    - 取值面（只在文档形状可**确定性**解码时判定，避免猜测编码）：TEXT 文档
      ``{"state":"value","value":{"locale":...,"value":...}}`` 超长 →
      ``text_too_long``；ENUM 文档 ``{"state":"value","value":{"kind":"enum",
      "code":...,"label_es":{...}}}`` 的 code 不在 Definition 选项 →
      ``enum_code_not_allowed``；label 与选项标签不一致 →
      ``enum_label_mismatch``；其它取值编码与其它 FieldType 的内容语义**不**在
      REVIEW 期猜测（编译期 ``ProductValidator`` 是权威）；
    - Variant 维度面（与 ``ProductValidator._check_dimension`` 同一判定语义与
      问题码）：Definition 要求该维度（REQUIRED）但 Variant 未带维度 →
      ``dimension_required``；Definition 不使用该维度（NOT_USED）但 Variant 带
      了维度 → ``dimension_not_allowed``；
    - 必填字段继承解析 / 正式身份 / 媒体字节事实 / SKU / 跨实体唯一性等需要
      Apply 期正式事实的内容**不猜测**、不产生 findings，全部留给既有
      ``compile`` + ``ProductValidator`` 权威校验（review 期无假通过/假阻断）。

    安全边界：Proposal 结构本身不含价格/库存/成本/发布决定；本适配器只按
    Definition 声明校验字段，任何试图携带 Definition 之外决定性内容的字段必然
    命中 ``unknown_field`` —— AI 不能借本层或 Apply 决定这些正式值。低置信度
    （Confidence.LOW）只是字段元数据，绝不自动成为 error。错误 details 只含
    稳定 field / reason；``repr`` 恒为 ``<redacted>``。
    """

    __slots__ = ("_product_types",)

    def __init__(self, *, product_types: object) -> None:
        if not isinstance(product_types, ProductTypeResolver):
            raise _invalid("product_types", REASON_DEPENDENCY_INVALID,
                           "the validator requires a product type resolver "
                           "dependency")
        self._product_types = product_types

    # ------------------------------------------------------------ Port

    def validate(self, session: IntakeSession) -> ValidationFindings:
        """对 Session 当前 Proposal 做确定性 Product Type 感知校验。"""
        if not isinstance(session, IntakeSession):
            raise _invalid("session", REASON_SESSION_INVALID,
                           "session must be an IntakeSession")
        proposal = session.proposal
        if proposal is None:
            return ValidationFindings()
        definition = self._resolve_definition(proposal)
        if definition is None:
            return ValidationFindings(
                errors=(ISSUE_PRODUCT_TYPE_NOT_REGISTERED,))
        codes: list[str] = []
        for container in _iter_containers(proposal):
            self._check_container(container, definition, codes)
        return ValidationFindings(errors=tuple(codes))

    # ------------------------------------------------------------ 内部

    def _resolve_definition(
        self, proposal: ProposalDraft,
    ) -> ProductTypeDefinition | None:
        """精确解析 Definition；未注册 → None（不回退 latest/其它版本）。

        product-core ``InvalidArgumentError``（未注册）→ None（稳定 finding）；
        其余未知异常原样上抛（``IntakeValidationService`` 会包装为稳定
        ``ConfigurationError``，不透传异常正文）。返回值必须为 exact
        ``ProductTypeDefinition``，否则 fail-closed（同 compile 防御）。
        """
        try:
            resolved = self._product_types.require(
                proposal.product_type_key, proposal.adapter_version,
            )
        except CoreInvalidArgumentError:
            return None
        if type(resolved) is not ProductTypeDefinition:
            raise _invalid("product_types", REASON_DEPENDENCY_INVALID,
                           "the product type resolver must return an exact "
                           "ProductTypeDefinition")
        return resolved

    @staticmethod
    def _definition_index(
        definition: ProductTypeDefinition,
    ) -> dict[str, object]:
        """field_key → FieldDefinition（Definition 权威索引）。"""
        return {field.field_key: field for field in definition.fields}

    def _check_container(
        self,
        container: _Container,
        definition: ProductTypeDefinition,
        codes: list[str],
    ) -> None:
        """一个实体的字段声明/取值与（variant 的）维度检查。"""
        scope = _SCOPE_OF[container.kind]
        by_key = self._definition_index(definition)
        for field in container.fields:
            self._check_field(field, scope, by_key, codes)
        if container.variant is not None:
            self._check_dimensions(container.variant, definition, codes)

    def _check_field(
        self,
        field: ProposalField,
        scope: FieldScope,
        by_key: dict[str, object],
        codes: list[str],
    ) -> None:
        """单字段：key → Definition 字段；策略 → state；可解码取值。"""
        field_definition = by_key.get(field.field_key)
        if field_definition is None:
            codes.append(ISSUE_UNKNOWN_FIELD)
            return
        policies = {
            policy.scope: policy
            for policy in field_definition.scope_policies
        }
        policy = policies.get(scope)
        if policy is None:
            codes.append(ISSUE_MISSING_SCOPE_POLICY)
            return
        doc = self._decode_document(field.value_json)
        if doc is None:
            codes.append(ISSUE_FIELD_DOCUMENT_INVALID)
            return
        state = doc.get("state")
        if state is None or not isinstance(state, str):
            codes.append(ISSUE_FIELD_DOCUMENT_INVALID)
            return
        state_member = _coerce_field_state(state)
        if state_member is None:
            codes.append(ISSUE_FIELD_DOCUMENT_INVALID)
            return
        if state_member is not FieldState.VALUE \
                and state_member not in policy.allowed_states:
            codes.append(ISSUE_STATE_NOT_ALLOWED)
            return
        if state_member is FieldState.VALUE:
            self._check_value(field_definition, doc, codes)

    def _check_value(
        self,
        field_definition: object,
        doc: dict[str, object],
        codes: list[str],
    ) -> None:
        """只对可确定性解码的 TEXT/ENUM 取值做内容检查（形状不符即跳过）。

        只消费 Definition 的 ``field_type`` 与约束属性，不复制 product-core
        内部 parser；无法确定性解码的取值（含其它 FieldType）留给编译期
        ``ProductValidator`` 权威校验，本层不猜测。
        """
        value = doc.get("value")
        if value is None or not isinstance(value, dict):
            return
        field_type = field_definition.field_type
        if field_type is FieldType.TEXT:
            self._check_text_value(value, field_definition, codes)
        elif field_type is FieldType.ENUM:
            self._check_enum_value(value, field_definition, codes)
        # 其余 FieldType 的内容语义不在 REVIEW 期猜测（编译期权威校验）。

    @staticmethod
    def _check_text_value(
        value: dict[str, object],
        field_definition: object,
        codes: list[str],
    ) -> None:
        """TEXT 文档 ``{locale, value}``：长度超限 → ``text_too_long``。"""
        text = value.get("value")
        if not isinstance(text, str):
            return  # 形状无法确定解码 → 编译期判定
        max_length = field_definition.constraints.max_length
        if max_length is not None and len(text) > max_length:
            codes.append(ISSUE_TEXT_TOO_LONG)

    @staticmethod
    def _check_enum_value(
        value: dict[str, object],
        field_definition: object,
        codes: list[str],
    ) -> None:
        """ENUM 文档 ``{kind, code, label_es}``：code/label 与选项一致性。"""
        if value.get("kind") != "enum":
            return  # 非标准形状 → 编译期判定
        code = value.get("code")
        label_doc = value.get("label_es")
        if not isinstance(code, str) \
                or not isinstance(label_doc, dict):
            return
        label = label_doc.get("value")
        if not isinstance(label, str):
            return
        option_by_code = {
            option.code: option
            for option in field_definition.constraints.options
        }
        option = option_by_code.get(code)
        if option is None:
            codes.append(ISSUE_ENUM_CODE_NOT_ALLOWED)
            return
        if option.label_es.value != label:
            codes.append(ISSUE_ENUM_LABEL_MISMATCH)

    def _check_dimensions(
        self,
        variant: DraftVariant,
        definition: ProductTypeDefinition,
        codes: list[str],
    ) -> None:
        """Variant 维度与 Definition dimension_policy 的用法一致性。"""
        usage_by_dimension = {
            "color": definition.dimension_policy.color,
            "size": definition.dimension_policy.size,
        }
        for dimension, usage in usage_by_dimension.items():
            current = None
            if dimension == "color":
                if variant.color_dimension is not None:
                    current = variant.color_dimension.current
            else:
                if variant.size_dimension is not None:
                    current = variant.size_dimension.current
            if usage is DimensionUsage.REQUIRED and current is None:
                codes.append(ISSUE_DIMENSION_REQUIRED)
            elif usage is DimensionUsage.NOT_USED and current is not None:
                codes.append(ISSUE_DIMENSION_NOT_ALLOWED)

    @staticmethod
    def _decode_document(value_json: str) -> dict[str, object] | None:
        """解码 canonical 文档；非 object / JSON 违约 → None。"""
        try:
            parsed = json.loads(value_json)
        except (json.JSONDecodeError, RecursionError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        return parsed

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _iter_containers(proposal: ProposalDraft):
    """确定性遍历：product → styles（含 fields）→ variants（含 fields）。"""
    yield _Container(kind="product", fields=proposal.product_fields)
    for style in proposal.styles:
        yield _Container(kind="style", fields=style.fields)
        for variant in style.variants:
            yield _Container(kind="variant", fields=variant.fields,
                             variant=variant)


def _coerce_field_state(token: str) -> FieldState | None:
    """把文档 state token 映射到 FieldState；未知 token → None。"""
    for member in FieldState:
        if member.value == token:
            return member
    return None
