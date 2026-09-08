"""Intake 基础设施包（S3-04C + S7-01e + S7-01e2 生产 Port 收敛）。

范围（实现 ``application.intake`` 冻结的上传/临时存储/生产 Port，见
plans/2026-09-06-v2-s3-04-web-intake.md §4 ``infrastructure.intake``）：

- ``IntakeUploadAdapter``：以 ``product-ingest`` 确定性门禁实现
  ``IntakeUploadPort``（暂存 + ``PreparedUpload`` 映射）与
  ``IntakeTemporaryStorage``（``read_media`` / ``cleanup_session``），物理布局位于
  ``DataPaths`` 派生的 ``staging/intake/<session_id>/``。
- ``IntakeAiInputAdapter``（``ai_input`` 子模块）：``IntakeAiInputPort`` 的
  product-ingest v1 manifest 适配（只读 Session + 受控媒体读取，绝不接触任意
  路径）。
- ``production_ports``（S7-01e/S7-01e2 生产 Port 模块）：Stage 7 Intake 生产
  Port 收敛 —— 直接复用既有 ``ProductTypeRegistry``（``ProductTypeResolver``）与
  ``ProductCoreRevisionAdapter.make_snapshot``（``SnapshotFactory``）；
  ``IntakeProductKeyAllocator``（确定性 key 分配）与
  ``IntakeProposalValidationAdapter``（``IntakeProposalValidationPort`` 生产
  实现）为 S7-01e；S7-01e2 新增 ``IntakeGenerationSettings`` +
  ``ConfiguredIntakeGenerationResolver``（受控远端模型生成配置，
  ``IntakeGenerationConfigResolver`` 生产实现）、
  ``IntakeSubmissionPreparationAdapter``（``IntakeSubmissionPreparationPort``
  生产实现：确定性正式身份/代码/媒体事实，无 AI/随机/时钟/存储）与
  ``intake_manifest_media``（Session manifest strict 读取助手）；Apply/Recovery
  消费面继续复用既有 ``ProductApplyExecutor`` / ``MutationRecoveryService`` /
  维护门禁，本包不复制执行/恢复/门禁。

公开错误不携带路径或输入值；details 只含稳定 reason。
"""

from __future__ import annotations

from .production_ports import (
    ConfiguredIntakeGenerationResolver,
    IntakeGenerationSettings,
    IntakeProductKeyAllocator,
    IntakeProposalValidationAdapter,
    IntakeSubmissionPreparationAdapter,
    ManifestMediaRecord,
    build_snapshot_factory,
    intake_manifest_media,
)
from .upload import IntakeStagingError, IntakeUploadAdapter

__all__ = [
    "IntakeUploadAdapter",
    "IntakeStagingError",
    # S7-01e：key allocator / REVIEW 校验 / snapshot 装配
    "IntakeProductKeyAllocator",
    "IntakeProposalValidationAdapter",
    "build_snapshot_factory",
    # S7-01e2：受控生成配置 / 提交准备 / manifest 读取
    "IntakeGenerationSettings",
    "ConfiguredIntakeGenerationResolver",
    "IntakeSubmissionPreparationAdapter",
    "ManifestMediaRecord",
    "intake_manifest_media",
]
