"""系统状态 Application 合同包（S1-05A/05B + S7-05A，V2 16.2 / 17.3）。

只提供纯合同与门禁能力（无存储实现）：

- ``SystemRuntimeMode``：只读门禁的固定模式 token。
- ``SystemRuntimeState``：系统运行时状态快照（default 为
  maintenance_read_only）。
- ``SystemStateRepository``：确定读取 + 原子替换的存储 Port。
- ``WriteEnablePreconditions``（S1-05B）：enable_writes 的注入式确定性前置
  条件命名 DTO（migration 完成/报告哈希/schema/data root/写锁）。
- ``SystemStateAuditRepository``（S1-05B）：状态+审计**同一事务原子写** Port
  （``replace_with_audit``）。
- ``MaintenanceWriteGate``（S1-05B）：持久 MAINTENANCE_READ_ONLY 门禁
  （fail-closed 写入口 + CLI Admin 显式模式切换）。

S7-05A（写入授权核心；``write_authorization`` 模块）追加：

- ``EvidenceBundleData`` / ``ActiveAuthorization`` / ``RuntimeHealth``：
  证据 bundle、活动授权记录与系统健康事实的 frozen DTO。
- ``BindingProbe`` / ``RuntimeHealthSource`` / ``ActiveAuthorizationRepository``
  / ``AuthorizationCommitRepository``：注入式 Port（实现位于
  ``infrastructure.system``：确定性绑定探针 / 健康采集 / 授权存储）。
- ``WriteAuthorizationService``：Admin enable-writes 服务——只接受 CLI Admin
  （OS 门禁在 CLI 侧；actor 取真实 principal）显式 reason/event_id/occurred_at
  与受控 final-gate evidence bundle；从报告/绑定探针/证据/系统健康**派生**全部
  前置事实（不接受调用方布尔真值）；成功 = 授权记录 + system_state(write_enabled)
  + 审计同一事务原子提交；每次调用先完成完整复验，复验通过后才允许幂等 no-op。
- 两个通用派生：``manifest_sha256``（证据 bundle 指纹）与模块内 bundle
  冻结文件名常量（读取侧共用）。

S7-05B（启动复验；``write_authorization`` 模块追加）：

- ``StartupEvidence`` / ``StartupEvidenceSource``：启动复验基础设施证据（bundle
  重读 + 当前绑定，由作为输入的活动授权派生、不回显授权身份）的 DTO 与只读
  采集 Port——证据源**不承载降级策略**。
- ``StartupWriteAuthorizationService``：**唯一启动复验策略入口**——只读状态零
  证据 IO/零写/零审计；WRITE_ENABLED 才复验活动授权/bundle/当前绑定/final 报告/
  实时健康（复用 S7-05A 同一套 ``_assess_blockers`` 规则，不复制第二套报告/健康
  判定）；任何失败经 ``SystemStateAuditRepository.replace_with_audit`` 原子降级
  MAINTENANCE_READ_ONLY，降级持久化失败抛错阻止服务启动；有效同绑定授权保持
  WRITE_ENABLED 且零写/零新审计。

S7-01a6a 追加（用户管理可恢复事务内核，Application 纯编排）：

- ``UserManagementService``：跨 SQLite（权威身份）与 users.caddy（Basic Auth
  凭据 snippet）两侧的可恢复用户变更编排——显式事务 begin → SQLite 写（未提交）
  → 原子替换 users.caddy → 候选 validate → active 时 reload / inactive 记
  ``pending_apply`` → 最后 commit；任一失败补偿恢复（恢复旧 snippet + 真实
  ROLLBACK + 必要时 reload 旧配置 + 字节复验），不伪称成功。
- ``UserTransaction`` / ``CaddyUsersStore`` / ``CaddyLifecycle``：注入式 Port
  （实现位于 ``infrastructure.sqlite`` / ``infrastructure.caddy``）；服务只依赖
  Port/DTO，不导入 SQLite/文件/subprocess，只接受预先生成的密码 hash。

存储实现位于 ``infrastructure.system``；denied/failure 审计经注入的
``AuditEventRepository`` 追加，成功切换经 ``SystemStateAuditRepository`` 原子写。
"""

from __future__ import annotations

from .contracts import SystemRuntimeMode, SystemRuntimeState, SystemStateRepository
from .user_management import (
    CaddyLifecycle,
    CaddyRunResult,
    CaddyUsersStore,
    SnippetRow,
    SnippetSnapshot,
    UserChangeResult,
    UserManagementService,
    UserTransaction,
    UsersConsistency,
)
from .write_authorization import (
    ACTION_ENABLE,
    ACTION_REVALIDATE,
    MANIFEST_FILE,
    OBJECT_ID,
    OBJECT_TYPE,
    ORIGINS_DIR,
    REPORT_FILE,
    TOKEN_ACTIVE_AUTHORIZATION_MISSING,
    TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE,
    TOKEN_BUNDLE_MANIFEST_DRIFT,
    TOKEN_EVIDENCE_UNAVAILABLE,
    TOKEN_HEALTH_UNAVAILABLE,
    TOKEN_REPORT_HASH_DRIFT,
    ActiveAuthorization,
    ActiveAuthorizationRepository,
    AuthorizationCommitRepository,
    BindingProbe,
    EvidenceBundleData,
    RuntimeHealth,
    RuntimeHealthSource,
    StartupEvidence,
    StartupEvidenceSource,
    StartupWriteAuthorizationService,
    WriteAuthorizationService,
    manifest_sha256,
)
from .write_gate import (
    MAINTENANCE_READ_ONLY_ALLOWLIST,
    MaintenanceWriteGate,
    SystemStateAuditRepository,
    WriteEnablePreconditions,
)

__all__ = [
    "SystemRuntimeMode",
    "SystemRuntimeState",
    "SystemStateRepository",
    "WriteEnablePreconditions",
    "SystemStateAuditRepository",
    "MaintenanceWriteGate",
    "MAINTENANCE_READ_ONLY_ALLOWLIST",
    "UserManagementService",
    "UserTransaction",
    "CaddyUsersStore",
    "CaddyLifecycle",
    "CaddyRunResult",
    "SnippetRow",
    "SnippetSnapshot",
    "UsersConsistency",
    "UserChangeResult",
    "ActiveAuthorization",
    "EvidenceBundleData",
    "RuntimeHealth",
    "BindingProbe",
    "RuntimeHealthSource",
    "ActiveAuthorizationRepository",
    "AuthorizationCommitRepository",
    "WriteAuthorizationService",
    "StartupEvidence",
    "StartupEvidenceSource",
    "StartupWriteAuthorizationService",
    "manifest_sha256",
    "REPORT_FILE",
    "MANIFEST_FILE",
    "ORIGINS_DIR",
    "ACTION_ENABLE",
    "ACTION_REVALIDATE",
    "TOKEN_ACTIVE_AUTHORIZATION_MISSING",
    "TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE",
    "TOKEN_EVIDENCE_UNAVAILABLE",
    "TOKEN_HEALTH_UNAVAILABLE",
    "TOKEN_BUNDLE_MANIFEST_DRIFT",
    "TOKEN_REPORT_HASH_DRIFT",
    "OBJECT_TYPE",
    "OBJECT_ID",
]
