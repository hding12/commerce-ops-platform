"""S2-04C3B 离线商品迁移编排服务（product_v1 → V2 整树迁移）。

本模块把 S2-04C1（源复核/媒体内存 payload）、S2-04B（确定性转换计划）、
媒体 Blob（content-addressed，无 delete）、S2-04C2（Product Apply 专用原子
UoW / intent / journal / Revision plan-stage-promote）与 S2-04C3A（run/item
迁移证据）串成**可恢复、可对账、同输入幂等**的内部离线迁移服务。它是**内部**
Application 编排：不导入 SQLite/Files/锁/门禁实现（只消费既有 runtime_checkable
Port），**不导出**到 Web/Worker/CLI/普通 Product Apply 入口，目标始终保持
``MAINTENANCE_READ_ONLY``，**不调用普通 ``ProductApplyExecutor``、不扩展
``MAINTENANCE_READ_ONLY_ALLOWLIST``、不注入伪造 allow gate、不改变运行模式**。

冻结语义（全部以任务合同为准）：

- **请求**：只接受 ``Source.CLI`` + ``Capability.ADMIN`` 与
  ``Capability.PRODUCT_WRITE`` 的 ``ExecutionContext``、``MigrationRunMode.APPLY``、
  **无 root issue、至少一个商品、全部 source 商品 READY**，且请求显式
  ``product_keys`` 与 source 盘点 READY 商品的 ``product_key`` 集合逐项精确一致
  （唯一、排序）；Web/Worker/viewer/editor/publisher、``dry_run``、空树或
  blocked inventory 均在目标零写前拒绝。
- **先全量转换再写**：先在内存对全部商品执行确定性 ``convert_product``；任一
  ``ProductConversionReport`` BLOCKED 时返回稳定 ``blocked`` 结果并保证目标
  Files/SQLite/Blob/evidence **零写**，不允许部分迁移。
- **逐商品作用域收敛**：整树 field/supplementary 规则 ``legacy_key`` 与媒体
  metadata SHA 先对所有 READY snapshots 求并校验（任何全树外声明在写前整体
  fail-closed，绝不因逐商品筛选静默消失）；随后每个 ``ConversionRequest`` 只
  接收当前 snapshot 实际存在的 ``field_rules`` / ``supplementary_rules`` /
  ``media_metadata``（顺序确定），其他商品的规则/媒体绝不把本商品误判为
  ``attribute_value_missing`` / ``media_evidence_unknown_file``。
- **确定性身份**：``run_id``、逐商品 ``mutation_id`` / ``revision_id`` /
  ``idempotency_key`` 由固定 domain + source inventory/facts/conversion 指纹 +
  ``product_key`` 确定性派生（``derive_*``），符合现有 token/path 合同；同输入
  重启后完全一致，**不使用随机数、当前时间或遍历顺序派生身份**。时间只用于
  evidence/journal/audit/assignment 的**显式时钟字段**——**时间不是确定性 run
  身份的一部分**：续跑时已有证据被读取、按冻结指纹/身份核对后**复用**（不按
  重建的 created_at/updated_at 制造假冲突）。
- **指纹**：逐商品 ``conversion_sha256`` 由 canonical Product Revision snapshot
  （``ProductCoreRevisionAdapter.make_snapshot`` 的两份文档哈希）、
  ``MediaConversionPlan`` 与 canonical SKU request 计算；整树
  ``conversion_plan_sha256`` 按 ``product_key`` 排序后对逐商品行计算；
  ``source_inventory_sha256`` 只反映整树结构（root issues/商品清单），
  ``source_facts_sha256`` 覆盖完整源侧事实（与 ``rescan_source_tree`` 的
  canonical 字节同构，源树漂移即不同）。
- **target guard**：应用层只消费 ``MigrationTargetGuard`` Port（只读
  fail-closed；真实实现 ``infrastructure.migration.product_v1.target_guard`` 用
  ``DataPaths`` + ``SQLiteDatabase``）。guard 区分「新空目标」与「同一 run
  受控续跑」；非空未知目标、未知 blob/staging、损坏状态、身份冲突一律在写前
  拒绝——**实际写许可必须由 target guard 证明**。guard 还强制**路径不变量**：
  注入的 ``SQLiteDatabase`` 必须就是该 ``DataPaths.db_path`` 的目标，且
  ``MigrationReport.target_data_root``（经 ``TargetExpectation`` 传入）必须与
  注入 ``DataPaths.real_data_root`` 做 canonical/realpath 精确对应——报告指向
  A 而 guard/依赖指向 B 时，在任何 SQLite/Files/Blob/evidence 写入前以稳定安全
  错误拒绝（错误不回显路径）。
- **锁顺序与 bootstrap 例外**：guard 判定前**零写**；guard 判定 NEW_EMPTY 后、
  取全局写锁前只允许**唯一 bootstrap 例外**——幂等创建纯受管布局并迁移 schema
  （仅空目录与 schema，**零业务/evidence/media 写**）。取锁后再次执行 guard
  二次复核 + 维护只读复核，通过后才允许 evidence/media/mutation 写入。
- **执行顺序**：新 run 在任何媒体/Mutation 写入前经
  ``MigrationEvidenceRepository.create_run`` 原子建档 run+全量 pending items；
  逐商品按 ``product_key`` 顺序：fd 锚定前后源快照复核 → 按
  ``MediaConversionPlan.relative_path`` 在 payload 中**精确匹配**并逐项核对
  路径/size/sha 后 put（计划路径缺失/错位——即使其它路径同字节——一律
  fail-closed；绝不按 sha256 随意取同内容文件）→ 先 put content-addressed
  Blob（同内容幂等、无 delete），后创建 pending mutation；随后完整执行与普通
  Product Apply 等价的 latest/precondition/idempotency/intent-journal-plan
  校验，``plan → create_product_pending → stage(exact) → promote → 同事务
  finalize_product_success``（Revision metadata + 全量 SKU + 完成 Audit +
  completed journal 原子，绝无半 Product）。其中逐商品首次 Apply **无条件调用**
  ``ProductApplyPreconditionChecker.check``（必选依赖，构造即校验）；完成后再次
  复核源商品快照。
- **Gallery seed（S7-04f）**：注入 ``ProductGalleryRepository`` 时（默认生产
  组合始终注入），在逐商品 Product Apply 完成后、item evidence 完成前，把该商品
  ``MediaConversionPlan`` 的全部媒体以 mapping ``media_metadata`` + 源 basename
  （relative_path 末段）确定性构造 ``ProductGalleryAsset`` 并经其 ``register``
  冲突校验登记（media_asset_facts + product_gallery_assets 两表，无
  media_mutations/审计新增，绝不绕过既有 canonical 幂等/冲突语义）。Gallery 身份
  是 ``(product_key, sha256)``：同一 sha256 被多个相对路径引用（同字节媒体复制）
  时按 sha256 确定性去重——每 sha256 只登记一条，规范 basename 取稳定顺序中
  首个相对路径末段，避免同 (product_key, sha256) 而 basename 漂移重复行被误报
  ``gallery_conflict``。任一计划媒体（含同 sha256 每个相对路径）缺完整 mapping
  事实（未知 metadata / decode_failed / 缺格式或尺寸）在**任何目标写前**整体
  fail-closed；seed 冲突（同 (product_key, sha256) 既有行事实漂移）受控标 item
  needs_review；存储级异常按崩溃语义续跑经对账收敛。素材 ``created_at`` 取
  item evidence 的持久时间锚（同 run 重试/续跑 canonical 一致、幂等收敛），时间
  不进入 run 身份或业务快照（双目标规范化业务快照仍一致）。
  ``TargetExpectation.gallery_seed_required`` 由本服务**按是否注入
  ``gallery_repository`` 显式设置**（注入 → true；未注入 → false），并随期望传给
  guard：true 时 MATCHING_RUN 对 completed 商品**无条件要求** Gallery 精确覆盖
  （seed 全空/缺任一商品关联 fail-closed）；false 时 media_asset_facts /
  product_gallery_assets / media_mutations 三表必须**全空**（任何媒体行
  fail-closed，completed 目标可幂等复跑）。该字段**不进入** run_id、逐商品身份/
  evidence 或业务指纹，只表达**当前执行器**对目标归属的合同；guard 不得根据目标
  表是否为空猜测（同一 run_id 可由注入/未注入两种执行器产生，互相不能误放行）。
- **初始主图 seed（S7-04k）**：``hero_seed_required`` 执行器（默认 maintenance
  composition 显式开启；测试/旧可选服务默认关闭保持零行为变化）逐商品从
  ``MediaConversionPlan`` 构造 ``InitialHeroVersionIntent``（版本名固定
  ``Inicial``；``hero_version_id`` 由固定 domain + product_key + source_sha256 +
  conversion_sha256 派生，无时钟/随机数；每个活动 Variant 恰一条绑定）。Codex 复核
  真实源数据后确认 167 个 Variant 中 159 个有唯一 hero，girls-briefs-pattern 的 8 个
  活动 Variant hero_asset_keys 为空但各有 12–24 张有序 detail：因此初始 hero 规则为
  ——``hero_asset_keys`` 恰 1 个则用该资产 SHA；为空则**确定性回退到有序
  ``detail_asset_keys[0]`` 的 SHA**（detail 列表保持不变，允许同 SHA 跨 hero/detail
  角色复用，满足 V2 每 Variant 1 hero + ≥1 detail）；hero 多于 1 个、或 hero 与 detail
  都为空（无任何图片）仍在**任何目标写前** fail-closed。该 intent 经
  ``ProductApplyRequest`` 传入，由既有 Product
  Apply UoW 与 intent/journal/SKU intent/Revision/Audit **同一事务**持久化——
  pending 时写 immutable ``product_initial_hero_intents`` 行，finalize 时同一事务
  提交 READY Hero Version + 全部绑定（不引入第二套 Hero 状态机、无直接 SQL 补写）。
  ``TargetExpectation.hero_seed_required`` 由本服务按执行器合同显式设置并随期望传
  给 guard：true 时 MATCHING_RUN **允许并精确验证**本 run 的 Hero 三表派生行
  （pending 商品允许零 Hero 行或与其计划完全匹配的成套行；completed 商品必须完整
  匹配；任何额外/跨商品/错误来源/非 ready/名称/SHA/variant/时间漂移 fail-closed）；
  false 时三表必须**全空**（completed 目标可幂等复跑）。该字段与逐商品期望
  ``initial_hero_version`` 不进入 run_id/逐商品身份/evidence 或业务指纹（guard 不
  按表内容猜测；同一 run_id 可由开启/未开启两种执行器产生，互相不能误放行）。
  completed/pending 对账在 guard 行级检查之上再严格核对持久 hero intent 与确定性
  计划（canonical 精确）；损坏/缺失绝不返回 ``already_migrated``。
  随后再以
  ``product_number`` + Product/manifest hash + canonical
  稳定业务 ``SkuAllocationResult`` 分配指纹（不含 assigned_at 运行时时间）完成
  item evidence。
- **续跑/对账**：run evidence 崩溃后非空目标只有在证据 intent、来源三哈希、
  逐商品 source/conversion hash、mutation/revision 身份与本次计划完全一致时才
  续跑。已 completed Product Apply（journal completed 但 item evidence
  pending）先构造当前 ProductApplyRequest/expected intent 并**逐字段核对**
  stored immutable intent 与 journal（mutation_id/operation/idempotency_key/
  payload_ref）与 plan，再重建核对 Revision metadata/权威 snapshot/SKU
  intent/Registry（含 basis/legacy/product 级字段与由实际 product_number 派生
  internal_sku）/完成 Audit/媒体 Blob/**初始 Hero intent（S7-04k：与确定性计划
  canonical 精确；READY Version/全部绑定行级核对由 target guard 承担）**后
  **补齐 item evidence**；不一致 →
  pending item 受控 needs_review，completed item/已完成 run 公开 fail-closed
  为稳定 CommerceOpsError。pending mutation 返回稳定 ``pending_recovery_required``
  交给既有启动恢复（不重复 promote/分配）；needs_review 传播到 item/run；
  completed run 重放先逐商品完整只读对账（journal/intent/revision snapshot/
  SKU/audit/evidence + 全部 MediaConversionPlan blobs 存在且内容哈希有效），
  损坏/缺失绝不返回 ``already_migrated``；通过后返回 ``already_migrated`` 且
  Revision/SKU/Audit/journal/evidence/计数器/文件零新增。
- **公开面**：DTO 均为 frozen+slots；``repr``/结果/错误不携带源/目标路径、JSON/
  媒体正文、SKU basis、异常 repr 或秘密值。

本模块只用 Python 标准库 + 既有 Application 合同（contracts/conversion/
run_evidence/source_inventory/source_payload/product/mutation/audit/system/
media.assets 的 Port 与纯 DTO）与 ``ProductCoreRevisionAdapter`` 纯内存快照 codec；
不读取环境变量、不读路径、不做 IO（除经注入 Port）。新增导出须 Codex 审核。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from core.v2 import ItemStatus, Product

from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.audit import AuditEventRepository
from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    MediaBlobRepository,
    MutationJournalRecord,
    MutationJournalRepository,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionMetadataRepository,
    RevisionSnapshot,
    RevisionSnapshotRepository,
    Source,
    StagedRevisionArtifact,
    ValidationFailedError,
    utc_now,
)
from commerce_ops.application.mutation import (
    MutationClock,
    MutationIntentRepository,
    MutationWriteLock,
    build_completion_audit_event,
)
from commerce_ops.application.product.apply import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyHeroIntentRepository,
    ProductApplyIntentRepository,
    ProductApplyPreconditionChecker,
    ProductApplyRequest,
    ProductApplyUnitOfWork,
    encode_sku_allocation_request,
)
from commerce_ops.application.product.hero import (
    HeroVersionBinding,
    InitialHeroVersionIntent,
    encode_initial_hero_version_intent,
    require_hero_version_name,
)
from commerce_ops.application.product.sku import (
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuRegistryPort,
    build_internal_sku,
)
from commerce_ops.application.system import SystemRuntimeMode, SystemStateRepository

from . import source_inventory
from .contracts import (
    MigrationReport,
    MigrationRequest,
    MigrationRunMode,
    ProductMigrationStatus,
    REASON_INVALID_TYPE,
    SourceProductSnapshot,
    canonical_json_bytes,
    is_safe_legacy_key,
    parse_product_json_document,
)
from .conversion import (
    ConversionIssue,
    ConversionRequest,
    ConversionStatus,
    LegacyAssetMedia,
    LegacyDimensionMapping,
    LegacyFieldRule,
    LegacyProductTypeMapping,
    LegacyStatusMapping,
    LegacyStyleCodeMapping,
    LegacySupplementaryRule,
    MediaConversionPlan,
    MediaMetadataFact,
    ProductConversionReport,
    convert_product,
)
from .run_evidence import (
    MigrationEvidenceRepository,
    MigrationProductEvidence,
    MigrationRunIntent,
    MigrationRunStatus,
)
from .source_payload import SourceProductPayload, read_product_payload
from commerce_ops.application.media.assets import (
    ProductGalleryAsset,
    ProductGalleryRepository,
)

# ---------------------------------------------------------------------------
# 固定 identity domain（与 S2-04B ``conversion._ID_DOMAIN`` 同一 v2 域前缀）
# ---------------------------------------------------------------------------

_ID_DOMAIN: str = "commerce-ops/v2/migration/product/v1/apply/"
_ID_SEPARATOR: str = "\x1f"

#: 稳定 details.reason token（新增须 Codex 审核）。
R_MODE_NOT_APPLY = "mode_not_apply"
R_SOURCE_REQUIRED = "source_not_cli"
R_ADMIN_REQUIRED = "admin_capability_required"
R_PRODUCT_WRITE_REQUIRED = "product_write_required"
R_EMPTY_INVENTORY = "empty_inventory"
R_ROOT_ISSUES = "inventory_root_issues"
R_BLOCKED_INVENTORY = "blocked_inventory"
R_PRODUCT_SET_MISMATCH = "product_set_mismatch"
R_TARGET_NOT_MAINTENANCE_DETAIL = "target_runtime_mode_not_read_only"
R_INTERNAL_INVARIANT = "internal_invariant"
#: S7-04 整树声明作用域稳定 reason（与统一编排入口同一受控 token）。
R_ATTRIBUTE_RULE_OUT_OF_TREE = "attribute_rule_out_of_tree"
R_MEDIA_METADATA_OUT_OF_TREE = "media_metadata_out_of_tree"
#: S7-04f Gallery seed：任一计划媒体缺完整 mapping 事实（未知 metadata /
#: decode_failed / 缺格式或尺寸）→ 任何目标写前整体 fail-closed。
R_GALLERY_METADATA_MISSING = "gallery_metadata_missing"

#: S7-04k Hero seed：逐商品 InitialHeroVersionIntent 构造的稳定 fail-closed reason
#: （初始主图版本；无任何图片/多主图/计划缺该活动 Variant/引用资产缺失一律在任何
#: 目标写前拒绝）。
#: MediaConversionPlan 缺少某活动 Variant 的绑定行。
R_HERO_VARIANT_UNBOUND = "hero_variant_unbound"
#: 该 Variant 无任何图片（hero_asset_keys 与 detail_asset_keys 均为空）——无法确定
#: 初始主图（不猜测、不跳过的唯一确定形态；Codex 复核真实源数据后保留的 fail-closed
#: 边界，见 build_initial_hero_version_intent）。
R_HERO_IMAGE_MISSING = "hero_image_missing"
#: 该 Variant 的计划 hero_asset_keys 多于一个（多主图仍 fail-closed，不做选择）。
R_HERO_IMAGE_MULTIPLE = "hero_image_multiple"
#: hero_asset_key 不存在于计划 assets（计划自身不变量被破坏）。
R_HERO_ASSET_KEY_UNKNOWN = "hero_asset_key_unknown"
#: hero_seed_required=True 但注入的 product-apply intent 仓储不提供 Hero 读取面。
R_HERO_INTENT_REPOSITORY_REQUIRED = "hero_intent_repository_required"

#: 受控 needs_review reason token（evidence 的受控自由文本；非完成结果侧）。
ITEM_REASON_SOURCE_DRIFT = "source_drift"
ITEM_REASON_APPLY_CONFLICT = "apply_conflict"
ITEM_REASON_EVIDENCE_MISMATCH = "evidence_mismatch"
ITEM_REASON_JOURNAL_NEEDS_REVIEW = "journal_needs_review"
#: S7-04f Gallery seed 冲突（同 (product_key, sha256) 既有行事实漂移）。
ITEM_REASON_GALLERY_CONFLICT = "gallery_conflict"
RUN_REASON_ITEM_NEEDS_REVIEW = "item_needs_review"
RUN_REASON_SOURCE_DRIFT = "source_tree_drift"

#: 每次 Product Apply 的固定 change_reason（受控常量；与内容无关）。
_CHANGE_REASON: str = "product v1 offline migration apply"

#: S7-04k：迁移商品初始主图版本的固定版本名（es-CL 商品数据语言；V2 10.3
#: 名称规则：纯 Unicode 字母）。每个 READY 迁移商品产生且只产生一个 READY
#: Hero Version，名称统一为 ``Inicial``。
INITIAL_HERO_VERSION_NAME: str = "Inicial"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _raise_invalid(*, field: str, reason: str) -> None:
    raise InvalidArgumentError(
        "invalid offline product migration request",
        details={"field": field, "reason": reason},
    )


def _clean_identity(value: object, *, field: str) -> str:
    """身份/键清洗：非空、无空白与控制字符（与 run_evidence 规则一致）。"""
    if not isinstance(value, str):
        _raise_invalid(field=field, reason=REASON_INVALID_TYPE)
    if not value:
        _raise_invalid(field=field, reason="empty")
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            _raise_invalid(field=field, reason="whitespace_or_control")
    return value


def _clean_sha256(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        _raise_invalid(field=field, reason=REASON_INVALID_TYPE)
    lowered = value.lower()
    if len(lowered) != 64 or any(ch not in "0123456789abcdef" for ch in lowered):
        _raise_invalid(field=field, reason="invalid_sha256")
    return lowered


def _clean_reason_text(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        _raise_invalid(field=field, reason=REASON_INVALID_TYPE)
    stripped = value.strip()
    if not stripped:
        _raise_invalid(field=field, reason="missing")
    return stripped


def _clean_opaque(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        _raise_invalid(field=field, reason=REASON_INVALID_TYPE)
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            _raise_invalid(field=field, reason="whitespace_or_control")
    if "/" in value or "\\" in value or ":" in value:
        _raise_invalid(field=field, reason="invalid_token")
    return value


# ---------------------------------------------------------------------------
# 确定性身份派生（同输入恒同输出；时间/随机数/遍历顺序不参与）
# ---------------------------------------------------------------------------


def _derive(*parts: str) -> str:
    """固定 domain 前缀 + 各段以 ``\\x1f`` 分隔的 SHA-256（完整 64 hex）。"""
    digest = hashlib.sha256()
    digest.update(_ID_DOMAIN.encode("utf-8"))
    for index, part in enumerate(parts):
        if index:
            digest.update(_ID_SEPARATOR.encode("utf-8"))
        digest.update(part.encode("utf-8"))
    return digest.hexdigest()


def derive_apply_mutation_id(
    *, product_key: str, source_sha256: str, conversion_sha256: str
) -> str:
    """逐商品 Product Apply mutation_id（固定 domain + 指纹 + product_key）。"""
    return _derive(
        "mutation",
        _clean_identity(product_key, field="product_key"),
        _clean_sha256(source_sha256, field="source_sha256"),
        _clean_sha256(conversion_sha256, field="conversion_sha256"),
    )


def derive_apply_revision_id(
    *, product_key: str, source_sha256: str, conversion_sha256: str
) -> str:
    """逐商品首个 Revision 的 revision_id（单路径组件安全；64 hex）。"""
    return _derive(
        "revision",
        _clean_identity(product_key, field="product_key"),
        _clean_sha256(source_sha256, field="source_sha256"),
        _clean_sha256(conversion_sha256, field="conversion_sha256"),
    )


def derive_apply_idempotency_key(
    *, product_key: str, source_sha256: str, conversion_sha256: str
) -> str:
    """逐商品 Product Apply 的 idempotency_key（同一确定性输入派生）。"""
    return _derive(
        "idempotency",
        _clean_identity(product_key, field="product_key"),
        _clean_sha256(source_sha256, field="source_sha256"),
        _clean_sha256(conversion_sha256, field="conversion_sha256"),
    )


def derive_hero_version_id(
    *, product_key: str, source_sha256: str, conversion_sha256: str
) -> str:
    """逐商品初始主图版本 ID（S7-04k）：固定 domain + 指纹 + product_key 确定性派生。

    与逐商品 mutation/revision/idempotency 身份同一纪律：同输入恒同输出，不使用
    时钟或随机数；guard/对账/重放以同一派生核对 READY Hero Version 行。
    """
    return _derive(
        "hero_version",
        _clean_identity(product_key, field="product_key"),
        _clean_sha256(source_sha256, field="source_sha256"),
        _clean_sha256(conversion_sha256, field="conversion_sha256"),
    )


def derive_migration_run_id(
    *, source_inventory_sha256: str, source_facts_sha256: str, conversion_plan_sha256: str
) -> str:
    """整树 run_id：固定 domain + 三个整树指纹。"""
    return _derive(
        "run",
        _clean_sha256(source_inventory_sha256, field="source_inventory_sha256"),
        _clean_sha256(source_facts_sha256, field="source_facts_sha256"),
        _clean_sha256(conversion_plan_sha256, field="conversion_plan_sha256"),
    )


# ---------------------------------------------------------------------------
# canonical 指纹
# ---------------------------------------------------------------------------

_SCHEMA_VERSION: int = 1


def _media_plan_jsonable(plan: MediaConversionPlan) -> dict[str, object]:
    """MediaConversionPlan → 确定性 JSON 结构（DTO 已按 asset/variant 排序）。"""
    return {
        "assets": [
            {"asset_key": asset.asset_key, "relative_path": asset.relative_path, "sha256": asset.sha256}
            for asset in plan.assets
        ],
        "variant_bindings": [
            {
                "variant_key": binding.variant_key,
                "hero_asset_keys": list(binding.hero_asset_keys),
                "detail_asset_keys": list(binding.detail_asset_keys),
            }
            for binding in plan.variant_bindings
        ],
    }


def media_plan_canonical_bytes(plan: MediaConversionPlan) -> bytes:
    """MediaConversionPlan 的稳定 canonical JSON 字节（紧凑、键排序）。"""
    if not isinstance(plan, MediaConversionPlan):
        _raise_invalid(field="media_plan", reason=REASON_INVALID_TYPE)
    return canonical_json_bytes(_media_plan_jsonable(plan))


def product_conversion_sha256(
    *,
    product_key: str,
    revision: RevisionSnapshot,
    media_plan: MediaConversionPlan,
    sku_request: SkuAllocationRequest,
) -> str:
    """逐商品转换指纹：canonical Product Revision 两份文档哈希 + MediaConversionPlan
    + canonical SKU request（都不含 mutation/revision 身份，杜绝循环）。

    ``revision`` 必须是 ``ProductCoreRevisionAdapter.make_snapshot`` 对同一 Product
    生成的 canonical RevisionSnapshot（其 ``product_sha256`` /
    ``media_manifest_sha256`` 由文档字节确定性计算；内容与 revision_id 无关）。
    """
    key = _clean_identity(product_key, field="product_key")
    if not isinstance(revision, RevisionSnapshot):
        _raise_invalid(field="revision", reason=REASON_INVALID_TYPE)
    if not isinstance(media_plan, MediaConversionPlan):
        _raise_invalid(field="media_plan", reason=REASON_INVALID_TYPE)
    if not isinstance(sku_request, SkuAllocationRequest):
        _raise_invalid(field="sku_request", reason=REASON_INVALID_TYPE)
    payload: dict[str, object] = {
        "schema_version": _SCHEMA_VERSION,
        "product_key": key,
        "product_sha256": revision.product_sha256,
        "media_manifest_sha256": revision.media_manifest_sha256,
        "media_plan": _media_plan_jsonable(media_plan),
        "sku_request": encode_sku_allocation_request(sku_request),
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def conversion_plan_sha256(rows: Any) -> str:
    """整树转换计划指纹：按 (product_key, conversion_sha256) 升序行的 canonical JSON。

    ``rows`` 为 ``Sequence[(product_key, conversion_sha256)]``（任意输入顺序都可，
    本函数按 product_key 稳定排序；重复 product_key fail-closed）。
    """
    items: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            _raise_invalid(field="rows", reason=REASON_INVALID_TYPE)
        items.append(
            (
                _clean_identity(row[0], field="product_key"),
                _clean_sha256(row[1], field="conversion_sha256"),
            )
        )
    if len({key for key, _digest in items}) != len(items):
        _raise_invalid(field="rows", reason="duplicate_product_key")
    ordered = sorted(items)
    payload: dict[str, object] = {
        "schema_version": _SCHEMA_VERSION,
        "products": [
            {"product_key": key, "conversion_sha256": digest} for key, digest in ordered
        ],
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _sku_basis_jsonable(basis: Any) -> dict[str, object]:
    return {
        "style_key": basis.style_key,
        "color": basis.color,
        "size": basis.size,
        "style_code": basis.style_code,
        "color_code": basis.color_code,
        "size_code": basis.size_code,
    }


def sku_allocation_sha256(result: SkuAllocationResult) -> str:
    """canonical **稳定业务分配**指纹（顺序/值全部确定，不含正文）。

    只覆盖稳定业务分配事实：Product 级分配身份
    （product_id/product_key/product_type_key/category_code/product_number/
    product_legacy_key）与逐 assignment 的 internal_sku / variant_id /
    variant_key / variant_legacy_key / 完整 basis。**不含** ``assigned_at`` 等
    运行时时间字段：同一冻结源与映射在任何目标、任何时钟时刻的分配必须产生
    同一 evidence 指纹（双目标独立迁移 business snapshot 一致的前提）。
    ``assigned_at`` 的存在/aware/批内一致约束仍由 ``SkuAllocationResult`` 自身
    校验与持久化承担，本指纹不覆盖它；任一稳定业务字段改变仍改变指纹。
    """
    if not isinstance(result, SkuAllocationResult):
        _raise_invalid(field="result", reason=REASON_INVALID_TYPE)
    assignments = sorted(result.assignments, key=lambda item: item.variant_id)
    payload: dict[str, object] = {
        "schema_version": _SCHEMA_VERSION,
        "product_id": result.product_id,
        "product_key": result.product_key,
        "product_type_key": result.product_type_key,
        "category_code": result.category_code,
        "product_number": result.product_number,
        "product_legacy_key": result.product_legacy_key,
        "assignments": [
            {
                "internal_sku": item.internal_sku,
                "variant_id": item.variant_id,
                "variant_key": item.variant_key,
                "variant_legacy_key": item.variant_legacy_key,
                "basis": _sku_basis_jsonable(item.basis),
            }
            for item in assignments
        ],
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def source_inventory_sha256(report: MigrationReport) -> str:
    """整树源清单指纹：只含结构（root issues / 逐商品状态 + product_key），不覆盖
    媒体哈希（媒体内容由 ``source_facts_sha256`` 覆盖）。"""
    payload: dict[str, object] = {
        "schema_version": report.schema_version,
        "root_issues": [issue.to_jsonable() for issue in report.root_issues],
        "products": [
            {
                "status": record.status.value,
                "source_dir": record.source_dir,
                "product_key": record.product_key,
            }
            for record in report.products
        ],
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def source_facts_sha256(report: MigrationReport) -> str:
    """整树源事实指纹：与 ``report_source_facts_bytes`` 同一 canonical 结构
    （含逐商品快照哈希与全部媒体 size/hash；源树任何内容变化都改变指纹）。"""
    return hashlib.sha256(source_inventory.report_source_facts_bytes(report)).hexdigest()


# ---------------------------------------------------------------------------
# 请求 / 期望目标 / 结果 DTO（frozen + slots；repr 一律脱敏）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class OfflineMigrationRequest:
    """一次离线商品迁移请求（不可变；构造即词法/结构校验，零 IO）。

    - ``context``：只接受 ``Source.CLI`` + ADMIN + PRODUCT_WRITE（服务执行期校验）。
    - ``mode``：只接受 ``MigrationRunMode.APPLY``。
    - ``source_products_root`` / ``target_data_root``：显式绝对路径（词法清洗）。
    - ``product_keys``：显式、唯一、升序的 legacy key 清单；必须与 source 盘点
      READY 商品集合逐项精确一致（防止静默迁移部分树）。
    - 其余为显式旧数据解释表（与 ``ConversionRequest`` 同类型同重复键拒绝规则），
      整树共享。转换前先对全部 READY snapshots 求并校验作用域：任何声明在
      全树外（无 READY snapshot 的属性键/媒体 SHA 引用它）→ 整体 fail-closed；
      转换时按每个 snapshot 的 attributes legacy_key 与媒体 SHA 确定性收敛
      ``ConversionRequest``（见模块 docstring「逐商品作用域收敛」）。
    """

    context: ExecutionContext
    source_products_root: str
    target_data_root: str
    product_keys: tuple[str, ...]
    mode: MigrationRunMode = MigrationRunMode.APPLY
    product_type_mappings: tuple[LegacyProductTypeMapping, ...] = ()
    status_mappings: tuple[LegacyStatusMapping, ...] = ()
    dimension_mappings: tuple[LegacyDimensionMapping, ...] = ()
    style_code_mappings: tuple[LegacyStyleCodeMapping, ...] = ()
    field_rules: tuple[LegacyFieldRule, ...] = ()
    supplementary_rules: tuple[LegacySupplementaryRule, ...] = ()
    media_metadata: tuple[MediaMetadataFact, ...] = ()
    name_localized_key: str = "title"

    def __post_init__(self) -> None:
        if not isinstance(self.context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": REASON_INVALID_TYPE},
            )
        if not isinstance(self.mode, MigrationRunMode):
            raise InvalidArgumentError(
                "mode must be a MigrationRunMode member",
                details={"field": "mode", "reason": REASON_INVALID_TYPE},
            )
        from .contracts import _clean_root_path  # 内部：复用冻结词法规则

        object.__setattr__(self, "source_products_root", _clean_root_path(self.source_products_root, field="source_products_root"))
        object.__setattr__(self, "target_data_root", _clean_root_path(self.target_data_root, field="target_data_root"))
        object.__setattr__(self, "product_keys", self._clean_product_keys(self.product_keys))
        for attribute, expected in (
            ("product_type_mappings", LegacyProductTypeMapping),
            ("status_mappings", LegacyStatusMapping),
            ("dimension_mappings", LegacyDimensionMapping),
            ("style_code_mappings", LegacyStyleCodeMapping),
            ("field_rules", LegacyFieldRule),
            ("supplementary_rules", LegacySupplementaryRule),
            ("media_metadata", MediaMetadataFact),
        ):
            items = tuple(getattr(self, attribute))
            if not all(type(item) is expected for item in items):
                raise InvalidArgumentError(
                    f"{attribute} must only contain {expected.__name__} values",
                    details={"field": attribute, "reason": REASON_INVALID_TYPE},
                )
            object.__setattr__(self, attribute, items)
        token = _clean_identity(self.name_localized_key, field="name_localized_key")
        if len(token) > 64:
            _raise_invalid(field="name_localized_key", reason="invalid_format")
        object.__setattr__(self, "name_localized_key", token)
        self._reject_duplicate_explicit()

    @staticmethod
    def _clean_product_keys(value: object) -> tuple[str, ...]:
        if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
            _raise_invalid(field="product_keys", reason=REASON_INVALID_TYPE)
        keys: list[str] = []
        previous: str | None = None
        for item in value:
            cleaned = _clean_identity(item, field="product_keys")
            if not is_safe_legacy_key(cleaned):
                _raise_invalid(field="product_keys", reason="unsafe_legacy_key")
            if previous is not None and cleaned <= previous:
                _raise_invalid(field="product_keys", reason="not_sorted_unique")
            previous = cleaned
            keys.append(cleaned)
        if not keys:
            _raise_invalid(field="product_keys", reason="empty")
        return tuple(keys)

    def _reject_duplicate_explicit(self) -> None:
        def _unique(items: tuple[Any, ...], key_of: Any, field: str) -> None:
            seen: set[str] = set()
            for item in items:
                key = key_of(item)
                if key in seen:
                    raise InvalidArgumentError(
                        f"{field} contains a duplicate explicit key",
                        details={"field": field, "reason": "duplicate_key"},
                    )
                seen.add(key)

        _unique(self.product_type_mappings, lambda item: item.legacy_product_type, "product_type_mappings")
        _unique(self.status_mappings, lambda item: item.legacy_status, "status_mappings")
        _unique(self.media_metadata, lambda item: item.sha256, "media_metadata")

    def conversion_config(self) -> dict[str, object]:
        """→ 显式解释表（供每个商品的 ``ConversionRequest`` 复用；防御复制）。"""
        return {
            "product_type_mappings": self.product_type_mappings,
            "status_mappings": self.status_mappings,
            "dimension_mappings": self.dimension_mappings,
            "style_code_mappings": self.style_code_mappings,
            "field_rules": self.field_rules,
            "supplementary_rules": self.supplementary_rules,
            "media_metadata": self.media_metadata,
            "name_localized_key": self.name_localized_key,
        }

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class BlockedProductSummary:
    """blocked 结果的单商品受控摘要：只含身份与稳定 issue（code/phase/field）。"""

    product_key: str
    issues: tuple[ConversionIssue, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", _clean_identity(self.product_key, field="product_key"))
        if not isinstance(self.issues, tuple):
            object.__setattr__(self, "issues", tuple(self.issues))
        for issue in self.issues:
            if not isinstance(issue, ConversionIssue):
                raise InvalidArgumentError(
                    "issues must contain ConversionIssue values",
                    details={"field": "issues", "reason": REASON_INVALID_TYPE},
                )

    def __repr__(self) -> str:
        return _redacted_repr(self)


class MigrationApplyStatus:
    """离线迁移结果状态（稳定 token）。"""

    BLOCKED = "blocked"
    COMPLETED = "completed"
    ALREADY_MIGRATED = "already_migrated"
    PENDING_RECOVERY_REQUIRED = "pending_recovery_required"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True, slots=True, repr=False)
class MigrationApplyResult:
    """一次离线迁移执行的结果（不可变；公开 repr 脱敏，不携带路径/正文/basis）。

    状态语义：

    - ``blocked``：转换 blocked（目标零写；无 ``run_id``）。
    - ``completed``：本次执行后 run 完成。
    - ``already_migrated``：同一 run 已完成的幂等重放（零新增写）。
    - ``pending_recovery_required``：命中 pending mutation，等待既有启动恢复。
    - ``needs_review``：受控 review（传播自 item/run；不伪造 completed）。
    """

    status: str
    run_id: str | None = None
    product_count: int = 0
    completed_products: int = 0
    needs_review_reason: str | None = None
    blocked_products: tuple[BlockedProductSummary, ...] = ()

    def __post_init__(self) -> None:
        allowed = frozenset(
            {
                MigrationApplyStatus.BLOCKED,
                MigrationApplyStatus.COMPLETED,
                MigrationApplyStatus.ALREADY_MIGRATED,
                MigrationApplyStatus.PENDING_RECOVERY_REQUIRED,
                MigrationApplyStatus.NEEDS_REVIEW,
            }
        )
        if not isinstance(self.status, str) or self.status not in allowed:
            raise InvalidArgumentError(
                "invalid migration apply status",
                details={"field": "status", "reason": "invalid_status"},
            )
        if self.run_id is not None:
            object.__setattr__(self, "run_id", _clean_identity(self.run_id, field="run_id"))
        if isinstance(self.product_count, bool) or not isinstance(self.product_count, int) or self.product_count < 0:
            raise InvalidArgumentError(
                "product_count must be a non-negative integer",
                details={"field": "product_count", "reason": "invalid_type"},
            )
        if isinstance(self.completed_products, bool) or not isinstance(self.completed_products, int) or self.completed_products < 0:
            raise InvalidArgumentError(
                "completed_products must be a non-negative integer",
                details={"field": "completed_products", "reason": "invalid_type"},
            )
        if self.completed_products > self.product_count:
            raise InvalidArgumentError(
                "completed_products must not exceed product_count",
                details={"field": "completed_products", "reason": "out_of_range"},
            )
        if not isinstance(self.blocked_products, tuple):
            object.__setattr__(self, "blocked_products", tuple(self.blocked_products))
        if self.status in (MigrationApplyStatus.COMPLETED, MigrationApplyStatus.ALREADY_MIGRATED):
            if self.run_id is None or self.product_count < 1:
                raise InvalidArgumentError(
                    "completed results require a run_id and a positive product_count",
                    details={"field": "status", "reason": "incomplete"},
                )
        if self.status is MigrationApplyStatus.BLOCKED:
            if not self.blocked_products:
                raise InvalidArgumentError(
                    "blocked results require at least one blocked product summary",
                    details={"field": "blocked_products", "reason": "empty"},
                )
        if self.needs_review_reason is not None:
            object.__setattr__(
                self, "needs_review_reason", _clean_reason_text(self.needs_review_reason, field="needs_review_reason")
            )

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 期望目标 DTO 与 guard Port（C3B 冻结）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class ExpectedInitialHeroVersion:
    """逐商品“期望初始主图版本”最小证明（S7-04k；服务对本次 run 的计算产物）。

    只在 ``hero_seed_required=True``（执行器会把逐商品 InitialHeroVersionIntent
    随 Product Apply 提交为 READY）时随 ``ExpectedProductApply`` 提供：承载 guard
    精确验证 ``product_initial_hero_intents`` / ``hero_versions`` /
    ``hero_version_bindings`` 三表本 run 派生行所需的全部确定性事实。

    - ``hero_version_id``：由固定 domain + product_key + source_sha256 +
      conversion_sha256 确定性派生（``derive_hero_version_id``；不使用时钟/随机）；
    - ``version_name``：固定 ``Inicial``（构造即执行 V2 10.3 名称规则）；
    - ``created_by``：READY Hero Version 的创建者（= 本次 run 请求 actor；UoW 从
      持久 ``MutationIntent.actor`` 派生）；
    - ``bindings``：按 Product 遍历顺序的每活动 Variant 恰一条内容寻址主图绑定
      ``(variant_id, sha256)``（不缺失、不重复；sha 由确定性计划决定——显式唯一
      hero_asset_key，或 hero 为空时回退到有序 detail_asset_keys[0]，见
      ``build_initial_hero_version_intent``）。

    该字段**不进入** run_id / 逐商品身份 / evidence / 业务指纹（只改变 guard 对
    既有目标的归属判定）；``repr`` 恒为 ``<redacted>``，错误不回显正文。
    """

    hero_version_id: str
    version_name: str
    created_by: str
    bindings: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "hero_version_id",
            _clean_identity(self.hero_version_id, field="hero_version_id"),
        )
        object.__setattr__(
            self, "created_by", _clean_identity(self.created_by, field="created_by")
        )
        require_hero_version_name(self.version_name)
        if not isinstance(self.bindings, tuple):
            object.__setattr__(self, "bindings", tuple(self.bindings))
        cleaned: list[tuple[str, str]] = []
        seen_variant_ids: set[str] = set()
        for pair in self.bindings:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                _raise_invalid(field="bindings", reason=REASON_INVALID_TYPE)
            variant_id = _clean_identity(pair[0], field="variant_id")
            sha256 = _clean_sha256(pair[1], field="sha256")
            if variant_id in seen_variant_ids:
                raise InvalidArgumentError(
                    "initial hero bindings must not repeat a variant id",
                    details={"field": "bindings", "reason": "duplicate_variant_id"},
                )
            seen_variant_ids.add(variant_id)
            cleaned.append((variant_id, sha256))
        if not cleaned:
            raise InvalidArgumentError(
                "initial hero bindings must not be empty",
                details={"field": "bindings", "reason": "empty"},
            )
        object.__setattr__(self, "bindings", tuple(cleaned))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class ExpectedProductApply:
    """逐商品“期望目标”最小证明（服务对本次 run 的计算产物；无正文/basis）。

    承载 guard 判定续跑集合所需的全部确定性身份/指纹与目标路径知识
    （media blob sha 集合来自 canonical media-manifest；payload_ref 来自
    ``plan()`` 的确定性 artifact）。

    ``initial_hero_version``（S7-04k）：可选逐商品初始主图版本期望；只在
    ``TargetExpectation.hero_seed_required=True`` 时提供（见
    ``ExpectedInitialHeroVersion``），不进入 run/商品身份与业务指纹。
    """

    product_key: str
    product_id: str
    product_type_key: str
    mutation_id: str
    revision_id: str
    source_sha256: str
    conversion_sha256: str
    payload_ref: str
    product_sha256: str
    media_manifest_sha256: str
    sku_category_code: str
    media_blob_sha256: tuple[str, ...]
    initial_hero_version: ExpectedInitialHeroVersion | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", _clean_identity(self.product_key, field="product_key"))
        object.__setattr__(self, "product_id", _clean_identity(self.product_id, field="product_id"))
        object.__setattr__(self, "product_type_key", _clean_identity(self.product_type_key, field="product_type_key"))
        object.__setattr__(self, "mutation_id", _clean_identity(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "revision_id", _clean_identity(self.revision_id, field="revision_id"))
        object.__setattr__(self, "source_sha256", _clean_sha256(self.source_sha256, field="source_sha256"))
        object.__setattr__(self, "conversion_sha256", _clean_sha256(self.conversion_sha256, field="conversion_sha256"))
        object.__setattr__(self, "payload_ref", _clean_opaque(self.payload_ref, field="payload_ref"))
        object.__setattr__(self, "product_sha256", _clean_sha256(self.product_sha256, field="product_sha256"))
        object.__setattr__(self, "media_manifest_sha256", _clean_sha256(self.media_manifest_sha256, field="media_manifest_sha256"))
        object.__setattr__(self, "sku_category_code", _clean_identity(self.sku_category_code, field="sku_category_code"))
        if not isinstance(self.media_blob_sha256, tuple):
            object.__setattr__(self, "media_blob_sha256", tuple(self.media_blob_sha256))
        shas: list[str] = []
        previous: str | None = None
        for sha in self.media_blob_sha256:
            cleaned = _clean_sha256(sha, field="media_blob_sha256")
            if previous is not None and cleaned <= previous:
                raise InvalidArgumentError(
                    "media_blob_sha256 must be unique and strictly sorted",
                    details={"field": "media_blob_sha256", "reason": "not_sorted_unique"},
                )
            previous = cleaned
            shas.append(cleaned)
        object.__setattr__(self, "media_blob_sha256", tuple(shas))
        hero = self.initial_hero_version
        if hero is not None and not isinstance(hero, ExpectedInitialHeroVersion):
            raise InvalidArgumentError(
                "initial_hero_version must be an ExpectedInitialHeroVersion or None",
                details={"field": "initial_hero_version", "reason": REASON_INVALID_TYPE},
            )
        object.__setattr__(self, "initial_hero_version", hero)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class TargetExpectation:
    """guard 的期望目标：run intent + 全量 pending items + 逐商品期望。

    ``target_data_root``：本次 run 指向的**目标数据根**（canonical realpath，
    取自 ``MigrationReport.target_data_root``）。guard 必须把它与其注入的
    ``DataPaths.real_data_root`` 做安全的 canonical/realpath 精确对应检查——
    报告指向 A 而 guard/服务依赖指向 B 时，在**任何** SQLite/Files/Blob/
    evidence 写入前以稳定安全错误拒绝（错误不回显路径）。

    ``gallery_seed_required``（S7-04i）：由 ``ProductV1MigrationApplyService``
    **按是否注入 ``gallery_repository`` 显式设置**的严格 bool——它只表达
    **当前执行器**是否会对本次 run 做 Gallery seed（S7-04f），是当前执行器对
    目标归属的合同：

    - ``True``（正式 maintenance composition 注入 Gallery）：guard 在
      MATCHING_RUN 对 completed 商品**无条件要求** Gallery 精确覆盖其期望媒体
      SHA 集（全空/缺任一商品关联 fail-closed；完整 seed 可幂等复跑）；
    - ``False``（未注入 Gallery 的测试/旧可选 service）：media_asset_facts /
      product_gallery_assets / media_mutations 三表必须**全空**，completed 目标
      可幂等复跑；任何媒体行 fail-closed。

    guard **不得**根据目标表是否为空猜测该字段（同一 run_id 可由两种执行器
    产生；猜测会造成互相误放行）。该字段**不进入** run_id、逐商品身份/
    migration evidence 或业务指纹（只改变 guard 对既有目标的归属判定，不改
    immutable intent 与任何持久化行）。

    ``hero_seed_required``（S7-04k）：由 ``ProductV1MigrationApplyService`` **按
    执行器是否开启初始主图 seed 显式设置**的严格 bool（默认 False 保持测试/
    旧可选服务兼容；默认 maintenance composition 显式启用）——它只表达**当前
    执行器**是否会把逐商品 ``InitialHeroVersionIntent`` 随 Product Apply 提交为
    READY Hero Version，是当前执行器对目标归属的合同：

    - ``True``：每个 ``ExpectedProductApply`` 必须携带 ``initial_hero_version``
      （见 ``ExpectedInitialHeroVersion``）；guard 在 MATCHING_RUN **允许并精确
      验证**本 run 的 Hero 三表派生行（pending 允许零 Hero 行或与其计划完全匹配
      的成套行；completed 必须完整匹配；任何额外/跨商品/漂移行 fail-closed）；
    - ``False``（默认；未开启 seed 的测试/旧可选 service）：products 不携带 Hero
      期望，guard 在 MATCHING_RUN 仍要求 Hero 三表**全空**（completed 目标可幂等
      复跑，任何 Hero 行 fail-closed）。NEW_EMPTY 始终要求三表全空。

    guard **不得**根据目标表是否为空猜测该字段（同一 run_id 可由开启/未开启
    两种执行器产生；猜测会造成互相误放行）。该字段与逐商品
    ``initial_hero_version`` **不进入** run_id / 逐商品身份 / evidence / 业务
    指纹（只改变 guard 对既有目标的归属判定，不改 immutable intent 与任何
    持久化行）。
    """

    run: MigrationRunIntent
    target_data_root: str
    items: tuple[MigrationProductEvidence, ...]
    products: tuple[ExpectedProductApply, ...]
    gallery_seed_required: bool = False
    hero_seed_required: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.run, MigrationRunIntent):
            raise InvalidArgumentError(
                "run must be a MigrationRunIntent",
                details={"field": "run", "reason": REASON_INVALID_TYPE},
            )
        from .contracts import _clean_root_path  # 复用冻结词法根规则（内部导入）

        object.__setattr__(
            self, "target_data_root", _clean_root_path(self.target_data_root, field="target_data_root")
        )
        if not isinstance(self.items, tuple):
            object.__setattr__(self, "items", tuple(self.items))
        if not isinstance(self.products, tuple):
            object.__setattr__(self, "products", tuple(self.products))
        for item in self.items:
            if not isinstance(item, MigrationProductEvidence):
                raise InvalidArgumentError(
                    "items must contain MigrationProductEvidence values",
                    details={"field": "items", "reason": REASON_INVALID_TYPE},
                )
        for product in self.products:
            if not isinstance(product, ExpectedProductApply):
                raise InvalidArgumentError(
                    "products must contain ExpectedProductApply values",
                    details={"field": "products", "reason": REASON_INVALID_TYPE},
                )
        if len(self.items) != self.run.product_count:
            raise InvalidArgumentError(
                "items must cover exactly the run product_count",
                details={"field": "items", "reason": "count_mismatch"},
            )
        if len(self.products) != len(self.items):
            raise InvalidArgumentError(
                "products must cover exactly the run items",
                details={"field": "products", "reason": "count_mismatch"},
            )
        if {item.product_key for item in self.items} != {product.product_key for product in self.products}:
            raise InvalidArgumentError(
                "products and items must reference the same product keys",
                details={"field": "products", "reason": "key_mismatch"},
            )
        # 严格 bool（S7-04i）：只接受 True/False，拒绝 0/1/None/其它 truthy 值。
        if type(self.gallery_seed_required) is not bool:
            raise InvalidArgumentError(
                "gallery_seed_required must be a strict bool",
                details={"field": "gallery_seed_required", "reason": REASON_INVALID_TYPE},
            )
        # 严格 bool（S7-04k）：只接受 True/False，拒绝 0/1/None/其它 truthy 值。
        if type(self.hero_seed_required) is not bool:
            raise InvalidArgumentError(
                "hero_seed_required must be a strict bool",
                details={"field": "hero_seed_required", "reason": REASON_INVALID_TYPE},
            )
        # Hero 期望与执行器合同一致（S7-04k）：开启 seed 时每个期望商品必须携带
        # 逐商品初始主图版本期望；未开启时一律不得携带（guard 只按显式字段判定，
        # 不做猜测/隐式降级）。
        for product in self.products:
            has_hero = product.initial_hero_version is not None
            if has_hero != self.hero_seed_required:
                raise InvalidArgumentError(
                    "every expected product must carry an initial hero version"
                    " exactly when hero_seed_required is set",
                    details={"field": "hero_seed_required", "reason": "hero_expectation_mismatch"},
                )

    def __repr__(self) -> str:
        return _redacted_repr(self)


class TargetVerdict:
    """target guard 判定（稳定 token）。"""

    NEW_EMPTY = "new_empty"
    MATCHING_RUN = "matching_run"


@dataclass(frozen=True, slots=True, repr=False)
class TargetInspection:
    """guard 只读判定的结果：新空目标或同一 run 受控续跑（携带存储 run/items）。"""

    verdict: str
    run: MigrationRunIntent
    items: tuple[MigrationProductEvidence, ...]

    def __post_init__(self) -> None:
        if self.verdict not in (TargetVerdict.NEW_EMPTY, TargetVerdict.MATCHING_RUN):
            raise InvalidArgumentError(
                "invalid target verdict",
                details={"field": "verdict", "reason": "invalid_verdict"},
            )
        if not isinstance(self.run, MigrationRunIntent):
            raise InvalidArgumentError(
                "run must be a MigrationRunIntent",
                details={"field": "run", "reason": REASON_INVALID_TYPE},
            )
        if not isinstance(self.items, tuple):
            object.__setattr__(self, "items", tuple(self.items))
        for item in self.items:
            if not isinstance(item, MigrationProductEvidence):
                raise InvalidArgumentError(
                    "items must contain MigrationProductEvidence values",
                    details={"field": "items", "reason": REASON_INVALID_TYPE},
                )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@runtime_checkable
class MigrationTargetGuard(Protocol):
    """只读 target guard Port（C3B）。

    对 ``TargetExpectation`` 做 fail-closed 只读检查并判定：

    - ``NEW_EMPTY``：目标缺失/空目录，或除 schema 与默认（maintenance_read_only）
      system state 外无任何 migration evidence、mutation/intent/
      product_apply_intent、Revision metadata、SKU、audit、权威/暂存 Revision
      或 media Blob。
    - ``MATCHING_RUN``：目标只含一个与期望完全一致的 run（run_id、三个整树
      指纹、product_count、逐商品 product_key/source/conversion 哈希与
      mutation/revision 身份——**时间无关**），数据库行/文件/目录/symlink/blob/
      staging 全部属于该 run 的期望集合。MATCHING_RUN 媒体三表语义由
      ``TargetExpectation.gallery_seed_required`` 显式决定（S7-04i）：true 时
      completed 商品要求 Gallery 精确覆盖；false 时三表必须全空。MATCHING_RUN
      Hero 三表语义由 ``TargetExpectation.hero_seed_required`` 显式决定
      （S7-04k）：true 时允许并精确验证本 run 派生行（pending 允许零行或成套
      匹配；completed 必须完整匹配）；false 时三表必须全空。NEW_EMPTY 对
      Hero/Gallery 行一律要求全空。

    任何其它形态（非空未知目标、未知 DB 行/表、未知 blob/staging、symlink、
    损坏状态、身份冲突、多 run）都抛稳定错误（fail-closed），不猜测、不修复、
    不写目标。真实实现见 ``infrastructure.migration.product_v1.target_guard``。
    """

    def inspect(self, expectation: TargetExpectation) -> TargetInspection:
        """只读判定；失败抛稳定 CommerceOpsError（零写）。"""
        ...


@runtime_checkable
class MigrationTargetBootstrapper(Protocol):
    """新空目标引导 Port：创建受管布局并迁移 schema 到当前版本（幂等）。

    只应在 guard 判定 ``NEW_EMPTY`` 后调用；对空/不存在目标只写空目录与
    schema（不含任何业务数据/evidence/media）。真实实现见
    ``infrastructure.migration.product_v1.target_guard``。
    """

    def ensure_initialized(self) -> None:
        """幂等初始化目标（布局目录 + schema_migrations 1..current）。"""
        ...


# ---------------------------------------------------------------------------
# 内部计划/受控信号
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ConversionOutcome:
    """单商品转换产出（含 READY 快照来源）；blocked 由调用方经 report.status 判定。"""

    product_key: str
    source_snapshot: SourceProductSnapshot
    report: ProductConversionReport


@dataclass(frozen=True, slots=True)
class _PlannedApply:
    """单商品 READY 计划（服务内部；含身份/指纹/计划快照；不序列化正文）。

    ``initial_hero_version_intent``（S7-04k）：hero_seed_required 执行器的逐商品
    初始主图版本 intent（由确定性计划构造；None = 未开启 seed 的执行器，行为与
    既有完全兼容）。
    """

    product_key: str
    source_sha256: str
    conversion_sha256: str
    outcome: ProductConversionReport
    source_snapshot: SourceProductSnapshot
    product: Product
    revision_snapshot: RevisionSnapshot
    artifact: StagedRevisionArtifact
    sku_request: SkuAllocationRequest
    mutation_id: str
    revision_id: str
    idempotency_key: str
    initial_hero_version_intent: InitialHeroVersionIntent | None = None


class _ProductReview(Exception):
    """内部受控 needs_review 信号（只携带受控 reason token；不携带内容）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _PendingRecoveryRequired(Exception):
    """内部哨兵：命中 pending mutation，整体返回 pending_recovery_required。"""


