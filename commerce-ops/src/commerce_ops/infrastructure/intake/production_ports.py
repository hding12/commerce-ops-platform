"""Intake 生产 Port 收敛模块（S7-01e + S7-01e2）。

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

S7-01e2 新增三个生产接缝（全仓库 ``src`` 无生产实现；fixture/内存实现只在 tests）：

- ``IntakeGenerationSettings`` + ``ConfiguredIntakeGenerationResolver``：
  ``IntakeGenerationConfigResolver`` 的生产实现。远端模型 profile/base_url/
  model/credential_ref/受控 prompt/schema 版本与每个 product type 的
  ``adapter_version`` 全部来自**显式非敏感配置对象**（``IntakeGenerationSettings``，
  组合方构造时逐字提供）；模型 Profile 冻结为 ``ProfileSnapshot``（构造即校验：
  remote 仅 HTTPS、LM Studio 仅 loopback；未知/不安全配置 fail-closed）。API key
  永不进入配置对象——只经统一 ``FileCredentialResolver`` 在 Provider 实际调用时按
  ``credential_ref`` 解析。
- ``IntakeSubmissionPreparationAdapter``：``IntakeSubmissionPreparationPort`` 的
  生产实现——只从当前 Session/Proposal/manifest 与幂等键**确定性**生成正式
  mutation/product/revision/hero 标识与 Style/Variant 映射行及脱敏媒体事实
  （固定域 SHA-256，无 AI/随机/时钟/存储）；重复请求幂等；proposal 结构或媒体
  事实漂移由既有 Apply 计划哈希/身份核对 fail-closed。SKU 特征代码只做可逆安全
  的确定性映射（大写 ASCII 字母数字 ≤5），无法安全映射（超长/非法）或需要未受控
  代码确认的命名 Style 结构一律 fail-closed（不猜测、不截断伪造）。
- ``intake_manifest_media``：Session manifest 的 strict 读取助手（product-ingest
  intake v1 canonical 合同精确键集/类型校验；损坏漂移 fail-closed），供提交准备
  与媒体查询共用同一解析面，不复制领域逻辑。

本模块新增的两个 S7-01e 生产适配器有明确缺口（全仓库 ``src`` 无生产实现）：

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

依赖纪律：本模块只 import Python 标准库 + product-core public API +
product-ingest ``contracts``（纯常量 DTO 模块，无 IO/Pillow）+ 已冻结
``application.contracts`` / ``application.ai`` / ``application.product`` /
``application.mutation`` / ``application.intake`` public 面与既有
``adapters.product_core`` 适配器；不导入 infrastructure.sqlite /
infrastructure.files / web / worker / 渠道 / AI Provider 实现，不读取环境变量、
路径、媒体或数据根。公开错误 details 只含稳定 field / reason；消息静态；不包含
任何输入正文、candidate key、字段值、路径、模型配置或 repr（``repr`` 恒为
``<redacted>``）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from core.product_types import (
    DimensionUsage,
    FieldType,
    ProductTypeDefinition,
)
from core.v2 import DEFAULT_KEY
from core.v2.enums import FieldScope, FieldState
from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.ai.contracts import (
    AiCapability,
    AiRunRequest,
    ProfileSnapshot,
)
from commerce_ops.application.contracts import RevisionMetadataRepository
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.intake.compile import (
    IntakeIdentityPlan,
    MediaFact,
    ProductTypeResolver,
    SnapshotFactory,
    StyleIdentity,
    VariantIdentity,
)
from commerce_ops.application.intake.sku_preflight import (
    SKU_PREFLIGHT_DUPLICATE_CODE,
    SkuPreflightResult,
    preflight_sku_allocation,
)
from commerce_ops.application.intake.generic_adapter import (
    GENERIC_ADAPTER_VERSIONS,
    GENERIC_FACT_GROUPS,
    GENERIC_MISSING_FACTS_WARNING,
    generic_product_type_keys,
    is_generic_product_type,
)
from commerce_ops.application.intake.workflow_generation import (
    IntakeGenerationConfig,
)
from commerce_ops.application.intake.workflow_submission import (
    PreparedSubmission,
)
from product_ingest.contracts import (
    ALLOWED_MIMES,
    MANIFEST_KIND,
    MANIFEST_SCHEMA_VERSION,
)

from commerce_ops.application.intake.contracts import (
    PENDING_ADAPTER_VERSION,
    PENDING_PRODUCT_TYPE_KEY,
    PENDING_PRODUCT_TYPE_LABEL_ES,
    DraftVariant,
    IntakeSession,
    ProposalDraft,
    ProposalField,
    collapse_ai_singleton_styles,
)
from commerce_ops.application.intake.category_catalog import (
    resolve_product_type_candidate,
)
from commerce_ops.application.intake.workflow_validation import (
    IntakeProposalValidationPort,
    ValidationFindings,
)
from commerce_ops.application.product.sku import (
    DEFAULT_STYLE_KEY,
    SkuGenerationBasis,
    SkuVariantRequest,
)

__all__ = [
    "IntakeProductKeyAllocator",
    "IntakeProposalValidationAdapter",
    "build_snapshot_factory",
    # S7-01e2 生产接缝
    "IntakeGenerationSettings",
    "ConfiguredIntakeGenerationResolver",
    "IntakeSubmissionPreparationAdapter",
    "ManifestMediaRecord",
    "intake_manifest_media",
    # 稳定 reason / issue token（追加须 Codex 审核）
    "REASON_DEPENDENCY_INVALID",
    "REASON_SESSION_INVALID",
    "REASON_INVALID_CANDIDATE",
    "REASON_METADATA_READ_FAILURE",
    "REASON_KEY_EXHAUSTED",
    "REASON_MANIFEST_CORRUPT",
    "REASON_MEDIA_FACT_INVALID",
    "REASON_FEATURE_CODE_UNSAFE",
    "REASON_VARIANT_ID_UNSAFE",
    "REASON_NAMED_STYLES_UNCONFIRMED",
    "REASON_PRODUCT_TYPE_UNCONFIGURED",
    "REASON_GENERATION_VISION_REQUIRED",
    "REASON_GENERATION_SETTINGS_INVALID",
    "REASON_PREPARATION_INPUT_INVALID",
    "REASON_PREPARATION_NO_PROPOSAL",
    "REASON_PREPARATION_SESSION_NOT_APPLICABLE",
    # 通用「AI 新类目（待补适配器）」保留 token（追加须 Codex 审核）
    "PENDING_PRODUCT_TYPE_KEY",
    "PENDING_ADAPTER_VERSION",
    "PENDING_PRODUCT_TYPE_LABEL_ES",
    "ISSUE_PRODUCT_TYPE_NOT_REGISTERED",
    "ISSUE_GENERIC_MISSING_FACTS",
    "ISSUE_UNKNOWN_FIELD",
    "ISSUE_MISSING_SCOPE_POLICY",
    "ISSUE_STATE_NOT_ALLOWED",
    "ISSUE_FIELD_DOCUMENT_INVALID",
    "ISSUE_ENUM_CODE_NOT_ALLOWED",
    "ISSUE_ENUM_LABEL_MISMATCH",
    "ISSUE_TEXT_TOO_LONG",
    "ISSUE_DIMENSION_REQUIRED",
    "ISSUE_DIMENSION_NOT_ALLOWED",
    "SKU_PREFLIGHT_DUPLICATE_CODE",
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
#: 通用兼容类目仍有商品事实字段缺失（只是 warning，不阻断 Apply）。
ISSUE_GENERIC_MISSING_FACTS: Final[str] = GENERIC_MISSING_FACTS_WARNING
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

# ---------------------------------------------------------------------------
# 通用「AI 新类目（待补适配器）」保留 token（追加须 Codex 审核）
# ---------------------------------------------------------------------------

# 通用「AI 新类目（待补适配器）」保留 token 的权威定义在 application 合同层
# （``application.intake.contracts``）；本层只引用/再导出，不另立第二套。
# ``PENDING_PRODUCT_TYPE_KEY`` / ``PENDING_ADAPTER_VERSION`` /
# ``PENDING_PRODUCT_TYPE_LABEL_ES`` 均由上方 contracts 导入。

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
      ``product_type_not_registered`` error（不自动回退其它版本）——正式内置
      定义与通用兼容定义都在运行时 Registry 中，只有真正未登记的组合才命中；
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
    - **通用兼容类目缺失事实**：Definition 为本模块识别的通用兼容类型时，按
      ``GENERIC_FACT_GROUPS``（canonical key + 兼容别名）统计未以 VALUE 声明的
      商品事实分组；存在缺失则产出单一 ``generic_missing_facts`` **warning**
      （缺失允许 UNSET、绝不阻断 Apply）；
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
        return self.validate_proposal(session.proposal)

    def validate_proposal(self, proposal: ProposalDraft | None) -> ValidationFindings:
        """对内存 Proposal 做同一套 Definition 校验（供二次生成门禁）。"""
        if proposal is None:
            return ValidationFindings()
        definition = self._resolve_definition(proposal)
        if definition is None:
            return ValidationFindings(
                errors=(ISSUE_PRODUCT_TYPE_NOT_REGISTERED,))
        codes: list[str] = []
        supplied_facts: set[str] = set()
        for container in _iter_containers(proposal):
            self._check_container(container, definition, codes)
            supplied_facts.update(
                field.field_key
                for field in container.fields
                if self._is_value_document(field)
            )
        warnings: tuple[str, ...] = ()
        if is_generic_product_type(definition):
            missing = tuple(
                group[0] for group in GENERIC_FACT_GROUPS
                if not any(key in supplied_facts for key in group)
            )
            if missing:
                warnings = (ISSUE_GENERIC_MISSING_FACTS,)
        preflight = self.preflight_proposal_sku(proposal, definition=definition)
        if preflight is not None and not preflight.ok:
            codes.extend(
                SKU_PREFLIGHT_DUPLICATE_CODE
                for _ in preflight.collisions
            )
        return ValidationFindings(errors=tuple(codes), warnings=warnings)

    def preflight_proposal_sku(
        self,
        proposal: ProposalDraft,
        *,
        definition: ProductTypeDefinition | None = None,
    ) -> SkuPreflightResult | None:
        """Return stable SKU collision diagnostics for a reviewed Proposal.

        This is an additive adapter helper for callers that need the affected
        stable variant IDs.  ``ValidationFindings`` remains code-only; the
        validation port adds ``sku_preflight_duplicate`` when a collision is
        present.  Unsupported formal identity shapes are left to compile's
        existing fail-closed identity checks.
        """
        if definition is None:
            definition = self._resolve_definition(proposal)
        if definition is None:
            return None
        normalized = collapse_ai_singleton_styles(proposal)
        try:
            style_rows, variant_rows = IntakeSubmissionPreparationAdapter._identity_rows(
                normalized, "review-preflight")
        except InvalidStateError:
            return None
        return _preflight_proposal_sku_from_rows(
            normalized, definition, style_rows, variant_rows)

    def _is_value_document(self, field: ProposalField) -> bool:
        """字段文档是否为可确定解码的 ``state == value`` 声明。"""
        doc = self._decode_document(field.value_json)
        return doc is not None and doc.get("state") == FieldState.VALUE.value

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


def _preflight_proposal_sku_from_rows(
    proposal: ProposalDraft,
    definition: ProductTypeDefinition,
    style_rows: tuple[StyleIdentity, ...],
    variant_rows: tuple[VariantIdentity, ...],
) -> SkuPreflightResult:
    """Build the same final feature-code basis used by submission preparation."""
    style_by_id = {row.draft_style_id: row for row in style_rows}
    variant_by_id = {row.draft_variant_id: row for row in variant_rows}
    sku_variants: list[SkuVariantRequest] = []
    for draft_style in proposal.styles:
        style_row = style_by_id[draft_style.style_id]
        for draft_variant in draft_style.variants:
            variant_row = variant_by_id[draft_variant.variant_id]
            color = _dimension_code(draft_variant, "color")
            size = _dimension_code(draft_variant, "size")
            if style_row.style_key == DEFAULT_KEY:
                basis = SkuGenerationBasis(
                    style_key=DEFAULT_STYLE_KEY,
                    color=color,
                    color_code=_feature_code(color, field="color_code"),
                    size=size,
                    size_code=_feature_code(size, field="size_code"),
                )
            else:
                basis = SkuGenerationBasis(
                    style_key=style_row.style_key,
                    style_code=style_row.style_code,
                    color=color,
                    color_code=_feature_code(color, field="color_code"),
                    size=size,
                    size_code=_feature_code(size, field="size_code"),
                )
            sku_variants.append(SkuVariantRequest(
                # Review diagnostics point at the proposal's stable draft ID;
                # compile diagnostics use the final identity from its request.
                variant_id=draft_variant.variant_id,
                variant_key=variant_row.variant_key,
                basis=basis,
                variant_legacy_key=False,
            ))
    return preflight_sku_allocation(
        category_code=definition.sku_category_code,
        variants=sku_variants,
    )


# ===========================================================================
# S7-01e2 生产接缝：受控生成配置 / 提交准备 / Session manifest 读取
# ===========================================================================
#
# 以下三个缺口（全仓库 ``src`` 无生产实现，fixture 只在 tests）在本节收敛。
# 全部对象构造**零 IO/零网络/零环境副作用**；所有正式身份/代码/事实只由
# 确定性纯函数从「当前 Session/Proposal/manifest + 幂等键」派生；失败一律
# fail-closed 且不回显输入正文 / 路径 / 配置值。
# ---------------------------------------------------------------------------

#: Intake Proposal 生成任务的固定 task_type（Profile 摘要白名单 token）。
TASK_TYPE_INTAKE_PROPOSAL: Final[str] = "intake_proposal"
#: IntakeGenerationSettings 缺省 prompt_version（非敏感标签；变更须 Codex 审核）。
DEFAULT_PROMPT_VERSION: Final[str] = "v1"
#: IntakeGenerationSettings 缺省 schema_version（非敏感标签；冻结的
#: ``INTAKE_PROPOSAL_SCHEMA`` 属 application.intake 合同，本层只引用其版本标签）。
DEFAULT_SCHEMA_VERSION: Final[str] = "v1"
#: 默认单次生成超时（秒；与 workflow_generation.DEFAULT_TIMEOUT_SECONDS 同值）。
DEFAULT_GENERATION_TIMEOUT_SECONDS: Final[float] = 60.0

#: session manifest 违反 strict JSON / product-ingest intake v1 合同。
REASON_MANIFEST_CORRUPT: Final[str] = "intake_manifest_corrupt"
#: manifest 条目无法确定性映射为脱敏媒体事实。
REASON_MEDIA_FACT_INVALID: Final[str] = "media_fact_invalid"
#: 维度事实无法安全映射为 1–5 位大写 ASCII 字母数字 SKU 特征代码。
REASON_FEATURE_CODE_UNSAFE: Final[str] = "feature_code_mapping_unsafe"
#: 无维度变体缺失稳定 draft id 时的稳定错误 reason。
REASON_VARIANT_ID_UNSAFE: Final[str] = "variant_id_unsafe"
#: 非通用多命名 Style 提案：正式 style_key/style_code 需人工确认接缝（Web
#: 尚无），生产准备一律 fail-closed，绝不自行发明款式代码。通用兼容类型
#: 使用提交准备阶段的确定性 hash 派生（不把模型自由文本直接当作身份）。
REASON_NAMED_STYLES_UNCONFIRMED: Final[str] = "named_styles_unconfirmed"
#: product type 没有受控生成配置（adapter_versions 未声明）。
REASON_PRODUCT_TYPE_UNCONFIGURED: Final[str] = "product_type_unconfigured"
#: 输入含媒体但配置 Profile 无 vision 能力（先于 AI_RUNNING 持久化拒绝）。
REASON_GENERATION_VISION_REQUIRED: Final[str] = "vision_required"
#: IntakeGenerationSettings 构造违约（配置缺失/不安全/漂移）。
REASON_GENERATION_SETTINGS_INVALID: Final[str] = "generation_settings_invalid"
#: 提交准备入参形状非法（非 IntakeSession / 非法幂等键）。
REASON_PREPARATION_INPUT_INVALID: Final[str] = "preparation_input_invalid"
#: 提交准备时 Session 无 Proposal（无法确定性生成正式身份）。
REASON_PREPARATION_NO_PROPOSAL: Final[str] = "preparation_no_proposal"
#: Session 状态/身份不适合正式首次提交（防御；Apply 服务仍为权威门禁）。
REASON_PREPARATION_SESSION_NOT_APPLICABLE: Final[str] = "session_not_applicable"

#: 正式身份派生的固定域前缀（与既有 web ``derive_intake_token`` / migration
#: ``_derive`` 同一“固定域 + 分隔符”纪律；本域与 migration 域隔离）。
_ID_DOMAIN: Final[str] = "commerce-ops/v2/intake/apply/v1/"
_ID_SEPARATOR: Final[str] = "\x1f"

#: 受控媒体条目（product-ingest intake v1）精确字段集合。
_MANIFEST_TOP_KEYS: Final[frozenset[str]] = frozenset({
    "schema_version",
    "manifest_kind",
    "media",
    "exact_duplicates",
    "near_duplicates",
})
_MEDIA_ENTRY_KEYS: Final[frozenset[str]] = frozenset({
    "index",
    "media_id",
    "original_path",
    "staging_relative_path",
    "detected_mime",
    "width",
    "height",
    "raw_sha256",
    "normalized_sha256",
})
#: 不透明 token / 64 位小写 hex（与 application.ai / intake 同形）。
_OPAQUE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: 合法 machine token（product_type_key / adapter_version 等）。
_MACHINE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_VERSION_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: original_path 的固定序号前缀（product-ingest 相对名由
#: ``infrastructure.intake.upload`` 加 ``<index>-`` 前缀保证唯一）。
_INDEX_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{1,8}-")
#: SKU 特征代码合同（与 application.product.sku 同形：1–5 位大写 ASCII 字母/数字）。
_FEATURE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z0-9]{1,5}$")
_UPPER_ALNUM = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
# 受控尺寸字典中的“无尺码”机器别名 → SKU 短码。这里只收录不含空格、
# 能进入 ControlledValue 的规范 token；任意未登记的长值仍然 fail-closed。
_ONE_SIZE_FEATURE_CODE_ALIASES: Final[dict[str, str]] = {
    "one_size": "OS",
    "one_size_fits_all": "OS",
    "talla_unica": "OS",
    "talla-unica": "OS",
}
#: detected_mime → MediaFact.image_format 稳定小写码（与 upload adapter 同值）。
_MIME_TO_FORMAT: Final[dict[str, str]] = {
    "image/jpeg": "jpeg",
    "image/png": "png",
    "image/webp": "webp",
}

#: manifest 顶层 schema 违约哨兵（映射 REASON_MANIFEST_CORRUPT）。
class _StrictManifestError(Exception):
    pass


def _manifest_corrupt() -> InvalidStateError:
    return InvalidStateError(
        "the intake session manifest is not a valid product-ingest intake "
        "manifest",
        details={"reason": REASON_MANIFEST_CORRUPT},
    )


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """strict JSON：任意层级重复键一律拒绝。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictManifestError()
        result[key] = value
    return result


