"""S7-01 A5 ``system status`` / ``system doctor`` + S7-05A ``system enable-writes``
命令模块（``cli.system``）。

定位与边界（本文件即 A5 契约面；S7-05A 追加写叶与失败入库受控返审叶）：

- 提供可由最终 registrar 接线的 ``system`` 子树：``register(registrar)`` 把
  ``Command(name="system")`` 注册进 ``cli.main.Registrar``，configure 追加
  ``status`` / ``doctor`` 两个只读叶（均支持 ``--json``）、**S7-05A
  ``enable-writes`` 写叶**与失败入库受控返审叶（Admin 显式授权；本文件不直接
  修改 main.py，最终接线由 Codex 在正式树合并）。
- ``status`` / ``doctor`` 两叶**绝对只读**：不创建/迁移/写入任何数据、不修改
  模式/审计/数据库/文件，不读取锁（flock 探测不创建文件、取得即释放），不调用
  渠道 API，不读取任何 secret 值。
- ``enable-writes``（S7-05A）经
  ``application.system.WriteAuthorizationService`` 执行**证据驱动授权**：只接受
  CLI Admin（先经 ``SystemOperatorAuthorization`` OS 用户/root 门禁，审计 actor
  由 ``principal_username()`` 取当前 OS 主身份，**不接受任何调用方伪造的
  actor**）与受控 final-gate evidence bundle（拒绝符号链接/路径逃逸/重复 JSON
  键/NaN/超限，见 infra 读取侧）；绑定由确定性生产探针独立生成；成功 = 授权
  记录 + system_state(write_enabled) + 审计同一事务原子提交。
  **绝不执行任何生产渠道动作、不读取/写入 secrets、不静默开放写入**；本叶自身
  也不做最终验收（那是 Codex 的职责）。
- 复用 bootstrap 只读 facts（``inspect_runtime``：零写副作用）与既有 SQLite
  只读检查（``integrity_check`` / ``foreign_key_check`` / journal / users /
  audit 的确定性读取面）。
- 交互输出语言中文；``status/doctor --json`` 输出冻结稳定 schema（见
  ``DoctorReport.to_public`` 与模块 docstring 底部）；公开输出**永不包含**：路径
  值、异常 repr、secret 值、密码哈希、报告正文/artifact 内容或其它敏感内容。

机器 JSON schema（冻结；版本 ``schema_version=1``）::

    {
      "schema_version": 1,
      "command": "system status | system doctor",
      "exit": 0 | 1,
      "generated_at": "<UTC ISO8601>",
      "mode": "<maintenance_read_only | write_enabled | unknown>",
      "summary": {"checks": <int>, "errors": <int>, "warnings": <int>},
      "checks": [
        {"id": "...", "status": "ok|error|warning|info", "severity": "...",
         "subject": "...", "current": "...", "impact": "...", "remediation": "..."}
      ]
    }

语义收口（本模块冻结；新增/改动须 Codex 审核）：

- ``status`` 评估子集 = ``runtime_consistency``、``schema_version``、
  ``pending_recovery``、``users_consistency``（轻量、适合监控轮询）；
  ``doctor`` 评估全部本地检查 = 上四者 + ``sqlite_integrity`` +
  ``lock_state`` + ``audit_recent``。
- 行 ``status`` ∈ ok/error/warning/info：error/warning 行计入结论并使退出码
  为 1（0=健康/无问题，1=发现问题，2/3 沿统一 CLI 约定）；``severity`` 为
  该 check 在 S7-01 合同 §3.3 表中的**上限严重度**（稳定常量，不随当次结果
  漂移）。
- 运行模式**只读本身不是故障**（``MAINTENANCE_READ_ONLY`` 不影响退出码）。
- 部署专属 / 预留检查（``credential_refs``、``channel_accounts``、
  ``web_service``、``worker_service``、``caddy_config``、``deploy_version``、
  ``backup_pending``）**不在本机运行面执行**：catalog 显式标注
  scope（deployment/reserved），中文输出明示"未执行及原因"，**绝不伪称健康**
  （部署运行态由 A7 ``deploy status/doctor`` 在持有部署事实时评估）。
- schema 非 CURRENT 时（未初始化 / 缺库 / 落后 / 不可读）不读取业务表
  （journal/users/audit 一律跳过并以中文明示原因），fail-closed、绝不自动迁移。
- ``users_consistency`` 的 Caddy 侧只解析 `users.caddy` 每行**首列用户名**
  （``COMMERCE_OPS_CADDY_USERS_FILE`` 注入；行内哈希属敏感内容，只作不可见
  瞬态读取，永不进入输出/摘要/日志）。规则：SQLite 启用用户缺条目 → error；
  users 文件缺失/为空（env 已配置）→ error（对齐部署 apply preflight 语义）；
  孤儿条目 / 已禁用用户缺条目 / 文件行格式异常 / 文件不可读 → warning；
  未配置 users 文件（非部署环境）→ 不比对、不降级为"健康"，按 SQLite 侧
  可读性报告 ok 并注明未比对。
- 受控失败信息只含稳定 reason token / 计数 / 用户名，不含路径、repr 或输入值。

S7-05A ``enable-writes`` 语义收口（Admin 人工动作；本叶不执行真实授权测试）：

- **OS 门禁最先**（S7-01 §2.1）：分派首先经 seam 工厂取得
  ``SystemOperatorAuthorization`` 并 ``require_system_operator()``——未授权 OS
  用户在读取 env/证据 bundle/打开 DB/任何写入之前即被中文拒绝（退出 3）；审计
  actor 一律取 ``principal_username()``（当前 OS 主身份），已移除可伪造的
  ``--actor`` 参数，杜绝任意 actor 直接赋 ADMIN。测试经窄 seam 注入冻结探针，
  生产缺省为真实 euid/用户名探针（绝不 fake）。
- 只接受显式 ``--reason`` 与受控证据 bundle（``--bundle``）和被测源码根
  （``--source-root``）；不接受 migration_complete/schema_current 等布尔真值
  （全部前置事实由服务从报告/探针/证据/系统健康**派生**）。
- 数据根 schema 非 CURRENT（未初始化/缺库/落后/不可读）时直接以中文拒绝且
  零写副作用（绝不创建数据库文件或审计行）。
- 失败输出为中文，只含稳定 reason token，不回显 bundle/报告/artifact/路径/
  异常 repr；成功输出中文摘要（含报告哈希与真实 principal，不含任何路径/正文）。
- 幂等 no-op 只在**完整复验通过后**生效（健康/报告/证据任一漂移 → 拒绝并审计）。
- 本叶执行只经 WriteAuthorizationService（三方原子提交）；不做最终验收。

本模块只用 Python 标准库 + 既有冻结合同 / CLI 骨架 / 基础设施只读面；导入
（含 ``register`` / 评估函数构造）零 env / 文件 / 网络副作用。测试只使用
``tmp_path`` 显式临时数据根与合成 fixture。
"""

from __future__ import annotations

import datetime as _dt
import errno
import fcntl
import json
import os
import stat as _stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts import (
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.dto import to_iso8601, utc_now
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidStateError,
)
from commerce_ops.application.system import SystemRuntimeMode
from commerce_ops.application.system.users import is_valid_username
from commerce_ops.application.system.write_authorization import WriteAuthorizationService
from commerce_ops.cli import bootstrap
from commerce_ops.cli._errors import ExitCode
from commerce_ops.cli.main import Command, Registrar
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteUserRepository
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
)
from commerce_ops.infrastructure.system import (
    EvidenceBundleReader,
    RuntimeBindingProbe,
    RuntimeHealthSource,
    SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore,
)

__all__ = [
    "CheckScope",
    "CheckStatus",
    "CheckSpec",
    "CheckRow",
    "DoctorReport",
    "STATUS_COMMAND",
    "DOCTOR_COMMAND",
    "STATUS_CHECK_IDS",
    "DOCTOR_CHECK_IDS",
    "CHECK_CATALOG",
    "JSON_DOCUMENT_SCHEMA_VERSION",
    "USERS_FILE_ENV",
    "register",
    "evaluate_status",
    "evaluate_doctor",
]

#: ``--json`` 顶层文档 schema 版本（冻结；见模块 docstring）。
JSON_DOCUMENT_SCHEMA_VERSION = 1

#: Caddy users 文件路径环境变量（与 A6 ``user`` 命令同一注入面；代码不硬编码路径）。
USERS_FILE_ENV = "COMMERCE_OPS_CADDY_USERS_FILE"

#: 全局写锁文件约定（与 S1-04B/bootstrap 同一规则：``<db file>.lock``）。
_LOCK_FILE_SUFFIX = ".lock"

