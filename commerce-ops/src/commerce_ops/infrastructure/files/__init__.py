"""Files 基础设施包（S1-03）。

范围（实现 ``application.contracts.files`` 冻结的文件侧 Port，见实施计划 §4.1
S1-03）：

- ``RevisionFileRepository``：``RevisionSnapshotRepository`` Port 实现——权威
  ``revisions/<product_key>/<revision_id>/`` 的两阶段 stage → promote →
  discard_staged 与权威 get（原子目录安装、幂等同内容、冲突拒绝、损坏 fail-closed）。
- ``MediaBlobFileRepository``：``MediaBlobRepository`` Port 实现——内容寻址
  ``media-blobs/<sha256>`` 的 put / get / contains（本阶段无 delete）。

布局与安全边界（真实 data_root 下）：

- 权威：``revisions/<product_key>/<revision_id>/{product.json, media-manifest.json}``
- 暂存：``staging/revisions/<payload_ref>/{artifact.json, product.json, media-manifest.json}``
- 媒体：``media-blobs/<sha256>``

数据根真实路径 / 符号链接防护 / 原子写原语位于 ``commerce_ops.infrastructure.paths``
（``DataPaths`` + 本包共享的底层原语）；公开错误不携带路径或输入值。
"""

from __future__ import annotations

from .media_blob_repository import MediaBlobFileRepository
from .revision_repository import RevisionFileRepository

__all__ = [
    "RevisionFileRepository",
    "MediaBlobFileRepository",
]