def _reject_binary_float(token: str) -> object:
    """拒绝 NaN/Infinity/-Infinity（含 ``1e999`` 溢出形态）等 binary float。"""
    if token in ("NaN", "Infinity", "-Infinity"):
        raise _StrictManifestError()
    return json.loads(token)


def _decode_strict_object(raw: bytes) -> dict[str, object]:
    """strict JSON object 解码（重复键/非有限常量/非 object → 违约）。"""
    if not isinstance(raw, bytes):
        raise _StrictManifestError()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _StrictManifestError() from None
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_binary_float,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (json.JSONDecodeError, RecursionError, ValueError):
        raise _StrictManifestError() from None
    if type(parsed) is not dict:
        raise _StrictManifestError()
    return parsed


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ManifestMediaRecord:
    """manifest 中一条受控媒体的事实（不可变；构造即类型校验，fail-closed）。

    - ``media_id``：受控媒体不透明 token（读取/绑定键）。
    - ``filename``：脱敏原文件名（剥离 product-ingest 序号前缀后的 basename；
      不含路径分隔符/控制字符）。
    - ``mime_type``：detected MIME（受限白名单）；``width`` / ``height``：正整
      数像素尺寸；``sha256``：暂存归一化内容哈希（内容寻址引用）。
    """

    media_id: str
    filename: str
    mime_type: str
    width: int
    height: int
    sha256: str

    def __init__(
        self,
        *,
        media_id: object,
        filename: object,
        mime_type: object,
        width: object,
        height: object,
        sha256: object,
    ) -> None:
        if not isinstance(media_id, str) \
                or _OPAQUE_TOKEN_RE.fullmatch(media_id) is None:
            raise _manifest_corrupt()
        if not isinstance(filename, str) or not filename \
                or "/" in filename or "\\" in filename \
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in filename):
            raise _manifest_corrupt()
        if not isinstance(mime_type, str) or mime_type not in ALLOWED_MIMES:
            raise _manifest_corrupt()
        if isinstance(width, bool) or not isinstance(width, int) or width <= 0 \
                or isinstance(height, bool) or not isinstance(height, int) \
                or height <= 0:
            raise _manifest_corrupt()
        if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
            raise _manifest_corrupt()
        object.__setattr__(self, "media_id", media_id)
        object.__setattr__(self, "filename", filename)
        object.__setattr__(self, "mime_type", mime_type)
        object.__setattr__(self, "width", width)
        object.__setattr__(self, "height", height)
        object.__setattr__(self, "sha256", sha256)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _clean_original_filename(original_path: object) -> str:
    """original_path → 脱敏原文件名（剥离 product-ingest ``<index>-`` 前缀）。

    original_path 必须是单路径组件（无分隔符/控制字符/超长）；前缀剥离只发生
    一次且结果必须仍是非空单组件，否则 fail-closed（不回显文件名）。
    """
    if not isinstance(original_path, str) or not original_path \
            or "/" in original_path or "\\" in original_path \
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in original_path) \
            or len(original_path.encode("utf-8")) > 260:
        raise _StrictManifestError()
    name = _INDEX_PREFIX_RE.sub("", original_path, count=1)
    if not name or "/" in name or "\\" in name \
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise _StrictManifestError()
    return name


