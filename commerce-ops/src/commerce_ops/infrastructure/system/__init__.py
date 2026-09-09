"""系统状态基础设施包（S1-05A/05B + S7-05A）。

- ``SQLiteSystemStateRepository``：``application.system.SystemStateRepository``
  Port 的 SQLite 实现（migration 2 单行 ``system_state`` 表的确定读取与
  原子替换；缺行返回 maintenance_read_only 默认；损坏行 fail-closed）。
- ``SQLiteSystemStateAuditRepository``（S1-05B）：
  ``application.system.SystemStateAuditRepository`` 的 SQLite 实现——在**同一
  SQLiteDatabase 事务**内原子写 system_state + audit_events（成功切换专用；
  任一步失败整体回滚，旧状态保持且无成功审计）。
- ``SQLiteWriteAuthorizationStore``（S7-05A）：``ActiveAuthorizationRepository``
  + ``AuthorizationCommitRepository`` 的 SQLite 实现（migration 17 单行
  ``write_authorization``）——授权记录 + system_state + audit 同一事务原子写。
- ``EvidenceBundleReader``（S7-05A）：受控 final-gate 证据 bundle 严格读取
  （限长、拒绝符号链接/非普通文件/重复 JSON 键/NaN/路径逃逸）。
- ``RuntimeBindingProbe``（S7-05A）：确定性生产绑定探针（git/uv.lock/包版本/
  python/配置/数据根/证据 manifest 独立派生；缺源 fail-closed）。
- ``RuntimeHealthSource``（S7-05A）：enable-writes 前置核验的系统健康事实采集
  （只读；任何不可判定都返回 None，fail-closed）。
- ``RuntimeStartupEvidenceSource``（S7-05B）：``StartupEvidenceSource`` 的生产
  实现——按活动授权记录只读重读证据 bundle + 独立生成当前绑定；证据源不承载
  降级策略（判定与原子降级由 Application 服务完成）。
"""

from __future__ import annotations

from .authorization_repository import SQLiteWriteAuthorizationStore
from .binding_probe import (
    RuntimeBindingProbe,
    config_hash_of,
    data_root_id_of,
    data_root_realpath_hash,
    migration_head_of,
    sha256_hex,
)
from .evidence_bundle import EvidenceBundleReader
from .runtime_health import RuntimeHealthSource
from .sqlite_repository import SQLiteSystemStateRepository
from .startup_evidence import RuntimeStartupEvidenceSource
from .write_gate_repository import SQLiteSystemStateAuditRepository

__all__ = [
    "SQLiteSystemStateRepository",
    "SQLiteSystemStateAuditRepository",
    "SQLiteWriteAuthorizationStore",
    "EvidenceBundleReader",
    "RuntimeBindingProbe",
    "RuntimeHealthSource",
    "RuntimeStartupEvidenceSource",
    "sha256_hex",
    "data_root_realpath_hash",
    "data_root_id_of",
    "config_hash_of",
    "migration_head_of",
]
