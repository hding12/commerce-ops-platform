"""S2-04C2 原子 Product 首次 Apply 纯合同与执行器（application/product/apply.py）。

本模块把 S2-04B 的确定性转换产物（``core.v2 Product`` + 首个 ``RevisionSnapshot``
+ 全量活动 Variant ``SkuAllocationRequest``）接成**可复用、可恢复、原子**的
Product 首次 Apply：

- 冻结不可变 ``ProductApplyRequest`` / ``ProductApplyResult``、只读
  ``ProductApplyIntentRepository``（Product Apply SKU intent 存储的只读读面）、
  ``ProductApplyUnitOfWork``（``create_product_pending`` /
  ``finalize_product_success`` 两个单事务原子写边界）与最小注入 Port
  ``ProductApplyPreconditionChecker``。
- ``ProductApplyRequest`` 构造即**交叉校验** Product / RevisionSnapshot /
  SkuAllocationRequest 的 ``product_id`` / ``product_key`` / ``product_type_key``
  / legacy 标记，以及 Product **全量活动 Variant**（ACTIVE Style/Variant）的
  identity / legacy 标记与 sku_request **逐项一致**；只接受首版
  （revision_number == 1，无父修订/回滚源）。``to_intent()`` 确定性派发
  ``MutationIntent``（operation 固定 ``product.apply``）。
- ``ProductApplyRequest`` 可选用 ``initial_hero_version_intent``（S3-03D1a，共享
  Hero DTO 见 ``application.product.hero``）携带同一个初始主图版本意图：有值时
  交叉校验其 ``product_key`` 与 Product 一致、bindings 恰好覆盖全量活动 Variant；
  无值（None）时普通/迁移 Product Apply 行为与既有完全兼容。``to_intent()``
  不包含 Hero 意图（Hero intent 经 ``ProductApplyUnitOfWork.create_product_pending``
  的可选参数与 intent/SKU intent 同事务持久化，不进入 MutationIntent）。
- ``encode_sku_allocation_request`` / ``decode_sku_allocation_request``：
  ``SkuAllocationRequest`` 的**严格 canonical JSON** 编解码（紧凑、键排序、
  ASCII、无尾随换行）；解码拒绝重复键、非有限常量/数值、未知键、非 object
  根、非 canonical 文本与损坏 DTO，公开错误不回显 SKU basis 事实或正文。
- ``ProductApplyExecutor`` 复用既有 Mutation 纪律：全局写锁、PRODUCT_WRITE
  capability、维护写门禁（operation ``product.apply`` 在
  MAINTENANCE_READ_ONLY 下**必须被门禁拒绝**，本模块绝不扩展
  MAINTENANCE_READ_ONLY_ALLOWLIST）、线性 Revision 乐观并发、幂等重放、Files
  plan/stage/promote、Mutation intent/journal、确定性完成 Audit、显式时钟与
  best-effort staging 清理。执行器只依赖 Application Protocol，**不导入**
  SQLite / Files / 锁 / 门禁具体实现，不读环境变量、不读路径。

原子性语义（实现由 SQLite ``mutation_uow`` 承担；本合同只冻结形状）：

- ``ProductApplyUnitOfWork.create_product_pending(intent, journal, artifact,
  sku_request)``：MutationIntent + pending journal + Product Apply SKU intent
  （canonical JSON）**同一事务**原子写入。
- ``ProductApplyUnitOfWork.finalize_product_success(metadata, audit_event,
  completed_at)``：同一事务内分配一个 ``product_number`` + 全量 SKU、插入
  Revision metadata、追加完成 Audit、journal pending→completed；任一步失败整体
  回滚（SKU 计数器/分配、metadata、Audit 与 journal 完成状态不得半写）。该专用
  原子 UoW **不自行决定授权或运行模式**——迁移侧授权与新空目标约束由后续 C3
  离线迁移编排负责，普通入口经 ProductApplyExecutor 的 Capability/门禁把关。
- 只读 ``ProductApplyIntentRepository.get(mutation_id)`` 把持久化 intent 解码回
  ``SkuAllocationRequest``（恢复/重放的确定性来源）。

依赖纪律：只用 Python 标准库 + ``core.v2`` 纯领域（Product/Style/Variant 只读
模型）与既有 Application DTO / Protocol（``application.contracts`` /
``application.audit`` / ``application.mutation`` / 本包 ``sku``）；**不导入**
infrastructure / adapters / cli / Web / Worker / 渠道代码；不读取或写入任何
数据根、state、secrets、日志或媒体。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from core.v2 import ItemStatus, Product

from ..audit import AuditEvent
from ..contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationJournalRepository,
    MutationStatus,
    RevisionMetadata,
    RevisionMetadataRepository,
    RevisionSnapshot,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
    ensure_aware_datetime,
)
from ..contracts._tokens import clean_free_text, clean_required_token
from ..contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from ..mutation.audit import build_completion_audit_event
from ..mutation.contracts import MutationIntent
from ..mutation.executor import MutationClock, MutationWriteGate, MutationWriteLock
from ..mutation.storage import MutationIntentRepository
from .hero import InitialHeroVersionIntent, encode_initial_hero_version_intent
from .sku import SkuAllocationRequest, SkuAllocationResult, SkuGenerationBasis, SkuVariantRequest

__all__ = [
    "PRODUCT_APPLY_OPERATION",
    "ProductApplyRequest",
    "ProductApplyResult",
    "ProductApplyIntentRepository",
    "ProductApplyHeroIntentRepository",
    "ProductApplyUnitOfWork",
    "ProductApplyPreconditionChecker",
    "ProductApplyExecutor",
    "encode_sku_allocation_request",
    "decode_sku_allocation_request",
]

#: Product 首次 Apply 的固定 operation token（普通 Product Apply 在维护只读被注入的
#: 维护门禁拒绝；本模块不扩展维护只读 allowlist）。
PRODUCT_APPLY_OPERATION = "product.apply"

#: Product Apply 只接受商品首版（无父修订/回滚源；SKU 全量分配只发生在首次 Apply）。
_PRODUCT_APPLY_REVISION_NUMBER = 1

# ---------------------------------------------------------------------------
# 稳定 details.reason（追加须 Codex 审核）
# ---------------------------------------------------------------------------

#: 锁等待秒数读取失败
_REASON_LOCK_WAIT_UNAVAILABLE = "lock_wait_unavailable"
#: 缺少 product.write 能力
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: journal 存在但 immutable intent 缺失（存储损坏）
_REASON_MISSING_INTENT = "missing_intent"
#: 既有 journal 的 mutation_id 与 intent 不一致（存储损坏）
_REASON_JOURNAL_MUTATION_MISMATCH = "journal_mutation_mismatch"
#: 既有 journal 的 operation 与 intent 不一致（存储损坏）
_REASON_JOURNAL_OPERATION_MISMATCH = "journal_operation_mismatch"
#: 既有 journal 的 idempotency_key 与 intent 不一致（存储损坏）
_REASON_JOURNAL_IDEMPOTENCY_MISMATCH = "journal_idempotency_mismatch"
#: 既有 journal 缺少 payload_ref（存储损坏）
_REASON_MISSING_PAYLOAD_REF = "missing_payload_ref"
#: 既有 journal 的 payload_ref 与当前请求 plan artifact 不一致
_REASON_PAYLOAD_REF_MISMATCH = "payload_ref_mismatch"
#: mutation_id 已被不同请求占用
_REASON_DUPLICATE_MUTATION_ID = "duplicate_mutation_id"
#: 幂等键已被另一 mutation 占用
_REASON_DUPLICATE_IDEMPOTENCY_KEY = "duplicate_idempotency_key"
#: 同请求的 pending journal 已存在（留给恢复服务）
_REASON_PENDING_RECOVERY_REQUIRED = "pending_recovery_required"
#: 首版请求但商品已有修订
_REASON_LATEST_REVISION_EXISTS = "latest_revision_exists"
#: create_product_pending 未返回 pending journal（存储违约）
_REASON_INVALID_PENDING_RESULT = "invalid_pending_result"
#: stage 返回 artifact 与 plan 不一致（Files Port 违约）
_REASON_PLAN_STAGE_MISMATCH = "plan_stage_mismatch"
#: finalize 未返回 completed journal（存储违约）
_REASON_INVALID_COMPLETED_RESULT = "invalid_completed_result"
#: completed_at 早于 created_at（时钟时间线非法）
_REASON_INVALID_TIMELINE = "invalid_timeline"
#: 显式时钟调用抛错 / 返回非 datetime / naive
_REASON_CLOCK_FAILURE = "clock_failure"
_REASON_CLOCK_INVALID_TYPE = "clock_invalid_type"
_REASON_CLOCK_NAIVE = "clock_naive"
#: 终态记录没有持久 SKU intent（无 SKU 状态，不可作为 Product Apply 重放）
_REASON_MISSING_PRODUCT_APPLY_INTENT = "missing_product_apply_intent"
#: 持久 SKU intent 与当前请求 SKU 不一致（同 mutation 不同 SKU basis/variant 集合）
_REASON_SKU_REQUEST_MISMATCH = "sku_request_mismatch"
#: 持久 SKU intent 损坏
_REASON_CORRUPT_STORED_RECORD = "corrupt_stored_record"
#: 请求带初始 Hero intent 但注入仓储不提供 Hero intent 读取面
_REASON_HERO_INTENT_REPOSITORY_REQUIRED = "hero_intent_repository_required"
#: 既有 mutation 的持久 Hero intent 缺失但请求携带（同 mutation 语义漂移）
_REASON_MISSING_STORED_HERO_INTENT = "missing_stored_hero_intent"
#: 既有 mutation 的持久 Hero intent 存在但请求未携带（同 mutation 语义漂移）
_REASON_UNEXPECTED_STORED_HERO_INTENT = "unexpected_stored_hero_intent"
#: 持久 Hero intent 与请求 Hero intent 不一致
_REASON_HERO_INTENT_MISMATCH = "hero_intent_mismatch"
#: 持久 Hero intent 返回类型损坏
_REASON_CORRUPT_STORED_HERO_INTENT = "corrupt_stored_hero_intent"

# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _normalize_lock_wait_seconds(value: object) -> float:
    """锁等待秒数：数值、有限且非负 → float（超大 int 稳定拒绝）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "lock_wait_seconds must be a number",
            details={"field": "lock_wait_seconds", "reason": "invalid_type"},
        )
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError(
                "lock_wait_seconds must be finite",
                details={"field": "lock_wait_seconds", "reason": "non_finite"},
            )
        if value < 0:
            raise InvalidArgumentError(
                "lock_wait_seconds must be non-negative",
                details={"field": "lock_wait_seconds", "reason": "negative"},
            )
        return value
    if value < 0:
        raise InvalidArgumentError(
            "lock_wait_seconds must be non-negative",
            details={"field": "lock_wait_seconds", "reason": "negative"},
        )
    try:
        return float(value)
    except OverflowError:
        raise InvalidArgumentError(
            "lock_wait_seconds is out of representable range",
            details={"field": "lock_wait_seconds", "reason": "out_of_range"},
        ) from None


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"executor requires a {field} dependency",
            details={"field": field, "reason": "invalid_type"},
        )