#: users 文件读取上限（受管 snippet，1 MiB 足够；超限按"不可核对"warning 处理）。
_MAX_USERS_FILE_BYTES = 1 << 20

STATUS_COMMAND = "system status"
DOCTOR_COMMAND = "system doctor"

_MODE_UNKNOWN = "unknown"

_CONFIG_REASON_ZH: dict[str, str] = {
    "missing": "必需的环境变量缺失",
    "empty": "配置值为空",
    "not_absolute": "配置值不是绝对路径",
    "invalid": "配置值含非法字符或类型不符",
    "identical": "数据根与 secrets 根指向同一目录",
    "nested": "数据根与 secrets 根相互嵌套",
}

# ---------------------------------------------------------------------------
# 枚举与 catalog
# ---------------------------------------------------------------------------


class CheckStatus(StrEnum):
    """单条检查的当次结果（稳定机器 token）。"""

    OK = "ok"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class CheckScope(StrEnum):
    """检查的评估范围（catalog 元数据；部署/预留项不在本机运行面评估）。"""

    LOCAL = "local"  # 本机只读可评估
    DEPLOYMENT = "deployment"  # 需要部署环境事实（A7 deploy doctor 持有）
    RESERVED = "reserved"  # 预留（后续阶段启用）


@dataclass(frozen=True, slots=True)
class CheckSpec:
    """check id 的稳定元数据（catalog 行；只读，新增须 Codex 审核）。"""

    id: str
    label: str  # 中文名
    subject: str  # 影响对象（中文）
    severity: str  # 严重度上限（S7-01 合同 §3.3 表，error/warning/info）
    scope: CheckScope
    note: str = ""  # 中文说明（部署/预留原因等）

    def __post_init__(self) -> None:
        for attr in ("id", "label", "subject", "severity"):
            value = getattr(self, attr)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{attr} must be a non-empty string")
        if self.severity not in ("error", "warning", "info"):
            raise ValueError("severity must be error/warning/info")
        object.__setattr__(self, "id", self.id.strip())
        object.__setattr__(self, "label", self.label.strip())
        object.__setattr__(self, "subject", self.subject.strip())
        object.__setattr__(self, "severity", self.severity.strip())


#: 冻结 check id 起始集（对齐 S7-01 合同 §3.3 表；顺序即输出顺序）。
CHECK_CATALOG: tuple[CheckSpec, ...] = (
    CheckSpec(
        id="runtime_consistency",
        label="数据根一致性",
        subject="数据根与配置解析",
        severity="error",
        scope=CheckScope.LOCAL,
        note="数据根/secrets 解析、realpath/符号链接/嵌套防护（web/worker 环境一致性属部署检查）",
    ),
    CheckSpec(
        id="sqlite_integrity",
        label="数据库完整性",
        subject="SQLite 数据库文件",
        severity="error",
        scope=CheckScope.LOCAL,
        note="只读 integrity_check 与外键检查",
    ),
    CheckSpec(
        id="schema_version",
        label="数据库 schema 版本",
        subject="SQLite schema 与迁移注册表",
        severity="error",
        scope=CheckScope.LOCAL,
        note="当前 vs 权威迁移注册表尾号（从注册表派生，不硬编码）；待迁移=error",
    ),
    CheckSpec(
        id="pending_recovery",
        label="遗留待恢复",
        subject="mutation journal 遗留项",
        severity="error",
        scope=CheckScope.LOCAL,
        note="遗留 pending journal 与恢复可处理性（本命令不执行恢复）",
    ),
    CheckSpec(
        id="lock_state",
        label="全局写锁状态",
        subject="跨进程写锁文件",
        severity="warning",
        scope=CheckScope.LOCAL,
        note="无异常残留写锁 / 单 Worker 租约（占用判定需部署进程上下文）",
    ),
    CheckSpec(
        id="users_consistency",
        label="用户一致性",
        subject="SQLite 用户记录与 Caddy users 条目",
        severity="error",
        scope=CheckScope.LOCAL,
        note="孤儿/缺失条目与启用用户缺失（S7-01 合同 §3.4 不变量）",
    ),
    CheckSpec(
        id="credential_refs",
        label="凭证引用检查",
        subject="渠道/AI credential_ref 引用文件",
        severity="warning",
        scope=CheckScope.DEPLOYMENT,
        note="只 stat 存在性与权限、校验引用文件存在，不读内容",
    ),
    CheckSpec(
        id="channel_accounts",
        label="渠道账号一致性",
        subject="渠道账号启用状态",
        severity="warning",
        scope=CheckScope.DEPLOYMENT,
        note="本地只读账号一致性，需部署渠道事实",
    ),
    CheckSpec(
        id="web_service",
        label="Web 服务检查",
        subject="commerce-ops-web 单元与健康检查",
        severity="error",
        scope=CheckScope.DEPLOYMENT,
        note="部署环境：unit active、healthz 回环探测",
    ),
    CheckSpec(
        id="worker_service",
        label="Worker 服务检查",
        subject="commerce-ops-worker 单元与心跳",
        severity="error",
        scope=CheckScope.DEPLOYMENT,
        note="部署环境：unit active、心跳新鲜",
    ),
    CheckSpec(
        id="caddy_config",
        label="Caddy 配置检查",
        subject="Caddy 配置与监听边界",
        severity="error",
        scope=CheckScope.DEPLOYMENT,
        note="部署环境：caddy validate（只读）与 s-ui 边界",
    ),
    CheckSpec(
        id="deploy_version",
        label="部署版本一致性",
        subject="部署版本标记与当前 release",
        severity="warning",
        scope=CheckScope.DEPLOYMENT,
        note="部署版本标记与当前 release 一致",
    ),
    CheckSpec(
        id="backup_pending",
        label="待办备份检查",
        subject="备份遗留事项",
        severity="info",
        scope=CheckScope.RESERVED,
        note="S7-02 启用（本阶段预留）",
    ),
    CheckSpec(
        id="audit_recent",
        label="审计可读性",
        subject="最近审计事件",
        severity="info",
        scope=CheckScope.LOCAL,
        note="最近审计可读性（只读）",
    ),
)

_CATALOG_BY_ID: dict[str, CheckSpec] = {spec.id: spec for spec in CHECK_CATALOG}

#: doctor 评估的本地 check id（全部 LOCAL scope，按 catalog 顺序）。
DOCTOR_CHECK_IDS: tuple[str, ...] = tuple(
    spec.id for spec in CHECK_CATALOG if spec.scope is CheckScope.LOCAL
)

#: status 评估的轻量子集（对齐 S7-01 合同 §3.3 status 输出项）。
STATUS_CHECK_IDS: tuple[str, ...] = (
    "runtime_consistency",
    "schema_version",
    "pending_recovery",
    "users_consistency",
)


def _spec(check_id: str) -> CheckSpec:
    spec = _CATALOG_BY_ID.get(check_id)
    if spec is None:
        raise KeyError(f"unknown check id: {check_id}")
    return spec


# ---------------------------------------------------------------------------
# 行与报告 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CheckRow:
    """单条检查结果（frozen；``to_public`` 为冻结 JSON 键序）。"""

    id: str
    status: CheckStatus
    severity: str  # 该 check 的严重度上限（catalog）
    subject: str
    current: str  # 当前事实（中文；只含安全内容）
    impact: str
    remediation: str

    def to_public(self) -> dict[str, str]:
        """稳定机器行（键序冻结：id/status/severity/subject/current/impact/remediation）。"""
        return {
            "id": self.id,
            "status": self.status.value,
            "severity": self.severity,
            "subject": self.subject,
            "current": self.current,
            "impact": self.impact,
            "remediation": self.remediation,
        }


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """``status`` / ``doctor`` 的机器报告（冻结 schema；见模块 docstring）。"""

    command: str
    mode: str
    rows: tuple[CheckRow, ...]
    generated_at: str

    @property
    def errors(self) -> int:
        return sum(1 for row in self.rows if row.status is CheckStatus.ERROR)

    @property
    def warnings(self) -> int:
        return sum(1 for row in self.rows if row.status is CheckStatus.WARNING)

    @property
    def exit_code(self) -> int:
        """0=健康/无问题；1=发现问题（任一 error 或 warning 行）。"""
        if self.errors or self.warnings:
            return int(ExitCode.ERROR)
        return int(ExitCode.OK)

    def to_public(self) -> dict[str, Any]:
        """冻结顶层 schema（键序：schema_version/command/exit/generated_at/mode/
        summary/checks）。"""
        return {
            "schema_version": JSON_DOCUMENT_SCHEMA_VERSION,
            "command": self.command,
            "exit": self.exit_code,
            "generated_at": self.generated_at,
            "mode": self.mode,
            "summary": {
                "checks": len(self.rows),
                "errors": self.errors,
                "warnings": self.warnings,
            },
            "checks": [row.to_public() for row in self.rows],
        }


