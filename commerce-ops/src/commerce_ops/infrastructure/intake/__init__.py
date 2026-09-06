"""Intake 基础设施包（S3-04C）。

范围（实现 ``application.intake`` 冻结的上传与临时存储 Port，见
plans/2026-09-06-v2-s3-04-web-intake.md §4 ``infrastructure.intake``）：

- ``IntakeUploadAdapter``：以 ``product-ingest`` 确定性门禁实现
  ``IntakeUploadPort``（暂存 + ``PreparedUpload`` 映射）与
  ``IntakeTemporaryStorage``（``read_media`` / ``cleanup_session``），物理布局位于
  ``DataPaths`` 派生的 ``staging/intake/<session_id>/``。

公开错误不携带路径或输入值；details 只含稳定 reason。
"""

from __future__ import annotations

from .upload import IntakeStagingError, IntakeUploadAdapter

__all__ = [
    "IntakeUploadAdapter",
    "IntakeStagingError",
]