def intake_manifest_media(session: IntakeSession) -> tuple[ManifestMediaRecord, ...]:
    """strict 读取 ``session.input_manifest_json`` 的受控媒体（product-ingest v1）。

    - Session 缺失/非法 → 稳定 ``InvalidArgumentError``（reason
      ``session_invalid``）；manifest 违约（未知/缺失/多余键、重复键、非有限
      数、非法 MIME/哈希/尺寸/路径、重复 media_id）→ 稳定 ``InvalidStateError``
      （reason ``intake_manifest_corrupt``），绝不猜测/归一。
    - 返回按 manifest 顺序的唯一受控媒体事实（不含 duplicate 记录、不含路径
      原文、不含 bytes）；零 IO。
    """
    if not isinstance(session, IntakeSession):
        raise _invalid("session", REASON_SESSION_INVALID,
                       "session must be an IntakeSession")
    try:
        document = _decode_strict_object(session.input_manifest_json)
    except _StrictManifestError:
        raise _manifest_corrupt() from None
    if set(document) != _MANIFEST_TOP_KEYS:
        raise _manifest_corrupt()
    schema_version = document.get("schema_version")
    if document.get("manifest_kind") != MANIFEST_KIND \
            or type(schema_version) is not int \
            or schema_version != MANIFEST_SCHEMA_VERSION:
        raise _manifest_corrupt()
    media = document.get("media")
    if not isinstance(media, list):
        raise _manifest_corrupt()
    records: list[ManifestMediaRecord] = []
    seen: set[str] = set()
    try:
        for index, entry in enumerate(media):
            if type(entry) is not dict or set(entry) != _MEDIA_ENTRY_KEYS:
                raise _manifest_corrupt()
            media_id = entry.get("media_id")
            if not isinstance(media_id, str) or media_id in seen:
                raise _manifest_corrupt()
            seen.add(media_id)
            filename = _clean_original_filename(entry.get("original_path"))
            records.append(ManifestMediaRecord(
                media_id=media_id,
                filename=filename,
                mime_type=entry.get("detected_mime"),
                width=entry.get("width"),
                height=entry.get("height"),
                sha256=entry.get("normalized_sha256"),
            ))
    except _StrictManifestError:
        raise _manifest_corrupt() from None
    return tuple(records)