def _row(
    check_id: str,
    status: CheckStatus,
    *,
    current: str,
    impact: str,
    remediation: str,
) -> CheckRow:
    spec = _spec(check_id)
    return CheckRow(
        id=spec.id,
        status=status,
        severity=spec.severity,
        subject=spec.subject,
        current=current,
        impact=impact,
        remediation=remediation,
    )


def _unexpected_row(check_id: str) -> CheckRow:
    return _row(
        check_id,
        CheckStatus.ERROR,
        current="检查执行时发生未预期的错误",
        impact="该检查结论未知（fail-closed）",
        remediation="重试本命令；如仍失败请联系运维查看受控日志",
    )


# ---------------------------------------------------------------------------
# 只读事实装配（零写副作用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Assembly:
    """一次评估共享的只读事实。

    ``paths`` 为 ``None`` 表示 realpath 防护失败（只评估 ``runtime_consistency``
    并跳过其余检查）；``facts`` 为 ``None`` 时同理。
    """

    config: RuntimeConfig
    environ: Mapping[str, str]
    paths: DataPaths | None
    paths_failure: str | None
    facts: bootstrap.RuntimeFacts | None


def _assemble(config: RuntimeConfig, environ: Mapping[str, str]) -> _Assembly:
    try:
        paths = DataPaths(config)
    except ConfigurationError as exc:
        reason = exc.details.get("reason") if exc.details else None
        if not isinstance(reason, str) or not reason:
            reason = "invalid"
        return _Assembly(
            config=config,
            environ=environ,
            paths=None,
            paths_failure=reason,
            facts=None,
        )
    facts = bootstrap.inspect_runtime(config)
    return _Assembly(
        config=config,
        environ=environ,
        paths=paths,
        paths_failure=None,
        facts=facts,
    )


def _mode_token(assembly: _Assembly) -> str:
    facts = assembly.facts
    if (
        facts is not None
        and facts.schema_status is bootstrap.SchemaStatus.CURRENT
        and facts.persisted_mode is not None
        and isinstance(facts.persisted_mode, SystemRuntimeMode)
    ):
        return facts.persisted_mode.value
    return _MODE_UNKNOWN


def _database(assembly: _Assembly) -> SQLiteDatabase | None:
    if assembly.paths is None:
        return None
    return SQLiteDatabase(assembly.paths.db_path)


def _mode_zh(mode: str) -> str:
    if mode == SystemRuntimeMode.MAINTENANCE_READ_ONLY.value:
        return "维护只读（maintenance_read_only）——只读本身不是故障"
    if mode == SystemRuntimeMode.WRITE_ENABLED.value:
        return "写入已启用（write_enabled）"
    return "未知（持久运行模式不可读）"


# ---------------------------------------------------------------------------
# 各本地检查（全部绝对只读）
# ---------------------------------------------------------------------------


def _check_runtime_consistency(assembly: _Assembly) -> CheckRow:
    if assembly.paths is None or assembly.facts is None:
        reason = assembly.paths_failure or "invalid"
        return _row(
            "runtime_consistency",
            CheckStatus.ERROR,
            current=(
                "数据根与 secrets 根 realpath 解析后相同或相互嵌套"
                f"（reason: {reason}）"
            ),
            impact="平台命令无法在该数据根上运行（fail-closed）",
            remediation=(
                "修正 COMMERCE_OPS_DATA_ROOT 与 COMMERCE_OPS_SECRETS_ROOT，"
                "使两者解析后互不相同且互不嵌套"
            ),
        )
    reasons: list[str] = []
    for directory in assembly.paths.managed_dirs:
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            continue
        except OSError:
            reasons.append("storage_unreadable")
            continue
        if _stat.S_ISLNK(info.st_mode):
            reasons.append("symlink_managed_dir")
        elif not _stat.S_ISDIR(info.st_mode):
            reasons.append("not_a_directory")
    if reasons:
        unique = sorted(set(reasons))
        return _row(
            "runtime_consistency",
            CheckStatus.ERROR,
            current=f"受管目录形态异常（{', '.join(unique)}）",
            impact="受管布局被符号链接/占位替换，读写存在路径风险",
            remediation="移除符号链接/占位并重新初始化受管布局",
        )
    current = (
        "数据根/secrets 根 realpath 防护通过；受管目录无符号链接或占位"
    )
    if assembly.facts.layout_ready is False:
        current += "（受管布局尚未初始化）"
    current += "；web/worker 环境一致性属部署检查，未在本运行评估"
    return _row(
        "runtime_consistency",
        CheckStatus.OK,
        current=current,
        impact="无",
        remediation="无需处理",
    )


def _check_schema_version(assembly: _Assembly) -> CheckRow | None:
    facts = assembly.facts
    if facts is None:
        return None  # realpath 防护失败已由 runtime_consistency 报告
    registry = facts.registry_version
    status = facts.schema_status
    current_version = facts.database_version
    if status is bootstrap.SchemaStatus.CURRENT:
        return _row(
            "schema_version",
            CheckStatus.OK,
            current=(
                f"数据库 schema 与迁移注册表一致（{current_version}/{registry}）"
            ),
            impact="无",
            remediation="无需处理",
        )
    if status is bootstrap.SchemaStatus.BEHIND:
        return _row(
            "schema_version",
            CheckStatus.ERROR,
            current=(
                "数据库 schema 落后（needs_migration）："
                f"当前 {current_version}，期望 {registry}；只读，不自动迁移"
            ),
            impact="业务写入受限、平台处于只读/待迁移状态",
            remediation="运行受控迁移命令（S7-02 提供）迁移到注册表尾部",
        )
    if status is bootstrap.SchemaStatus.NOT_INITIALIZED:
        return _row(
            "schema_version",
            CheckStatus.ERROR,
            current=(
                "受管数据根尚未初始化（not_initialized）；"
                f"期望 schema {registry}"
            ),
            impact="平台尚未初始化，无法运行",
            remediation="运行数据根初始化（首次安装引导）后再复查",
        )
    if status is bootstrap.SchemaStatus.MISSING_DATABASE:
        return _row(
            "schema_version",
            CheckStatus.ERROR,
            current=(
                "数据库文件缺失（missing_database）；"
                f"期望 schema {registry}"
            ),
            impact="平台无法打开数据库",
            remediation="补齐数据库文件（显式初始化仅限新空数据根）",
        )
    return _row(
        "schema_version",
        CheckStatus.ERROR,
        current="数据库文件存在但不可读或版本无法识别（unreadable_database）",
        impact="平台无法打开数据库（fail-closed）",
        remediation="检查数据库文件损坏情况并恢复",
    )


def _check_sqlite_integrity(assembly: _Assembly) -> CheckRow | None:
    facts = assembly.facts
    if facts is None or assembly.paths is None:
        return None
    if facts.schema_status in (
        bootstrap.SchemaStatus.NOT_INITIALIZED,
        bootstrap.SchemaStatus.MISSING_DATABASE,
    ):
        return None  # 无数据库文件可查（schema_version 已报告）
    database = _database(assembly)
    assert database is not None
    try:
        issues = database.integrity_check()
        violations = database.foreign_key_check()
    except CommerceOpsError as exc:
        reason = exc.details.get("reason") if exc.details else None
        if not isinstance(reason, str) or not reason:
            reason = "storage_failure"
        return _row(
            "sqlite_integrity",
            CheckStatus.ERROR,
            current=(
                "数据库文件存在但无法执行只读完整性检查"
                f"（reason: {reason}）"
            ),
            impact="数据库可能损坏或不可识别",
            remediation="检查数据库文件损坏情况并从备份恢复",
        )
    integrity_ok = all(str(issue.detail) == "ok" for issue in issues)
    if integrity_ok and not violations:
        return _row(
            "sqlite_integrity",
            CheckStatus.OK,
            current="只读完整性检查通过（integrity_check ok；无失效外键引用）",
            impact="无",
            remediation="无需处理",
        )
    problem_count = 0 if integrity_ok else len(issues)
    fk_tables = sorted({violation.table for violation in violations})
    detail = []
    if problem_count:
        detail.append(f"integrity_check 发现 {problem_count} 个问题")
    if violations:
        detail.append(
            f"外键检查发现 {len(violations)} 个失效引用"
            + (f"（涉及表：{', '.join(fk_tables)}）" if fk_tables else "")
        )
    return _row(
        "sqlite_integrity",
        CheckStatus.ERROR,
        current="；".join(detail),
        impact="数据库存在损坏或引用不一致风险",
        remediation="从备份恢复数据库或联系运维修复",
    )