# ---------------------------------------------------------------------------
# SkuAllocationRequest 严格 canonical JSON 编解码
# ---------------------------------------------------------------------------

#: canonical JSON 键白名单（未知键一律拒绝；键名不回显进错误）。
_ROOT_KEYS = frozenset(
    {"product_id", "product_key", "product_type_key", "category_code", "product_legacy_key", "variants"}
)
_VARIANT_KEYS = frozenset({"variant_id", "variant_key", "variant_legacy_key", "basis"})
_BASIS_KEYS = frozenset(
    {"style_key", "color", "size", "style_code", "color_code", "size_code"}
)
_BASIS_FIELD_NAMES = ("style_key", "color", "size", "style_code", "color_code", "size_code")


class _StrictJsonError(Exception):
    """内部：严格 JSON 校验失败。只携带稳定 reason，不携带正文内容。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reject_json_constant(constant: str) -> Any:
    """``parse_constant``：任何非有限常量（NaN/Infinity/-Infinity）一律拒绝。"""
    raise _StrictJsonError("non_finite")


def _unique_key_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook``：任意层级重复键直接失败（不 last-key-wins）。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_non_finite_values(value: Any) -> None:
    """递归拒绝解析结果中的非有限 float（如 ``1e999`` 溢出产生的 inf）。"""
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite_values(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite_values(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _StrictJsonError("non_finite")


def _sku_codec_error(reason: str) -> InvalidArgumentError:
    """canonical 编解码稳定错误：不回显正文/SKU basis 事实/输入值。"""
    return InvalidArgumentError(
        "sku_request_json is not a strictly canonical product apply sku intent",
        details={"field": "sku_request_json", "reason": reason},
    )


def _reject_unknown_keys(value: dict[str, Any], allowed: frozenset[str]) -> None:
    for key in value:
        if key not in allowed:
            raise _sku_codec_error("unknown_key")


def encode_sku_allocation_request(request: object) -> str:
    """把已校验 ``SkuAllocationRequest`` 编码为严格 canonical JSON 文本。

    确定性：紧凑（``separators=(",", ":")``）、键排序（``sort_keys=True``）、
    ASCII 转义（``ensure_ascii=True``）、拒绝非有限数值（``allow_nan=False``）；
    同输入恒得同文本。basis 保存完整 ``SkuGenerationBasis``（含 None 字段）。
    """
    if not isinstance(request, SkuAllocationRequest):
        raise InvalidArgumentError(
            "request must be a validated SkuAllocationRequest",
            details={"field": "sku_request", "reason": "invalid_type"},
        )
    payload: dict[str, Any] = {
        "product_id": request.product_id,
        "product_key": request.product_key,
        "product_type_key": request.product_type_key,
        "category_code": request.category_code,
        "product_legacy_key": request.product_legacy_key,
        "variants": [
            {
                "variant_id": variant.variant_id,
                "variant_key": variant.variant_key,
                "variant_legacy_key": variant.variant_legacy_key,
                "basis": {
                    field: getattr(variant.basis, field) for field in _BASIS_FIELD_NAMES
                },
            }
            for variant in request.variants
        ],
    }
    try:
        return json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            "sku_request_json encoding failed",
            details={"field": "sku_request_json", "reason": "encoding_failed"},
        ) from exc


def decode_sku_allocation_request(text: object) -> SkuAllocationRequest:
    """严格解码 canonical SKU intent 文本回 ``SkuAllocationRequest``。

    拒绝（全部稳定 reason，不回显正文）：非字符串 / 空串 / 首尾空白非 canonical
    文本、非法 JSON、非有限常量与溢出形态（``non_finite``）、任意层级重复键
    （``duplicate_key``）、顶层非 object（``not_object``）、未知键
    （``unknown_key``）、variants/basis 形状损坏（``invalid_variants`` /
    ``invalid_variant`` / ``invalid_basis``）与无法 roundtrip 的乱序/非紧凑/
    转义非规范形态（``not_canonical``）。DTO 语义（成对事实、字符集等）由
    ``SkuGenerationBasis`` / ``SkuVariantRequest`` / ``SkuAllocationRequest``
    构造器二次校验，错误不回显输入值。
    """
    if not isinstance(text, str):
        raise _sku_codec_error("invalid_type")
    if not text or not text.strip():
        raise _sku_codec_error("empty")
    if text != text.strip():
        raise _sku_codec_error("not_canonical")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_key_object,
            parse_constant=_reject_json_constant,
        )
        _reject_non_finite_values(parsed)
    except _StrictJsonError as exc:
        raise _sku_codec_error(exc.reason) from None
    except json.JSONDecodeError:
        raise _sku_codec_error("invalid_json") from None
    if not isinstance(parsed, dict):
        raise _sku_codec_error("not_object")
    _reject_unknown_keys(parsed, _ROOT_KEYS)
    variants_raw = parsed.get("variants")
    if not isinstance(variants_raw, list):
        raise _sku_codec_error("invalid_variants")
    variants: list[SkuVariantRequest] = []
    for index in range(len(variants_raw)):
        variant_raw = variants_raw[index]
        if not isinstance(variant_raw, dict):
            raise _sku_codec_error("invalid_variant")
        _reject_unknown_keys(variant_raw, _VARIANT_KEYS)
        basis_raw = variant_raw.get("basis")
        if not isinstance(basis_raw, dict):
            raise _sku_codec_error("invalid_basis")
        _reject_unknown_keys(basis_raw, _BASIS_KEYS)
        try:
            basis = SkuGenerationBasis(
                style_key=basis_raw.get("style_key"),
                color=basis_raw.get("color"),
                size=basis_raw.get("size"),
                style_code=basis_raw.get("style_code"),
                color_code=basis_raw.get("color_code"),
                size_code=basis_raw.get("size_code"),
            )
            variants.append(
                SkuVariantRequest(
                    variant_id=variant_raw.get("variant_id"),
                    variant_key=variant_raw.get("variant_key"),
                    basis=basis,
                    variant_legacy_key=variant_raw.get("variant_legacy_key"),
                )
            )
        except InvalidArgumentError as exc:
            # DTO 语义拒绝（不回显输入值）；原样传播稳定 details。
            raise exc
    try:
        request = SkuAllocationRequest(
            product_id=parsed.get("product_id"),
            product_key=parsed.get("product_key"),
            product_type_key=parsed.get("product_type_key"),
            category_code=parsed.get("category_code"),
            variants=variants,
            product_legacy_key=parsed.get("product_legacy_key"),
        )
    except InvalidArgumentError as exc:
        raise exc
    if encode_sku_allocation_request(request) != text:
        raise _sku_codec_error("not_canonical")
    return request


# ---------------------------------------------------------------------------
# ProductApplyRequest / ProductApplyResult
# ---------------------------------------------------------------------------


def _active_variant_items(product: Product) -> tuple[tuple[str, str, bool], ...]:
    """按 Product 遍历顺序返回**全量活动 Variant** 的 (variant_id, variant_key,
    legacy_key)。

    活动定义：Style 与 Variant 均为 ``ItemStatus.ACTIVE``；归档项不参与 SKU。
    """
    items: list[tuple[str, str, bool]] = []
    for style in product.styles:
        if style.status is not ItemStatus.ACTIVE:
            continue
        for variant in style.variants:
            if variant.status is not ItemStatus.ACTIVE:
                continue
            items.append((variant.variant_id, variant.variant_key, variant.legacy_key))
    return tuple(items)


@dataclass(frozen=True, slots=True, repr=False)
class ProductApplyRequest:
    """一次 Product **首次 Apply** 的完整输入（不可变；构造即交叉校验）。

    成员：``mutation_id`` / ``context`` / ``product``（core.v2 渠道无关 Product）/
    ``snapshot``（首个 Revision 完整快照）/ ``sku_request``（该 Product 全量活动
    Variant 的批量 SKU 请求）/ ``change_reason`` / 可选
    ``initial_hero_version_intent``（S3-03D1a；None = 普通/迁移 Product Apply）。

    构造即校验：

    - 类型：``context`` / ``product`` / ``snapshot`` / ``sku_request`` 必须为
      对应已校验类型；``initial_hero_version_intent`` 可选，非 None 时必须为
      已校验 ``InitialHeroVersionIntent``（``application.product.hero`` 共享 DTO）；
    - Product 身份：``snapshot.product_key == product.product_key``；以及
      ``sku_request`` 的 ``product_id`` / ``product_key`` / ``product_type_key``
      / ``product_legacy_key`` 与 ``product`` 完全一致；
    - 全量活动 Variant：``sku_request.variants`` 必须与 Product 遍历顺序下的
      活动 Variant（id, key, legacy）**逐项一致**（数量/身份/legacy 各自校验）；
    - Hero 意图：非 None 时 ``hero_version_intent.product_key`` 必须等于
      ``product.product_key``，且其 bindings 恰好覆盖 Product 的全量活动
      Variant（每个活动 Variant 恰一条绑定，不缺失、不重复、不越界）；
    - 只接受首版：``to_intent()`` 派发 ``revision_number=1``、无父修订与回滚源。

    ``repr`` 不含任何动态输入或内容（``<redacted>``）。失败抛稳定
    ``InvalidArgumentError``，details 只含固定 ``field`` / ``reason``，不回显
    输入值、SKU basis 事实、Hero 版本名或正文。
    """

    mutation_id: str
    context: ExecutionContext
    product: Product
    snapshot: RevisionSnapshot
    sku_request: SkuAllocationRequest
    change_reason: str | None = None
    initial_hero_version_intent: InitialHeroVersionIntent | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        if not isinstance(self.context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        if not isinstance(self.product, Product):
            raise InvalidArgumentError(
                "product must be a core.v2 Product instance",
                details={"field": "product", "reason": "invalid_type"},
            )
        if not isinstance(self.snapshot, RevisionSnapshot):
            raise InvalidArgumentError(
                "snapshot must be a validated RevisionSnapshot",
                details={"field": "snapshot", "reason": "invalid_type"},
            )
        if not isinstance(self.sku_request, SkuAllocationRequest):
            raise InvalidArgumentError(
                "sku_request must be a validated SkuAllocationRequest",
                details={"field": "sku_request", "reason": "invalid_type"},
            )
        hero_intent = self.initial_hero_version_intent
        if hero_intent is not None and not isinstance(hero_intent, InitialHeroVersionIntent):
            raise InvalidArgumentError(
                "initial_hero_version_intent must be a validated "
                "InitialHeroVersionIntent or None",
                details={"field": "initial_hero_version_intent",
                         "reason": "invalid_type"},
            )
        object.__setattr__(
            self, "initial_hero_version_intent", hero_intent)
        object.__setattr__(self, "change_reason", clean_free_text(self.change_reason, field="change_reason"))
        self._cross_validate()

    def _cross_validate(self) -> None:
        product = self.product
        snapshot = self.snapshot
        sku = self.sku_request
        if snapshot.product_key != product.product_key:
            raise InvalidArgumentError(
                "the revision snapshot product_key must equal the product product_key",
                details={"field": "product", "reason": "product_key_mismatch"},
            )
        if sku.product_key != product.product_key:
            raise InvalidArgumentError(
                "the sku request product_key must equal the product product_key",
                details={"field": "sku_request", "reason": "sku_product_key_mismatch"},
            )
        if sku.product_id != product.product_id:
            raise InvalidArgumentError(
                "the sku request product_id must equal the product product_id",
                details={"field": "sku_request", "reason": "sku_product_id_mismatch"},
            )
        if sku.product_type_key != product.product_type_key:
            raise InvalidArgumentError(
                "the sku request product_type_key must equal the product product_type_key",
                details={"field": "sku_request", "reason": "sku_product_type_mismatch"},
            )
        if sku.product_legacy_key != product.legacy_key:
            raise InvalidArgumentError(
                "the sku request legacy flag must equal the product legacy flag",
                details={"field": "sku_request", "reason": "sku_legacy_mismatch"},
            )
        active = _active_variant_items(product)
        if not active:
            raise InvalidArgumentError(
                "a product apply requires at least one active variant",
                details={"field": "product", "reason": "no_active_variants"},
            )
        if len(active) != len(sku.variants):
            raise InvalidArgumentError(
                "the sku request must cover exactly the product's active variants",
                details={"field": "sku_request", "reason": "variant_count_mismatch"},
            )
        for (variant_id, variant_key, legacy_key), item in zip(active, sku.variants):
            if item.variant_id != variant_id or item.variant_key != variant_key:
                raise InvalidArgumentError(
                    "the sku request variants must match the product's active variants",
                    details={"field": "sku_request", "reason": "variant_mismatch"},
                )
            if item.variant_legacy_key != legacy_key:
                raise InvalidArgumentError(
                    "the sku request variant legacy flag must match the product variant",
                    details={"field": "sku_request", "reason": "variant_legacy_mismatch"},
                )
        hero_intent = self.initial_hero_version_intent
        if hero_intent is not None:
            if hero_intent.product_key != product.product_key:
                raise InvalidArgumentError(
                    "the initial hero intent product_key must equal the product product_key",
                    details={"field": "initial_hero_version_intent",
                             "reason": "hero_product_key_mismatch"},
                )
            active_ids = frozenset(item[0] for item in active)
            seen_binding_ids: set[str] = set()
            for binding in hero_intent.bindings:
                if binding.variant_id not in active_ids \
                        or binding.variant_id in seen_binding_ids:
                    raise InvalidArgumentError(
                        "the initial hero intent bindings must cover exactly the "
                        "product's active variants once",
                        details={"field": "initial_hero_version_intent",
                                 "reason": "hero_variant_coverage_mismatch"},
                    )
                seen_binding_ids.add(binding.variant_id)
            if len(seen_binding_ids) != len(active):
                raise InvalidArgumentError(
                    "the initial hero intent bindings must cover exactly the "
                    "product's active variants once",
                    details={"field": "initial_hero_version_intent",
                             "reason": "hero_variant_coverage_mismatch"},
                )

    def to_intent(self) -> MutationIntent:
        """纯转换：派发首版 MutationIntent（确定性；供随 pending journal 持久化）。

        时间不在此重复（pending journal.created_at 为恢复时间锚）；operation 固定
        ``product.apply``。
        """
        return MutationIntent(
            mutation_id=self.mutation_id,
            operation=PRODUCT_APPLY_OPERATION,
            context=self.context,
            product_key=self.product.product_key,
            revision_id=self.snapshot.revision_id,
            revision_number=_PRODUCT_APPLY_REVISION_NUMBER,
            parent_revision_id=None,
            product_sha256=self.snapshot.product_sha256,
            media_manifest_sha256=self.snapshot.media_manifest_sha256,
            change_reason=self.change_reason,
            restored_from_revision_id=None,
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class ProductApplyResult:
    """一次 Product Apply 的**终态**结果（不可变；构造即校验）。

    - ``mutation_id`` / ``operation`` / ``product_key`` / ``revision_id``：结果身份。
    - ``status``：只允许终态（``completed`` / ``needs_review``）；``completed``
      必须携带 ``completed_at``，``needs_review`` 不允许携带。
    - ``replayed``：是否幂等重放（相同请求此前已产生终态，本次未重复写入）。
    - ``lock_wait_seconds``：锁等待时间，有限且非负。
    - ``allocation``：``SkuAllocationResult | None`` —— 只在**全新完成**
      （``replayed=False`` 且 ``status=completed``）时携带；重放/needs_review 恒为
      None，且分配必须属于本结果的 product_key。

    ``repr`` 只含静态 ``<redacted>`` 标记；本结果属 Application ↔ 编排内部合同值，
    不经 Web/CLI 入口公开序列化。
    """

    mutation_id: str
    operation: str
    product_key: str
    revision_id: str
    status: MutationStatus
    replayed: bool
    lock_wait_seconds: float
    completed_at: datetime | None = None
    allocation: SkuAllocationResult | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "operation", clean_required_token(self.operation, field="operation"))
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        if self.operation != PRODUCT_APPLY_OPERATION:
            raise InvalidArgumentError(
                "a product apply result requires the product.apply operation",
                details={"field": "operation", "reason": "invalid_operation"},
            )
        if not isinstance(self.status, MutationStatus):
            raise InvalidArgumentError(
                "status must be a MutationStatus member",
                details={"field": "status", "reason": "invalid_status"},
            )
        if self.status is MutationStatus.PENDING:
            raise InvalidStateError(
                "a product apply result must be terminal",
                details={"field": "status", "reason": "not_terminal"},
            )
        if not isinstance(self.replayed, bool):
            raise InvalidArgumentError(
                "replayed must be a bool",
                details={"field": "replayed", "reason": "invalid_type"},
            )
        object.__setattr__(
            self,
            "lock_wait_seconds",
            _normalize_lock_wait_seconds(self.lock_wait_seconds),
        )
        completed_at = (
            ensure_aware_datetime(self.completed_at, field="completed_at")
            if self.completed_at is not None
            else None
        )
        if self.status is MutationStatus.COMPLETED:
            if completed_at is None:
                raise InvalidStateError(
                    "a completed product apply result requires completed_at",
                    details={"field": "completed_at", "reason": "missing"},
                )
        elif completed_at is not None:
            raise InvalidStateError(
                "completed_at is only allowed for completed results",
                details={"field": "completed_at", "reason": "invalid_status"},
            )
        object.__setattr__(self, "completed_at", completed_at)
        allocation = self.allocation
        if allocation is not None:
            if not isinstance(allocation, SkuAllocationResult):
                raise InvalidArgumentError(
                    "allocation must be a SkuAllocationResult",
                    details={"field": "allocation", "reason": "invalid_type"},
                )
            if self.status is not MutationStatus.COMPLETED or self.replayed:
                raise InvalidArgumentError(
                    "allocation is only present on a fresh completed product apply",
                    details={"field": "allocation", "reason": "requires_fresh_completed"},
                )
            if allocation.product_key != self.product_key:
                raise InvalidArgumentError(
                    "allocation product_key must equal the result product_key",
                    details={"field": "allocation", "reason": "product_mismatch"},
                )
        object.__setattr__(self, "allocation", allocation)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 冻结 Port
# ---------------------------------------------------------------------------


@runtime_checkable
class ProductApplyIntentRepository(Protocol):
    """Product Apply SKU intent 只读存储 Port（S2-04C2）。

    immutable ``SkuAllocationRequest`` intent（product_apply_intents 行）的持久化
    只允许经 ``ProductApplyUnitOfWork.create_product_pending`` 与 pending journal
    同事务写入；本 Port **只暴露** ``get(mutation_id)``。

    - ``get``：按 ``mutation_id`` 精确读取并解码 SKU intent；不存在返回 None。
    - 损坏/非 canonical 行 fail-closed（``ConfigurationError``），不静默跳过、
      不猜测、不归一化。
    """

    def get(self, mutation_id: str) -> SkuAllocationRequest | None:
        """按 mutation_id 精确读取 Product Apply SKU intent；不存在返回 None。"""
        ...


@runtime_checkable
class ProductApplyHeroIntentRepository(ProductApplyIntentRepository, Protocol):
    """带可选初始 Hero intent 读取面的 Product Apply intent 仓储（S3-03D1a）。

    S3-03D 把初始 Hero intent 与 Mutation/SKU intent 一同纳入同一 ``mutation_id``
    pending 事务；本 Port 在 ``ProductApplyIntentRepository`` 之上追加
    ``get_hero_intent`` 读取面（SQLite 侧由后续任务在同一个实现类落地；同时满足
    两个 runtime Protocol）。executor 通过 ``isinstance`` 协商能力：只有实现本
    Port 的仓储才进入严格的 Hero intent 状态分派前核对；既有（无 Hero 持久化
    能力）仓储保持原行为（存储侧不可能存在 Hero 行）。

    - ``get_hero_intent``：按 ``mutation_id`` 精确读取并解码可选
      ``InitialHeroVersionIntent``；无 Hero intent 行返回 None（普通/迁移
      Product Apply 与 V1 离线迁移均无 Hero 行）。
    - 损坏/非 canonical 行 fail-closed（``ConfigurationError``），不静默跳过、
      不猜测、不归一化。
    """

    def get_hero_intent(self, mutation_id: str) -> InitialHeroVersionIntent | None:
        """按 mutation_id 精确读取可选初始 Hero intent；不存在返回 None。"""
        ...


@runtime_checkable
class ProductApplyUnitOfWork(Protocol):
    """Product Apply 专用 Unit-of-Work Port（S2-04C2）。

    一次 Product 首次 Apply 的持久状态变化只能经本 UoW 完成，每个步骤都是
    **同一事务**原子操作：

    - ``create_product_pending(intent, journal, artifact, sku_request)``：
      MutationIntent + pending journal + Product Apply SKU intent（canonical
      JSON）**同一事务**原子落库；``artifact`` 必须是 Files Port
      ``plan(snapshot)`` 的 ``StagedRevisionArtifact``；``sku_request`` 必须是已
      校验 ``SkuAllocationRequest``（其 canonical 文本原样持久化）。
      ``hero_intent``（S3-03D1a）为**可选**初始 Hero intent：非 None 时与
      intent/SKU intent 同事务持久化（缺失、损坏或重放不一致 fail-closed）；
      None 时保持既有 Product Apply 与 V1 离线迁移原行为（不写 Hero 行）。
    - ``finalize_product_success(metadata, audit_event, completed_at)``：同一事务
      内分配一个 ``product_number`` 并写入**全量 SKU**（分配源 = 持久化 SKU
      intent 行的确定性解码）、插入 Revision metadata、追加完成 Audit、journal
      pending→completed；任一步失败**整体回滚**（SKU 计数器/分配、metadata、
      Audit 与 journal 完成状态零半写）。返回 ``(completed journal,
      SkuAllocationResult)``。
    - 本 UoW **不读取时钟**：``completed_at`` 由调用方显式提供 timezone-aware
      datetime（SKU ``assigned_at`` 固定等于该显式时间）。**不自行决定授权或运行
      模式**：调用方（ProductApplyExecutor 的 Capability/门禁或 C3 离线迁移编排）
      负责授权与目标约束。
    """

    def create_product_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
        sku_request: SkuAllocationRequest,
        hero_intent: InitialHeroVersionIntent | None = None,
    ) -> MutationJournalRecord:
        """原子持久化 intent + pending journal + SKU intent（同一事务），返回存储结果。

        校验与冲突语义与 ``MutationUnitOfWork.create_pending`` 一致，另要求
        ``sku_request`` 为已校验 ``SkuAllocationRequest``；SKU intent 的 canonical
        文本与原请求**完全相同**地持久化（读取侧严格解码 roundtrip）。
        ``hero_intent`` 可选：非 None 时在同一事务内持久化初始 Hero intent。
        """
        ...

    def finalize_product_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: datetime,
    ) -> tuple[MutationJournalRecord, SkuAllocationResult]:
        """原子完成一次 Product Apply，返回 completed journal + SkuAllocationResult。

        在**同一事务**内：分配 product_number + 全量 SKU（来自持久 SKU intent）→
        写 Revision metadata → 追加完成 Audit → journal pending→completed；任一
        步失败整体回滚。目标 mutation 必须为带 product_apply_intent 的 pending
        记录（无 SKU intent 的普通 mutation 拒绝，普通 finalize 亦不得完成带 SKU
        intent 的记录）。
        """
        ...


@runtime_checkable
class ProductApplyPreconditionChecker(Protocol):
    """Product Apply 业务前置检查注入 Port（Use Case 专属）。

    ``check(request, latest)`` 在锁内、线性 Revision 重查之后、任何持久化之前
    调用；失败抛任意稳定 ``CommerceOpsError`` 即中止本次提交（零写入）。
    ``latest`` 为持锁时重查到的商品最新 Revision 元数据（无修订为 None）。
    """

    def check(self, request: ProductApplyRequest, latest: RevisionMetadata | None) -> None:
        """业务前置检查；不满足抛稳定错误（零写入中止）。"""


# ---------------------------------------------------------------------------
# ProductApplyExecutor
# ---------------------------------------------------------------------------


class ProductApplyExecutor:
    """Product 首次 Apply 的正常提交执行器（固定流程见模块 docstring）。

    只消费 Application Protocol（写锁/门禁/时钟/前置为最小 runtime_checkable
    Port；journal/intent/SKU-intent/Hero-intent/revision/snapshot/UoW 为既有或
    本模块冻结 Protocol），**不导入**任何 SQLite / Files / 锁 / 门禁具体实现，
    不读取环境变量或路径。普通 Product Apply（operation ``product.apply``）在
    维护只读由注入门禁实时拒绝；本执行器不扩展 MAINTENANCE_READ_ONLY_ALLOWLIST。

    S3-03D1a：请求可携带可选初始 Hero intent（``ProductApplyRequest`` 共享 DTO）；
    新提交把它透传给 ``ProductApplyUnitOfWork.create_product_pending``（与
    Mutation/SKU intent 同事务）；既有 mutation 在状态分派前经
    ``ProductApplyHeroIntentRepository`` 严格核对持久 Hero intent（仓储无 Hero
    面时仅接受无 Hero 请求，行为与既有完全兼容）。
    """

    __slots__ = (
        "_write_lock",
        "_maintenance_gate",
        "_journal_repository",
        "_intent_repository",
        "_product_apply_intent_repository",
        "_revision_metadata_repository",
        "_snapshot_repository",
        "_unit_of_work",
        "_precondition_checker",
        "_clock",
    )

    def __init__(
        self,
        *,
        write_lock: MutationWriteLock,
        maintenance_gate: MutationWriteGate,
        journal_repository,
        intent_repository: MutationIntentRepository,
        product_apply_intent_repository: ProductApplyIntentRepository,
        revision_metadata_repository,
        snapshot_repository: RevisionSnapshotRepository,
        unit_of_work: ProductApplyUnitOfWork,
        precondition_checker: ProductApplyPreconditionChecker,
        clock: MutationClock,
    ) -> None:
        _require_dependency(write_lock, MutationWriteLock, "write_lock")
        _require_dependency(maintenance_gate, MutationWriteGate, "maintenance_gate")
        _require_dependency(journal_repository, MutationJournalRepository, "journal_repository")
        _require_dependency(intent_repository, MutationIntentRepository, "intent_repository")
        _require_dependency(
            product_apply_intent_repository,
            ProductApplyIntentRepository,
            "product_apply_intent_repository",
        )
        _require_dependency(
            revision_metadata_repository,
            RevisionMetadataRepository,
            "revision_metadata_repository",
        )
        _require_dependency(snapshot_repository, RevisionSnapshotRepository, "snapshot_repository")
        _require_dependency(unit_of_work, ProductApplyUnitOfWork, "unit_of_work")
        _require_dependency(
            precondition_checker,
            ProductApplyPreconditionChecker,
            "precondition_checker",
        )
        _require_dependency(clock, MutationClock, "clock")
        self._write_lock = write_lock
        self._maintenance_gate = maintenance_gate
        self._journal_repository = journal_repository
        self._intent_repository = intent_repository
        self._product_apply_intent_repository = product_apply_intent_repository
        self._revision_metadata_repository = revision_metadata_repository
        self._snapshot_repository = snapshot_repository
        self._unit_of_work = unit_of_work
        self._precondition_checker = precondition_checker
        self._clock = clock

    # ------------------------------------------------------------ execute

    def execute(self, request: ProductApplyRequest) -> ProductApplyResult:
        """执行一次已校验的 Product 首次 Apply。

        锁外唯一零 IO 计算为 ``plan(snapshot)``；所有授权 / 门禁 / Revision /
        precondition / 幂等判定都在持锁时进行；成功提交在锁释放后 best-effort
        清理 staging。
        """
        if not isinstance(request, ProductApplyRequest):
            raise InvalidArgumentError(
                "request must be a validated ProductApplyRequest",
                details={"field": "request", "reason": "invalid_type"},
            )
        planned = self._snapshot_repository.plan(request.snapshot)
        cleanup_payload_ref: str | None = None
        try:
            with self._write_lock as acquired:
                lock_wait = self._lock_wait_seconds(acquired)
                self._require_capability(request)
                self._maintenance_gate.require_write_allowed(request.context, PRODUCT_APPLY_OPERATION)
                result, cleanup_payload_ref = self._execute_locked(request, planned, lock_wait)
            return result
        finally:
            if cleanup_payload_ref is not None:
                self._best_effort_discard(cleanup_payload_ref)

    # ------------------------------------------------------------ 锁内主流程

    def _execute_locked(
        self,
        request: ProductApplyRequest,
        planned: StagedRevisionArtifact,
        lock_wait: float,
    ) -> tuple[ProductApplyResult, str | None]:
        """幂等判定 → 线性 Revision（首版）→ 业务 precondition → 新请求提交。"""
        if request.initial_hero_version_intent is not None:
            # 携带 Hero intent 的请求必须落在提供 Hero 读取面的仓储上（fail-closed；
            # 防止 Hero 意图被静默丢弃）。既有无 Hero 面的仓储只接受 None 请求。
            self._require_hero_intent_repository()
        record = self._journal_repository.get(request.mutation_id)
        if record is not None:
            return self._handle_existing(request, record, planned, lock_wait)
        idempotency_key = request.context.idempotency_key
        if idempotency_key is not None:
            other = self._journal_repository.get_by_idempotency_key(idempotency_key)
            if other is not None:
                raise IdempotencyConflictError(
                    "the idempotency key is already used by another mutation",
                    details={"reason": _REASON_DUPLICATE_IDEMPOTENCY_KEY},
                )
        latest = self._revision_metadata_repository.latest(request.product.product_key)
        if latest is not None:
            # Product Apply 只接受商品首版（首次 Apply）。
            raise ConflictError(
                "this product already has a revision; a first product apply is not allowed",
                details={"reason": _REASON_LATEST_REVISION_EXISTS},
            )
        self._precondition_checker.check(request, latest)
        return self._commit_new(request, planned, lock_wait)

    def _handle_existing(
        self,
        request: ProductApplyRequest,
        record: MutationJournalRecord,
        planned: StagedRevisionArtifact,
        lock_wait: float,
    ) -> tuple[ProductApplyResult, None]:
        """既有 mutation 记录的幂等分派（零文件写入）。

        intent 缺失/冲突 → 错误；intent 一致后先核对 journal 自身持久语义与
        intent / plan 完全一致（fail-closed）；随后在**状态分派前**读取并严格核对
        持久 Product Apply SKU intent（缺失 → ConfigurationError
        ``missing_product_apply_intent``；与请求不同 basis / Variant 集合 →
        ConflictError ``sku_request_mismatch``；损坏 → ConfigurationError），
        以及（仓储提供 Hero 读取面时）持久可选 Hero intent 与请求严格一致
        （缺失/多余/不同 → ConflictError；类型违约 → ConfigurationError）。只有
        与持久 SKU/Hero intent 逐字段一致时：pending → ``pending_recovery_required``
        （留给恢复服务）；completed/needs_review → 返回 replayed 终态。
        """
        intent = self._intent_repository.get(request.mutation_id)
        if intent is None:
            raise ConfigurationError(
                "a journal record exists without its immutable intent",
                details={"reason": _REASON_MISSING_INTENT},
            )
        if intent != request.to_intent():
            raise ConflictError(
                "this mutation id is already used by a different request",
                details={"reason": _REASON_DUPLICATE_MUTATION_ID},
            )
        self._require_journal_matches_intent_and_plan(intent, record, planned)
        # 状态分派前的持久 SKU intent 核对：pending/completed/needs_review 一律先
        # 严格核对，缺失/不同请求在进入分派前 fail-closed。
        stored_sku = self._product_apply_intent_repository.get(request.mutation_id)
        if stored_sku is None:
            raise ConfigurationError(
                "the stored record has no product apply sku intent",
                details={"reason": _REASON_MISSING_PRODUCT_APPLY_INTENT},
            )
        if encode_sku_allocation_request(stored_sku) != encode_sku_allocation_request(request.sku_request):
            raise ConflictError(
                "the stored product apply sku intent conflicts with this request",
                details={"reason": _REASON_SKU_REQUEST_MISMATCH},
            )
        # 状态分派前严格核对持久 Hero intent：缺失/多余/不同全部 fail-closed（见
        # ``_require_stored_hero_intent_matches``）。
        self._require_stored_hero_intent_matches(request)
        if record.status is MutationStatus.PENDING:
            raise InvalidStateError(
                "mutation is pending and will be completed by the recovery service",
                details={"reason": _REASON_PENDING_RECOVERY_REQUIRED},
            )
        completed_at = record.completed_at if record.status is MutationStatus.COMPLETED else None
        result = ProductApplyResult(
            mutation_id=request.mutation_id,
            operation=PRODUCT_APPLY_OPERATION,
            product_key=request.product.product_key,
            revision_id=request.snapshot.revision_id,
            status=record.status,
            replayed=True,
            lock_wait_seconds=lock_wait,
            completed_at=completed_at,
        )
        return result, None

    @staticmethod
    def _require_journal_matches_intent_and_plan(
        intent: MutationIntent,
        record: MutationJournalRecord,
        planned: StagedRevisionArtifact,
    ) -> None:
        """终态重放 / pending 分派前的 journal 持久语义核对（fail-closed）。"""
        pairs = (
            ("mutation_id", intent.mutation_id),
            ("operation", intent.operation),
            ("idempotency_key", intent.context.idempotency_key),
        )
        reasons = {
            "mutation_id": _REASON_JOURNAL_MUTATION_MISMATCH,
            "operation": _REASON_JOURNAL_OPERATION_MISMATCH,
            "idempotency_key": _REASON_JOURNAL_IDEMPOTENCY_MISMATCH,
        }
        for field, expected in pairs:
            if getattr(record, field) != expected:
                raise ConfigurationError(
                    "the stored journal record is inconsistent with its immutable intent",
                    details={"field": field, "reason": reasons[field]},
                )
        if record.payload_ref is None:
            raise ConfigurationError(
                "the stored journal record is missing its payload reference",
                details={"reason": _REASON_MISSING_PAYLOAD_REF},
            )
        if record.payload_ref != planned.payload_ref:
            raise ConfigurationError(
                "the stored journal payload reference does not match the planned artifact",
                details={"reason": _REASON_PAYLOAD_REF_MISMATCH},
            )

    # ------------------------------------------------------------ 新请求提交

    def _commit_new(
        self,
        request: ProductApplyRequest,
        planned: StagedRevisionArtifact,
        lock_wait: float,
    ) -> tuple[ProductApplyResult, str]:
        """新请求提交：SKU intent + intent + pending journal 先落库（单事务），
        stage 必须等于 plan，promote 后以显式 completed_at 原子 finalize（SKU +
        metadata + audit + journal）；任何失败保留恢复证据。请求携带可选 Hero
        intent 时透传给 ``create_product_pending``（与 intent/SKU intent 同一
        pending 事务；None 时保持既有调用形状，兼容尚未扩展 Hero 面的实现）。"""
        created_at = self._clock_now()
        intent = request.to_intent()
        journal = MutationJournalRecord(
            mutation_id=request.mutation_id,
            operation=PRODUCT_APPLY_OPERATION,
            status=MutationStatus.PENDING,
            idempotency_key=request.context.idempotency_key,
            payload_ref=planned.payload_ref,
            created_at=created_at,
        )
        hero_intent = request.initial_hero_version_intent
        if hero_intent is None:
            pending = self._unit_of_work.create_product_pending(
                intent, journal, planned, request.sku_request
            )
        else:
            pending = self._unit_of_work.create_product_pending(
                intent, journal, planned, request.sku_request,
                hero_intent=hero_intent,
            )
        if pending != journal:
            raise InvalidStateError(
                "create_product_pending must return the persisted pending journal unchanged",
                details={"reason": _REASON_INVALID_PENDING_RESULT},
            )
        staged = self._snapshot_repository.stage(request.snapshot)
        if staged != planned:
            raise InvalidStateError(
                "the staged artifact must equal the planned artifact",
                details={"reason": _REASON_PLAN_STAGE_MISMATCH},
            )
        self._snapshot_repository.promote(staged)
        metadata = self._build_metadata(intent, pending)
        audit_event = build_completion_audit_event(intent, pending)
        completed_at = self._clock_now()
        if completed_at < pending.created_at:
            raise InvalidStateError(
                "completed_at must not be earlier than created_at",
                details={"reason": _REASON_INVALID_TIMELINE},
            )
        completed, allocation = self._unit_of_work.finalize_product_success(
            metadata, audit_event, completed_at
        )
        if completed.status is not MutationStatus.COMPLETED or completed.mutation_id != request.mutation_id:
            raise InvalidStateError(
                "finalize_product_success must return a completed journal for this mutation",
                details={"reason": _REASON_INVALID_COMPLETED_RESULT},
            )
        if not isinstance(allocation, SkuAllocationResult) or allocation.product_key != request.product.product_key:
            raise InvalidStateError(
                "finalize_product_success must return the sku allocation of this product",
                details={"reason": _REASON_INVALID_COMPLETED_RESULT},
            )
        result = ProductApplyResult(
            mutation_id=request.mutation_id,
            operation=PRODUCT_APPLY_OPERATION,
            product_key=request.product.product_key,
            revision_id=request.snapshot.revision_id,
            status=MutationStatus.COMPLETED,
            replayed=False,
            lock_wait_seconds=lock_wait,
            completed_at=completed.completed_at,
            allocation=allocation,
        )
        return result, planned.payload_ref

    @staticmethod
    def _build_metadata(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
        """由 intent + pending journal 构造 RevisionMetadata（恢复时间锚 = journal.created_at）。"""
        return RevisionMetadata(
            revision_id=intent.revision_id,
            product_key=intent.product_key,
            revision_number=intent.revision_number,
            parent_revision_id=intent.parent_revision_id,
            product_sha256=intent.product_sha256,
            media_manifest_sha256=intent.media_manifest_sha256,
            mutation_id=intent.mutation_id,
            changed_by=intent.context.actor,
            change_reason=intent.change_reason,
            restored_from_revision_id=intent.restored_from_revision_id,
            created_at=journal.created_at,
        )

    # ------------------------------------------------------------ 门禁 / 时钟 / 清理

    def _require_hero_intent_repository(self) -> None:
        """携带 Hero intent 的请求要求注入仓储提供 Hero intent 读取面。"""
        if not isinstance(self._product_apply_intent_repository,
                          ProductApplyHeroIntentRepository):
            raise ConfigurationError(
                "a product apply with an initial hero intent requires a "
                "hero-capable product apply intent repository",
                details={"reason": _REASON_HERO_INTENT_REPOSITORY_REQUIRED},
            )

    def _require_stored_hero_intent_matches(self, request: ProductApplyRequest) -> None:
        """状态分派前严格核对持久 Hero intent（缺失/多余/不同全部 fail-closed）。

        - 仓储不提供 Hero 读取面（既有/离线迁移栈）：存储侧不可能存在 Hero 行，
          请求为 None 时原样通过（零行为变化）；携带 Hero 的请求在
          ``_execute_locked`` 已被拒绝。
        - 仓储提供读取面：请求 None 而存储有值（多余）、请求有值而存储缺失
          （缺失）、双方有值但 canonical 不一致（不同）一律在进入 pending /
          completed / needs_review 分派前稳定冲突；只有双方一致
          （None==None 或 canonical 文本相等）才继续分派。损坏/类型违约
          fail-closed（``ConfigurationError``），不猜测。
        """
        repository = self._product_apply_intent_repository
        if not isinstance(repository, ProductApplyHeroIntentRepository):
            return
        stored = repository.get_hero_intent(request.mutation_id)
        requested = request.initial_hero_version_intent
        if stored is None and requested is None:
            return
        if stored is None:
            raise ConflictError(
                "this mutation was committed without an initial hero intent",
                details={"reason": _REASON_MISSING_STORED_HERO_INTENT},
            )
        if requested is None:
            raise ConflictError(
                "this mutation carries a stored initial hero intent not present "
                "in this request",
                details={"reason": _REASON_UNEXPECTED_STORED_HERO_INTENT},
            )
        if not isinstance(stored, InitialHeroVersionIntent):
            raise ConfigurationError(
                "the stored initial hero intent is corrupt",
                details={"reason": _REASON_CORRUPT_STORED_HERO_INTENT},
            )
        if encode_initial_hero_version_intent(stored) \
                != encode_initial_hero_version_intent(requested):
            raise ConflictError(
                "the stored initial hero intent conflicts with this request",
                details={"reason": _REASON_HERO_INTENT_MISMATCH},
            )

    def _require_capability(self, request: ProductApplyRequest) -> None:
        """固定要求 Capability.PRODUCT_WRITE（V2 5.2 后端授权唯一判定基础）。"""
        if not request.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    def _lock_wait_seconds(self, acquired: MutationWriteLock) -> float:
        """读取并校验持锁对象的 wait_seconds（有限非负；读不到即 fail-closed）。"""
        try:
            raw = acquired.wait_seconds
        except Exception as exc:
            raise ConfigurationError(
                "the write lock did not report a wait duration",
                details={"reason": _REASON_LOCK_WAIT_UNAVAILABLE},
            ) from exc
        return _normalize_lock_wait_seconds(raw)

    def _clock_now(self) -> datetime:
        """显式时钟读取：非 datetime / naive / 抛错一律 fail-closed（稳定错误）。"""
        try:
            value = self._clock.now()
        except Exception as exc:
            raise ConfigurationError(
                "the product apply clock failed",
                details={"reason": _REASON_CLOCK_FAILURE},
            ) from exc
        if not isinstance(value, datetime):
            raise ConfigurationError(
                "the product apply clock must return a datetime",
                details={"reason": _REASON_CLOCK_INVALID_TYPE},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConfigurationError(
                "the product apply clock must return a timezone-aware datetime",
                details={"reason": _REASON_CLOCK_NAIVE},
            )
        return value

    def _best_effort_discard(self, payload_ref: str) -> None:
        """锁释放后的 best-effort 暂存清理（幂等）。

        清理失败**不得**把已完成结果改成失败，也**不得**重写 journal/audit。
        """
        try:
            self._snapshot_repository.discard_staged(payload_ref)
        except Exception:
            pass
