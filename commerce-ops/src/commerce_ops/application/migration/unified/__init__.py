"""``commerce_ops.application.migration.unified``：S7-02 统一迁移纯 Application 编排。

角色与边界：

- **编排壳**：dry-run（只读）、独立目标 apply（三时刻源复核）、目标 verify
  （§4.4 + 迁移更严语义）、规范化业务快照抽取与逐项 compare、确定性统一报告
  （§8.3）。目标写入/恢复收敛全部委托**调用方显式注入**的既有 product_v1 apply
  执行器与备份校验原语；本子包不复制 product 转换 / Mutation / Repository /
  全局锁 / 恢复规则，不读取环境变量、不触碰正式 workspace / secrets / 运行态，
  不调用渠道 API，不改变目标 ``MAINTENANCE_READ_ONLY`` 运行模式。
- 文件分工：
  - ``contracts.py``：稳定 token / 错误语义 / ``MappingDocument``（显式映射值
    对象，校验委托既有冻结路径）与映射 canonical 序列化；
  - ``source.py``：只读源侧 Port + 基于 product_v1 的默认适配器（三时刻源
    facts 复核载荷）；
  - ``apply.py``：``ApplyTargetExecutor`` Port 与单目标 apply 编排（三时刻
    复核、状态透传）；
  - ``snapshot.py``：规范化业务快照抽取（排除 wall-clock/运行元数据，保留
    实体关系/业务值/确定性计数）与逐项比较；
  - ``verify.py``：目标只读 verify（SQLite 三查复用 backup/verify、唯一约束、
    Revision/media 引用、孤立/未知内容扫描、run/evidence 形状）+ 权威文件树
    digest；
  - ``report.py``：dry-run 与统一最终报告的确定性装配（schema_version 1）；
  - ``service.py``：门面（dry-run / apply / verify / compare / report /
    §6.2 双目标独立跑 ``migrate_pair``）。
- 只读依赖面：本子包可导入 ``application/migration/product_v1`` 与
  ``application/backup/verify``（§4.4 校验原语 / product_v1 canonical 规则，
  §2.1/§8.1 复用约定）；**不写入**这两个子包的任何文件。

新增导出须 Codex 审核（与既有子包惯例一致）。
"""

from .contracts import (
    MappingDocument,
    mapping_document_jsonable,
    mapping_sha256,
)
from .apply import ApplyTargetExecutor, TargetApplyOutcome, apply_to_target
from .snapshot import (
    BusinessSnapshot,
    SnapshotCompareResult,
    SnapshotDifference,
    compare_snapshots,
    extract_business_snapshot,
)
from .source import (
    ProductV1SourceInventory,
    SourceFactsSnapshot,
    SourceInventoryPort,
)
from .verify import (
    RunEvidenceFacts,
    TargetVerifyReport,
    disk_blob_set,
    verify_target,
)
from .report import (
    DryRunReport,
    PairCompare,
    UnifiedMigrationReport,
    assemble_pair_report,
    assemble_dry_run_report,
)
from .service import (
    PairRunResult,
    UnifiedMigrationService,
    apply_one_target,
    compare_targets,
    migrate_pair,
    run_dry_run,
    verify_one_target,
)

__all__ = [
    # contracts
    "MappingDocument",
    "mapping_document_jsonable",
    "mapping_sha256",
    # source
    "SourceFactsSnapshot",
    "SourceInventoryPort",
    "ProductV1SourceInventory",
    # apply
    "ApplyTargetExecutor",
    "TargetApplyOutcome",
    "apply_to_target",
    # snapshot / compare
    "BusinessSnapshot",
    "SnapshotDifference",
    "SnapshotCompareResult",
    "compare_snapshots",
    "extract_business_snapshot",
    # verify
    "RunEvidenceFacts",
    "TargetVerifyReport",
    "disk_blob_set",
    "verify_target",
    # report
    "DryRunReport",
    "PairCompare",
    "UnifiedMigrationReport",
    "assemble_pair_report",
    "assemble_dry_run_report",
    # service
    "PairRunResult",
    "UnifiedMigrationService",
    "apply_one_target",
    "compare_targets",
    "migrate_pair",
    "run_dry_run",
    "verify_one_target",
]
