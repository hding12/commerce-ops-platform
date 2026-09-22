"""ProductCoreRevisionAdapter（S2-03B）。

把 product-core 的 V2 Product Revision codec（``runtime.v2_product_store``）与
commerce-ops 既有文件侧 ``RevisionSnapshotRepository``（两阶段
plan/stage/promote/discard_staged + get）组合为稳定 Python 适配层。

边界与约束：

- 只经 **product-core public API** 编码/解码（``encode_product_revision`` /
  ``decode_product_revision_documents``），不重复解析 product.json 或
  media-manifest.json、不复制 core.v2 模型、不自己实现 canonical JSON。
- 持久化只委托构造时注入的 ``RevisionSnapshotRepository``：plan/stage/
  promote/discard_staged/get **原样转发**，不直接读写路径、环境、SQLite 或
  媒体 Blob，不绕过既有原子写/同内容幂等/冲突拒绝/路径防护。
- ``make_snapshot`` 生成 canonical 快照字节；``product_key`` **必须来自
  Product**（不接受调用方覆盖），``revision_id`` 由调用方显式提供；两份文档
  经 commerce-ops ``RevisionSnapshot`` 构造校验（严格 JSON object / 内容哈希
  由字节计算）。
- ``get`` 不存在返回 None；存在时经 product-core public decoder 严格校验
  两份文档（canonical 字节 / core.v2 结构 / product_key / 逐 sha filename 集合
  一致），损坏或 mismatch fail-closed，绝不静默修复。
- 错误沿用既有安全错误：装配/参数错误抛 commerce-ops 错误；codec 与持久化层
  错误原样透传（core.v2 与 commerce-ops 错误均不回显文档正文、路径或 repr）。

本模块不执行任何 I/O，可安全导入；运行时数据根与写门禁由上层编排。
"""

from __future__ import annotations

from core.v2 import Product
from runtime.v2_product_store import (
    decode_product_revision_documents,
    encode_product_revision,
)

from commerce_ops.application.contracts import (
    InvalidArgumentError,
    RevisionSnapshot,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
)


class ProductCoreRevisionAdapter:
    """Product ⇄ RevisionSnapshotRepository 稳定适配层（无自有 I/O）。

    构造注入一个满足 ``RevisionSnapshotRepository`` Protocol 的仓库；所有
    持久化方法只做逐参转发（精确委托），异常原样透传。
    """

    def __init__(self, repository: RevisionSnapshotRepository) -> None:
        if not isinstance(repository, RevisionSnapshotRepository):
            raise InvalidArgumentError(
                "repository must implement the RevisionSnapshotRepository "
                "protocol",
                details={"field": "repository",
                         "reason": "invalid_repository"},
            )
        self._repository = repository

    def make_snapshot(self, product: Product,
                      revision_id: str) -> RevisionSnapshot:
        """Product → canonical RevisionSnapshot（纯内存，无 I/O）。

        - ``product_key`` 取 ``product.product_key``（Product 权威值，不接受
          调用方覆盖）；``revision_id`` 必须由调用方显式提供。
        - product.json 精确为 ``core.v2 product_to_json`` 的 UTF-8 canonical
          bytes；media-manifest / 引用由 ``encode_product_revision`` 确定性
          派生；随后经 ``RevisionSnapshot`` 构造校验（两份文档必须是严格
          JSON object，哈希由内容字节计算）。
        """
        if not isinstance(product, Product):
            raise InvalidArgumentError(
                "product must be a core.v2 Product instance",
                details={"field": "product", "reason": "invalid_type"},
            )
        content = encode_product_revision(product)
        return RevisionSnapshot(
            product_key=product.product_key,
            revision_id=revision_id,
            product_json=content.product_json,
            media_manifest_json=content.media_manifest_json,
        )

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        """零 IO 预计算 artifact（只委托仓库的 plan 语义）。"""
        return self._repository.plan(snapshot)

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        """写入非权威暂存区（只委托仓库的 stage 语义）。"""
        return self._repository.stage(snapshot)

    def promote(self, artifact: StagedRevisionArtifact) -> None:
        """原子提升为权威 Revision（只委托仓库的 promote 语义）。"""
        self._repository.promote(artifact)

    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None:
        """读取暂存引用（恢复链路所需的窄转发）。"""
        return self._repository.get_staged(payload_ref)

    def discard_staged(self, payload_ref: str) -> None:
        """幂等丢弃暂存内容（只委托仓库的 discard_staged 语义）。"""
        self._repository.discard_staged(payload_ref)

    def get(self, product_key: str, revision_id: str) -> Product | None:
        """读取权威 Revision 并 decode 为 Product；不存在返回 None。

        存在时把快照的两份文档交给 product-core public decoder 严格校验
        （canonical 字节 / core.v2 结构 / product_key / manifest 与 product
        逐 sha filename 集合一致）；损坏 / mismatch fail-closed，不静默修复。
        """
        snapshot = self._repository.get(product_key, revision_id)
        if snapshot is None:
            return None
        return decode_product_revision_documents(
            snapshot.product_json, snapshot.media_manifest_json)


__all__ = ["ProductCoreRevisionAdapter"]
