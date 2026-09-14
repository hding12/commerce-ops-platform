"""``commerce_ops.application.intake``：Intake Session / Proposal 纯 Application 层（S3-03A + S3-03C + S3-03D）。

本包冻结 V2 S3-03（plans/2026-09-05-v2-s3-03-proposal-review-apply-contract.md）：

- ``contracts``：IntakeSession / ProposalDraft / DraftStyle / DraftVariant /
  ProposalField / 证据 / 受控值 等**不可变 DTO**（构造即 fail-closed）、固定枚举、
  与 ``IntakeSessionRepository`` Protocol（仅冻结，S3-03B 实现）。
- ``codec``：strict canonical JSON codec（拒绝未知字段 / 重复 key / binary
  float / 非有限数 / 未知 enum / 非 canonical / 破坏不变量内容；失败无半状态）。
- ``review``：审核编辑状态机 —— AI Run 生命周期（失败/取消保留旧稿、迟到结果
  拒绝、成功整体替换）、Style / Variant / 媒体 / 字段编辑、显式合并拆分、
  Product Type 切换（NEEDS_REGENERATION）、Apply 生命周期（begin_apply /
  mark_applied / abandon）与结构诊断。
- ``compile``：纯确定性 Proposal 编译器（S3-03C）—— REVIEW Session + 显式
  正式身份/代码映射 + 脱敏媒体事实 → ``PreparedIntakeApply``（ProductApplyRequest
  + InitialHeroVersionIntent + cleanup refs）；只做校验与纯转换，零持久化。
- ``apply``：Intake 首次入库组合服务（S3-03D）—— ``IntakeApplyCommand`` /
  ``IntakeApplyResult`` / ``IntakeApplyResultStatus`` / ``IntakeTemporaryStorage`` /
  ``IntakeApplyService``（``execute`` 入口）与 ``compute_intake_apply_plan_sha256``，
  把编译、媒体预检、APPLYING 检查点、既有 ProductApplyExecutor / 定向
  recovery、APPLIED 与成功后清理连成完整可恢复应用服务。

本层只用 Python 标准库 + 已冻结 ``application.contracts`` / ``application.product``
与 ``core.v2`` / ``core.product_types`` public API；**不依赖** infrastructure /
product_ingest / web / worker / SQLite / 渠道 / AI 实现。公开符号在此显式导出；
子模块细节不属公共面。
"""

from __future__ import annotations

from commerce_ops.application.contracts.errors import (  # 共享稳定错误类（再导出）
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)

from . import apply, codec, compile, contracts, review
from .apply import (
    IntakeApplyCommand,
    IntakeApplyResult,
    IntakeApplyResultStatus,
    IntakeApplyService,
    IntakeTemporaryStorage,
    compute_intake_apply_plan_sha256,
)
from .workflow_upload import (
    AppendMediaCommand,
    AppendMediaResult,
    IntakeMediaUploadService,
    IntakeUploadAppendPort,
)
from .codec import canonical_object_text, decode_session, encode_session
from .compile import (
    CleanupRef,
    HeroVersionBinding,
    InitialHeroVersionIntent,
    IntakeCompileRequest,
    IntakeIdentityPlan,
    MediaFact,
    PreparedIntakeApply,
    ProductKeyAllocator,
    ProductTypeResolver,
    SnapshotFactory,
    StyleIdentity,
    VariantIdentity,
    compile_intake_apply,
)
from .contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    ProductTypeMatchStatus,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    DEFAULT_HERO_VERSION_NAME,
    EvidenceItem,
    FieldScope,
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    MediaRole,
    ProposalDraft,
    ProposalDimension,
    ProposalField,
    PROFILE_SUMMARY_KEYS,
    collapse_ai_singleton_styles,
)
from .review import (
    StructureIssue,
    abandon_session,
    append_media_to_variant,
    assign_media,
    begin_apply,
    cancel_ai_run,
    clear_input_text,
    create_intake_session,
    create_style,
    create_variant,
    delete_style,
    delete_variant,
    diagnose_structure,
    edit_field,
    edit_initial_hero_version_name,
    edit_product_key_candidate,
    edit_product_name,
    finish_ai_run_failed,
    finish_ai_run_success,
    mark_applied,
    merge_variants,
    move_variant,
    refresh_validation,
    rename_style,
    rename_variant,
    reorder_media,
    reorder_unused_media,
    split_variant,
    start_ai_run,
    switch_product_type,
    unassign_media,
)

__all__ = [
    # 子模块（完整公共面；符号仍须从顶层显式导入）
    "contracts",
    "codec",
    "review",
    "compile",
    "apply",    # enums / DTO / Repository Port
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
    "PROFILE_SUMMARY_KEYS",
    # codec
    "encode_session",
    "decode_session",
    "canonical_object_text",
    # review 状态机
    "create_intake_session",
    "start_ai_run",
    "finish_ai_run_success",
    "finish_ai_run_failed",
    "cancel_ai_run",
    "clear_input_text",
    "switch_product_type",
    "refresh_validation",
    "edit_product_name",
    "edit_product_key_candidate",
    "edit_initial_hero_version_name",
    "edit_field",
    "create_style",
    "rename_style",
    "delete_style",
    "create_variant",
    "rename_variant",
    "delete_variant",
    "move_variant",
    "merge_variants",
    "split_variant",
    "assign_media",
    "unassign_media",
    "reorder_media",
    "reorder_unused_media",
    "begin_apply",
    "mark_applied",
    "abandon_session",
    "append_media_to_variant",
    "AppendMediaCommand",
    "AppendMediaResult",
    "IntakeMediaUploadService",
    "IntakeUploadAppendPort",
    "diagnose_structure",
    "StructureIssue",
    # compile（S3-03C 纯确定性编译器）
    "compile_intake_apply",
    "IntakeCompileRequest",
    "IntakeIdentityPlan",
    "StyleIdentity",
    "VariantIdentity",
    "MediaFact",
    "ProductTypeResolver",
    "ProductKeyAllocator",
    "SnapshotFactory",
    "InitialHeroVersionIntent",
    "HeroVersionBinding",
    "PreparedIntakeApply",
    "CleanupRef",
    # apply（S3-03D 组合服务）
    "IntakeApplyCommand",
    "IntakeApplyResult",
    "IntakeApplyResultStatus",
    "IntakeTemporaryStorage",
    "IntakeApplyService",
    "compute_intake_apply_plan_sha256",
    # 共享错误类（稳定；与 application.contracts.errors 同一对象）
    "InvalidArgumentError",
    "InvalidStateError",
    "NotFoundError",
    "ConflictError",
]