# ---------------------------------------------------------------------------
# 受控生成配置（IntakeGenerationSettings）与 Resolver 生产实现
# ---------------------------------------------------------------------------


class IntakeGenerationSettings:
    """远端模型生成任务的**显式非敏感配置**（S7-01e2；构造即校验，fail-closed）。

    只携带非敏感值：``profile_key`` / ``provider_kind`` / ``base_url`` /
    ``model`` / ``capabilities`` / 可选 ``credential_ref``（**只引用**，永不携带
    key 本身）/ ``prompt``（受控提示正文）/ ``prompt_version`` /
    ``schema_version`` / ``adapter_versions``（每个可生成 product type 的受控
    adapter 版本）/ 可选 ``parameters``。API key 只经统一
    ``FileCredentialResolver`` 在实际模型调用时按 ``credential_ref`` 解析。

    构造期（组合方/调用方显式提供；本对象不读环境变量/文件/网络）：

    - 必填 profile_key / base_url / model / prompt / adapter_versions；不提供
      缺省值（不默认真实 key / 模型 / prompt / base_url）。
    - ``base_url`` 经 ``ProfileSnapshot`` 构造器按 provider kind 校验：
      ``openai_compatible`` 仅 HTTPS；``lm_studio`` 仅 loopback HTTP(S)——
      HTTP remote 一律 fail-closed。
    - ``parameters`` 必须为 JSON-safe 映射且不含保留键（model/messages/stream）
      与敏感键名；capabilities 必须含 ``text``（可含 ``vision``）。
    - adapter_versions 至少一项；key/version 均按受控 token 校验。
    - 任何违约 → 稳定 ``ConfigurationError``（reason ``generation_settings_``
      ``invalid``；details 只含 field/reason），不回显配置值。
    """

    __slots__ = (
        "_profile",
        "_prompt",
        "_adapter_rows",
        "_adapter_by_type",
        "_timeout_seconds",
    )

    def __init__(
        self,
        *,
        profile_key: object,
        provider_kind: object,
        base_url: object,
        model: object,
        prompt: object,
        adapter_versions: object,
        capabilities: object = ("text",),
        credential_ref: object = None,
        prompt_version: object = DEFAULT_PROMPT_VERSION,
        schema_version: object = DEFAULT_SCHEMA_VERSION,
        timeout_seconds: object = DEFAULT_GENERATION_TIMEOUT_SECONDS,
        parameters: object = None,
    ) -> None:
        try:
            if not isinstance(profile_key, str) \
                    or _MACHINE_TOKEN_RE.fullmatch(profile_key) is None:
                raise _invalid("profile_key", REASON_GENERATION_SETTINGS_INVALID,
                               "profile_key must be a machine token")
            rows = _clean_adapter_rows(adapter_versions)
            capabilities_set = _clean_capabilities(capabilities)
            if AiCapability.TEXT not in capabilities_set:
                raise _invalid("capabilities",
                               REASON_GENERATION_SETTINGS_INVALID,
                               "capabilities must include text")
            cleaned_prompt = _clean_settings_prompt(prompt)
            cleaned_ref = _clean_settings_credential_ref(credential_ref)
            cleaned_version = _clean_settings_version_token
            version_probe = cleaned_version(prompt_version, field="prompt_version")
            schema_probe = cleaned_version(schema_version, field="schema_version")
            timeout = _clean_settings_timeout(timeout_seconds)
            cleaned_parameters = _clean_settings_parameters(parameters)
            profile = ProfileSnapshot(
                profile_key=profile_key,
                task_type=TASK_TYPE_INTAKE_PROPOSAL,
                provider_kind=provider_kind,
                base_url=base_url,
                model=model,
                prompt_version=version_probe,
                schema_version=schema_probe,
                capabilities=capabilities_set,
                parameters=cleaned_parameters,
                credential_ref=cleaned_ref,
            )
        except ConfigurationError:
            raise
        except CommerceOpsError as exc:
            raise ConfigurationError(
                "the intake generation settings are invalid",
                details={"reason": REASON_GENERATION_SETTINGS_INVALID},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 构造违约统一 fail-closed
            raise ConfigurationError(
                "the intake generation settings are invalid",
                details={"reason": REASON_GENERATION_SETTINGS_INVALID},
            ) from exc
        self._profile = profile
        self._prompt = cleaned_prompt
        self._adapter_rows = rows
        self._adapter_by_type = {key: version for key, version in rows}
        self._timeout_seconds = timeout

    # ------------------------------------------------------------ 只读面

    @property
    def profile(self) -> ProfileSnapshot:
        """本次部署的模型 Profile 快照（不可变；无 secret）。"""
        return self._profile

    @property
    def prompt(self) -> str:
        """受控 Prompt 正文（只来自本配置）。"""
        return self._prompt

    @property
    def adapter_rows(self) -> tuple[tuple[str, str], ...]:
        """(product_type_key, adapter_version) 受控行（确定性排序；只读元组）。"""
        return self._adapter_rows

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    def adapter_version_for(self, product_type_key: object) -> str | None:
        """某 product type 的受控 adapter_version；未配置 → None。"""
        if not isinstance(product_type_key, str):
            return None
        return self._adapter_by_type.get(product_type_key)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _clean_adapter_rows(value: object) -> tuple[tuple[str, str], ...]:
    """adapter_versions：非空映射；key/version 受控 token；确定性排序。"""
    if isinstance(value, (str, bytes)) or not isinstance(value, Mapping):
        raise _invalid("adapter_versions", REASON_GENERATION_SETTINGS_INVALID,
                       "adapter_versions must be a mapping of product type "
                       "keys to adapter versions")
    if not value:
        raise _invalid("adapter_versions", REASON_GENERATION_SETTINGS_INVALID,
                       "adapter_versions must not be empty")
    rows: list[tuple[str, str]] = []
    for raw_key, raw_version in value.items():
        if not isinstance(raw_key, str) \
                or _MACHINE_TOKEN_RE.fullmatch(raw_key) is None:
            raise _invalid("adapter_versions",
                           REASON_GENERATION_SETTINGS_INVALID,
                           "adapter version keys must be machine tokens")
        if not isinstance(raw_version, str) \
                or _VERSION_TOKEN_RE.fullmatch(raw_version) is None:
            raise _invalid("adapter_versions",
                           REASON_GENERATION_SETTINGS_INVALID,
                           "adapter versions must be version tokens")
        rows.append((raw_key, raw_version))
    return tuple(sorted(rows))


def _clean_capabilities(value: object) -> frozenset[AiCapability]:
    """capabilities：非空可迭代，成员 ∈ {text, vision}。"""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise _invalid("capabilities", REASON_GENERATION_SETTINGS_INVALID,
                       "capabilities must be an iterable of capability tokens")
    cleaned: set[AiCapability] = set()
    for index, item in enumerate(value):
        if isinstance(item, AiCapability):
            member = item
        elif isinstance(item, str):
            try:
                member = AiCapability(item)
            except ValueError:
                raise _invalid(f"capabilities[{index}]",
                               REASON_GENERATION_SETTINGS_INVALID,
                               "unknown capability token") from None
        else:
            raise _invalid(f"capabilities[{index}]",
                           REASON_GENERATION_SETTINGS_INVALID,
                           "capabilities must be tokens or members")
        cleaned.add(member)
    return frozenset(cleaned)


def _clean_settings_prompt(value: object) -> str:
    """Prompt：必填非空字符串；只允许 \\t/\\n/\\r 控制字符；限长。"""
    if not isinstance(value, str):
        raise _invalid("prompt", REASON_GENERATION_SETTINGS_INVALID,
                       "prompt must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid("prompt", REASON_GENERATION_SETTINGS_INVALID,
                       "prompt must not be empty")
    for ch in stripped:
        if (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r":
            raise _invalid("prompt", REASON_GENERATION_SETTINGS_INVALID,
                           "prompt must not contain control characters")
    if len(stripped) > 200_000:
        raise _invalid("prompt", REASON_GENERATION_SETTINGS_INVALID,
                       "prompt is too long")
    return stripped


def _clean_settings_credential_ref(value: object) -> str | None:
    """credential_ref：None 或合法不透明 token（只引用 secrets，不携带值）。"""
    if value is None:
        return None
    if not isinstance(value, str) \
            or _OPAQUE_TOKEN_RE.fullmatch(value) is None:
        raise _invalid("credential_ref", REASON_GENERATION_SETTINGS_INVALID,
                       "credential_ref must be an opaque token or None")
    return value


def _clean_settings_version_token(value: object, *, field: str) -> str:
    if not isinstance(value, str) \
            or _VERSION_TOKEN_RE.fullmatch(value) is None:
        raise _invalid(field, REASON_GENERATION_SETTINGS_INVALID,
                       f"{field} must be a version token")
    return value


def _clean_settings_timeout(value: object) -> float:
    """timeout：有限正数（bool/NaN/∞/<=0 拒绝）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid("timeout_seconds", REASON_GENERATION_SETTINGS_INVALID,
                       "timeout_seconds must be a positive finite number")
    if isinstance(value, float) and not _isfinite(value):
        raise _invalid("timeout_seconds", REASON_GENERATION_SETTINGS_INVALID,
                       "timeout_seconds must be a positive finite number")
    if value <= 0:
        raise _invalid("timeout_seconds", REASON_GENERATION_SETTINGS_INVALID,
                       "timeout_seconds must be a positive finite number")
    return float(value)


def _isfinite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


_RESERVED_BODY_KEYS = frozenset({"model", "messages", "stream"})


def _clean_settings_parameters(value: object) -> dict[str, object]:
    """parameters：None → {}；否则 JSON-safe 深拷贝且无敏感键/保留键。"""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _invalid("parameters", REASON_GENERATION_SETTINGS_INVALID,
                       "parameters must be a mapping or None")
    collisions = [key for key in value if key in _RESERVED_BODY_KEYS]
    if collisions:
        raise _invalid("parameters", REASON_GENERATION_SETTINGS_INVALID,
                       "parameters must not override reserved request keys")
    from commerce_ops.application.ai.validation import is_sensitive_key_name

    def deep_copy(item: object) -> object:
        if item is None or isinstance(item, (bool, int, str)):
            return item
        if isinstance(item, float):
            if not _isfinite(item):
                raise _invalid("parameters",
                               REASON_GENERATION_SETTINGS_INVALID,
                               "parameters must be JSON-safe")
            return item
        if isinstance(item, Mapping):
            result: dict[str, object] = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise _invalid("parameters",
                                   REASON_GENERATION_SETTINGS_INVALID,
                                   "parameters must be JSON-safe")
                if is_sensitive_key_name(key):
                    raise _invalid("parameters",
                                   REASON_GENERATION_SETTINGS_INVALID,
                                   "parameters must not carry sensitive keys")
                result[key] = deep_copy(child)
            return result
        if isinstance(item, (list, tuple)):
            return [deep_copy(child) for child in item]
        raise _invalid("parameters", REASON_GENERATION_SETTINGS_INVALID,
                       "parameters must be JSON-safe")

    return dict(deep_copy(dict(value)))


class ConfiguredIntakeGenerationResolver:
    """``IntakeGenerationConfigResolver`` 生产实现（只读受控配置）。

    构造注入 ``IntakeGenerationSettings``（显式非敏感配置；类型不满足 →
    稳定 ``InvalidArgumentError``，reason ``dependency_invalid``）。每次
    ``resolve`` 返回冻结 ``IntakeGenerationConfig``：

    - ``product_type_key`` 未在配置声明的受控 adapter 行中 → 稳定
      ``ConfigurationError``（reason ``product_type_unconfigured``；不回显 key）。
      历史类目与通用入口 ``ai-unclassified`` 的通用兼容定义已由
      ``cli.intake_settings.load_intake_product_types`` 注册并进入受控
      ``adapter_versions``，因此它们与正式类型一样**精确**解析到自己的
      ``adapter_version``；本层不做任何 pending 回退（未配置就是未配置）。
    - ``has_media=True`` 但 Profile 无 vision 能力 → 稳定
      ``ConfigurationError``（reason ``vision_required``）——在 AI_RUNNING
      持久化之前 fail-closed（Application 层以同一语义兜底）。
    - Prompt / adapter_version / timeout 只来自配置；ProfileSnapshot 在配置
      构造期已校验（remote HTTPS / LM Studio loopback / 无 secret）。
    ``repr`` 恒 ``<redacted>``；无任何 IO/网络副作用。
    """

    __slots__ = ("_settings", "_product_types")

    def __init__(self, settings: object, product_types: object = None) -> None:
        if type(settings) is not IntakeGenerationSettings:
            raise _invalid("settings", REASON_DEPENDENCY_INVALID,
                           "the resolver requires IntakeGenerationSettings")
        self._settings = settings
        self._product_types = product_types

    def resolve(
        self,
        *,
        product_type_key: str,
        has_media: bool,
    ) -> IntakeGenerationConfig:
        if not isinstance(product_type_key, str) \
                or _MACHINE_TOKEN_RE.fullmatch(product_type_key) is None:
            raise _invalid("product_type_key", REASON_DEPENDENCY_INVALID,
                           "product_type_key must be a machine token")
        if type(has_media) is not bool:
            raise _invalid("has_media", REASON_DEPENDENCY_INVALID,
                           "has_media must be a boolean")
        adapter_version = self._settings.adapter_version_for(product_type_key)
        if adapter_version is None:
            # 只接受受控配置行；未配置类型（含拼写错误/未注册的历史类目）
            # fail-closed，不伪装成已登记 Product Type。
            raise ConfigurationError(
                "no generation configuration is declared for this product type",
                details={"reason": REASON_PRODUCT_TYPE_UNCONFIGURED,
                         "field": "product_type_key"},
            )
        profile = self._settings.profile
        if has_media and not profile.supports_vision:
            raise ConfigurationError(
                "media input requires a vision-capable generation profile",
                details={"reason": REASON_GENERATION_VISION_REQUIRED},
            )
        try:
            return IntakeGenerationConfig(
                profile=profile,
                prompt=self._settings.prompt,
                adapter_version=adapter_version,
                timeout_seconds=self._settings.timeout_seconds,
            )
        except CommerceOpsError:
            raise
        except Exception as exc:  # noqa: BLE001 - 配置违约防御
            raise ConfigurationError(
                "the generation configuration is not usable",
                details={"reason": REASON_GENERATION_SETTINGS_INVALID},
            ) from exc

    def resolve_product_type_candidate(
        self, candidate: object,
    ) -> tuple[str, str] | None:
        """按 catalog alias 解析并以同一 Registry 精确校验版本。"""
        match = resolve_product_type_candidate(candidate)
        if match.key is None:
            return None
        version = self._settings.adapter_version_for(match.key)
        if version is None:
            return None
        registry = self._product_types
        if registry is not None:
            try:
                definition = registry.get(match.key, version)
            except Exception:
                return None
            if definition is None:
                return None
            if getattr(definition, "product_type_key", match.key) != match.key:
                return None
        return match.key, version

    def proposal_is_compatible(
        self, proposal: ProposalDraft, product_type_key: str, adapter_version: str,
    ) -> bool:
        """比较 source/target 完整 Definition schema，而非只比较字段名。"""
        if self._product_types is None:
            return False
        try:
            source_version = self._settings.adapter_version_for(
                PENDING_PRODUCT_TYPE_KEY)
            if source_version is None:
                return False
            source = self._product_types.get(
                PENDING_PRODUCT_TYPE_KEY, source_version)
            target = self._product_types.get(product_type_key, adapter_version)
        except Exception:
            return False
        if source is None or target is None:
            return False
        try:
            from core.product_types.serialization import definition_to_dict
            source_doc = definition_to_dict(source)
            target_doc = definition_to_dict(target)
        except Exception:
            return False
        # identity/name/SKU 元数据变化不影响 proposal schema；fields、scope、
        # constraints、dimension、uniqueness、copy/media 约束均必须完全相同。
        for document in (source_doc, target_doc):
            for key in ("product_type_key", "adapter_version", "sku_category_code",
                        "name_es", "name_zh"):
                document.pop(key, None)
        return source_doc == target_doc

    def validate_target_proposal(self, proposal: ProposalDraft) -> ValidationFindings:
        """二次生成后复用同一 REVIEW Definition validator。"""
        if self._product_types is None:
            return ValidationFindings(errors=(ISSUE_PRODUCT_TYPE_NOT_REGISTERED,))
        return IntakeProposalValidationAdapter(
            product_types=self._product_types).validate_proposal(proposal)

    def normalize_review_proposal(self, draft: ProposalDraft):
        """按 Registry 精确 Definition 执行一次纯字段整理并追加 system history。"""
        if self._product_types is None:
            raise _invalid("product_types", REASON_GENERATION_SETTINGS_INVALID,
                           "review normalization requires a product type registry")
        from commerce_ops.application.intake.field_repair_workflow import (
            normalize_review_proposal,
        )
        try:
            return normalize_review_proposal(draft, self._product_types)
        except (TypeError, ValueError) as exc:
            raise _invalid("proposal", REASON_GENERATION_SETTINGS_INVALID,
                           "review proposal normalization is unavailable") from exc

    def diagnose_review_proposal(self, draft: ProposalDraft):
        """返回纯 repair projection，供 Review/UI 读取 issues 与合法目标。"""
        if self._product_types is None:
            raise _invalid("product_types", REASON_GENERATION_SETTINGS_INVALID,
                           "review diagnosis requires a product type registry")
        from commerce_ops.application.intake.field_repair_workflow import (
            project_repair,
        )
        definition = self._product_types.get(
            draft.product_type_key, draft.adapter_version)
        if definition is None:
            raise _invalid("proposal", REASON_GENERATION_SETTINGS_INVALID,
                           "proposal definition is not registered")
        return project_repair(draft, definition)

    def build_target_request(
        self, request: AiRunRequest, product_type_key: str, adapter_version: str,
    ) -> AiRunRequest:
        """为不兼容的候选构造一次目标 Definition 生成请求。"""
        if self._product_types is None:
            return request
        definition = self._product_types.get(product_type_key, adapter_version)
        if definition is None:
            raise ConfigurationError(
                "target product type definition is unavailable",
                details={"reason": REASON_PRODUCT_TYPE_UNCONFIGURED},
            )
        from commerce_ops.application.intake.schema_contract import (
            scoped_proposal_schema, scope_contract_prompt,
        )
        schema, scope_contract = scoped_proposal_schema(request.schema, definition)
        context = request.context
        context["target_product_type_key"] = product_type_key
        context["target_adapter_version"] = adapter_version
        context["target_field_keys"] = sorted(field.field_key for field in definition.fields)
        context["target_scope_contract"] = scope_contract
        prompt = (
            self._settings.prompt
            + "\nTipo objetivo exacto: " + product_type_key
            + scope_contract_prompt(scope_contract)
        )
        return AiRunRequest(
            run_id=request.run_id,
            profile=request.profile,
            prompt=prompt,
            schema=schema,
            context=context,
            media=request.media,
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 提交准备生产实现（IntakeSubmissionPreparationAdapter）
# ---------------------------------------------------------------------------


def _derive_identity(*parts: str) -> str:
    """固定域 + ``\\x1f`` 分隔段的完整 SHA-256（64 位小写 hex）。

    与既有 web ``derive_intake_token`` / migration ``_derive`` 同一确定性纪律；
    输入非法（非字符串/控制字符）由调用方先行清洗。
    """
    digest = hashlib.sha256()
    digest.update(_ID_DOMAIN.encode("utf-8"))
    for index, part in enumerate(parts):
        if index:
            digest.update(_ID_SEPARATOR.encode("utf-8"))
        digest.update(part.encode("utf-8"))
    return digest.hexdigest()


def _feature_code(value: object, *, field: str) -> str | None:
    """维度当前 code → SKU 特征代码（大写 ASCII 字母/数字，1–5 位）。

    确定性映射：已有合法短码保持不变；非空长码或非 ASCII 名称派生
    SHA-256 五位短码。商品维度原值不变，正式 SKU 分配仍执行唯一性校验。模型使用的标准“无尺码”值及尺寸字典中登记的机器别名
    映射为平台 SKU 约定的短码 ``OS``。None（维度无当前值）→ None。
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value
    ):
        raise InvalidStateError(
            "a dimension code cannot be mapped to a safe SKU feature code",
            details={"field": field, "reason": REASON_FEATURE_CODE_UNSAFE},
        )
    # AI schema 的默认尺寸 code 为 ``one_size``，其直译 ``ONESIZE`` 超过
    # SKU 特征码 5 位上限。对尺寸字典已登记的机器别名使用同一短码；其它
    # 超长值通过确定性摘要映射，最终 SKU 唯一性仍由分配器判定。
    alias = (_ONE_SIZE_FEATURE_CODE_ALIASES.get(value.strip().lower())
             if field == "size_code" else None)
    if alias is not None:
        return alias
    mapped = "".join(ch for ch in value.upper() if ch in _UPPER_ALNUM)
    if not mapped or _FEATURE_CODE_RE.fullmatch(mapped) is None:
        # Include the dimension namespace; never truncate a natural-language code.
        mapped = hashlib.sha256(
            (field + ":" + value).encode("utf-8")
        ).hexdigest()[:5].upper()
    return mapped


def _generic_style_identity(style_id: str) -> tuple[str, str]:
    """为通用多 Style Proposal 派生稳定的 core style key/code。

    Style 名称是可编辑的展示文本，不能直接作为正式身份；使用 opaque
    ``style_id`` 的 SHA-256 前缀可保证同一审核稿重放稳定，且不把自然语言
    或路径字符带入 core/SKU。style_code 维持 5 位上限，碰撞由调用方显式
    拒绝而不是静默覆盖。
    """
    digest = hashlib.sha256(style_id.encode("utf-8")).hexdigest().upper()
    return f"style-{digest[:16].lower()}", f"S{digest[:4]}"


def _qualify_generic_variant_key(
    base: str,
    *,
    style_code: str,
    variant_id: str,
    occupied: set[str],
) -> str:
    """把通用多 Style 下的 Variant key 做确定性全局去重。

    同一 color/size 在不同 Style 中是合法的可售身份，但 core 要求
    ``variant_key`` 在整个 Product 内唯一；Style code 作为受控后缀，不改变
    任何颜色/尺寸事实。极端长度或碰撞均使用 draft id 的哈希后缀，仍无法
    唯一时 fail-closed。
    """
    suffix = style_code
    candidate = f"{base}-{suffix}"
    if len(candidate) > 200:
        candidate = f"{base[:200 - len(suffix) - 1]}-{suffix}"
    if candidate in occupied:
        variant_suffix = hashlib.sha256(variant_id.encode("utf-8")).hexdigest()[:12]
        if len(candidate) > 200 - len(variant_suffix) - 1:
            candidate = candidate[:200 - len(variant_suffix) - 1]
        candidate = f"{candidate}-{variant_suffix}"
    if candidate in occupied or not candidate:
        raise InvalidStateError(
            "generic variant identities cannot be made unique",
            details={"reason": REASON_FEATURE_CODE_UNSAFE},
        )
    return candidate


class IntakeSubmissionPreparationAdapter:
    """``IntakeSubmissionPreparationPort`` 生产实现（确定性正式身份/媒体事实）。

    无状态；``prepare(session, idempotency_key)`` 只从**当前** Session /
    Proposal / manifest 与幂等键生成 ``PreparedSubmission``：

    - ``mutation_id`` / ``product_id`` / ``revision_id`` / ``hero_version_id``
      = 固定域 SHA-256(session_id, idempotency_key)（同请求重复调用/崩溃重试
      逐字节相等；proposal 结构漂移由既有 Apply 计划哈希/身份核对 fail-closed，
      本层不重复校验内容）。
    - Style/Variant 映射行逐条覆盖 Proposal（缺/多 → 稳定错误）。单 Style 提案
      → 正式 ``DEFAULT`` style（无 style_code）；通用兼容类型的多个 singleton
      Style → 使用 opaque draft id 派生稳定 style_key/style_code，保留不同
      图案的 Style 身份；其它多个命名 Style 仍需受控人工确认，绝不自行发明
      业务身份。variant_key 由确认的维度事实确定性派生（``<color>-<size>``
      组合，无维度时 ``DEFAULT``），通用多 Style 再追加受控 style_code 后缀；
      color/size 特征代码 = 维度当前 code 的大写 ASCII 映射（不安全映射
      fail-closed）。
    - 媒体事实 = Session manifest 的全部受控媒体（strict 解析；损坏 fail-
      closed），sha256 引用暂存归一化内容；Apply 期以实际 bytes 复核。
    - AI/Web/时钟/随机/存储一律不参与身份派生。

    错误 details 只含稳定 field/reason；``repr`` 恒 ``<redacted>``。
    """

    __slots__ = ()

    def prepare(
        self, *, session: IntakeSession, idempotency_key: str,
    ) -> PreparedSubmission:
        if not isinstance(session, IntakeSession):
            raise _invalid("session", REASON_PREPARATION_INPUT_INVALID,
                           "session must be an IntakeSession")
        if not isinstance(idempotency_key, str) or not idempotency_key \
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in idempotency_key):
            raise _invalid("idempotency_key", REASON_PREPARATION_INPUT_INVALID,
                           "idempotency_key must be a non-empty token")
        proposal = session.proposal
        if proposal is None:
            raise InvalidStateError(
                "an intake submission requires a reviewed proposal",
                details={"reason": REASON_PREPARATION_NO_PROPOSAL},
            )
        # 状态机由 Apply 服务按既有会话状态权威分派（REVIEW 首次 / APPLYING
        # 崩溃重试 / APPLIED 同请求重放都携带同一 proposal 与身份输入，本层不做
        # 二次状态门禁——会话推进或漂移由既有计划哈希/身份核对 fail-closed）。
        facts = tuple(
            MediaFact(
                media_id=record.media_id,
                sha256=record.sha256,
                filename=record.filename,
                image_format=_MIME_TO_FORMAT.get(record.mime_type),
                width=record.width,
                height=record.height,
            )
            for record in intake_manifest_media(session)
        )
        mutation_id = _derive_identity(
            "mutation", session.session_id, idempotency_key)
        product_id = _derive_identity(
            "product", session.session_id, idempotency_key)
        revision_id = _derive_identity(
            "revision", session.session_id, idempotency_key)
        hero_version_id = _derive_identity(
            "hero-version", session.session_id, idempotency_key)
        styles, variants = self._identity_rows(proposal, mutation_id)
        return PreparedSubmission(
            mutation_id=mutation_id,
            identity_plan=IntakeIdentityPlan(
                product_id=product_id,
                revision_id=revision_id,
                hero_version_id=hero_version_id,
                styles=styles,
                variants=variants,
            ),
            media_facts=facts,
        )

    # ------------------------------------------------------------ 内部

    @staticmethod
    def _identity_rows(
        proposal: ProposalDraft, mutation_id: str,
    ) -> tuple[tuple[StyleIdentity, ...], tuple[VariantIdentity, ...]]:
        """Proposal → 正式 Style/Variant 映射行（确定性；覆盖不全 fail-closed）。"""
        # AI 常把通用待适配商品的不同图案误拆为 singleton Style。与编译器
        # 使用相同纯规则折叠后生成单一 DEFAULT Style 的身份计划；如果不同
        # 图案共享 color/size，折叠函数会保留多 Style，此处为通用兼容类型
        # 派生稳定身份；真正含多个命名 Style 的已登记类型仍保持门禁。
        proposal = collapse_ai_singleton_styles(proposal)
        generic_multi_style = (
            len(proposal.styles) > 1
            and proposal.product_type_key in generic_product_type_keys()
            and proposal.adapter_version in (GENERIC_ADAPTER_VERSIONS | {PENDING_ADAPTER_VERSION})
        )
        if len(proposal.styles) != 1 and not generic_multi_style:
            raise InvalidStateError(
                "named multi-style proposals need a style-code confirmation "
                "seam that is not part of the intake review flow",
                details={"reason": REASON_NAMED_STYLES_UNCONFIRMED},
            )
        style_rows: list[StyleIdentity] = []
        style_codes: set[str] = set()
        for draft_style in proposal.styles:
            if generic_multi_style:
                style_key, style_code = _generic_style_identity(
                    draft_style.style_id)
                if style_code in style_codes:
                    raise InvalidStateError(
                        "generic style identities cannot be made unique",
                        details={"reason": REASON_FEATURE_CODE_UNSAFE},
                    )
                style_codes.add(style_code)
            else:
                style_key, style_code = DEFAULT_KEY, None
            style_rows.append(StyleIdentity(
                draft_style_id=draft_style.style_id,
                style_id=_derive_identity(
                    "style", mutation_id, draft_style.style_id),
                style_key=style_key,
                style_code=style_code,
            ))
        variant_rows: list[VariantIdentity] = []
        # A proposal may contain several variants whose color/size facts are
        # still unknown (for example, visual patterns).  Keep the first
        # unknown variant as the implicit DEFAULT and give every following
        # one a stable explicit key derived from its opaque draft id.  Do not
        # invent a color/size value merely to make the identity unique.
        default_empty_variant_seen = False
        occupied_variant_keys: set[str] = set()
        for style_index, draft_style in enumerate(proposal.styles):
            style_row = style_rows[style_index]
            for variant in draft_style.variants:
                has_dimensions = (
                    _dimension_code(variant, "color") is not None
                    or _dimension_code(variant, "size") is not None
                )
                variant_key = _variant_key(
                    variant,
                    default_for_empty=(
                        not generic_multi_style
                        and not default_empty_variant_seen
                    ),
                    # Generic multi-style keys are qualified below; the base
                    # key need not consume the global occupied set first.
                    occupied_keys=None if generic_multi_style
                    else occupied_variant_keys,
                )
                if generic_multi_style:
                    variant_key = _qualify_generic_variant_key(
                        variant_key,
                        style_code=style_row.style_code or "STYLE",
                        variant_id=variant.variant_id,
                        occupied=occupied_variant_keys,
                    )
                if not has_dimensions:
                    default_empty_variant_seen = True
                occupied_variant_keys.add(variant_key)
                variant_rows.append(VariantIdentity(
                    draft_variant_id=variant.variant_id,
                    variant_id=_derive_identity(
                        "variant", mutation_id, draft_style.style_id,
                        variant.variant_id),
                    variant_key=variant_key,
                    color_code=_feature_code(
                        _dimension_code(variant, "color"), field="color_code"),
                    size_code=_feature_code(
                        _dimension_code(variant, "size"), field="size_code"),
                ))
        return tuple(style_rows), tuple(variant_rows)