def _check_pending_recovery(assembly: _Assembly) -> CheckRow | None:
    facts = assembly.facts
    if facts is None or assembly.paths is None:
        return None
    if facts.schema_status is not bootstrap.SchemaStatus.CURRENT:
        return None  # schema 非 CURRENT：不读取业务表（fail-closed）
    database = _database(assembly)
    assert database is not None
    try:
        pending = SQLiteMutationJournalRepository(database).list_pending()
    except CommerceOpsError:
        return _row(
            "pending_recovery",
            CheckStatus.ERROR,
            current="无法读取遗留 pending journal（存储读取失败或记录损坏）",
            impact="遗留恢复事项不可判定（fail-closed）",
            remediation="检查数据库与 journal 存储状态后重试",
        )
    count = len(pending)
    if count == 0:
        return _row(
            "pending_recovery",
            CheckStatus.OK,
            current="无遗留 pending journal（启动恢复无事可做）",
            impact="无",
            remediation="无需处理",
        )
    return _row(
        "pending_recovery",
        CheckStatus.WARNING,
        current=(
            f"存在 {count} 条遗留 pending journal"
            "（启动恢复将补齐；本命令不执行恢复）"
        ),
        impact="存在未完成写入的中断事务（可恢复），等待启动恢复处理",
        remediation="重启 web/worker 触发启动恢复后复查；长期存在需排查",
    )