class _VerifyMismatch(Exception):
    """内部只读对账不一致信号（只携带受控 reason token；不携带内容）。

    只允许在本模块内消费：pending item 路径转为受控 needs_review；completed
    item / 已完成 run 路径必须转成公开稳定 CommerceOpsError（绝不外泄本内部
    类型或 ``_ProductReview``）。
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_payload_media_content(
    payload: SourceProductPayload, asset: LegacyAssetMedia
) -> bytes:
    """按 ``MediaConversionPlan`` asset 的 ``relative_path`` **精确**匹配
    ``SourceProductPayload.media``，逐项核对路径/大小/内容 sha 后返回字节。

    反例：两个文件字节相同但计划路径缺失/错位——只要 asset.relative_path 在
    payload 中不存在（即使其它路径有相同 sha），或该路径条目 sha/size 与 asset
    不一致，一律 fail-closed（抛 ``InvalidStateError``，reason ``media_path_*
    ``），绝不按 sha256 随意取同内容文件。
    """
    if not isinstance(payload, SourceProductPayload) or not isinstance(asset, LegacyAssetMedia):
        _raise_invalid(field="payload", reason=REASON_INVALID_TYPE)
    entry = None
    for candidate in payload.media:
        if candidate.relative_path == asset.relative_path:
            entry = candidate
            break
    if entry is None:
        raise InvalidStateError(
            "the planned media path is missing from the source payload",
            details={"reason": "media_path_missing"},
        )
    if entry.sha256 != asset.sha256:
        raise InvalidStateError(
            "the media at the planned path does not match the planned content hash",
            details={"reason": "media_path_content_mismatch"},
        )
    content = entry.content
    if len(content) != entry.size or hashlib.sha256(content).hexdigest() != asset.sha256:
        raise InvalidStateError(
            "the media content does not match its recorded size and hash",
            details={"reason": "media_content_mismatch"},
        )
    return content


# ---------------------------------------------------------------------------
# Gallery seed（S7-04f）：媒体事实 + 源 basename → ProductGalleryAsset
# ---------------------------------------------------------------------------


def _gallery_basename(relative_path: str) -> str:
    """源媒体相对路径（POSIX ``media/`` 内）→ 单段 basename（末段）。"""
    return relative_path.rsplit("/", 1)[-1]


def build_gallery_seed_assets(
    *,
    product_key: object,
    media_plan: object,
    source_snapshot: object,
    media_metadata: object,
    created_by: object,
    created_at: object,
) -> tuple[ProductGalleryAsset, ...]:
    """确定性构造本商品全部计划媒体（``MediaConversionPlan.assets``）的
    Product Gallery 素材事实（S7-04f gallery seed；纯内存、零 IO、零时钟）。

    - Gallery 身份是 ``(product_key, sha256)``：同一内容 SHA 可对应真实旧商品
      ``media/`` 下多个不同相对路径（同字节媒体被复制/多处引用）。本函数按
      sha256 **确定性去重**——每个 sha256 只登记一条 ``ProductGalleryAsset``，
      规范 ``basename`` 取 ``MediaConversionPlan.assets`` 稳定顺序中该 sha256
      **首个**相对路径的末段（确定性、跨目标一致），后续同 sha256 相对路径不再
      重复登记（避免同 ``(product_key, sha256)`` 而 basename 漂移的多行被既有
      register canonical 冲突误报 ``gallery_conflict``）；不同 sha256 仍各自
      登记，素材顺序 = ``MediaConversionPlan.assets`` 中每个 sha256 首次出现顺序。
    - 每个计划媒体（含同 sha256 的**每个**相对路径）仍须以 mapping
      ``media_metadata``（按 sha256：image_format/width/height，且非
      ``decode_failed``）+ 源快照条目（同相对路径的 size/内容 sha）提供完整
      事实；任一相对路径缺完整 metadata / 源条目缺失/哈希不一致/大小为 0 →
      稳定 ``InvalidArgumentError``（details 只带 field/reason/count，不回显
      sha/正文）；调用方必须在任何目标写之前 fail-closed。去重只改变 Gallery
      行的多重性，**不吞掉**同 sha256 其它路径缺失/漂移的事实、不改变 metadata
      校验语义。basename/格式/尺寸/时间等剩余规则由 ``ProductGalleryAsset``
      构造期校验（同一规则源，无第二套实现）。
    - ``created_by``/``created_at`` 由调用方显式提供；调用方取既有 item
      evidence 的持久 ``created_at`` 作时间锚（同 run 重试/续跑 canonical
      一致 → register 幂等收敛）。
    """
    key = _clean_identity(product_key, field="product_key")
    if not isinstance(media_plan, MediaConversionPlan):
        _raise_invalid(field="media_plan", reason=REASON_INVALID_TYPE)
    if not isinstance(source_snapshot, SourceProductSnapshot):
        _raise_invalid(field="source_snapshot", reason=REASON_INVALID_TYPE)
    if isinstance(media_metadata, (str, bytes)) or not isinstance(
        media_metadata, Sequence
    ):
        _raise_invalid(field="media_metadata", reason=REASON_INVALID_TYPE)
    entries_by_path = {
        entry.relative_path: entry for entry in source_snapshot.media_entries
    }
    facts_by_sha: dict[str, MediaMetadataFact] = {}
    for fact in media_metadata:
        if type(fact) is not MediaMetadataFact:
            _raise_invalid(field="media_metadata", reason=REASON_INVALID_TYPE)
        facts_by_sha[fact.sha256] = fact
    missing = 0
    for asset in media_plan.assets:
        entry = entries_by_path.get(asset.relative_path)
        fact = facts_by_sha.get(asset.sha256)
        complete = (
            entry is not None
            and entry.sha256 == asset.sha256
            and entry.size >= 1
            and fact is not None
            and not fact.decode_failed
            and fact.image_format is not None
            and fact.width is not None
            and fact.height is not None
        )
        if not complete:
            missing += 1
    if missing:
        raise InvalidArgumentError(
            "every migrated media must carry complete gallery metadata in the"
            " request mapping",
            details={
                "field": "media_metadata",
                "reason": R_GALLERY_METADATA_MISSING,
                "count": missing,
            },
        )
    owner = _clean_identity(created_by, field="created_by")
    assets: list[ProductGalleryAsset] = []
    emitted_shas: set[str] = set()
    for asset in media_plan.assets:
        if asset.sha256 in emitted_shas:
            # 同 sha256 重复相对路径：已按稳定顺序首个登记；跳过避免重复行
            # （同一内容被多个相对路径引用时的确定性去重）。
            continue
        emitted_shas.add(asset.sha256)
        entry = entries_by_path[asset.relative_path]
        fact = facts_by_sha[asset.sha256]
        assert entry.sha256 == asset.sha256 and entry.size >= 1 and fact is not None
        assert (
            fact.image_format is not None
            and fact.width is not None
            and fact.height is not None
        )
        assets.append(
            ProductGalleryAsset(
                product_key=key,
                sha256=asset.sha256,
                basename=_gallery_basename(asset.relative_path),
                image_format=fact.image_format,
                width=fact.width,
                height=fact.height,
                byte_size=entry.size,
                created_by=owner,
                created_at=created_at,
            )
        )
    return tuple(assets)


# ---------------------------------------------------------------------------
# 初始主图版本 seed（S7-04k）：计划 → 每活动 Variant 恰一条 hero 绑定的 intent
# ---------------------------------------------------------------------------


def _active_variant_pairs(product: Product) -> tuple[tuple[str, str], ...]:
    """按 Product 遍历顺序返回**全量活动 Variant** 的 (variant_id, variant_key)。

    活动定义与 ``application.product.apply`` 的 SKU/hero 覆盖校验同语义：Style 与
    Variant 均为 ``ItemStatus.ACTIVE``；归档项不参与主图绑定。
    """
    pairs: list[tuple[str, str]] = []
    for style in product.styles:
        if style.status is not ItemStatus.ACTIVE:
            continue
        for variant in style.variants:
            if variant.status is not ItemStatus.ACTIVE:
                continue
            pairs.append((variant.variant_id, variant.variant_key))
    return tuple(pairs)


def build_initial_hero_version_intent(
    *,
    product_key: str,
    product: Product,
    media_plan: MediaConversionPlan,
    source_sha256: str,
    conversion_sha256: str,
) -> InitialHeroVersionIntent:
    """由确定性计划构造逐商品 ``InitialHeroVersionIntent``（S7-04k）。

    - ``hero_version_id``：由固定 domain + product_key + source_sha256 +
      conversion_sha256 确定性派生（``derive_hero_version_id``；无时钟/随机数）；
    - ``version_name``：固定 ``Inicial``（构造即执行 V2 10.3 名称规则）；
    - ``bindings``：按 Product 遍历顺序的每个活动 Variant 恰一条内容寻址 hero
      绑定。初始 hero 资产的确定规则（Codex 复核真实源数据后的冻结合同）：

      1. ``hero_asset_keys`` 恰 1 个 → 使用该资产的 SHA（显式主图）；
      2. ``hero_asset_keys`` 为空 → **确定性回退**到有序 ``detail_asset_keys[0]``
         的 SHA（该 Variant 无显式主图但有详情图；girls-briefs-pattern 的 8 个
         活动 Variant 即此形态）。detail 列表保持不变，允许同 SHA 跨 hero/detail
         角色复用——满足 V2 每 Variant 1 hero + ≥1 detail；
      3. ``hero_asset_keys`` 多于 1 个（多主图）、或 hero 与 detail 均为空（无任何
         图片）→ 在任何目标写前稳定 fail-closed（reason token 见模块常量
         ``R_HERO_*``），不猜测、不选择、不跳过。

    纯函数零 IO；本模块服务只在开启 ``hero_seed_required`` 的执行器上调用。
    """
    key = _clean_identity(product_key, field="product_key")
    if not isinstance(product, Product):
        _raise_invalid(field="product", reason=REASON_INVALID_TYPE)
    if not isinstance(media_plan, MediaConversionPlan):
        _raise_invalid(field="media_plan", reason=REASON_INVALID_TYPE)
    source_sha = _clean_sha256(source_sha256, field="source_sha256")
    conversion_sha = _clean_sha256(conversion_sha256, field="conversion_sha256")
    assets_by_key = {asset.asset_key: asset for asset in media_plan.assets}
    binding_by_key = {binding.variant_key: binding for binding in media_plan.variant_bindings}
    active = _active_variant_pairs(product)
    if not active:
        raise InvalidStateError(
            "a hero-seeded migration product requires at least one active variant",
            details={"reason": "no_active_variants"},
        )
    bindings: list[HeroVersionBinding] = []
    for variant_id, variant_key in active:
        binding = binding_by_key.get(variant_key)
        if binding is None:
            raise InvalidStateError(
                "the media plan lacks the binding of an active variant",
                details={"reason": R_HERO_VARIANT_UNBOUND},
            )
        if len(binding.hero_asset_keys) == 1:
            # 显式唯一主图：hero_asset_keys[0]。
            asset_key = binding.hero_asset_keys[0]
        elif not binding.hero_asset_keys:
            if not binding.detail_asset_keys:
                # hero 与 detail 均为空：无任何图片可作初始主图 → fail-closed。
                raise InvalidStateError(
                    "an active variant has no image at all for an initial hero",
                    details={"reason": R_HERO_IMAGE_MISSING},
                )
            # 无显式主图但有序 detail 非空：确定性回退到首张 detail（同 SHA 跨
            # hero/detail 角色复用；detail 列表保持不变，不在此改写计划）。
            asset_key = binding.detail_asset_keys[0]
        else:
            # 多个不同 hero 资产 → 不做选择，fail-closed。
            raise InvalidStateError(
                "an active variant has multiple hero images in the media plan",
                details={"reason": R_HERO_IMAGE_MULTIPLE},
            )
        asset = assets_by_key.get(asset_key)
        if asset is None:
            raise InvalidStateError(
                "a hero asset key is missing from the media plan assets",
                details={"reason": R_HERO_ASSET_KEY_UNKNOWN},
            )
        bindings.append(
            HeroVersionBinding(variant_id=variant_id, sha256=asset.sha256)
        )
    return InitialHeroVersionIntent(
        hero_version_id=derive_hero_version_id(
            product_key=key, source_sha256=source_sha, conversion_sha256=conversion_sha
        ),
        product_key=key,
        version_name=INITIAL_HERO_VERSION_NAME,
        bindings=bindings,
    )


# ---------------------------------------------------------------------------
# 整树声明作用域（S7-04）：并集校验 + 逐商品确定性收敛
# ---------------------------------------------------------------------------


def _document_attribute_keys(snapshot: SourceProductSnapshot) -> frozenset[str]:
    """严格读取 snapshot 顶层 ``attributes`` 映射的键集合（零 IO；无宽松解析）。

    ``SourceProductSnapshot`` 构造已保证 ``product_json`` 是严格 JSON object，
    此处复用同一冻结的 ``parse_product_json_document`` 读取顶层 ``attributes``
    的键。attributes 缺失或非映射 → 空集：该商品由逐商品转换以既有 issue 确定性
    blocked（不猜测键），不参与整树声明并集。
    """
    parsed, code = parse_product_json_document(snapshot.product_json)
    if code is not None or parsed is None:
        return frozenset()
    attributes = parsed.get("attributes")
    if not isinstance(attributes, dict):
        return frozenset()
    return frozenset(attributes)


def _require_tree_scoped_declarations(
    request: OfflineMigrationRequest,
    ready_by_key: dict[str, SourceProductSnapshot],
) -> None:
    """整树声明作用域校验（纯只读；任何目标写入前整体 fail-closed）。

    全部 READY snapshot 的属性键并集必须先覆盖整树声明的 field_rules 与
    supplementary_rules 的 ``legacy_key``，媒体 SHA 并集必须先覆盖
    ``media_metadata`` 的 ``sha256``。任何声明落在并集之外 → 稳定
    ``InvalidArgumentError``（与统一编排入口同一受控 reason；details 只带稳定
    field 名与 count，绝不回显 stray 键/值），绝不因后续逐商品筛选而静默消失。
    校验顺序确定：field 规则 → supplementary 规则 → media metadata。
    """
    attribute_union: set[str] = set()
    media_sha_union: set[str] = set()
    for snapshot in ready_by_key.values():
        attribute_union |= _document_attribute_keys(snapshot)
        for entry in snapshot.media_entries:
            media_sha_union.add(entry.sha256)
    field_stray = [
        rule for rule in request.field_rules if rule.legacy_key not in attribute_union
    ]
    if field_stray:
        raise InvalidArgumentError(
            "every declared field rule must reference an attribute present in the"
            " source tree",
            details={
                "field": "field_rules",
                "reason": R_ATTRIBUTE_RULE_OUT_OF_TREE,
                "count": len(field_stray),
            },
        )
    supplementary_stray = [
        rule
        for rule in request.supplementary_rules
        if rule.legacy_key not in attribute_union
    ]
    if supplementary_stray:
        raise InvalidArgumentError(
            "every declared supplementary rule must reference an attribute present"
            " in the source tree",
            details={
                "field": "supplementary_rules",
                "reason": R_ATTRIBUTE_RULE_OUT_OF_TREE,
                "count": len(supplementary_stray),
            },
        )
    media_stray = [
        fact for fact in request.media_metadata if fact.sha256 not in media_sha_union
    ]
    if media_stray:
        raise InvalidArgumentError(
            "every declared media metadata fact must reference media present in the"
            " source tree",
            details={
                "field": "media_metadata",
                "reason": R_MEDIA_METADATA_OUT_OF_TREE,
                "count": len(media_stray),
            },
        )


def _conversion_config_for_snapshot(
    request: OfflineMigrationRequest, snapshot: SourceProductSnapshot
) -> dict[str, object]:
    """逐商品收敛的显式解释表（顺序确定；防御复制由 ``ConversionRequest`` 完成）。

    只保留当前 snapshot 实际存在的解释：field_rules / supplementary_rules 按
    ``attributes`` legacy_key、media_metadata 按 snapshot 媒体 SHA 收敛（保持整
    树请求表顺序的子集投影；同一请求恒同投影）。其余整树共享表
    （product_type/status/dimension/style_code 映射与 name_localized_key）原样传
    入。另一商品的规则/媒体绝不进入本商品的 ``ConversionRequest``，因而不会把本
    商品误判为 ``attribute_value_missing`` / ``media_evidence_unknown_file``；
    真正缺失的覆盖仍由逐商品转换以既有 blocked issue 拒绝。
    """
    attribute_keys = _document_attribute_keys(snapshot)
    media_shas = frozenset(entry.sha256 for entry in snapshot.media_entries)
    return {
        "product_type_mappings": request.product_type_mappings,
        "status_mappings": request.status_mappings,
        "dimension_mappings": request.dimension_mappings,
        "style_code_mappings": request.style_code_mappings,
        "field_rules": tuple(
            rule for rule in request.field_rules if rule.legacy_key in attribute_keys
        ),
        "supplementary_rules": tuple(
            rule for rule in request.supplementary_rules if rule.legacy_key in attribute_keys
        ),
        "media_metadata": tuple(
            fact for fact in request.media_metadata if fact.sha256 in media_shas
        ),
        "name_localized_key": request.name_localized_key,
    }


# ---------------------------------------------------------------------------
# 离线迁移编排服务
# ---------------------------------------------------------------------------


class ProductV1MigrationApplyService:
    """S2-04C3B 离线商品迁移编排（专用；不导出 Web/Worker/普通 Product Apply）。

    构造只接受既有 runtime_checkable Port/依赖；本服务**不自行决定运行模式**：
    授权（CLI/ADMIN/PRODUCT_WRITE）与目标约束（guard + 锁内
    ``MAINTENANCE_READ_ONLY`` 复核）由本服务的执行纪律负责，运行模式始终不
    改变。锁内执行期间任何写都持有调用方注入的全局跨进程写锁；本服务**不调用
    普通 ``ProductApplyExecutor``**（只复用其 UoW/intent/Repository 合同与等价
    校验序列）。
    """

    __slots__ = (
        "_evidence_repository",
        "_journal_repository",
        "_intent_repository",
        "_product_apply_intent_repository",
        "_revision_metadata_repository",
        "_audit_event_repository",
        "_snapshot_repository",
        "_media_blob_repository",
        "_sku_registry",
        "_unit_of_work",
        "_target_guard",
        "_bootstrapper",
        "_write_lock",
        "_system_state_repository",
        "_precondition_checker",
        "_clock",
        "_gallery_repository",
        "_hero_seed_required",
        "_revision_adapter",
    )

    def __init__(
        self,
        *,
        evidence_repository: MigrationEvidenceRepository,
        journal_repository: MutationJournalRepository,
        intent_repository: MutationIntentRepository,
        product_apply_intent_repository: ProductApplyIntentRepository,
        revision_metadata_repository: RevisionMetadataRepository,
        audit_event_repository: AuditEventRepository,
        snapshot_repository: RevisionSnapshotRepository,
        media_blob_repository: MediaBlobRepository,
        sku_registry: SkuRegistryPort,
        unit_of_work: ProductApplyUnitOfWork,
        target_guard: MigrationTargetGuard,
        bootstrapper: MigrationTargetBootstrapper,
        write_lock: MutationWriteLock,
        system_state_repository: SystemStateRepository,
        precondition_checker: ProductApplyPreconditionChecker,
        clock: MutationClock | None = None,
        gallery_repository: Any | None = None,
        hero_seed_required: bool = False,
    ) -> None:
        self._require(evidence_repository, MigrationEvidenceRepository, "evidence_repository")
        self._require(journal_repository, MutationJournalRepository, "journal_repository")
        self._require(intent_repository, MutationIntentRepository, "intent_repository")
        self._require(product_apply_intent_repository, ProductApplyIntentRepository, "product_apply_intent_repository")
        self._require(revision_metadata_repository, RevisionMetadataRepository, "revision_metadata_repository")
        self._require(audit_event_repository, AuditEventRepository, "audit_event_repository")
        self._require(snapshot_repository, RevisionSnapshotRepository, "snapshot_repository")
        self._require(media_blob_repository, MediaBlobRepository, "media_blob_repository")
        self._require(sku_registry, SkuRegistryPort, "sku_registry")
        self._require(unit_of_work, ProductApplyUnitOfWork, "unit_of_work")
        self._require(target_guard, MigrationTargetGuard, "target_guard")
        self._require(bootstrapper, MigrationTargetBootstrapper, "bootstrapper")
        self._require(write_lock, MutationWriteLock, "write_lock")
        self._require(system_state_repository, SystemStateRepository, "system_state_repository")
        # ProductApplyPreconditionChecker 是必选依赖：逐商品首次 Apply 无条件调用。
        self._require(precondition_checker, ProductApplyPreconditionChecker, "precondition_checker")
        # S7-04f Gallery seed 为可选注入：提供 ProductGalleryRepository 时逐商品
        # 在 Product Apply 完成后登记全部计划媒体素材（mapping media_metadata +
        # 源 basename）；缺省（None）保持既有无 Gallery 语义（迁移仍写 Blob/Revision）。
        if gallery_repository is not None and not isinstance(
            gallery_repository, ProductGalleryRepository
        ):
            raise InvalidArgumentError(
                "service requires a gallery repository dependency",
                details={"field": "gallery_repository", "reason": REASON_INVALID_TYPE},
            )
        # S7-04k 初始主图 seed 为**执行器显式合同**（严格 bool，默认 False 保持测试/
        # 旧可选服务零行为变化；默认 maintenance composition 显式开启）：开启时逐
        # 商品从确定性计划构造 ``InitialHeroVersionIntent`` 并经既有 Product Apply
        # UoW 原子提交为 READY Hero Version（与 intent/journal/SKU/Revision/Audit
        # 同一事务），且必须落在提供 Hero intent 读取面的仓储上（对账/重放要读回
        # 持久 intent；fail-closed，防止 intent 被静默丢弃）。
        if type(hero_seed_required) is not bool:
            raise InvalidArgumentError(
                "hero_seed_required must be a strict bool",
                details={"field": "hero_seed_required", "reason": REASON_INVALID_TYPE},
            )
        if hero_seed_required and not isinstance(
            product_apply_intent_repository, ProductApplyHeroIntentRepository
        ):
            raise InvalidArgumentError(
                "a hero-seeded migration requires a hero-capable product apply"
                " intent repository",
                details={"field": "hero_seed_required",
                         "reason": R_HERO_INTENT_REPOSITORY_REQUIRED},
            )
        self._evidence_repository = evidence_repository
        self._journal_repository = journal_repository
        self._intent_repository = intent_repository
        self._product_apply_intent_repository = product_apply_intent_repository
        self._revision_metadata_repository = revision_metadata_repository
        self._audit_event_repository = audit_event_repository
        self._snapshot_repository = snapshot_repository
        self._media_blob_repository = media_blob_repository
        self._sku_registry = sku_registry
        self._unit_of_work = unit_of_work
        self._target_guard = target_guard
        self._bootstrapper = bootstrapper
        self._write_lock = write_lock
        self._system_state_repository = system_state_repository
        self._precondition_checker = precondition_checker
        self._clock = clock
        self._gallery_repository = gallery_repository
        self._hero_seed_required = hero_seed_required
        self._revision_adapter = ProductCoreRevisionAdapter(snapshot_repository)

    @staticmethod
    def _require(value: object, protocol: type[Any], field: str) -> None:
        if not isinstance(value, protocol):
            raise InvalidArgumentError(
                f"service requires a {field} dependency",
                details={"field": field, "reason": REASON_INVALID_TYPE},
            )

    # ------------------------------------------------------------ 时钟

    def _clock_now(self) -> datetime:
        if self._clock is None:
            return utc_now()
        try:
            value = self._clock.now()
        except Exception as exc:
            raise InvalidStateError(
                "the migration clock failed",
                details={"reason": "clock_failure"},
            ) from exc
        if not isinstance(value, datetime):
            raise InvalidStateError(
                "the migration clock must return a datetime",
                details={"reason": "clock_invalid_type"},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise InvalidStateError(
                "the migration clock must return a timezone-aware datetime",
                details={"reason": "clock_naive"},
            )
        return value

    # ------------------------------------------------------------ execute

    def execute(self, request: OfflineMigrationRequest) -> MigrationApplyResult:
        """执行一次离线迁移请求（详见模块 docstring）。

        校验请求/清单/全量转换（blocked → 稳定结果，目标零写）→ 写前只读 guard
        →（新空时引导布局/schema）→ 全局写锁内复核目标 + ``MAINTENANCE_READ_ONLY``
        → run evidence（先于媒体/Mutation）→ 逐商品媒体/Apply/证据 → 整树复核 →
        run 终态。
        """
        if not isinstance(request, OfflineMigrationRequest):
            raise InvalidArgumentError(
                "request must be an OfflineMigrationRequest",
                details={"field": "request", "reason": REASON_INVALID_TYPE},
            )
        self._require_authorization(request)
        report = self._run_inventory_request(request)
        outcomes = self._convert_all(request, report)
        blocked = tuple(
            BlockedProductSummary(product_key=outcome.product_key, issues=tuple(outcome.report.issues))
            for outcome in outcomes
            if outcome.report.status is not ConversionStatus.READY
        )
        if blocked:
            return MigrationApplyResult(
                status=MigrationApplyStatus.BLOCKED,
                product_count=len(outcomes),
                blocked_products=blocked,
            )
        planned = tuple(
            self._plan_ready(request, outcome, report)
            for outcome in outcomes
            if outcome.report.status is ConversionStatus.READY
        )
        run, fresh_items, expectation = self._build_expectation(request, report, planned)
        # 写前只读 guard：区分新空目标 / 同一 run 续跑（写许可证明；冲突即拒）。
        preflight = self._target_guard.inspect(expectation)
        if preflight.verdict is TargetVerdict.NEW_EMPTY:
            self._bootstrapper.ensure_initialized()
        with self._write_lock as acquired:
            self._lock_wait_seconds(acquired)
            inspection = self._target_guard.inspect(expectation)
            return self._execute_locked(
                request, report, planned, run, fresh_items, inspection
            )

    def _execute_locked(
        self,
        request: OfflineMigrationRequest,
        report: MigrationReport,
        planned: tuple[_PlannedApply, ...],
        run: MigrationRunIntent,
        fresh_items: tuple[MigrationProductEvidence, ...],
        inspection: TargetInspection,
    ) -> MigrationApplyResult:
        self._require_maintenance_read_only()
        if inspection.verdict is TargetVerdict.NEW_EMPTY:
            stored_run, stored_items = self._evidence_repository.create_run(run, fresh_items)
        else:
            stored_run, stored_items = inspection.run, inspection.items
            if stored_run.status is MigrationRunStatus.COMPLETED:
                # 已 completed run 重放：先对每个商品执行**完整只读对账**，再返回
                # already_migrated；损坏/缺失绝不返回 already_migrated（重放零写）。
                self._replay_completed_run(request, planned, stored_items)
                return MigrationApplyResult(
                    status=MigrationApplyStatus.ALREADY_MIGRATED,
                    run_id=stored_run.run_id,
                    product_count=stored_run.product_count,
                    completed_products=stored_run.product_count,
                )
            if stored_run.status is MigrationRunStatus.NEEDS_REVIEW:
                return MigrationApplyResult(
                    status=MigrationApplyStatus.NEEDS_REVIEW,
                    run_id=stored_run.run_id,
                    product_count=stored_run.product_count,
                    completed_products=self._completed_count(stored_items),
                    needs_review_reason=stored_run.needs_review_reason,
                )
        try:
            self._process_items(request, report, planned, stored_run, stored_items)
        except _PendingRecoveryRequired:
            return MigrationApplyResult(
                status=MigrationApplyStatus.PENDING_RECOVERY_REQUIRED,
                run_id=stored_run.run_id,
                product_count=stored_run.product_count,
                completed_products=self._completed_count(
                    self._evidence_repository.list_items(stored_run.run_id)
                ),
            )
        stored_items = self._evidence_repository.list_items(stored_run.run_id)
        completed = self._completed_count(stored_items)
        if completed == stored_run.product_count:
            if not self._rescan_source_matches(report):
                review = self._evidence_repository.mark_run_needs_review(
                    stored_run.run_id, reason=RUN_REASON_SOURCE_DRIFT, at=self._clock_now()
                )
                return MigrationApplyResult(
                    status=MigrationApplyStatus.NEEDS_REVIEW,
                    run_id=review.run_id,
                    product_count=review.product_count,
                    completed_products=completed,
                    needs_review_reason=review.needs_review_reason,
                )
            completed_run = self._evidence_repository.mark_run_completed(
                stored_run.run_id, completed_at=self._clock_now()
            )
            return MigrationApplyResult(
                status=MigrationApplyStatus.COMPLETED,
                run_id=completed_run.run_id,
                product_count=completed_run.product_count,
                completed_products=completed,
            )
        # 存在 needs_review 的 item：run 只能受控 needs_review，不得伪造 completed。
        review = self._evidence_repository.mark_run_needs_review(
            stored_run.run_id, reason=RUN_REASON_ITEM_NEEDS_REVIEW, at=self._clock_now()
        )
        return MigrationApplyResult(
            status=MigrationApplyStatus.NEEDS_REVIEW,
            run_id=review.run_id,
            product_count=review.product_count,
            completed_products=completed,
            needs_review_reason=review.needs_review_reason,
        )

    # ------------------------------------------------------------ 请求/清单/转换

    def _require_authorization(self, request: OfflineMigrationRequest) -> None:
        context = request.context
        if request.mode is not MigrationRunMode.APPLY:
            _raise_invalid(field="mode", reason=R_MODE_NOT_APPLY)
        if context.source is not Source.CLI:
            raise PermissionDeniedError(
                "offline product migration requires the cli source",
                details={"reason": R_SOURCE_REQUIRED},
            )
        if not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError(
                "offline product migration requires the admin capability",
                details={"reason": R_ADMIN_REQUIRED},
            )
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "offline product migration requires the product.write capability",
                details={"reason": R_PRODUCT_WRITE_REQUIRED},
            )

    @staticmethod
    def _run_inventory_request(request: OfflineMigrationRequest) -> MigrationReport:
        """只读盘点（APPLY 允许只读盘点非空目标）；不 READY/有 root issue 即拒。"""
        report = source_inventory.run_inventory(
            MigrationRequest(
                source_products_root=request.source_products_root,
                target_data_root=request.target_data_root,
                mode=request.mode,
            )
        )
        if report.root_issues:
            raise InvalidStateError(
                "the source tree carries root issues; offline migration is not possible",
                details={"reason": R_ROOT_ISSUES},
            )
        ready_count = sum(
            1
            for record in report.products
            if record.status is ProductMigrationStatus.READY and record.snapshot is not None
        )
        if ready_count < 1:
            raise InvalidArgumentError(
                "offline migration requires at least one ready source product",
                details={"reason": R_EMPTY_INVENTORY},
            )
        if ready_count != len(report.products):
            raise InvalidStateError(
                "offline migration requires every source product to be ready",
                details={"reason": R_BLOCKED_INVENTORY},
            )
        return report

    def _convert_all(
        self, request: OfflineMigrationRequest, report: MigrationReport
    ) -> tuple[_ConversionOutcome, ...]:
        """在内存全量转换全部 READY 商品（零目标写）；产物按 product_key 升序。

        先在整树层面对声明作用域做并集校验（field/supplementary 规则的
        ``legacy_key`` 与 ``media_metadata`` 的 SHA 必须先落在全部 READY snapshot
        的属性键/媒体 SHA 并集内；任何全树外声明 → 稳定 fail-closed，不因逐商品
        筛选静默消失），再按每个 snapshot 实际存在的 attributes legacy_key 与
        媒体 SHA 确定性收敛 ``ConversionRequest``（顺序确定；逐商品转换既有的
        未知规则/媒体 blocked 语义不变）。
        """
        ready_by_key: dict[str, SourceProductSnapshot] = {}
        for record in report.products:
            if record.status is ProductMigrationStatus.READY and record.snapshot is not None:
                ready_by_key[record.product_key or record.source_dir] = record.snapshot
        actual_keys = tuple(sorted(ready_by_key))
        if tuple(request.product_keys) != actual_keys:
            raise InvalidArgumentError(
                "the requested product_keys must exactly match the ready source products",
                details={"field": "product_keys", "reason": R_PRODUCT_SET_MISMATCH},
            )
        _require_tree_scoped_declarations(request, ready_by_key)
        outcomes: list[_ConversionOutcome] = []
        for key in actual_keys:
            snapshot = ready_by_key[key]
            conversion_request = ConversionRequest(
                snapshot=snapshot,
                **_conversion_config_for_snapshot(request, snapshot),
            )
            outcomes.append(
                _ConversionOutcome(
                    product_key=key,
                    source_snapshot=snapshot,
                    report=convert_product(conversion_request),
                )
            )
        return tuple(outcomes)

    def _plan_ready(
        self,
        request: OfflineMigrationRequest,
        outcome: _ConversionOutcome,
        report: MigrationReport,
    ) -> _PlannedApply:
        """把 READY outcome 展开为计划（身份/指纹/Revision snapshot/artifact；
        Gallery seed 接线时做计划期媒体 metadata 完整性校验，见 docstring）。"""
        del report
        key = outcome.product_key
        result = outcome.report
        if result.status is not ConversionStatus.READY:
            raise InvalidStateError(
                "plan_ready requires a ready conversion report",
                details={"reason": R_INTERNAL_INVARIANT},
            )
        assert result.product is not None and result.media_plan is not None
        assert result.sku_request is not None
        source_snapshot = outcome.source_snapshot
        conversion_sha = product_conversion_sha256(
            product_key=key,
            revision=self._revision_adapter.make_snapshot(result.product, "placeholder"),
            media_plan=result.media_plan,
            sku_request=result.sku_request,
        )
        mutation_id = derive_apply_mutation_id(
            product_key=key, source_sha256=source_snapshot.source_sha256, conversion_sha256=conversion_sha
        )
        revision_id = derive_apply_revision_id(
            product_key=key, source_sha256=source_snapshot.source_sha256, conversion_sha256=conversion_sha
        )
        idempotency_key = derive_apply_idempotency_key(
            product_key=key, source_sha256=source_snapshot.source_sha256, conversion_sha256=conversion_sha
        )
        revision = self._revision_adapter.make_snapshot(result.product, revision_id)
        artifact = self._snapshot_repository.plan(revision)
        if self._gallery_repository is not None:
            # S7-04f Gallery seed 接线时：任一计划媒体缺完整 mapping 事实（未知
            # metadata / decode_failed / 缺格式或尺寸 / 源条目大小为 0）必须在任何
            # 目标写之前整体 fail-closed（确定性；构造产物不持久，created_at 仅作
            # 校验锚，正式登记以 item evidence 持久时间为锚）。
            build_gallery_seed_assets(
                product_key=key,
                media_plan=result.media_plan,
                source_snapshot=source_snapshot,
                media_metadata=request.media_metadata,
                created_by=request.context.actor,
                created_at=self._clock_now(),
            )
        hero_intent: InitialHeroVersionIntent | None = None
        if self._hero_seed_required:
            # S7-04k 初始主图 seed 执行器：逐商品从确定性计划构造 intent
            # （每个活动 Variant 恰一条 hero 绑定：显式唯一主图，或 hero 为空时
            # 确定性回退到有序首张 detail；无任何图片/多主图/计划缺绑定在这里、
            # **任何目标写前**稳定 fail-closed，不猜测、不选择、不跳过）。
            # 计划期纯内存构造零持久化；正式 intent 行与 READY 版本由既有
            # Product Apply UoW 同一事务提交。
            hero_intent = build_initial_hero_version_intent(
                product_key=key,
                product=result.product,
                media_plan=result.media_plan,
                source_sha256=source_snapshot.source_sha256,
                conversion_sha256=conversion_sha,
            )
        return _PlannedApply(
            product_key=key,
            source_sha256=source_snapshot.source_sha256,
            conversion_sha256=conversion_sha,
            outcome=result,
            source_snapshot=source_snapshot,
            product=result.product,
            revision_snapshot=revision,
            artifact=artifact,
            sku_request=result.sku_request,
            mutation_id=mutation_id,
            revision_id=revision_id,
            idempotency_key=idempotency_key,
            initial_hero_version_intent=hero_intent,
        )

    def _build_expectation(
        self,
        request: OfflineMigrationRequest,
        report: MigrationReport,
        planned: tuple[_PlannedApply, ...],
    ) -> tuple[MigrationRunIntent, tuple[MigrationProductEvidence, ...], TargetExpectation]:
        """run/items/期望：身份全由指纹派生（时间仅作显式证据时钟字段）。

        S7-04k：逐商品期望初始主图版本（``ExpectedInitialHeroVersion``）与
        ``hero_seed_required`` 只表达**当前执行器**的 seed 合同，不进入
        run_id/items/业务指纹（guard 按显式字段决定 MATCHING_RUN 的 Hero 三表
        语义，绝不按表内容猜测）。
        """
        created_at = self._clock_now()
        inv_sha = source_inventory_sha256(report)
        facts_sha = source_facts_sha256(report)
        plan_sha = conversion_plan_sha256(
            [(plan.product_key, plan.conversion_sha256) for plan in planned]
        )
        run_id = derive_migration_run_id(
            source_inventory_sha256=inv_sha,
            source_facts_sha256=facts_sha,
            conversion_plan_sha256=plan_sha,
        )
        run = MigrationRunIntent(
            run_id=run_id,
            source_inventory_sha256=inv_sha,
            source_facts_sha256=facts_sha,
            conversion_plan_sha256=plan_sha,
            product_count=len(planned),
            created_at=created_at,
        )
        items: list[MigrationProductEvidence] = []
        products: list[ExpectedProductApply] = []
        for plan in planned:
            items.append(
                MigrationProductEvidence(
                    run_id=run_id,
                    product_key=plan.product_key,
                    source_sha256=plan.source_sha256,
                    conversion_sha256=plan.conversion_sha256,
                    mutation_id=plan.mutation_id,
                    revision_id=plan.revision_id,
                    created_at=created_at,
                )
            )
            assert plan.outcome.media_plan is not None
            manifest_shas = tuple(
                sorted({asset.sha256 for asset in plan.outcome.media_plan.assets})
            )
            hero_intent = plan.initial_hero_version_intent
            expected_hero: ExpectedInitialHeroVersion | None = None
            if hero_intent is not None:
                # S7-04k：逐商品期望初始主图版本（READY 记录 + 创建者；bindings 按
                # Product 遍历顺序 = intent 顺序）。created_by = 本次 run 请求 actor
                # （UoW 从持久 MutationIntent.actor 派生，guard 用它核对版本行）。
                expected_hero = ExpectedInitialHeroVersion(
                    hero_version_id=hero_intent.hero_version_id,
                    version_name=hero_intent.version_name,
                    created_by=request.context.actor,
                    bindings=tuple(
                        (binding.variant_id, binding.sha256)
                        for binding in hero_intent.bindings
                    ),
                )
            products.append(
                ExpectedProductApply(
                    product_key=plan.product_key,
                    product_id=plan.product.product_id,
                    product_type_key=plan.product.product_type_key,
                    mutation_id=plan.mutation_id,
                    revision_id=plan.revision_id,
                    source_sha256=plan.source_sha256,
                    conversion_sha256=plan.conversion_sha256,
                    payload_ref=plan.artifact.payload_ref,
                    product_sha256=plan.revision_snapshot.product_sha256,
                    media_manifest_sha256=plan.revision_snapshot.media_manifest_sha256,
                    sku_category_code=plan.sku_request.category_code,
                    media_blob_sha256=manifest_shas,
                    initial_hero_version=expected_hero,
                )
            )
        expectation = TargetExpectation(
            run=run,
            target_data_root=report.target_data_root,
            items=tuple(items),
            products=tuple(products),
            # S7-04i：显式目标归属合同——本执行器是否注入 Gallery seed 依赖。
            # 不进入 run_id/evidence/业务指纹，guard 按它决定 MATCHING_RUN 的
            # 媒体三表语义（不得按目标表是否为空猜测）。
            gallery_seed_required=self._gallery_repository is not None,
            # S7-04k：显式目标归属合同——本执行器是否开启初始主图 seed。不进入
            # run_id/evidence/业务指纹，guard 按它决定 MATCHING_RUN 的 Hero 三表
            # 语义（true：允许并精确验证本 run 派生行；false：三表全空）。
            hero_seed_required=self._hero_seed_required,
        )
        return run, tuple(items), expectation

    # ------------------------------------------------------------ 锁内主流程

    def _require_maintenance_read_only(self) -> None:
        """锁内复核目标运行模式：必须仍为 MAINTENANCE_READ_ONLY（不改变模式、
        不扩展 allowlist、不调用普通 Product Apply 门禁）。"""
        try:
            state = self._system_state_repository.get()
        except Exception as exc:
            raise InvalidStateError(
                "the target system state could not be read",
                details={"reason": "system_state_unreadable"},
            ) from exc
        if state.mode is not SystemRuntimeMode.MAINTENANCE_READ_ONLY:
            raise PermissionDeniedError(
                "offline migration requires the target to remain in maintenance"
                " read-only mode",
                details={"reason": R_TARGET_NOT_MAINTENANCE_DETAIL},
            )

    def _process_items(
        self,
        request: OfflineMigrationRequest,
        report: MigrationReport,
        planned: tuple[_PlannedApply, ...],
        run: MigrationRunIntent,
        items: tuple[MigrationProductEvidence, ...],
    ) -> None:
        plans_by_key = {plan.product_key: plan for plan in planned}
        for item in items:
            plan = plans_by_key[item.product_key]
            if item.status is MigrationRunStatus.COMPLETED:
                self._verify_completed_item(request, plan, item)
                continue
            if item.status is MigrationRunStatus.NEEDS_REVIEW:
                continue
            journal = self._journal_repository.get(item.mutation_id)
            if journal is None:
                self._apply_live_product(request, report, plan, item)
            elif journal.status is MutationStatus.COMPLETED:
                self._reconcile_completed_journal(request, plan, item)
            elif journal.status is MutationStatus.NEEDS_REVIEW:
                self._evidence_repository.mark_item_needs_review(
                    run.run_id, plan.product_key, reason=ITEM_REASON_JOURNAL_NEEDS_REVIEW, at=self._clock_now()
                )
            else:
                raise _PendingRecoveryRequired()

    def _apply_live_product(
        self,
        request: OfflineMigrationRequest,
        report: MigrationReport,
        plan: _PlannedApply,
        item: MigrationProductEvidence,
    ) -> None:
        """新商品 Apply：复核 → 媒体 Blob（先于 pending）→ 原子链 → 复核 →
        item evidence。受控失败标 item needs_review；存储级异常上抛（崩溃语义，
        留给后续续跑/恢复收敛）。"""
        try:
            self._read_payload_and_put_blobs(report, plan)
        except _ProductReview as review:
            self._mark_item_review(item, plan, review.reason)
            return
        try:
            self._apply_product_chain(request, plan)
            self._recheck_source_product(report, plan)
            self._seed_product_gallery(request, plan, item)
        except _ProductReview as review:
            self._mark_item_review(item, plan, review.reason)
            return
        except _ReviewableApplyFailure as failure:
            self._mark_item_review(item, plan, failure.reason)
            return
        allocation = self._require_allocation(plan)
        evidence = self._evidence_repository.mark_item_completed(
            item.run_id,
            plan.product_key,
            product_number=allocation.product_number,
            product_sha256=plan.revision_snapshot.product_sha256,
            media_manifest_sha256=plan.revision_snapshot.media_manifest_sha256,
            sku_allocation_sha256=sku_allocation_sha256(allocation),
            completed_at=self._clock_now(),
        )
        if evidence.status is not MigrationRunStatus.COMPLETED:
            raise InvalidStateError(
                "mark_item_completed must produce completed product evidence",
                details={"reason": R_INTERNAL_INVARIANT},
            )

    def _read_payload_and_put_blobs(self, report: MigrationReport, plan: _PlannedApply) -> None:
        """fd 锚定读取源 payload 并把全部媒体 Blob 先于 pending mutation 写入。

        每个媒体必须按 ``MediaConversionPlan`` asset 的 ``relative_path`` 在
        payload 中**精确匹配**并逐项核对路径/大小/内容 sha 后再 put（见
        ``resolve_payload_media_content``）；绝不按 sha256 随意取同内容文件。
        """
        expected = plan.source_snapshot
        if expected is None:
            raise _ProductReview(ITEM_REASON_SOURCE_DRIFT)
        payload = self._read_payload_verified(report.source_products_root, expected)
        assert plan.outcome.media_plan is not None
        for asset in plan.outcome.media_plan.assets:
            try:
                content = resolve_payload_media_content(payload, asset)
            except InvalidStateError:
                # 计划路径缺失/错位或内容不一致 → 源漂移受控 review。
                raise _ProductReview(ITEM_REASON_SOURCE_DRIFT) from None
            stored = self._media_blob_repository.put(content)
            if stored != asset.sha256:
                # 存储违反 content-addressed 保证（不应发生）：fail-closed 上抛。
                raise ConfigurationError(
                    "media blob repository violated the content-addressed guarantee",
                    details={"reason": "blob_hash_mismatch"},
                )

    def _read_payload_verified(self, source_root: str, expected: SourceProductSnapshot):
        """读取 payload；源复核漂移 → 受控 source_drift review。"""
        try:
            return read_product_payload(source_root, expected)
        except InvalidStateError:
            raise _ProductReview(ITEM_REASON_SOURCE_DRIFT) from None

    def _recheck_source_product(self, report: MigrationReport, plan: _PlannedApply) -> None:
        """Product Apply 成功后再次复核源商品快照（读取前/后复核 + 内容一致性）。"""
        expected = plan.source_snapshot
        if expected is not None:
            self._read_payload_verified(report.source_products_root, expected)

    def _seed_product_gallery(
        self,
        request: OfflineMigrationRequest,
        plan: _PlannedApply,
        item: MigrationProductEvidence,
    ) -> None:
        """Product Apply 完成后、item evidence 完成前，确定性登记本商品全部计划
        媒体的 Product Gallery 素材（S7-04f gallery seed）。

        - 素材事实 = mapping ``media_metadata`` + 源 basename（``MediaConversionPlan``
          assets 稳定顺序首个相对路径末段；缺失 metadata 已在计划期零写
          fail-closed）。同一 sha256 多相对路径按 sha256 确定性去重（每个 sha256
          只登记一条，避免同 (product_key, sha256) basename 漂移被误报
          gallery_conflict）；经注入 ``ProductGalleryRepository.register`` 的
          canonical 幂等/冲突校验登记（media_asset_facts + product_gallery_assets
          两表；不写 media_mutations/审计，不绕过冲突校验）。
        - ``created_by`` = 请求 actor；``created_at`` = 既有 item evidence 的持久
          ``created_at``（同 run 重试/续跑构造一致 → register canonical 幂等收敛）。
        - register 冲突（同 (product_key, sha256) 既有行事实漂移）→ 受控
          ``_ReviewableApplyFailure``（ITEM_REASON_GALLERY_CONFLICT）；存储级/
          契约级异常原样上抛（崩溃语义，续跑经对账路径收敛）。
        """
        if self._gallery_repository is None:
            return
        assert plan.outcome.media_plan is not None
        if not plan.outcome.media_plan.assets:
            return
        created_at = item.created_at
        if not isinstance(created_at, datetime):
            raise InvalidStateError(
                "product evidence must carry a created_at for the gallery seed",
                details={"reason": R_INTERNAL_INVARIANT},
            )
        assets = build_gallery_seed_assets(
            product_key=plan.product_key,
            media_plan=plan.outcome.media_plan,
            source_snapshot=plan.source_snapshot,
            media_metadata=request.media_metadata,
            created_by=request.context.actor,
            created_at=created_at,
        )
        for asset in assets:
            try:
                stored = self._gallery_repository.register(asset)
            except ConflictError:
                # 既有 (product_key, sha256) 行事实漂移：确定性冲突 → 受控 needs_review。
                raise _ReviewableApplyFailure(ITEM_REASON_GALLERY_CONFLICT) from None
            if not isinstance(stored, ProductGalleryAsset) or stored != asset:
                raise InvalidStateError(
                    "the gallery repository did not confirm the seeded asset",
                    details={"reason": "gallery_register_mismatch"},
                )

    def _product_context(self, request: OfflineMigrationRequest, plan: _PlannedApply) -> ExecutionContext:
        """逐商品 ExecutionContext（继承 actor/source/capabilities/request_id；
        idempotency_key 确定性派生；product.apply 只发生在本服务锁内）。"""
        base = request.context
        return ExecutionContext(
            actor=base.actor,
            source=base.source,
            capabilities=base.capabilities,
            request_id=base.request_id,
            idempotency_key=plan.idempotency_key,
            triggered_by=base.triggered_by,
        )

    def _build_apply_request(
        self, request: OfflineMigrationRequest, plan: _PlannedApply
    ) -> ProductApplyRequest:
        """由当前计划构造已交叉校验的 ProductApplyRequest（live apply 与只读对账
        共用同一构造，保证 expected intent 完全一致）。

        S7-04k：hero_seed_required 执行器的计划携带 ``initial_hero_version_intent``，
        经既有 ``ProductApplyRequest`` 交叉校验（product_key 一致、bindings 恰好覆盖
        全量活动 Variant）后透传——Hero intent 由既有 Product Apply UoW 与
        intent/journal/SKU/Revision/Audit 同一事务持久化，不引入第二套状态机。
        """
        hero_intent = plan.initial_hero_version_intent
        if hero_intent is None:
            return ProductApplyRequest(
                mutation_id=plan.mutation_id,
                context=self._product_context(request, plan),
                product=plan.product,
                snapshot=plan.revision_snapshot,
                sku_request=plan.sku_request,
                change_reason=_CHANGE_REASON,
            )
        return ProductApplyRequest(
            mutation_id=plan.mutation_id,
            context=self._product_context(request, plan),
            product=plan.product,
            snapshot=plan.revision_snapshot,
            sku_request=plan.sku_request,
            change_reason=_CHANGE_REASON,
            initial_hero_version_intent=hero_intent,
        )

    def _apply_product_chain(self, request: OfflineMigrationRequest, plan: _PlannedApply) -> None:
        """与普通 Product Apply 等价的确定性提交链（latest/precondition/idempotency/
        intent-journal-plan 校验；plan → create_product_pending → stage exact →
        promote → 同事务 finalize_product_success）。

        ``ProductApplyPreconditionChecker.check`` 对每个商品的首次 Apply **无条件**
        调用；拒绝按确定性业务冲突映射为受控 needs_review（不绕过、不吞掉）。
        """
        expected = plan.source_snapshot
        if expected is None:
            raise _ProductReview(ITEM_REASON_SOURCE_DRIFT)
        apply_request = self._build_apply_request(request, plan)
        intent = apply_request.to_intent()
        existing = self._journal_repository.get(plan.mutation_id)
        if existing is not None:
            # 锁内 guard 已确认无此 mutation；此处出现说明证据与 DB 冲突（损坏/篡改）。
            raise ConflictError(
                "this mutation already has a journal record",
                details={"reason": "duplicate_mutation_id"},
            )
        if intent.context.idempotency_key is not None:
            other = self._journal_repository.get_by_idempotency_key(intent.context.idempotency_key)
            if other is not None:
                raise _ReviewableApplyFailure(ITEM_REASON_APPLY_CONFLICT)
        latest = self._revision_metadata_repository.latest(plan.product_key)
        if latest is not None:
            raise _ReviewableApplyFailure(ITEM_REASON_APPLY_CONFLICT)
        try:
            # 业务前置检查：无条件调用（首个 Revision 时 latest=None）。
            self._precondition_checker.check(apply_request, latest)
            self._commit_product_apply(plan, intent)
        except (_ReviewableApplyFailure, _ProductReview):
            raise
        except (ConflictError, IdempotencyConflictError, NotFoundError, InvalidArgumentError, ValidationFailedError, InvalidStateError):
            # 确定性目标冲突（含前置拒绝、外部先行分配/既有修订）→ 受控 needs_review；
            # 存储/配置级错误（ConfigurationError/CommerceOpsError）不在此列。
            raise _ReviewableApplyFailure(ITEM_REASON_APPLY_CONFLICT) from None

    def _commit_product_apply(self, plan: _PlannedApply, intent: Any) -> None:
        """create_pending → stage exact → promote → 同事务 finalize（专用原子链）。

        S7-04k：计划携带 ``initial_hero_version_intent``（hero_seed_required 执行器）
        时把它传给 ``create_product_pending``——与 Mutation intent / SKU intent 同
        一 pending 事务持久化（finalize 在同一事务内提交 READY Hero Version +
        全部绑定）；None 时保持既有调用形状（未扩展 Hero 面的实现兼容）。
        """
        created_at = self._clock_now()
        journal = MutationJournalRecord(
            mutation_id=plan.mutation_id,
            operation=PRODUCT_APPLY_OPERATION,
            status=MutationStatus.PENDING,
            idempotency_key=intent.context.idempotency_key,
            payload_ref=plan.artifact.payload_ref,
            created_at=created_at,
        )
        hero_intent = plan.initial_hero_version_intent
        if hero_intent is None:
            pending = self._unit_of_work.create_product_pending(
                intent, journal, plan.artifact, plan.sku_request
            )
        else:
            pending = self._unit_of_work.create_product_pending(
                intent, journal, plan.artifact, plan.sku_request,
                hero_intent=hero_intent,
            )
        if pending != journal:
            raise InvalidStateError(
                "create_product_pending must return the persisted pending journal unchanged",
                details={"reason": "invalid_pending_result"},
            )
        staged = self._snapshot_repository.stage(plan.revision_snapshot)
        if staged != plan.artifact:
            raise InvalidStateError(
                "the staged artifact must equal the planned artifact",
                details={"reason": "plan_stage_mismatch"},
            )
        self._snapshot_repository.promote(staged)
        metadata = self._build_metadata(intent, pending)
        audit_event = build_completion_audit_event(intent, pending)
        completed_at = self._clock_now()
        if completed_at < pending.created_at:
            raise InvalidStateError(
                "completed_at must not be earlier than created_at",
                details={"reason": "invalid_timeline"},
            )
        completed, allocation = self._unit_of_work.finalize_product_success(
            metadata, audit_event, completed_at
        )
        if completed.status is not MutationStatus.COMPLETED or completed.mutation_id != plan.mutation_id:
            raise InvalidStateError(
                "finalize_product_success must return a completed journal for this mutation",
                details={"reason": "invalid_completed_result"},
            )
        if not isinstance(allocation, SkuAllocationResult) or allocation.product_key != plan.product_key:
            raise InvalidStateError(
                "finalize_product_success must return the sku allocation of this product",
                details={"reason": "invalid_completed_result"},
            )
        self._require_allocation_matches_plan(allocation, plan)
        self._best_effort_discard(plan.artifact.payload_ref)

    @staticmethod
    def _build_metadata(intent: Any, journal: MutationJournalRecord) -> RevisionMetadata:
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

    @staticmethod
    def _allocation_plan_mismatch(allocation: SkuAllocationResult, plan: _PlannedApply) -> str | None:
        """分配结果与 ``plan.sku_request`` 的**精确逐字段**核对（返回首个不一致的
        受控 token；None = 完全一致）。

        覆盖：product_id / product_key / product_type_key / category_code /
        product_legacy_key；以及每个 variant 的 variant_id / variant_key /
        variant_legacy_key / 完整 basis（六个事实字段）与由**实际分配的
        product_number** 确定性派生的 internal_sku。时间字段（assigned_at）只
        验证结构自身（存在且 aware、批内一致由 DTO 保证），不作为计划输入。
        """
        request = plan.sku_request
        product_pairs = (
            ("product_id", allocation.product_id, request.product_id),
            ("product_key", allocation.product_key, request.product_key),
            ("product_type_key", allocation.product_type_key, request.product_type_key),
            ("category_code", allocation.category_code, request.category_code),
            ("product_legacy_key", allocation.product_legacy_key, request.product_legacy_key),
        )
        for field, actual, expected in product_pairs:
            if actual != expected:
                return field + "_mismatch"
        request_by_id = {variant.variant_id: variant for variant in request.variants}
        allocation_by_id = {assignment.variant_id: assignment for assignment in allocation.assignments}
        if len(request.variants) != len(allocation.assignments):
            return "variant_count_mismatch"
        basis_fields = ("style_key", "color", "size", "style_code", "color_code", "size_code")
        for variant in request.variants:
            assignment = allocation_by_id.get(variant.variant_id)
            if assignment is None:
                return "variant_missing"
            if assignment.variant_key != variant.variant_key:
                return "variant_key_mismatch"
            if assignment.variant_legacy_key != variant.variant_legacy_key:
                return "variant_legacy_mismatch"
            for field in basis_fields:
                if getattr(assignment.basis, field) != getattr(variant.basis, field):
                    return "basis_mismatch"
            expected_sku = build_internal_sku(
                category_code=allocation.category_code,
                product_number=allocation.product_number,
                basis=variant.basis,
            )
            if assignment.internal_sku != expected_sku:
                return "internal_sku_mismatch"
        del request_by_id
        return None

    @staticmethod
    def _require_allocation_matches_plan(allocation: SkuAllocationResult, plan: _PlannedApply) -> None:
        """live apply / 对账用：分配结果必须与计划 SKU 请求逐字段一致。"""
        mismatch = ProductV1MigrationApplyService._allocation_plan_mismatch(allocation, plan)
        if mismatch is not None:
            raise InvalidStateError(
                "the allocated sku result does not match the planned sku request",
                details={"reason": "allocation_plan_mismatch"},
            )

    def _require_allocation(self, plan: _PlannedApply) -> SkuAllocationResult:
        allocation = self._sku_registry.get_product_allocation(plan.product_key)
        if allocation is None:
            raise InvalidStateError(
                "a completed product apply must leave a persisted sku allocation",
                details={"reason": R_INTERNAL_INVARIANT},
            )
        return allocation

    def _best_effort_discard(self, payload_ref: str) -> None:
        try:
            self._snapshot_repository.discard_staged(payload_ref)
        except Exception:
            # 清理失败不回滚完成结果（与既有 executor 的 best-effort 语义一致）。
            return

    # ------------------------------------------------------------ 续跑对账

    def _reconcile_completed_journal(
        self, request: OfflineMigrationRequest, plan: _PlannedApply, item: MigrationProductEvidence
    ) -> None:
        """journal completed 而 item evidence pending：先构造当前 ProductApplyRequest
        /expected intent 并逐字段核对 stored immutable intent、journal（mutation_id /
        operation / idempotency_key / payload_ref）与 plan，再重建核对 Revision
        metadata / 权威 snapshot / SKU intent/Registry / 完成 Audit / 媒体 Blob 后
        补齐 evidence（不重复 promote/分配）。任何不一致：pending item 进入受控
        needs_review，绝不伪造 completed。"""
        try:
            self._run_completed_apply_checks(request, plan, item)
            self._seed_product_gallery(request, plan, item)
            allocation = self._require_allocation(plan)
            completed = self._evidence_repository.mark_item_completed(
                item.run_id,
                plan.product_key,
                product_number=allocation.product_number,
                product_sha256=plan.revision_snapshot.product_sha256,
                media_manifest_sha256=plan.revision_snapshot.media_manifest_sha256,
                sku_allocation_sha256=sku_allocation_sha256(allocation),
                completed_at=self._clock_now(),
            )
            if completed.status is not MigrationRunStatus.COMPLETED:
                raise InvalidStateError(
                    "reconcile must complete the product evidence",
                    details={"reason": R_INTERNAL_INVARIANT},
                )
            self._best_effort_discard(plan.artifact.payload_ref)
        except _VerifyMismatch:
            # 受控 needs_review：pending item 不允许伪造 completed。
            self._mark_item_review(item, plan, ITEM_REASON_EVIDENCE_MISMATCH)
        except _ReviewableApplyFailure as failure:
            # Gallery seed 冲突等确定性受控失败：pending item 不允许伪造 completed。
            self._mark_item_review(item, plan, failure.reason)

    def _mark_item_review(
        self, item: MigrationProductEvidence, plan: _PlannedApply, reason: str
    ) -> None:
        """受控地把逐商品证据标为 needs_review（只接受 pending item；终态不覆盖）。"""
        try:
            self._evidence_repository.mark_item_needs_review(
                item.run_id, plan.product_key, reason=reason, at=self._clock_now()
            )
        except InvalidStateError:
            # run 已在并发下终态：逐商品不可再转换；fail-closed 上抛（不静默）。
            raise

    # ------------------------------------------------------------ 只读对账（#3/#4/#5）

    def _run_completed_apply_checks(
        self,
        request: OfflineMigrationRequest,
        plan: _PlannedApply,
        item: MigrationProductEvidence,
    ) -> None:
        """一次已 completed Product Apply 的**完整只读对账**（journal / immutable
        intent / Revision metadata / 权威 snapshot / SKU intent / Registry /
        完成 Audit / evidence 哈希来源 / 媒体 Blob / 初始 Hero intent 全部核对）。

        第一步先构造当前 ``ProductApplyRequest`` 与 expected intent，并把 stored
        immutable intent 与 expected intent **逐字段**核对；随后等价执行普通
        ProductApplyExecutor 对 journal 的 mutation_id / operation /
        idempotency_key / payload_ref 与 plan（planned artifact）精确核对。
        S7-04k：计划携带 ``initial_hero_version_intent``（hero_seed_required 执行器）
        时对持久 Hero intent 与确定性计划做 canonical 精确核对（缺失/多余/不同一律
        mismatch；READY Version 与全部绑定的**行级**精确核对由 target guard 在
        MATCHING_RUN 对同一目标行完成——本服务经 guard 先于对账运行的只读检查后
        再补齐 evidence，两层共同构成 completed/pending 对账）。
        任何不一致抛内部 ``_VerifyMismatch``（由调用方按 item/run 状态转受控
        needs_review 或公开稳定 CommerceOpsError；本方法绝不外泄内部异常类型）。
        """

        def mismatch(reason: str) -> None:
            raise _VerifyMismatch(reason)

        journal = self._journal_repository.get(item.mutation_id)
        if journal is None:
            mismatch("journal_missing")
        if journal.status is not MutationStatus.COMPLETED:
            mismatch("journal_not_completed")
        apply_request = self._build_apply_request(request, plan)
        expected_intent = apply_request.to_intent()
        # ① stored immutable intent == expected intent（逐字段 dataclass 相等）。
        stored_intent = self._intent_repository.get(item.mutation_id)
        if stored_intent is None:
            mismatch("intent_missing")
        if stored_intent != expected_intent:
            mismatch("intent_mismatch")
        # ② journal ↔ intent ↔ plan 精确核对（等价普通 ProductApplyExecutor）。
        if journal.mutation_id != expected_intent.mutation_id:
            mismatch("journal_mutation_mismatch")
        if journal.operation != expected_intent.operation or expected_intent.operation != PRODUCT_APPLY_OPERATION:
            mismatch("journal_operation_mismatch")
        if journal.idempotency_key != expected_intent.context.idempotency_key:
            mismatch("journal_idempotency_mismatch")
        if journal.payload_ref is None:
            mismatch("journal_payload_missing")
        if journal.payload_ref != plan.artifact.payload_ref:
            mismatch("journal_payload_mismatch")
        # ③ Revision metadata 与确定性重建逐字段一致。
        stored_metadata = self._revision_metadata_repository.get(plan.revision_id)
        if stored_metadata != self._build_metadata(expected_intent, journal):
            mismatch("metadata_mismatch")
        # ④ 权威 Revision 快照与计划快照完全一致。
        authoritative = self._snapshot_repository.get(plan.product_key, plan.revision_id)
        if authoritative is None:
            mismatch("revision_missing")
        if authoritative != plan.revision_snapshot:
            mismatch("revision_content_mismatch")
        # ⑤ 持久 Product Apply SKU intent == plan.sku_request（canonical 精确）。
        stored_sku = self._product_apply_intent_repository.get(item.mutation_id)
        if stored_sku is None or encode_sku_allocation_request(stored_sku) != encode_sku_allocation_request(
            plan.sku_request
        ):
            mismatch("sku_intent_mismatch")
        # ⑤b 持久初始 Hero intent == 计划（S7-04k；hero_seed_required 执行器逐商品
        # 必带；canonical 精确）。缺失/多余/不同/损坏一律 mismatch（fail-closed，
        # 不猜测；目标行级 READY Version/绑定漂移由 target guard 在同一 run 的
        # MATCHING_RUN 只读检查拒绝，服务侧与 guard 构成 completed/pending 对账）。
        expected_hero = plan.initial_hero_version_intent
        if expected_hero is not None:
            repository = self._product_apply_intent_repository
            if not isinstance(repository, ProductApplyHeroIntentRepository):
                mismatch("hero_intent_repository_missing")
            try:
                stored_hero = repository.get_hero_intent(item.mutation_id)
            except ConfigurationError:
                raise  # 损坏/非 canonical 行：存储级错误保持崩溃语义（fail-closed）。
            if stored_hero is None:
                mismatch("hero_intent_missing")
            if encode_initial_hero_version_intent(stored_hero) != encode_initial_hero_version_intent(
                expected_hero
            ):
                mismatch("hero_intent_mismatch")
        # （未开启 seed 的执行器不核对：guard 在 hero_seed_required=False 时要求
        #  Hero 三表全空，MATCHING_RUN 已拒绝任何 Hero 行；此处行为与既有完全一致。）
        # ⑥ SKU Registry 分配结果与 plan.sku_request 逐字段精确核对（#4）。
        allocation: SkuAllocationResult | None = None
        try:
            allocation = self._require_allocation(plan)
        except InvalidStateError:
            mismatch("allocation_missing")
        if allocation is None:
            mismatch("allocation_missing")
        field_mismatch = self._allocation_plan_mismatch(allocation, plan)
        if field_mismatch is not None:
            mismatch(field_mismatch)
        # ⑦ 完成 Audit == 确定性重建（pending clone 保留 journal 时间锚）。
        pending_clone = MutationJournalRecord(
            mutation_id=journal.mutation_id,
            operation=journal.operation,
            status=MutationStatus.PENDING,
            idempotency_key=journal.idempotency_key,
            payload_ref=journal.payload_ref,
            created_at=journal.created_at,
        )
        expected_event = build_completion_audit_event(expected_intent, pending_clone)
        stored_event = self._audit_event_repository.get(expected_event.event_id)
        if stored_event != expected_event:
            mismatch("audit_mismatch")
        # ⑧ 全部 MediaConversionPlan blobs 存在且内容哈希有效（#5）。
        self._verify_media_blobs(plan)

    def _verify_media_blobs(self, plan: _PlannedApply) -> None:
        """只读：本商品 MediaConversionPlan 全部 asset blobs 必须存在且内容哈希有效。"""
        assert plan.outcome.media_plan is not None
        shas = sorted({asset.sha256 for asset in plan.outcome.media_plan.assets})
        for sha in shas:
            try:
                blob = self._media_blob_repository.get(sha)
            except CommerceOpsError:
                raise  # 存储级失败：保持崩溃语义
            if blob is None:
                raise _VerifyMismatch("media_blob_missing")
            if hashlib.sha256(blob).hexdigest() != sha:
                raise _VerifyMismatch("media_blob_corrupt")

    def _verify_completed_item(
        self, request: OfflineMigrationRequest, plan: _PlannedApply, item: MigrationProductEvidence
    ) -> None:
        """completed item 只读重放核对（含 already_migrated 重放）。

        与持久结果一致则零写通过；任何不一致（journal/intent/revision/SKU/audit/
        evidence/媒体 Blob）一律**公开 fail-closed 为稳定 CommerceOpsError**
        （reason ``completed_apply_inconsistent`` / ``evidence_inconsistent``），
        绝不泄漏内部 ``_ProductReview`` / ``_VerifyMismatch``。
        """
        try:
            self._run_completed_apply_checks(request, plan, item)
        except _VerifyMismatch as exc:
            raise InvalidStateError(
                "a completed product apply is inconsistent with its planned intent",
                details={"reason": "completed_apply_inconsistent"},
            ) from exc
        allocation = self._require_allocation(plan)
        expected_sku = sku_allocation_sha256(allocation)
        if (
            item.product_number != allocation.product_number
            or item.product_sha256 != plan.revision_snapshot.product_sha256
            or item.media_manifest_sha256 != plan.revision_snapshot.media_manifest_sha256
            or item.sku_allocation_sha256 != expected_sku
        ):
            raise InvalidStateError(
                "completed product evidence is inconsistent with the target state",
                details={"reason": "evidence_inconsistent"},
            )

    def _replay_completed_run(
        self,
        request: OfflineMigrationRequest,
        planned: tuple[_PlannedApply, ...],
        stored_items: tuple[MigrationProductEvidence, ...],
    ) -> None:
        """已完成 run 重放：返回 already_migrated 前对每个商品执行完整只读对账。
        任何损坏/缺失都抛稳定错误（绝不返回 already_migrated）；重放零写。"""
        plans_by_key = {plan.product_key: plan for plan in planned}
        for item in stored_items:
            plan = plans_by_key[item.product_key]
            if item.status is not MigrationRunStatus.COMPLETED:
                raise InvalidStateError(
                    "a completed migration run must carry only completed item evidence",
                    details={"reason": "evidence_inconsistent"},
                )
            self._verify_completed_item(request, plan, item)

    # ------------------------------------------------------------ 收尾 / 工具

    def _rescan_source_matches(self, report: MigrationReport) -> bool:
        try:
            facts = source_inventory.rescan_source_tree(report.source_products_root)
            return source_inventory.source_facts_match(facts, report)
        except CommerceOpsError:
            return False

    def _lock_wait_seconds(self, acquired: MutationWriteLock) -> float:
        try:
            raw = acquired.wait_seconds
        except Exception as exc:
            raise InvalidStateError(
                "the write lock did not report a wait duration",
                details={"reason": "lock_wait_unavailable"},
            ) from exc
        return _normalize_wait(raw)

    @staticmethod
    def _completed_count(items: tuple[MigrationProductEvidence, ...]) -> int:
        return sum(1 for item in items if item.status is MigrationRunStatus.COMPLETED)


class _ReviewableApplyFailure(Exception):
    """受控 apply 失败（映射自语义错误；不携带异常 repr/内容）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _normalize_wait(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidStateError(
            "lock wait must be a number",
            details={"reason": "invalid_type"},
        )
    if isinstance(value, float):
        if value != value or value == float("inf") or value == float("-inf") or value < 0:
            raise InvalidStateError(
                "lock wait must be finite and non-negative",
                details={"reason": "invalid_wait"},
            )
        return value
    if value < 0:
        raise InvalidStateError(
            "lock wait must be non-negative",
            details={"reason": "invalid_wait"},
        )
    return float(value)


__all__ = [
    # 结果/请求/期望 DTO 与状态 token
    "OfflineMigrationRequest",
    "BlockedProductSummary",
    "MigrationApplyStatus",
    "MigrationApplyResult",
    "ExpectedProductApply",
    "ExpectedInitialHeroVersion",
    "TargetExpectation",
    "TargetVerdict",
    "TargetInspection",
    # Ports
    "MigrationTargetGuard",
    "MigrationTargetBootstrapper",
    # 确定性派生与 canonical 指纹
    "derive_apply_mutation_id",
    "derive_apply_revision_id",
    "derive_apply_idempotency_key",
    "derive_hero_version_id",
    "derive_migration_run_id",
    "product_conversion_sha256",
    "conversion_plan_sha256",
    "media_plan_canonical_bytes",
    "sku_allocation_sha256",
    "source_inventory_sha256",
    "source_facts_sha256",
    # S7-04k 初始主图 seed（构建 + 常量）
    "INITIAL_HERO_VERSION_NAME",
    "build_initial_hero_version_intent",
    # 服务
    "ProductV1MigrationApplyService",
]