def _dimension_code(variant: object, kind: str) -> str | None:
    """Variant 当前维度 code（kind ∈ color/size）；无维度/无当前值 → None。"""
    if kind == "color":
        dimension = getattr(variant, "color_dimension", None)
    else:
        dimension = getattr(variant, "size_dimension", None)
    if dimension is None:
        return None
    current = getattr(dimension, "current", None)
    if current is None:
        return None
    return getattr(current, "code", None)


def _variant_key(
    variant: object,
    *,
    default_for_empty: bool = True,
    occupied_keys: set[str] | None = None,
) -> str:
    """Variant 正式 key：由确认维度事实确定性派生。

    无 color/size 事实时，只有一个变体可以使用隐式 ``DEFAULT``。其它
    变体使用其稳定的审核稿 ``variant_id`` 作为显式 key；这保留“未知就是
    未知”的事实边界，同时避免把图案/款式误报成颜色或尺寸。
    """
    color = _dimension_code(variant, "color")
    size = _dimension_code(variant, "size")
    if color is None and size is None:
        if default_for_empty:
            return DEFAULT_KEY
        draft_variant_id = getattr(variant, "variant_id", None)
        if not isinstance(draft_variant_id, str) or not draft_variant_id:
            raise InvalidStateError(
                "an empty-dimension variant requires a stable draft id",
                details={"reason": REASON_VARIANT_ID_UNSAFE},
            )
        key = f"variant-{draft_variant_id}"
        if len(key) > 200:
            key = f"variant-{hashlib.sha256(draft_variant_id.encode()).hexdigest()[:32]}"
        if occupied_keys is not None and key in occupied_keys:
            key = f"{key[:167]}-{hashlib.sha256(draft_variant_id.encode()).hexdigest()[:32]}"
        return key
    parts = []
    if color is not None:
        parts.append(color)
    if size is not None:
        parts.append(size)
    key = "-".join(parts)
    if not key or len(key) > 200 \
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in key):
        raise InvalidStateError(
            "a variant key cannot be derived from its dimension facts",
            details={"reason": REASON_FEATURE_CODE_UNSAFE},
        )
    return key