def _check_lock_state(assembly: _Assembly) -> CheckRow | None:
    if assembly.paths is None:
        return None
    lock_path = assembly.paths.db_path + _LOCK_FILE_SUFFIX
    try:
        os.lstat(lock_path)
    except FileNotFoundError:
        return _row(
            "lock_state",
            CheckStatus.OK,
            current="未发现写锁文件",
            impact="无",
            remediation="无需处理",
        )
    except OSError:
        return _row(
            "lock_state",
            CheckStatus.WARNING,
            current="无法探测写锁文件存在性",
            impact="写锁状态未知",
            remediation="确认数据根可读后重试",
        )
    # 锁文件存在：只读 fd 上做非阻塞 flock 探测（不创建文件；取得即释放）。
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        return _row(
            "lock_state",
            CheckStatus.OK,
            current="未发现写锁文件",
            impact="无",
            remediation="无需处理",
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _row(
                "lock_state",
                CheckStatus.WARNING,
                current="写锁路径被符号链接替换（reason: symlink_lock_file）",
                impact="写锁防护可能被绕过",
                remediation="移除符号链接并恢复受管锁文件",
            )
        if exc.errno == errno.EISDIR:
            return _row(
                "lock_state",
                CheckStatus.WARNING,
                current="写锁路径被目录占位（reason: lock_file_not_regular）",
                impact="写锁不可用",
                remediation="移除目录占位并恢复受管锁文件",
            )
        return _row(
            "lock_state",
            CheckStatus.INFO,
            current="写锁文件存在但当前进程无法打开探测（权限隔离属正常）",
            impact="仅信息：锁占用状态未探测",
            remediation="无需处理",
        )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return _row(
                    "lock_state",
                    CheckStatus.INFO,
                    current=(
                        "写锁文件存在且正被另一进程占用"
                        "（写入进行中属正常；异常残留判定需部署进程上下文）"
                    ),
                    impact="仅信息：锁占用状态",
                    remediation="无需处理",
                )
            if exc.errno == errno.EINTR:
                return _row(
                    "lock_state",
                    CheckStatus.INFO,
                    current="写锁占用探测被信号中断（可重试）",
                    impact="仅信息：锁占用状态未确认",
                    remediation="无需处理",
                )
            return _row(
                "lock_state",
                CheckStatus.WARNING,
                current="写锁占用探测失败（未知原因）",
                impact="锁占用状态未知",
                remediation="重试或联系运维排查",
            )
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return _row(
            "lock_state",
            CheckStatus.INFO,
            current=(
                "写锁文件存在但当前未被占用"
                "（S1-04B 正常残留：进程退出自动释放，无碍）"
            ),
            impact="仅信息：锁文件残留属正常",
            remediation="无需处理",
        )
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _read_users_file(path: str) -> tuple[frozenset[str], int, str | None]:
    """只读解析 users 文件用户名集合（只取每行首列；行内哈希永不外泄）。

    返回 ``(entries, malformed_count, error_reason)``；``error_reason`` 非 None
    表示无法核对（missing/unreadable/too_large），此时另两项为 0。
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read(_MAX_USERS_FILE_BYTES + 1)
    except OSError:
        return frozenset(), 0, "unreadable"
    except UnicodeDecodeError:
        return frozenset(), 0, "unreadable"
    if len(content) > _MAX_USERS_FILE_BYTES:
        return frozenset(), 0, "too_large"
    entries: set[str] = set()
    malformed = 0
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        # 受管格式：``username hash`` 每行一个（A6 合同）；首列必须是合法用户名。
        if len(parts) < 2 or not is_valid_username(parts[0]):
            malformed += 1
            continue
        entries.add(parts[0])
    return frozenset(entries), malformed, None


def _check_users_consistency(assembly: _Assembly) -> CheckRow | None:
    facts = assembly.facts
    if facts is None or assembly.paths is None:
        return None
    if facts.schema_status is not bootstrap.SchemaStatus.CURRENT:
        return None  # users 表属 migration 14；schema 非 CURRENT 不读取业务表
    database = _database(assembly)
    assert database is not None
    try:
        accounts = SQLiteUserRepository(database).list()
    except CommerceOpsError:
        return _row(
            "users_consistency",
            CheckStatus.ERROR,
            current="SQLite 用户记录读取失败（存储损坏或不可用）",
            impact="无法判定用户一致性，登录授权可能受影响",
            remediation="检查用户存储损坏原因或恢复数据库",
        )
    enabled = frozenset(user.username for user in accounts if user.enabled)
    known = frozenset(user.username for user in accounts)
    total = len(known)
    enabled_count = len(enabled)

    users_file = assembly.environ.get(USERS_FILE_ENV)
    if users_file is None or not str(users_file).strip():
        return _row(
            "users_consistency",
            CheckStatus.OK,
            current=(
                f"SQLite 用户记录可读（启用 {enabled_count} / 共 {total}）；"
                "未配置 Caddy users 文件（非部署环境，不做文件侧比对）"
            ),
            impact="无",
            remediation="无需处理",
        )

    try:
        exists = os.path.isfile(users_file)
    except OSError:
        exists = False
    if not exists:
        return _row(
            "users_consistency",
            CheckStatus.ERROR,
            current="配置的 Caddy users 文件不存在（users_file_missing）",
            impact="不存在可用的 Basic Auth 条目（启用用户无法登录或认证未配置）",
            remediation="运行 commerce-ops user add 创建启用用户并生成 users.caddy",
        )
    entries, malformed, error_reason = _read_users_file(users_file)
    if error_reason is not None:
        return _row(
            "users_consistency",
            CheckStatus.WARNING,
            current=(
                "无法读取配置的 Caddy users 文件进行比对"
                f"（reason: {error_reason}；不读取/不输出文件内容）"
            ),
            impact="Caddy 侧条目无法核对，可能掩盖缺失/孤儿条目",
            remediation="确认运行身份可读受管 users 文件且大小/编码正常",
        )
    if not entries:
        return _row(
            "users_consistency",
            CheckStatus.ERROR,
            current="配置的 Caddy users 文件为空（users_file_empty）",
            impact="不存在可用的 Basic Auth 条目",
            remediation="运行 commerce-ops user add 写入启用用户条目",
        )

    error_parts: list[str] = []
    warning_parts: list[str] = []
    missing_enabled = sorted(name for name in enabled if name not in entries)
    if missing_enabled:
        error_parts.append(
            "启用用户缺失对应 Caddy 条目："
            + "、".join(missing_enabled)
        )
    orphans = sorted(name for name in entries if name not in known)
    if orphans:
        warning_parts.append("Caddy 文件中存在孤儿条目（SQLite 无此用户）：" + "、".join(orphans))
    missing_disabled = sorted(name for name in known - enabled if name not in entries)
    if missing_disabled:
        warning_parts.append(
            "已禁用用户缺失对应 Caddy 条目（disable 语义应保留条目）："
            + "、".join(missing_disabled)
        )
    if malformed:
        warning_parts.append(f"users 文件含 {malformed} 行无法识别的条目（内容不外泄）")

    if error_parts:
        return _row(
            "users_consistency",
            CheckStatus.ERROR,
            current="；".join(error_parts + warning_parts)
            or "SQLite 用户与 Caddy 条目不一致",
            impact="启用用户无法通过 Basic Auth 登录（安全边界阻断）",
            remediation=(
                "运行 commerce-ops user update/add 重写 users.caddy 对应条目"
                "（含候选组合 validate 与受管 reload）"
            ),
        )
    if warning_parts:
        return _row(
            "users_consistency",
            CheckStatus.WARNING,
            current="；".join(warning_parts),
            impact="Caddy 侧存在不受 SQLite 管理的条目或异常残留，需人工核对",
            remediation="核对 users.caddy 与 SQLite 用户记录并收敛为一致状态",
        )
    return _row(
        "users_consistency",
        CheckStatus.OK,
        current=(
            f"SQLite 用户（启用 {enabled_count} / 共 {total}）"
            "与 Caddy users 条目一致"
        ),
        impact="无",
        remediation="无需处理",
    )


def _check_audit_recent(assembly: _Assembly) -> CheckRow | None:
    facts = assembly.facts
    if facts is None or assembly.paths is None:
        return None
    if facts.schema_status is not bootstrap.SchemaStatus.CURRENT:
        return None  # schema 非 CURRENT：不读取审计表
    database = _database(assembly)
    assert database is not None
    try:
        events = SQLiteAuditEventRepository(database).list(limit=1)
    except CommerceOpsError:
        return _row(
            "audit_recent",
            CheckStatus.ERROR,
            current="审计存储读取失败（存储损坏或不可用）",
            impact="最近审计可读性受损，影响追溯能力",
            remediation="检查审计存储损坏原因或恢复数据库",
        )
    if not events:
        return _row(
            "audit_recent",
            CheckStatus.OK,
            current="审计存储可读；尚无审计事件（新系统）",
            impact="无",
            remediation="无需处理",
        )
    occurred_at = events[0].occurred_at
    current = "审计存储可读；最近事件时间"
    if isinstance(occurred_at, _dt.datetime):
        current += f" {to_iso8601(occurred_at)}"
    return _row(
        "audit_recent",
        CheckStatus.OK,
        current=current,
        impact="无",
        remediation="无需处理",
    )


_EVALUATORS: dict[str, Callable[[_Assembly], CheckRow | None]] = {
    "runtime_consistency": _check_runtime_consistency,
    "sqlite_integrity": _check_sqlite_integrity,
    "schema_version": _check_schema_version,
    "pending_recovery": _check_pending_recovery,
    "lock_state": _check_lock_state,
    "users_consistency": _check_users_consistency,
    "audit_recent": _check_audit_recent,
}


# ---------------------------------------------------------------------------
# 评估入口（机器面；不输出、不抛受控错误）
# ---------------------------------------------------------------------------


def _evaluate(
    check_ids: tuple[str, ...],
    command: str,
    config: RuntimeConfig,
    environ: Mapping[str, str],
) -> DoctorReport:
    assembly = _assemble(config, environ)
    rows: list[CheckRow] = []
    for check_id in check_ids:
        evaluator = _EVALUATORS.get(check_id)
        if evaluator is None:  # 只评估已实现的本地产物；部署/预留项不在本机面
            continue
        try:
            row = evaluator(assembly)
        except Exception:  # noqa: BLE001 —— 行级兜底：永不外泄 repr/路径
            row = _unexpected_row(check_id)
        if row is not None:
            rows.append(row)
    return DoctorReport(
        command=command,
        mode=_mode_token(assembly),
        rows=tuple(rows),
        generated_at=to_iso8601(utc_now()),
    )


def evaluate_status(
    config: RuntimeConfig, *, environ: Mapping[str, str] | None = None
) -> DoctorReport:
    """评估 ``system status`` 子集（只读机器报告；配置须已通过词法校验）。"""
    if not isinstance(config, RuntimeConfig):
        raise TypeError("config must be a RuntimeConfig instance")
    return _evaluate(
        STATUS_CHECK_IDS,
        STATUS_COMMAND,
        config,
        dict(os.environ) if environ is None else dict(environ),
    )


def evaluate_doctor(
    config: RuntimeConfig, *, environ: Mapping[str, str] | None = None
) -> DoctorReport:
    """评估 ``system doctor`` 全部本地检查（只读机器报告）。"""
    if not isinstance(config, RuntimeConfig):
        raise TypeError("config must be a RuntimeConfig instance")
    return _evaluate(
        DOCTOR_CHECK_IDS,
        DOCTOR_COMMAND,
        config,
        dict(os.environ) if environ is None else dict(environ),
    )


# ---------------------------------------------------------------------------
# CLI 面（中文输出 / --json；中文错误面）
# ---------------------------------------------------------------------------


def _config_error_text(exc: ConfigurationError) -> str:
    reason = exc.details.get("reason") if exc.details else None
    if not isinstance(reason, str):
        reason = "invalid"
    reason_zh = _CONFIG_REASON_ZH.get(reason, "不符合词法校验规则")
    return (
        "系统命令无法运行：数据根环境变量配置无效"
        f"（{reason_zh}）。请设置正确的 COMMERCE_OPS_DATA_ROOT 与"
        " COMMERCE_OPS_SECRETS_ROOT 后重试。"
    )


def _status_text(report: DoctorReport) -> str:
    lines: list[str] = []
    lines.append("平台只读状态（commerce-ops system status）")
    lines.append(f"- 运行模式：{_mode_zh(report.mode)}")
    for row in report.rows:
        lines.append(f"- {row.subject}（{row.id}）：{row.current}")
    lines.append(
        "- Web/Worker 服务：未部署"
        "（本命令不读取 systemd/心跳；部署运行态由 deploy status/doctor 提供）"
    )
    lines.append(
        f"- 结论：error {report.errors} 项，warning {report.warnings} 项"
    )
    lines.append("- 完整检查明细请运行 commerce-ops system doctor")
    return "\n".join(lines)


def _doctor_text(report: DoctorReport) -> str:
    lines: list[str] = []
    lines.append("平台只读诊断（commerce-ops system doctor）")
    for row in report.rows:
        lines.append(
            f"[{row.status.value}] {row.id}（{row.subject}）：{row.current}"
        )
        if row.impact and row.status is not CheckStatus.OK:
            lines.append(f"    影响：{row.impact}")
        if row.remediation and row.status is not CheckStatus.OK:
            lines.append(f"    建议：{row.remediation}")
    not_run = [
        spec
        for spec in CHECK_CATALOG
        if spec.id not in {row.id for row in report.rows}
    ]
    if not_run:
        notes = []
        for spec in not_run:
            if spec.scope is CheckScope.DEPLOYMENT:
                reason = "需要部署环境事实，由 deploy doctor 评估"
            elif spec.scope is CheckScope.RESERVED:
                reason = "S7-02 预留启用"
            else:
                reason = "本次未执行，前置状态不满足（见 schema_version 等结论）"
            notes.append(f"{spec.id}（{reason}）")
        lines.append("未执行（不伪称健康）：" + "、".join(notes))
    lines.append(
        f"结论：error {report.errors} 项，warning {report.warnings} 项"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# S7-05A ``system enable-writes``（Admin 显式写入授权；只经 Application 服务）
# ---------------------------------------------------------------------------

_ENABLE_EVENT_PREFIX = "system-enable-writes"

# 前置拒绝（InvalidStateError details.checks）的中文翻译（稳定；未知 token 原样）。
_REFUSAL_ZH: dict[str, str] = {
    "binding_fixture_mismatch": "证据指纹与当前绑定不一致",
    "binding_db_schema_mismatch": "绑定数据库 schema 与当前迁移注册表不一致",
    "system_schema_not_current": "数据库 schema 未处于当前版本",
    "database_version_mismatch": "数据库台账版本与迁移注册表不一致",
    "data_root_layout_unsafe": "数据根受管目录形态异常（缺失/符号链接/占位）",
    "sqlite_integrity_failed": "SQLite 完整性检查未通过",
    "foreign_keys_failed": "SQLite 外键检查发现失效引用",
    "pending_journal_present": "存在遗留 pending 迁移日志",
    "needs_review_journal_present": "存在 needs_review 迁移日志",
    "write_lock_not_free": "全局写锁被占用或状态不可判定",
    "requires_migration_replica_final_report": "报告不是 migration_replica 最终报告",
    "current_binding_required": "当前绑定缺失",
    "artifact_manifest_required": "证据 manifest 缺失",
    "report_blocked": "报告存在阻断项（failed/unknown/missing/stale 非零）",
    "not_final_pass_candidate": "报告未达到 13 维全通过的最终通过候选",
    "binding_probe_failed": "当前绑定无法独立生成",
    "binding_drift": "当前绑定与报告绑定不一致（漂移）",
    "report_invalid": "报告结构/自哈希校验失败",
    "report_unparseable": "报告结构无法解析（缺必需字段或顶层不是对象）",
}

# 配置/存储/证据类失败（ConfigurationError / ConflictError）的中文翻译。
_CONFIG_FAILURE_ZH: dict[str, str] = {
    "storage_unavailable": "写入授权存储不可用",
    "corrupt_authorization": "存储的活动授权记录损坏",
    "duplicate_event_id": "审计事件重复（请更换 event_id 后重试）",
    "encoding_failed": "审计事件编码失败",
    "bundle_path_invalid": "证据 bundle 路径无效",
    "bundle_path_not_absolute": "证据 bundle 必须是绝对路径",
    "bundle_path_symlink": "证据 bundle 路径含符号链接",
    "bundle_missing": "证据 bundle 目录不存在",
    "bundle_unreadable": "证据 bundle 目录不可读",
    "bundle_not_directory": "证据 bundle 路径不是目录",
    "report_missing": "final-gate 报告缺失",
    "report_symlink": "final-gate 报告是符号链接",
    "report_not_regular": "final-gate 报告不是普通文件",
    "report_unreadable": "final-gate 报告不可读",
    "report_too_large": "final-gate 报告超过读取上限",
    "report_invalid_json": "final-gate 报告 JSON 非法（重复键/非有限数值等）",
    "report_not_object": "final-gate 报告顶层不是对象",
    "manifest_missing": "证据 manifest 缺失",
    "manifest_symlink": "证据 manifest 是符号链接",
    "manifest_not_regular": "证据 manifest 不是普通文件",
    "manifest_unreadable": "证据 manifest 不可读",
    "manifest_too_large": "证据 manifest 超过读取上限",
    "manifest_invalid_json": "证据 manifest JSON 非法（重复键/非有限数值等）",
    "manifest_not_object": "证据 manifest 顶层不是对象",
    "invalid_manifest_path": "证据 manifest 含非法路径条目",
    "invalid_manifest_sha256": "证据 manifest 含非法哈希条目",
    "artifact_missing": "证据工件缺失",
    "artifact_symlink": "证据工件是符号链接",
    "artifact_not_regular": "证据工件不是普通文件",
    "artifact_unreadable": "证据工件不可读",
    "artifact_too_large": "证据工件超过读取上限",
    "manifest_hash_mismatch": "证据工件内容与 manifest 声明哈希不一致",
    "origins_unreadable": "origins 目录不可读",
    "origins_symlink": "origins 目录是符号链接",
    "origins_not_directory": "origins 路径不是目录",
    "origins_too_many": "origins 文件过多",
    "invalid_origin_name": "origins 文件名非法",
    "invalid_origin_report": "origins 报告结构非法",
    "origin_id_mismatch": "origins 报告 report_id 与文件名不一致",
    "origin_missing": "复用出处报告缺失",
    "origin_symlink": "复用出处报告是符号链接",
    "origin_not_regular": "复用出处报告不是普通文件",
    "origin_too_large": "复用出处报告超过读取上限",
    "release_source_missing": "当前源码发布来源缺失（无法解析 git HEAD/uv.lock）",
    "lock_file_missing": "依赖锁文件（uv.lock）缺失",
    "lock_file_invalid": "依赖锁文件（uv.lock）形态非法",
    "lock_file_unavailable": "依赖锁文件（uv.lock）不可读",
    "data_root_unavailable": "数据根真实路径不可用",
    "registry_version_mismatch": "迁移注册表与软件版本不一致",
    "not_absolute": "路径参数必须是绝对路径",
}

_SCHEMA_STATUS_ZH: dict[str, str] = {
    "not_initialized": "数据根尚未初始化",
    "missing_database": "数据库文件缺失",
    "fresh": "数据库尚未完成 schema 初始化",
    "behind": "数据库 schema 落后于注册表（需显式迁移）",
    "unreadable": "数据库文件不可读或无法识别",
}


def _parse_occurred_at(value: str | None) -> _dt.datetime:
    """可选 occurred_at：ISO-8601 → UTC aware；缺省当前 UTC；naive/非法拒绝。"""
    if value is None or not value.strip():
        return _dt.datetime.now(_dt.timezone.utc)
    try:
        parsed = _dt.datetime.fromisoformat(value.strip())
    except (TypeError, ValueError):
        raise ConfigurationError(
            "occurred_at 必须是合法 ISO-8601 时间",
            details={"field": "occurred_at", "reason": "invalid_occurred_at"},
        ) from None
    if parsed.tzinfo is None:
        raise ConfigurationError(
            "occurred_at 必须带时区（不允许 naive 时间）",
            details={"field": "occurred_at", "reason": "naive_occurred_at"},
        ) from None
    return parsed.astimezone(_dt.timezone.utc)


def _event_id_default(occurred_at: _dt.datetime) -> str:
    """默认唯一审计事件 id（无空白/控制字符）。"""
    stamp = occurred_at.strftime("%Y%m%dT%H%M%S%f") + "Z"
    return f"cli-{_ENABLE_EVENT_PREFIX}:{stamp}"


def _enable_admin_context(principal: str) -> ExecutionContext:
    """由已授权 OS 主身份构造 CLI Admin 执行上下文（actor 不可由调用方伪造）。"""
    return ExecutionContext(
        actor=principal,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )


def _default_system_operator_authorization() -> Any:
    """生产缺省：真实 OS 用户/root 门禁（有效 euid/用户名实探；构造零副作用）。"""
    from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization

    return SystemOperatorAuthorization()


#: 窄注入 seam（S7-05A）：enable-writes 分派经本工厂取得 OS 门禁；生产缺省为
#: 真实 ``SystemOperatorAuthorization``（真实 euid/用户名探针），测试可替换为
#: 冻结探针工厂（``euid_probe``/``username_probe`` 注入）。缺省**绝不 fake**。
_system_operator_authorization_factory = _default_system_operator_authorization


def _error_reason(exc: CommerceOpsError) -> str:
    details = exc.details
    if not isinstance(details, dict):
        return "unavailable"
    reason = details.get("reason")
    return reason if isinstance(reason, str) and reason else "unavailable"


def _error_details_list(exc: CommerceOpsError) -> tuple[str, ...]:
    details = exc.details
    if not isinstance(details, dict):
        return ()
    checks = details.get("checks")
    if isinstance(checks, (tuple, list)):
        return tuple(str(item) for item in checks if isinstance(item, str))
    return ()


def _zh_reason(reason: str) -> str:
    """reason token → 中文（未知 token 按前缀映射；绝不回显路径/报告正文/输入值）。"""
    if reason in _REFUSAL_ZH:
        return _REFUSAL_ZH[reason]
    if reason in _CONFIG_FAILURE_ZH:
        return _CONFIG_FAILURE_ZH[reason]
    # 复合 token（如 ``binding_drift:source_commit`` / ``report_invalid:self_hash_``
    # ``mismatch``）按稳定前缀映射；前缀未知时保留原 token（仍是稳定机器码，非输入值）。
    if ":" in reason:
        prefix = reason.split(":", 1)[0]
        if prefix in _REFUSAL_ZH:
            return _REFUSAL_ZH[prefix]
    return reason


def _enable_error_text(exc: CommerceOpsError) -> str:
    """enable-writes 受控失败 → 中文 stderr 文本（稳定 token；无路径/正文/repr）。"""
    reason = _error_reason(exc)
    if isinstance(exc, InvalidStateError):
        if reason == "authorization_refused":
            checks = _error_details_list(exc)
            if checks:
                zh = "；".join(_zh_reason(check) for check in checks)
                return f"写入授权前置核验未通过：{zh}"
            return "写入授权前置核验未通过。"
        if reason == "binding_probe_failed":
            details = exc.details if isinstance(exc.details, dict) else {}
            probe_reason = details.get("probe_reason")
            probe_zh = (
                _zh_reason(str(probe_reason))
                if isinstance(probe_reason, str) and probe_reason
                else "当前绑定无法独立生成"
            )
            return f"写入授权被拒绝：{probe_zh}。"
        return f"写入授权被拒绝（{_zh_reason(reason)}）。"
    if exc.code is ErrorCode.CONFLICT:
        return f"写入授权失败：{_CONFIG_FAILURE_ZH.get(reason, '操作冲突')}。"
    # ConfigurationError / 其它受控错误
    zh = _CONFIG_FAILURE_ZH.get(reason)
    if zh is None:
        return "写入授权失败：参数或运行环境不符合授权要求。"
    return f"写入授权失败：{zh}。"


def _enable_schema_refusal_text(status: str) -> str:
    zh = _SCHEMA_STATUS_ZH.get(status, status)
    return (
        "写入授权被拒绝：平台仅在 schema 与迁移注册表一致时接受授权"
        f"（当前状态：{zh}）。"
    )


def _enable_os_user_denied_text() -> str:
    return (
        "写入授权被拒绝：本命令必须以授权系统用户执行"
        "（root 或 commerce-ops 服务用户）。"
    )


_FAILED_INTAKE_REASON_ZH: dict[str, str] = {
    "source_session_missing": "原入库会话不存在",
    "source_not_applying": "原入库会话当前不处于待处置状态",
    "source_session_changed": "原入库会话版本已变化，请重新核对版本",
    "missing_apply_identity": "原入库会话缺少完整失败凭据",
    "child_association_mismatch": "返审会话关联关系不一致",
    "mutation_not_needs_review": "原入库会话当前不满足受控处置条件",
    "maintenance_read_only": "当前维护模式不允许该处置",
    "product_write_required": "当前身份缺少商品写入能力",
}


def _resolve_failed_intake_error_text(exc: CommerceOpsError) -> str:
    """把失败入库处置的受控错误转换为脱敏中文文案。"""
    reason = _error_reason(exc)
    return f"失败入库处置未完成：{_FAILED_INTAKE_REASON_ZH.get(reason, '服务拒绝了该处置请求')}。"


def _non_negative_int(value: str) -> int:
    """argparse 的非负整数类型，避免把 ValueError 暴露到 CLI。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError("必须是非负整数") from None
    if parsed < 0:
        raise ValueError("必须是非负整数")
    return parsed


def _build_failed_apply_review_service(runtime: Any) -> Any:
    """组装受控失败入库处置服务，不复用 Web/AI 组合根。"""
    from commerce_ops.application.intake.recovery_review import (
        IntakeFailedApplyReviewService,
    )
    from commerce_ops.infrastructure.intake import IntakeUploadAdapter
    from commerce_ops.infrastructure.sqlite import SQLiteIntakeSessionRepository
    from commerce_ops.infrastructure.sqlite.intake_recovery import (
        SQLiteIntakeRecoveryRepository,
    )

    return IntakeFailedApplyReviewService(
        sessions=SQLiteIntakeSessionRepository(runtime.database),
        commit=SQLiteIntakeRecoveryRepository(runtime.database),
        media=IntakeUploadAdapter(runtime.data_paths),
        maintenance_gate=runtime.maintenance_gate,
        write_lock=runtime.lock,
    )


def _public_recovery_result(result: Any) -> dict[str, Any]:
    """只投影受控返审结果的稳定、无路径公开字段。"""
    child = getattr(result, "child_session", None)
    if child is None:
        raise ConfigurationError(
            "recovery service returned no child session",
            details={"reason": "invalid_recovery_result"},
        )
    session_id = getattr(child, "session_id", None)
    source_session_id = getattr(child, "recovery_of_session_id", None)
    if not all(
        isinstance(value, str)
        and bool(value)
        and len(value) <= 256
        and all(
            ord(char) >= 0x20 and ord(char) != 0x7F and char not in "/\\"
            for char in value
        )
        for value in (session_id, source_session_id)
    ):
        raise ConfigurationError(
            "recovery service returned invalid session identifiers",
            details={"reason": "invalid_recovery_result"},
        )
    status = getattr(child, "status", None)
    status_value = getattr(status, "value", status)
    if not isinstance(status_value, str) or not status_value:
        raise ConfigurationError(
            "recovery service returned an invalid session status",
            details={"reason": "invalid_recovery_result"},
        )
    version = getattr(child, "version", None)
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise ConfigurationError(
            "recovery service returned an invalid session version",
            details={"reason": "invalid_recovery_result"},
        )
    created = getattr(result, "created", None)
    if not isinstance(created, bool):
        raise ConfigurationError(
            "recovery service returned an invalid creation flag",
            details={"reason": "invalid_recovery_result"},
        )
    return {
        "session_id": session_id,
        "status": status_value,
        "version": version,
        "created": created,
        "source_session_id": source_session_id,
        "review_url": f"/intake/{session_id}",
    }


def _run_resolve_failed_intake(namespace: Any) -> int:
    """``system resolve-failed-intake``：Admin 受控终止并建立返审会话。"""
    # OS 用户门禁必须先于任何配置、数据库或运行时读取。
    try:
        authorization = _system_operator_authorization_factory()
        authorization.require_system_operator()
        principal = authorization.principal_username()
    except CommerceOpsError:
        sys.stderr.write(_enable_os_user_denied_text() + "\n")
        return int(ExitCode.CONFIGURATION)

    source_session_id = str(getattr(namespace, "session_id", "")).strip()
    expected_version = getattr(namespace, "expected_version", None)
    reason = str(getattr(namespace, "reason", "")).strip()
    if not source_session_id or not reason:
        sys.stderr.write("用法错误：session-id 与 reason 不能为空。\n")
        return int(ExitCode.USAGE)
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 0
    ):
        sys.stderr.write("用法错误：expected-version 必须是非负整数。\n")
        return int(ExitCode.USAGE)

    try:
        config = bootstrap.resolve_config(None)
        facts = bootstrap.inspect_runtime(config)
        if facts.schema_status is not bootstrap.SchemaStatus.CURRENT:
            sys.stderr.write(_enable_schema_refusal_text(facts.schema_status.value) + "\n")
            return int(ExitCode.ERROR)
        runtime = bootstrap.open_runtime(config)
        service = _build_failed_apply_review_service(runtime)
        result = service.resolve_failed_apply(
            source_session_id=source_session_id,
            context=_enable_admin_context(principal),
            expected_source_version=expected_version,
            reason=reason,
        )
        payload = _public_recovery_result(result)
    except ConfigurationError as exc:
        sys.stderr.write(_config_error_text(exc) + "\n")
        return int(ExitCode.CONFIGURATION)
    except CommerceOpsError as exc:
        sys.stderr.write(_resolve_failed_intake_error_text(exc) + "\n")
        return int(ExitCode.ERROR)
    except Exception:  # noqa: BLE001 - CLI 安全面禁止异常 repr/路径
        sys.stderr.write("失败入库处置未完成：发生未预期的受控错误。\n")
        return int(ExitCode.ERROR)

    if bool(getattr(namespace, "json", False)):
        sys.stdout.write(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
    else:
        created_text = "已创建" if payload["created"] else "已存在并复用"
        sys.stdout.write(
            "失败入库处置完成（commerce-ops system resolve-failed-intake）\n"
            f"- 返审会话：{payload['session_id']}（{created_text}）\n"
            f"- 状态：{payload['status']}，版本：{payload['version']}\n"
            f"- 原会话：{payload['source_session_id']}\n"
            f"- 审核入口：{payload['review_url']}\n"
        )
    return int(ExitCode.OK)


def _run_enable_writes(namespace: Any) -> int:
    """``system enable-writes`` 分派：Admin 显式授权（绝不执行生产渠道动作）。

    顺序（S7-01 §2.1 / S7-05A）：**OS 用户/root 门禁最先**——未授权 OS 用户在
    读取 env/证据 bundle/打开 DB/任何写入之前即被拒绝，审计 actor 由
    ``principal_username()``（当前 OS 主身份）决定，调用方无法伪造 ``--actor``
    提权（参数已移除）；随后 schema 必须 CURRENT（零写前置）→ 读取受控证据
    bundle → 构造生产绑定探针 → 经 ``WriteAuthorizationService`` 授权（三方
    原子提交）→ 中文结果/错误输出。任何失败都保持原状态（不开放写入）。
    """
    # 1) OS 用户/root 门禁（最先；真实门禁来自 seam 工厂，缺省真实探针）。
    try:
        authorization = _system_operator_authorization_factory()
        authorization.require_system_operator()
        principal = authorization.principal_username()
    except CommerceOpsError:
        sys.stderr.write(_enable_os_user_denied_text() + "\n")
        return int(ExitCode.CONFIGURATION)
    try:
        config = bootstrap.resolve_config(None)
    except ConfigurationError as exc:
        sys.stderr.write(_config_error_text(exc) + "\n")
        return int(ExitCode.CONFIGURATION)
    occurred_at = _parse_occurred_at(getattr(namespace, "occurred_at", None))
    event_id = getattr(namespace, "event_id", None)
    if event_id is None or not str(event_id).strip():
        event_id = _event_id_default(occurred_at)
    paths = DataPaths(config)
    facts = bootstrap.inspect_runtime(config)
    # schema 非 CURRENT：直接拒绝且零写副作用（不创建数据库文件/审计行）。
    if facts.schema_status is not bootstrap.SchemaStatus.CURRENT:
        sys.stderr.write(_enable_schema_refusal_text(facts.schema_status.value) + "\n")
        return int(ExitCode.ERROR)
    bundle_dir = str(getattr(namespace, "bundle", "")).strip()
    source_root = str(getattr(namespace, "source_root", "")).strip()
    reason = str(getattr(namespace, "reason", "")).strip()
    try:
        bundle = EvidenceBundleReader().read(bundle_dir)
        database = SQLiteDatabase(paths.db_path)
        store = SQLiteWriteAuthorizationStore(database)
        service = WriteAuthorizationService(
            system_state_repository=SQLiteSystemStateRepository(database),
            audit_repository=SQLiteAuditEventRepository(database),
            active_authorization_repository=store,
            commit_repository=store,
            health_source=RuntimeHealthSource(
                database=database,
                lock_path=paths.db_path + ".lock",
                managed_dirs=paths.managed_dirs,
            ),
        )
        probe = RuntimeBindingProbe(
            repo_root=source_root,
            config=config,
            manifest_sha256=bundle.manifest_sha256,
        )
        state = service.enable_writes(
            _enable_admin_context(principal),
            reason=reason,
            event_id=str(event_id),
            occurred_at=occurred_at,
            bundle=bundle,
            probe=probe,
        )
    except CommerceOpsError as exc:
        sys.stderr.write(_enable_error_text(exc) + "\n")
        if exc.code is ErrorCode.CONFIGURATION:
            return int(ExitCode.CONFIGURATION)
        return int(ExitCode.ERROR)
    mode = (
        "写入已启用（write_enabled）"
        if state.mode is SystemRuntimeMode.WRITE_ENABLED
        else "维护只读（maintenance_read_only）"
    )
    sys.stdout.write(
        "写入授权完成（commerce-ops system enable-writes）\n"
        f"- 运行模式：{mode}\n"
        f"- 授权人：{principal}\n"
        f"- 授权原因：{reason}\n"
        f"- 授权报告哈希：{bundle.report_sha256}\n"
        "- 证据 bundle 与当前绑定已逐项核验一致；任何漂移会在服务重启时自动降级只读\n"
    )
    return int(ExitCode.OK)


def _run_cli(command: str, as_json: bool) -> int:
    try:
        config = bootstrap.resolve_config(None)
    except ConfigurationError as exc:
        sys.stderr.write(_config_error_text(exc) + "\n")
        return int(ExitCode.CONFIGURATION)
    if command == STATUS_COMMAND:
        report = evaluate_status(config)
    else:
        report = evaluate_doctor(config)
    if as_json:
        sys.stdout.write(
            json.dumps(report.to_public(), ensure_ascii=False, indent=2) + "\n"
        )
    else:
        text = _status_text(report) if command == STATUS_COMMAND else _doctor_text(report)
        sys.stdout.write(text + "\n")
    return int(report.exit_code)


def _system_handler(namespace: Any) -> int:
    """``system`` 叶分派（状态、授权与失败入库处置；required 保证）。"""
    leaf = getattr(namespace, "system_leaf", None)
    if leaf == "enable-writes":
        return _run_enable_writes(namespace)
    if leaf == "resolve-failed-intake":
        return _run_resolve_failed_intake(namespace)
    as_json = bool(getattr(namespace, "json", False))
    if leaf == "status":
        return _run_cli(STATUS_COMMAND, as_json)
    if leaf == "doctor":
        return _run_cli(DOCTOR_COMMAND, as_json)
    # 理论不可达（叶 required=True）；防御性 fallback 为用法错误。
    sys.stderr.write(
        "用法错误：system 需要 status、doctor、enable-writes 或 resolve-failed-intake 子命令。\n"
    )
    return int(ExitCode.USAGE)


def _configure_system(parser: Any) -> None:
    """为 ``system`` 追加状态、授权与失败入库处置叶。"""
    leaves = parser.add_subparsers(
        dest="system_leaf",
        metavar="LEAF",
        title="system 子命令",
        description="平台状态、诊断与写入授权（status / doctor 只读；enable-writes 仅 Admin 显式执行）。",
        required=True,
    )
    status_parser = leaves.add_parser(
        "status",
        help="平台只读状态摘要",
        description="输出数据根解析、运行模式、schema、遗留待恢复与用户一致性摘要。",
    )
    status_parser.add_argument(
        "--json", action="store_true", help="以稳定机器 JSON 输出（schema_version=1）。"
    )
    doctor_parser = leaves.add_parser(
        "doctor",
        help="平台只读诊断（按 check id 输出问题）",
        description="按 check id 运行本地只读检查；部署专属检查明示未执行，不伪称健康。",
    )
    doctor_parser.add_argument(
        "--json", action="store_true", help="以稳定机器 JSON 输出（schema_version=1）。"
    )
    enable_parser = leaves.add_parser(
        "enable-writes",
        help="Admin 显式开放写入（S7-05A：final-gate 证据驱动授权）",
        description=(
            "写入授权（S7-05A）CLI Admin 人工动作：复验 migration_replica final-gate"
            " 报告、当前绑定、证据 bundle 与系统完整性后，把授权记录、"
            " write_enabled 状态与审计在同一事务原子持久化。不接受任何布尔前置"
            " 真值；不执行生产渠道动作。"
        ),
    )
    enable_parser.add_argument(
        "--bundle",
        metavar="DIR",
        required=True,
        help="受控 final-gate 证据 bundle 目录（含报告/manifest/origins；绝对路径）。",
    )
    enable_parser.add_argument(
        "--source-root",
        metavar="DIR",
        required=True,
        help="当前被测源码根（含 .git 与 uv.lock；绝对路径；探针独立派生绑定用）。",
    )
    enable_parser.add_argument(
        "--reason",
        metavar="TEXT",
        required=True,
        help="授权原因（审计 reason；显式必填）。",
    )
    enable_parser.add_argument(
        "--event-id",
        metavar="TOKEN",
        default=None,
        help="审计事件 id（缺省自动生成唯一 id）。",
    )
    enable_parser.add_argument(
        "--occurred-at",
        metavar="ISO8601",
        default=None,
        help="授权时间（缺省当前 UTC；显式传入便于确定性复现）。",
    )
    recovery_parser = leaves.add_parser(
        "resolve-failed-intake",
        help="Admin 受控终止失败入库并建立返审会话",
        description=(
            "仅授权系统用户可执行。严格校验原会话版本，在维护门禁与写锁保护下"
            "建立一个可审核的返审会话；不会重放原入库、不接受 actor 参数。"
        ),
    )
    recovery_parser.add_argument(
        "--session-id",
        metavar="ID",
        required=True,
        help="失败入库原会话 ID。",
    )
    recovery_parser.add_argument(
        "--expected-version",
        metavar="N",
        required=True,
        type=_non_negative_int,
        help="原会话的严格版本号（非负整数）。",
    )
    recovery_parser.add_argument(
        "--reason",
        metavar="TEXT",
        required=True,
        help="人工处置原因（仅传给受控服务，不回显到公开结果）。",
    )
    recovery_parser.add_argument(
        "--json", action="store_true", help="以白名单 JSON 输出返审会话摘要。"
    )


def register(registrar: Registrar) -> None:
    """把 ``system`` 子树注册进给定 Registrar（供最终 main.py 接线调用）。

    幂等性由 Registrar 保证（重复注册同名命令抛 ``DuplicateCommandError``）。
    本函数不修改任何文件/环境/运行态；``enable-writes`` 只在分派时才解析数据根。
    """
    if not isinstance(registrar, Registrar):
        raise TypeError("registrar must be a Registrar instance")
    registrar.register(
        Command(
            name="system",
            help="平台状态、诊断与写入授权（status / doctor / enable-writes）",
            description=(
                "system 命令组：status 输出平台状态摘要，doctor 按 check id 输出"
                " 只读诊断（均支持 --json 稳定机器 schema）；enable-writes 为"
                " S7-05A Admin 显式写入授权（final-gate 证据驱动，三方原子提交）。"
            ),
            handler=_system_handler,
            configure=_configure_system,
        )
    )
