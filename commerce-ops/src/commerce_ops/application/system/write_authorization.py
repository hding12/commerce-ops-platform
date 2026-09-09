"""写入授权核心：S7-05A Admin enable-writes + S7-05B 启动复验（V2 17.3 / S7-03 合同 §4.5/§5）。

本模块提供**唯一**的两条写入授权策略入口：

- ``WriteAuthorizationService.enable_writes``（S7-05A）：CLI Admin 显式开启写入。
- ``StartupWriteAuthorizationService.revalidate``（S7-05B）：WRITE_ENABLED 启动时
  的自动复验——活动授权、证据 bundle、当前绑定、final 报告与实时健康，失败经
  状态+审计事务原子降级只读。两条入口共用同一份 blocker 判定
  （模块函数 ``_assess_blockers`` 派生自 S7-05A 报告/健康规则），**不复制两套
  报告/健康规则**；Web/Worker/CLI 入口只调用本服务，不携带降级规则。

以下段落展开 S7-05A 语义：

本模块把「Admin 显式 enable-writes」冻结为**证据驱动的确定性授权**：

- 命令只接受 CLI Admin 显式 actor/reason/event_id/occurred_at 与**受控
  final-gate evidence bundle**（由读取侧 ``infrastructure.system.evidence_bundle``
  严格解析：限长、拒绝符号链接/非普通文件/重复 JSON 键/NaN/路径逃逸）。调用方
  **不能**传入 ``migration_complete`` / ``schema_current`` 等布尔真值——五个前置
  事实全部由本服务从报告、绑定探针、bundle 与实时系统健康中**派生**。
- 当前生产绑定必须由确定性 ``BindingProbe`` 独立生成（release/runtime/config/
  数据根 + 已归档证据 manifest；生产实现 ``infrastructure.system.binding_probe``，
  绝不在缺源时返回部分值或 fake）；报告内 binding 从不被直接信任。
- 成功授权 = ``ActiveAuthorization``（report_sha256 + 完整 binding + 证据 bundle
  定位与 manifest 哈希 + actor/time/reason）+ ``system_state``（write_enabled）+
  ``audit_events`` 由注入的 ``AuthorizationCommitRepository`` 在**同一 SQLite
  事务**原子提交；失败/重复 event 冲突不留任何半状态。每次调用都先完成完整复验，
  幂等 no-op 只在复验通过且活动授权逐项一致时生效；漂移后必须重新人工授权。
  绑定/证据漂移后必须重新人工授权。
- denied/failure 路径保持原状态并追加审计（审计失败也不开放写入）；审计事件
  event_id 每次尝试唯一，复用旧 id 得 ``ConflictError``。
- 本服务不读取 env/文件/时钟，不做任何文件 IO：bundle 由调用方经读取侧解析后
  传入；探测/健康/存储全部经注入 Port。绝不执行任何生产渠道动作、绝不自动
  开放写入（不存在活动授权时系统保持 MAINTENANCE_READ_ONLY）。

S7-05B（启动复验）语义：

- ``StartupWriteAuthorizationService.revalidate`` 每次进程启动被调用一次：持久
  状态为 ``MAINTENANCE_READ_ONLY`` 时**零证据 IO、零写、零审计**直接返回当前
  状态（首启/迁移期/已降级环境不触碰 bundle/探针/健康）；仅 ``WRITE_ENABLED``
  才复验。
- 复验内容（全部 fail-closed，任一失败即降级）：活动授权记录存在且可读；按其
  ``bundle_dir`` 经读取侧安全重读证据 bundle（artifact 逐项重哈希）；
  ``StartupEvidenceSource`` 独立生成当前绑定；bundle manifest/报告哈希与授权
  记录逐项一致；当前绑定与授权绑定全字段一致；最终报告/健康判定复用 S7-05A
  ``_assess_blockers``（schema/台账/integrity/fk/pending/needs_review/lock 与
  final report 证据有效性）。
- 任何失败都生成**稳定 blocker token**，经 ``SystemStateAuditRepository``
  ``replace_with_audit`` 把 ``system_state`` + 一条 FAILURE 审计**同一事务原子
  降级** ``MAINTENANCE_READ_ONLY``；降级持久化失败则异常向上传播（阻止服务
  启动），绝不伪称已降级。实时健康采集本身不可用（探针抛稳定错误或返回非
  健康对象）同样生成 ``health_unavailable[:detail]`` / ``health_unavailable:invalid_result``
  并走原子降级；非 ``CommerceOpsError`` 的程序错误不吞，向上传播阻止启动。
- 有效同绑定授权（无漂移且健康/报告全部通过）→ 保持 ``WRITE_ENABLED``，返回
  当前状态；**零写、零新审计**——普通同绑定重启不要求重新人工授权（V2 17.3
  “服务重启不能绕过”；S7-03 合同 §4.5）。
- 本服务不读取 env/文件/时钟，不做任何文件 IO：活动授权经注入的读取 Port，
  证据重读与当前绑定生成全部经注入的 ``StartupEvidenceSource``，健康经注入的
  ``RuntimeHealthSource``，降级经注入的 ``SystemStateAuditRepository``。

错误边界：所有公开错误只携带稳定 message 与结构化 details（稳定 token），
不包含路径、报告正文、artifact 内容、secret 值或调用方自由文本的回显。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.acceptance import Binding, check_writable_authorization
from commerce_ops.application.acceptance.canonical import canonical_dumps
from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Source,
    ensure_aware_datetime,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.system.contracts import (
    SystemRuntimeMode,
    SystemRuntimeState,
    SystemStateRepository,
)
from commerce_ops.application.system.write_gate import SystemStateAuditRepository

# ---------------------------------------------------------------- 固定常量

# 审计动作/对象 token（machine token；与 application.audit 合同一致）。
ACTION_ENABLE = "system.enable_writes"
OBJECT_TYPE = "system.authorization"
OBJECT_ID = "active"

# 稳定拒绝原因短语（进审计 reason；不含路径/报告正文/调用方自由文本）。
_REASON_SOURCE_REQUIRED = "write authorization requires the cli source"
_REASON_ADMIN_REQUIRED = "actor lacks the admin capability"
_FAILURE_PREFIX = "write enablement refused: "

# S7-05B 启动复验：审计动作 token 与失败原因前缀（不含路径/正文/输入值）。
ACTION_REVALIDATE = "system.startup_revalidation"
_REVALIDATE_FAILURE_PREFIX = "startup write revalidation failed: "

# 启动复验稳定 blocker token（进审计 reason/checks；不带路径/报告正文/输入值）。
TOKEN_ACTIVE_AUTHORIZATION_MISSING = "active_authorization_missing"
TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE = "active_authorization_unreadable"
TOKEN_EVIDENCE_UNAVAILABLE = "evidence_unavailable"
TOKEN_BUNDLE_MANIFEST_DRIFT = "bundle_manifest_drift"
TOKEN_REPORT_HASH_DRIFT = "report_hash_drift"
TOKEN_HEALTH_UNAVAILABLE = "health_unavailable"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# 稳定细节 token 形状（异常 details.reason 只允许小写字母/数字/下划线开头段）。
_DETAIL_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# 证据 bundle 相对文件名的冻结约定（读取侧与文档一致）。
REPORT_FILE = "final-gate-report.json"
MANIFEST_FILE = "evidence-manifest.json"
ORIGINS_DIR = "origins"


def _clean_reason(value: object, *, field: str = "reason") -> str:
    """必填 reason：非空、无首尾空白、拒绝控制字符（允许内部普通空格）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    return cleaned


def _clean_event_id(value: object) -> str:
    """必填 event_id：非空、无首尾空白、无控制字符/内部空白。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "event_id must be a string",
            details={"field": "event_id", "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "event_id must not be empty",
            details={"field": "event_id", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "event_id must not contain control characters",
            details={"field": "event_id", "reason": "control_characters"},
        )
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "event_id must not contain whitespace",
            details={"field": "event_id", "reason": "whitespace"},
        )
    return cleaned


def _clean_token(value: object, *, field: str, allow_none: bool = False) -> str | None:
    """身份类 token：None（可选时）或非空、无控制字符/内部空白的字符串。"""
    if value is None:
        if allow_none:
            return None
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None or _WHITESPACE_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"{field} must not contain whitespace or control characters",
            details={"field": field, "reason": "invalid_token"},
        )
    return cleaned


def _normalize_sha256(value: object, *, field: str) -> str:
    """64 位小写十六进制 sha256；输入必须已是小写（存储/报告 canonical 形态）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if _SHA256_RE.fullmatch(cleaned) is None:
        raise InvalidArgumentError(
            f"{field} must be a 64-character lowercase hex sha256",
            details={"field": field, "reason": "invalid_sha256"},
        )
    return cleaned


def _validate_bundle_dir(value: object) -> str:
    """bundle 定位：非空、无控制字符/首尾空白（读取侧已保证真实绝对目录）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "bundle_dir must be a string",
            details={"field": "bundle_dir", "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "bundle_dir must not be empty",
            details={"field": "bundle_dir", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "bundle_dir must not contain control characters",
            details={"field": "bundle_dir", "reason": "control_characters"},
        )
    return cleaned


def _artifact_path_ok(path: str) -> bool:
    """与 acceptance 冻结规则一致的**报告内相对路径**形状（仅形状判断）。"""
    if not path or path != path.strip():
        return False
    if _CONTROL_RE.search(path) or "\\" in path or ":" in path:
        return False
    if path.startswith("/") or path.endswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


# ---------------------------------------------------------------- DTO


@dataclass(frozen=True, slots=True, repr=False)
class EvidenceBundleData:
    """读取侧严格解析后的受控 final-gate 证据 bundle（S7-05A，schema v1）。

    字段（全部由 ``infrastructure.system.evidence_bundle.EvidenceBundleReader``
    填充并逐项核验）：

    - ``bundle_dir``：bundle 根的真实绝对目录（已拒绝符号链接/路径逃逸）。
    - ``report_bytes`` / ``report``：``final-gate-report.json`` 的原文与严格
      canonical 解析对象（重复 JSON 键/NaN/非有限数在读取侧即拒绝）。
    - ``manifest``：``evidence-manifest.json`` 解析后的 ``{相对 artifact 路径:
      sha256}``（每个文件已按声明哈希逐项复核、限长、拒绝符号链接/非普通文件）。
    - ``manifest_sha256``：manifest 内容（canonical 形态）的 sha256——证据 bundle
      的确定性指纹，授权记录保存它供重启复验核对 bundle 是否被改写。
    - ``origins``：``origins/<report_id>.json`` 的解析对象（report_id 与文件名
      一致）；报告含 ``reused_from`` 时经它证明复用出处。

    本 DTO 只携带已核验内容；语义判定（类别/维度/自哈希/绑定/复用）由
    ``acceptance.check_writable_authorization`` 完成。``repr`` 不输出任何动态值
    （含 bundle 定位与报告内容）。
    """

    bundle_dir: str
    report_bytes: bytes
    report: Mapping[str, Any]
    manifest: Mapping[str, str]
    manifest_sha256: str
    origins: Mapping[str, Mapping[str, Any]]

    def __post_init__(self) -> None:
        if not isinstance(self.bundle_dir, str):
            raise InvalidArgumentError(
                "bundle_dir must be a string",
                details={"field": "bundle_dir", "reason": "invalid_type"},
            )
        object.__setattr__(self, "bundle_dir", _validate_bundle_dir(self.bundle_dir))
        if not isinstance(self.report_bytes, bytes) or not self.report_bytes:
            raise InvalidArgumentError(
                "report_bytes must be non-empty bytes",
                details={"field": "report_bytes", "reason": "invalid_type"},
            )
        if not isinstance(self.report, Mapping):
            raise InvalidArgumentError(
                "report must be a parsed object",
                details={"field": "report", "reason": "invalid_type"},
            )
        if not isinstance(self.manifest, Mapping):
            raise InvalidArgumentError(
                "manifest must be a parsed object",
                details={"field": "manifest", "reason": "invalid_type"},
            )
        for raw_path, raw_sha in self.manifest.items():
            if not isinstance(raw_path, str) or not _artifact_path_ok(raw_path):
                raise InvalidArgumentError(
                    "manifest contains an unsafe artifact path",
                    details={"field": "manifest", "reason": "invalid_artifact_path"},
                )
            if not isinstance(raw_sha, str) or _SHA256_RE.fullmatch(raw_sha) is None:
                raise InvalidArgumentError(
                    "manifest contains an invalid artifact hash",
                    details={"field": "manifest", "reason": "invalid_artifact_sha256"},
                )
        object.__setattr__(
            self,
            "manifest_sha256",
            _normalize_sha256(self.manifest_sha256, field="manifest_sha256"),
        )
        if not isinstance(self.origins, Mapping):
            raise InvalidArgumentError(
                "origins must be a parsed object",
                details={"field": "origins", "reason": "invalid_type"},
            )
        for report_id, origin in self.origins.items():
            if not isinstance(report_id, str) or not report_id:
                raise InvalidArgumentError(
                    "origin key must be a non-empty report_id",
                    details={"field": "origins", "reason": "invalid_origin_key"},
                )
            if not isinstance(origin, Mapping):
                raise InvalidArgumentError(
                    "origin value must be a parsed report object",
                    details={"field": "origins", "reason": "invalid_origin_report"},
                )

    @property
    def report_sha256(self) -> str:
        """报告自哈希（读取侧只做 canonical 解析；形状在此归一校验）。"""
        stored = self.report.get("report_sha256")
        return _normalize_sha256(stored, field="report.report_sha256")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class ActiveAuthorization:
    """持久化的**唯一活动写入授权**（S7-05A；对应 migration 17 单行表）。

    - ``report_sha256``：被授权 migration_replica final-gate 报告的自哈希。
    - ``binding``：授权时核验过的完整绑定（报告 binding 与生产探针逐字段一致）。
    - ``bundle_dir``：证据 bundle 真实定位（重启复验用它重新读取证据；公开面
      绝不回显）。
    - ``bundle_manifest_sha256``：证据 manifest 的 canonical 哈希（bundle 指纹；
      启动复验据此发现 bundle 被改写）。
    - ``authorized_by`` / ``authorized_at`` / ``reason``：授权 actor / 时间 /
      原因（who / when / why，与 ``SystemRuntimeState`` 元数据同源）。
    """

    report_sha256: str
    binding: Binding
    bundle_dir: str
    bundle_manifest_sha256: str
    authorized_by: str
    authorized_at: datetime
    reason: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "report_sha256", _normalize_sha256(self.report_sha256, field="report_sha256")
        )
        if not isinstance(self.binding, Binding):
            raise InvalidArgumentError(
                "binding must be a Binding",
                details={"field": "binding", "reason": "invalid_type"},
            )
        object.__setattr__(self, "bundle_dir", _validate_bundle_dir(self.bundle_dir))
        object.__setattr__(
            self,
            "bundle_manifest_sha256",
            _normalize_sha256(self.bundle_manifest_sha256, field="bundle_manifest_sha256"),
        )
        object.__setattr__(
            self,
            "authorized_by",
            _clean_token(self.authorized_by, field="authorized_by"),
        )
        if not isinstance(self.authorized_at, datetime):
            raise InvalidArgumentError(
                "authorized_at must be a datetime",
                details={"field": "authorized_at", "reason": "invalid_type"},
            )
        object.__setattr__(
            self, "authorized_at", ensure_aware_datetime(self.authorized_at, field="authorized_at")
        )
        object.__setattr__(self, "reason", _clean_reason(self.reason, field="reason"))

    def matches(
        self,
        *,
        report_sha256: str,
        binding: Binding,
        bundle_dir: str,
        bundle_manifest_sha256: str,
    ) -> bool:
        """与一次新请求逐项一致 → 同一有效授权（幂等 no-op 判据）。"""
        return (
            self.report_sha256 == report_sha256
            and self.binding == binding
            and self.bundle_dir == bundle_dir
            and self.bundle_manifest_sha256 == bundle_manifest_sha256
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"


@dataclass(frozen=True, slots=True)
class RuntimeHealth:
    """enable-writes 前置核验用的当前系统只读健康事实（原始事实；判定由服务）。

    ``None`` 表示该事实不可判定（读取失败/文件异常），一律按 fail-closed 处理。
    全部由 ``RuntimeHealthSource.snapshot()`` 从真实数据根/DB/锁实时采集，
    不由调用方提供布尔结论。
    """

    schema_current: bool | None
    database_version: int | None
    registry_version: int | None
    layout_safe: bool | None
    integrity_ok: bool | None
    foreign_keys_ok: bool | None
    pending_journal_count: int | None
    needs_review_journal_count: int | None
    write_lock_free: bool | None


# ---------------------------------------------------------------- Ports


@runtime_checkable
class BindingProbe(Protocol):
    """确定性当前绑定探针 Port（S7-05A）。

    ``current_binding()`` 从当前 release/runtime/config/数据根与已归档证据
    manifest **独立生成**完整 ``Binding``；任何来源缺失/不可读一律抛稳定
    ``CommerceOpsError``（fail-closed），绝不返回部分绑定或信任报告内 binding。
    生产实现见 ``infrastructure.system.binding_probe``；测试可注入冻结探针。
    """

    def current_binding(self) -> Binding:
        """返回当前生产绑定；来源缺失 → 稳定错误（缺源即 fail-closed）。"""


@runtime_checkable
class RuntimeHealthSource(Protocol):
    """当前系统健康事实采集 Port（S7-05A）。"""

    def snapshot(self) -> RuntimeHealth:
        """实时采集一次健康快照（只读、无副作用）。"""


@runtime_checkable
class ActiveAuthorizationRepository(Protocol):
    """活动授权记录读取 Port（S7-05A）。

    ``get_active()`` 返回当前持久活动授权；无行返回 ``None``；损坏/篡改行
    fail-closed（稳定 ``CommerceOpsError``）。实现位于
    ``infrastructure.system.authorization_repository``。
    """

    def get_active(self) -> ActiveAuthorization | None:
        """返回唯一活动授权；无授权时返回 None。"""


@runtime_checkable
class AuthorizationCommitRepository(Protocol):
    """授权 + 状态 + 审计**同一事务原子写** Port（S7-05A）。

    ``commit_authorization(state, authorization, event)`` 在同一个
    SQLiteDatabase.transaction 内原子写入：``write_authorization`` 单行
    （upsert，保持唯一活动授权）+ ``system_state``（upsert）+ ``audit_events``
    （append）。任一步失败整体回滚：旧状态/旧授权保持、无成功审计、绝无
    状态/授权/审计半写；重复 ``event_id`` 抛 ``ConflictError``。实现位于
    ``infrastructure.system.authorization_repository``。
    """

    def commit_authorization(
        self,
        state: SystemRuntimeState,
        authorization: ActiveAuthorization,
        event: AuditEvent,
    ) -> None:
        """在同一事务内原子写授权记录 + 系统状态 + 审计事件。"""


# ---------------------------------------------------------------- 共享 blocker 判定

# S7-05A/05B 共用的一份「健康 + 报告/证据/绑定」blocker 规则（稳定 token；空 =
# 通过）。S7-05B 启动复验与 S7-05A enable-writes 都从这里派生，不复制第二套
# 报告/健康规则。


def _assess_blockers(
    health: RuntimeHealth,
    bundle: EvidenceBundleData,
    probe_binding: Binding,
) -> tuple[str, ...]:
    """核验实时健康 + 报告/证据/当前绑定；返回稳定 blocker token（空=通过）。

    规则内容与 S7-05A ``WriteAuthorizationService`` 冻结语义完全一致：

    - 实时健康（schema 当前、数据库版本==注册表、布局安全、integrity/fk、
      pending/needs_review 零遗留、写锁空闲）任一不成立 → 对应稳定 token。
    - bundle manifest 指纹与探针 fixture_hash 不一致 → ``binding_fixture_mismatch``
      （防 bundle 被改写后探针/读取不一致）。
    - 探针数据根 db_schema_version 与注册表版本不一致 → ``binding_db_schema_mismatch``。
    - final-gate 报告纯判定（acceptance，fail-closed）：报告结构/自哈希/类别/维度/
      绑定漂移/evidence 状态任一不通过 → 对应稳定 reason；畸形报告折叠为
      ``report_unparseable``，绝不外泄解析异常。
    """
    blockers: list[str] = []
    # —— 实时系统健康（原始事实，全部 fail-closed）——
    if health.schema_current is not True:
        blockers.append("system_schema_not_current")
    if (
        health.database_version is None
        or health.registry_version is None
        or health.database_version != health.registry_version
    ):
        blockers.append("database_version_mismatch")
    if health.layout_safe is not True:
        blockers.append("data_root_layout_unsafe")
    if health.integrity_ok is not True:
        blockers.append("sqlite_integrity_failed")
    if health.foreign_keys_ok is not True:
        blockers.append("foreign_keys_failed")
    if health.pending_journal_count is None or health.pending_journal_count > 0:
        blockers.append("pending_journal_present")
    if health.needs_review_journal_count is None or health.needs_review_journal_count > 0:
        blockers.append("needs_review_journal_present")
    if health.write_lock_free is not True:
        blockers.append("write_lock_not_free")
    # —— bundle 指纹与探针/注册表一致性（防御接线与注入错误）——
    if probe_binding.fixture_hash != bundle.manifest_sha256:
        blockers.append("binding_fixture_mismatch")
    registry_version = health.registry_version
    if registry_version is not None and probe_binding.data_root.db_schema_version != str(
        registry_version
    ):
        blockers.append("binding_db_schema_mismatch")
    # —— final-gate 报告/证据/绑定纯判定（acceptance，fail-closed）——
    # acceptance.verify_report 对缺顶层必需键的畸形报告会抛 KeyError（其
    # 内容性保障承诺不覆盖空对象）；此处把它折叠为稳定 blocker，绝不外泄。
    try:
        verdict = check_writable_authorization(
            bundle.report_bytes,
            current_binding=probe_binding,
            artifact_manifest=dict(bundle.manifest),
            reuse_origins={key: dict(value) for key, value in bundle.origins.items()},
        )
    except (KeyError, TypeError, ValueError):
        verdict = None
        blockers.append("report_unparseable")
    if verdict is not None and not verdict.holds:
        blockers.extend(sorted(set(verdict.reasons)))
    return tuple(sorted(set(blockers)))


# ---------------------------------------------------------------- 服务


class WriteAuthorizationService:
    """S7-05A Admin 写入授权服务（无 IO；全部依赖注入）。

    依赖（均为 Port/实现，构造即窄校验）：

    - ``system_state_repository``：实时读取持久运行模式（``SystemStateRepository``）。
    - ``audit_repository``：denied/failure 审计事件（``AuditEventRepository``）。
    - ``active_authorization_repository``：活动授权读取（幂等比较/启动复验用）。
    - ``commit_repository``：成功授权的三方原子提交
      （``AuthorizationCommitRepository``）。
    - ``health_source``：实时系统健康事实（``RuntimeHealthSource``）。

    ``enable_writes`` 另以参数接收每次操作独立的 ``probe``（绑定随本次 bundle
    的 manifest 指纹变化）与已读取的 ``bundle``。详见模块 docstring。
    """

    def __init__(
        self,
        *,
        system_state_repository: SystemStateRepository,
        audit_repository: AuditEventRepository,
        active_authorization_repository: ActiveAuthorizationRepository,
        commit_repository: AuthorizationCommitRepository,
        health_source: RuntimeHealthSource,
    ) -> None:
        if not isinstance(system_state_repository, SystemStateRepository):
            raise InvalidArgumentError(
                "write authorization service requires a SystemStateRepository",
                details={"field": "system_state_repository", "reason": "invalid_type"},
            )
        if not isinstance(audit_repository, AuditEventRepository):
            raise InvalidArgumentError(
                "write authorization service requires an AuditEventRepository",
                details={"field": "audit_repository", "reason": "invalid_type"},
            )
        if not isinstance(active_authorization_repository, ActiveAuthorizationRepository):
            raise InvalidArgumentError(
                "write authorization service requires an ActiveAuthorizationRepository",
                details={"field": "active_authorization_repository", "reason": "invalid_type"},
            )
        if not isinstance(commit_repository, AuthorizationCommitRepository):
            raise InvalidArgumentError(
                "write authorization service requires an AuthorizationCommitRepository",
                details={"field": "commit_repository", "reason": "invalid_type"},
            )
        if not isinstance(health_source, RuntimeHealthSource):
            raise InvalidArgumentError(
                "write authorization service requires a RuntimeHealthSource",
                details={"field": "health_source", "reason": "invalid_type"},
            )
        self._system_state_repository = system_state_repository
        self._audit_repository = audit_repository
        self._active_authorization_repository = active_authorization_repository
        self._commit_repository = commit_repository
        self._health_source = health_source

    # -------------------------------------------------------- enable_writes

    def enable_writes(
        self,
        context: ExecutionContext,
        *,
        reason: str,
        event_id: str,
        occurred_at: datetime,
        bundle: EvidenceBundleData,
        probe: BindingProbe,
    ) -> SystemRuntimeState:
        """CLI Admin 显式开放写入（S7-03 合同 §5 复验 + 原子授权）。

        - 只接受 ``Source.CLI`` 且含 ``Capability.ADMIN`` 的上下文、非空 reason、
          显式 event_id 与 timezone-aware occurred_at；证据 bundle 由读取侧解析。
        - 当前绑定由 ``probe`` 独立生成，报告/证据/bundle/系统健康逐项复验；
          任一失败保持原状态并追加 failure 审计（审计失败也不开放写入）。
        - 成功：``ActiveAuthorization`` + ``system_state(write_enabled)`` +
          success 审计经 ``commit_repository`` **同一事务**原子提交。
        - **每次调用都先完成完整复验**（绑定探针 + 报告/证据/健康）；仅当完整
          复验通过、系统已为 ``write_enabled`` 且活动授权与本次请求逐项一致时
          才幂等 no-op 返回当前状态（不写状态/授权、不追加审计）——已启用后
          出现健康漂移/报告失效/证据篡改仍稳定拒绝，绝不跳过复验直接放行。
          漂移后必须重新人工授权。
        """
        cleaned_reason, cleaned_event_id, aware_at = self._prepare_arguments(
            context, reason=reason, event_id=event_id, occurred_at=occurred_at, bundle=bundle
        )
        if not isinstance(probe, BindingProbe):
            raise InvalidArgumentError(
                "probe must be a BindingProbe",
                details={"field": "probe", "reason": "invalid_type"},
            )
        self._require_authorization(context, event_id=cleaned_event_id, occurred_at=aware_at)

        # —— 完整复验（每次调用都执行；幂等 no-op 不跳过）——
        probe_binding = self._probe_binding(
            probe, context=context, event_id=cleaned_event_id, occurred_at=aware_at
        )
        blockers = self._collect_blockers(bundle, probe_binding)
        if blockers:
            self._append_failure(
                context,
                event_id=cleaned_event_id,
                occurred_at=aware_at,
                reason=f"{_FAILURE_PREFIX}{blockers[0]}",
            )
            raise InvalidStateError(
                "write authorization preconditions are not satisfied",
                details={"reason": "authorization_refused", "checks": blockers},
            )

        current = self._system_state_repository.get()
        if current.mode is SystemRuntimeMode.WRITE_ENABLED:
            active = self._active_authorization_repository.get_active()
            if active is not None and active.matches(
                report_sha256=bundle.report_sha256,
                binding=probe_binding,
                bundle_dir=bundle.bundle_dir,
                bundle_manifest_sha256=bundle.manifest_sha256,
            ):
                return current  # 完整复验已通过 + 同一有效授权 → 幂等 no-op

        target = SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=aware_at,
            updated_by=context.actor,
            reason=cleaned_reason,
        )
        authorization = ActiveAuthorization(
            report_sha256=bundle.report_sha256,
            binding=probe_binding,
            bundle_dir=bundle.bundle_dir,
            bundle_manifest_sha256=bundle.manifest_sha256,
            authorized_by=context.actor,
            authorized_at=aware_at,
            reason=cleaned_reason,
        )
        event = AuditEvent.from_context(
            context,
            event_id=cleaned_event_id,
            action=ACTION_ENABLE,
            object_type=OBJECT_TYPE,
            object_id=OBJECT_ID,
            result=AuditResult.SUCCESS,
            change_summary={
                "previous_mode": current.mode.value,
                "new_mode": target.mode.value,
                "report_sha256": authorization.report_sha256,
                "bundle_manifest_sha256": authorization.bundle_manifest_sha256,
            },
            reason=cleaned_reason,
            occurred_at=aware_at,
        )
        self._commit_repository.commit_authorization(target, authorization, event)
        return target

    # -------------------------------------------------------- 内部

    def _prepare_arguments(
        self,
        context: object,
        *,
        reason: object,
        event_id: object,
        occurred_at: object,
        bundle: object,
    ) -> tuple[str, str, datetime]:
        """结构校验（先于授权/审计；失败即 InvalidArgumentError，不产生审计）。"""
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        if not isinstance(bundle, EvidenceBundleData):
            raise InvalidArgumentError(
                "bundle must be an EvidenceBundleData",
                details={"field": "bundle", "reason": "invalid_type"},
            )
        cleaned_reason = _clean_reason(reason)
        cleaned_event_id = _clean_event_id(event_id)
        aware_at = _require_explicit_aware(occurred_at, field="occurred_at")
        return cleaned_reason, cleaned_event_id, aware_at

    def _require_authorization(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
    ) -> None:
        """CLI Admin 判定；未通过追加 denied 审计后抛 PermissionDeniedError。"""
        if context.source is not Source.CLI:
            self._append_denied(
                context, event_id=event_id, occurred_at=occurred_at, reason=_REASON_SOURCE_REQUIRED
            )
            raise PermissionDeniedError(
                _REASON_SOURCE_REQUIRED,
                details={"reason": "cli_source_required"},
            )
        if not context.has_capability(Capability.ADMIN):
            self._append_denied(
                context, event_id=event_id, occurred_at=occurred_at, reason=_REASON_ADMIN_REQUIRED
            )
            raise PermissionDeniedError(
                _REASON_ADMIN_REQUIRED,
                details={"reason": "admin_capability_required"},
            )

    def _probe_binding(
        self,
        probe: BindingProbe,
        *,
        context: ExecutionContext,
        event_id: str,
        occurred_at: datetime,
    ) -> Binding:
        """独立生成当前绑定；探针来源缺失 → failure 审计 + InvalidStateError。"""
        try:
            binding = probe.current_binding()
        except CommerceOpsError as exc:
            reason = self._probe_reason(exc)
            self._append_failure(
                context,
                event_id=event_id,
                occurred_at=occurred_at,
                reason=f"{_FAILURE_PREFIX}binding_probe_failed:{reason}",
            )
            raise InvalidStateError(
                "current binding could not be determined",
                details={"reason": "binding_probe_failed", "probe_reason": reason},
            ) from exc
        if not isinstance(binding, Binding):
            self._append_failure(
                context,
                event_id=event_id,
                occurred_at=occurred_at,
                reason=f"{_FAILURE_PREFIX}binding_probe_failed:invalid_result",
            )
            raise InvalidStateError(
                "binding probe returned an invalid binding",
                details={"reason": "binding_probe_failed", "probe_reason": "invalid_result"},
            )
        return binding

    def _probe_reason(self, exc: CommerceOpsError) -> str:
        details = exc.details
        reason = details.get("reason") if isinstance(details, Mapping) else None
        if isinstance(reason, str) and reason and _CONTROL_RE.search(reason) is None:
            return reason
        return "unavailable"

    def _collect_blockers(
        self, bundle: EvidenceBundleData, probe_binding: Binding
    ) -> tuple[str, ...]:
        """S7-05A 判定：实时健康 + 报告/证据/绑定 → 稳定 blocker token（空=通过）。

        委托模块级 ``_assess_blockers``（S7-05B 启动复验共用同一份规则，不复制
        第二套报告/健康判定）。
        """
        return _assess_blockers(
            self._health_source.snapshot(), bundle, probe_binding
        )

    def _append_denied(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        reason: str,
    ) -> None:
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=ACTION_ENABLE,
            object_type=OBJECT_TYPE,
            object_id=OBJECT_ID,
            result=AuditResult.DENIED,
            reason=reason,
            occurred_at=occurred_at,
        )
        self._audit_repository.append(event)

    def _append_failure(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        reason: str,
    ) -> None:
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=ACTION_ENABLE,
            object_type=OBJECT_TYPE,
            object_id=OBJECT_ID,
            result=AuditResult.FAILURE,
            reason=reason,
            occurred_at=occurred_at,
        )
        self._audit_repository.append(event)


# ---------------------------------------------------------------- S7-05B 启动复验


def _detail_reason_token(exc: CommerceOpsError) -> str | None:
    """从稳定错误 details 提取 shape 受限细节 token（无匹配 → None）。"""
    details = exc.details
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if isinstance(reason, str) and _DETAIL_TOKEN_RE.fullmatch(reason) is not None:
        return reason
    return None


@dataclass(frozen=True, slots=True, repr=False)
class StartupEvidence:
    """S7-05B 一次启动复验的基础设施证据（只读采集；不含任何降级/判定策略）。

    - ``bundle``：按被复验授权记录的 ``bundle_dir`` 重新安全读取/逐项哈希复核
      后的证据 bundle（``EvidenceBundleData``；由 ``StartupEvidenceSource`` 产生）。
    - ``current_binding``：从当前 release/runtime/config/数据根独立生成的当前
      绑定（绝不信任报告内 binding）。

    证据一律以传入 ``collect`` 的活动授权为**输入**派生，输出不回显授权身份：
    判定锚点始终是服务从 ``ActiveAuthorizationRepository`` 读到的当前活动授权
    记录（``StartupWriteAuthorizationService`` 拿它与本证据逐项比较），因此
    不存在「证据携带另一条授权」造成误判的边界。``repr`` 不输出任何动态值
    （含 bundle 定位与报告内容）。
    """

    bundle: EvidenceBundleData
    current_binding: Binding

    def __post_init__(self) -> None:
        if not isinstance(self.bundle, EvidenceBundleData):
            raise InvalidArgumentError(
                "bundle must be an EvidenceBundleData",
                details={"field": "bundle", "reason": "invalid_type"},
            )
        if not isinstance(self.current_binding, Binding):
            raise InvalidArgumentError(
                "current_binding must be a Binding",
                details={"field": "current_binding", "reason": "invalid_type"},
            )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"


@runtime_checkable
class StartupEvidenceSource(Protocol):
    """启动复验证据源 Port（S7-05B）。

    ``collect(authorization)`` 依据作为**输入**的活动授权记录**只读**完成两件事：
    按其记录的 ``bundle_dir`` 重新安全读取证据 bundle（artifact 逐项重哈希），
    并从当前 release/runtime/config/数据根**独立生成当前绑定**。任何来源缺失/
    不可读/被改写一律抛稳定 ``CommerceOpsError``（fail-closed），绝不返回部分
    证据或信任报告内 binding。生产实现见
    ``infrastructure.system.startup_evidence.RuntimeStartupEvidenceSource``；
    测试可注入冻结证据源。

    本 Port **不携带任何降级/授权判定策略**——判定与原子降级只属于
    ``StartupWriteAuthorizationService``；返回的 ``StartupEvidence`` 只含重新
    派生的证据（不回显授权身份），服务以自己从仓库读到的活动授权记录为唯一
    比较锚点。
    """

    def collect(self, authorization: ActiveAuthorization) -> StartupEvidence:
        """按给定授权派生重读证据 + 当前绑定；来源缺失 → 稳定错误。"""


class StartupWriteAuthorizationService:
    """S7-05B 启动授权复验服务（唯一启动复验策略入口；无 IO，全部依赖注入）。

    依赖（均为 Port/实现，构造即窄校验）：

    - ``system_state_repository``：持久运行模式实时读取（``SystemStateRepository``）。
    - ``active_authorization_repository``：活动授权记录读取
      （``ActiveAuthorizationRepository``）。
    - ``evidence_source``：证据重读 + 当前绑定生成（``StartupEvidenceSource``）。
    - ``health_source``：实时系统健康事实（``RuntimeHealthSource``）。
    - ``state_audit_repository``：状态+审计同一事务原子写（``SystemStateAuditRepository``）。

    ``revalidate`` 语义详见模块 docstring：只读状态零证据 IO/零写/零审计；
    WRITE_ENABLED 才复验，任何失败经 ``replace_with_audit`` 原子降级只读；
    降级持久化失败异常向上传播（阻止服务启动，不伪称已降级）。
    """

    def __init__(
        self,
        *,
        system_state_repository: SystemStateRepository,
        active_authorization_repository: ActiveAuthorizationRepository,
        evidence_source: StartupEvidenceSource,
        health_source: RuntimeHealthSource,
        state_audit_repository: SystemStateAuditRepository,
    ) -> None:
        if not isinstance(system_state_repository, SystemStateRepository):
            raise InvalidArgumentError(
                "startup revalidation service requires a SystemStateRepository",
                details={"field": "system_state_repository", "reason": "invalid_type"},
            )
        if not isinstance(active_authorization_repository, ActiveAuthorizationRepository):
            raise InvalidArgumentError(
                "startup revalidation service requires an ActiveAuthorizationRepository",
                details={"field": "active_authorization_repository", "reason": "invalid_type"},
            )
        if not isinstance(evidence_source, StartupEvidenceSource):
            raise InvalidArgumentError(
                "startup revalidation service requires a StartupEvidenceSource",
                details={"field": "evidence_source", "reason": "invalid_type"},
            )
        if not isinstance(health_source, RuntimeHealthSource):
            raise InvalidArgumentError(
                "startup revalidation service requires a RuntimeHealthSource",
                details={"field": "health_source", "reason": "invalid_type"},
            )
        if not isinstance(state_audit_repository, SystemStateAuditRepository):
            raise InvalidArgumentError(
                "startup revalidation service requires a SystemStateAuditRepository",
                details={"field": "state_audit_repository", "reason": "invalid_type"},
            )
        self._system_state_repository = system_state_repository
        self._active_authorization_repository = active_authorization_repository
        self._evidence_source = evidence_source
        self._health_source = health_source
        self._state_audit_repository = state_audit_repository

    # -------------------------------------------------------- revalidate

    def revalidate(
        self,
        context: object,
        *,
        event_id: object,
        occurred_at: object,
    ) -> SystemRuntimeState:
        """WRITE_ENABLED 才复验的启动授权检查；返回复验后的持久状态。

        - 参数结构校验（ExecutionContext / event_id / aware occurred_at）失败 →
          ``InvalidArgumentError``，无副作用。
        - 持久状态非 WRITE_ENABLED（首启/迁移期/已降级）→ **零证据 IO、零写、
          零审计**，直接返回当前状态。
        - WRITE_ENABLED → 活动授权/证据/绑定/报告/健康逐项复验；无任何 blocker
          时保持 WRITE_ENABLED 并**零写/零新审计**返回当前状态。
        - 任一失败 → 状态+FAILURE 审计经 ``replace_with_audit`` **同一事务原子
          降级** MAINTENANCE_READ_ONLY 并返回降级状态；降级持久化失败则异常
          向上传播（阻止服务启动），绝不伪称已降级。
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        cleaned_event_id = _clean_event_id(event_id)
        aware_at = _require_explicit_aware(occurred_at, field="occurred_at")

        current = self._system_state_repository.get()
        if current.mode is not SystemRuntimeMode.WRITE_ENABLED:
            return current

        blockers = self._collect_revalidation_blockers()
        if not blockers:
            return current
        return self._downgrade(
            context,
            current,
            blockers,
            event_id=cleaned_event_id,
            occurred_at=aware_at,
        )

    # -------------------------------------------------------- 内部

    def _collect_revalidation_blockers(self) -> tuple[str, ...]:
        """启动复验全部稳定 blocker token（空 = 授权/证据/绑定/报告/健康通过）。"""
        try:
            active = self._active_authorization_repository.get_active()
        except CommerceOpsError as exc:
            detail = _detail_reason_token(exc)
            token = TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE
            return (token,) if detail is None else (f"{token}:{detail}",)
        if active is None:
            # WRITE_ENABLED 却无授权记录：不一致状态，绝不保持可写。
            return (TOKEN_ACTIVE_AUTHORIZATION_MISSING,)
        try:
            evidence = self._evidence_source.collect(active)
        except CommerceOpsError as exc:
            detail = _detail_reason_token(exc)
            token = TOKEN_EVIDENCE_UNAVAILABLE
            return (token,) if detail is None else (f"{token}:{detail}",)
        if not isinstance(evidence, StartupEvidence):
            return (f"{TOKEN_EVIDENCE_UNAVAILABLE}:invalid_result",)

        blockers: list[str] = []
        # —— bundle/artifact 与授权时记录的指纹逐项一致（证据被改写 → 漂移）——
        if evidence.bundle.manifest_sha256 != active.bundle_manifest_sha256:
            blockers.append(TOKEN_BUNDLE_MANIFEST_DRIFT)
        if evidence.bundle.report_sha256 != active.report_sha256:
            blockers.append(TOKEN_REPORT_HASH_DRIFT)
        # —— 当前绑定 vs 授权绑定：release/config/数据根/migration 全字段漂移 ——
        drifted = evidence.current_binding.diff(active.binding)
        blockers.extend(f"binding_drift:{field}" for field in drifted)
        # —— 实时健康采集（fail-closed：探针抛稳定错误/返回错误类型也走降级，
        #    绝不绕过 _downgrade；非 CommerceOpsError 程序错误不吞，向上传播）——
        try:
            health = self._health_source.snapshot()
        except CommerceOpsError as exc:
            detail = _detail_reason_token(exc)
            token = TOKEN_HEALTH_UNAVAILABLE
            blockers.append(token if detail is None else f"{token}:{detail}")
            return tuple(sorted(set(blockers)))
        if not isinstance(health, RuntimeHealth):
            return tuple(
                sorted(set(blockers + [f"{TOKEN_HEALTH_UNAVAILABLE}:invalid_result"]))
            )
        # —— S7-05A 同一套 blocker 判定：健康 + final 报告/证据/绑定（不复制规则）——
        blockers.extend(_assess_blockers(health, evidence.bundle, evidence.current_binding))
        return tuple(sorted(set(blockers)))

    def _downgrade(
        self,
        context: ExecutionContext,
        current: SystemRuntimeState,
        blockers: tuple[str, ...],
        *,
        event_id: str,
        occurred_at: datetime,
    ) -> SystemRuntimeState:
        """原子降级只读：system_state + FAILURE 审计同一事务；失败整体抛错。"""
        reason = f"{_REVALIDATE_FAILURE_PREFIX}{';'.join(blockers)}"
        target = SystemRuntimeState(
            mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
            updated_at=occurred_at,
            updated_by=context.actor,
            reason=reason,
        )
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=ACTION_REVALIDATE,
            object_type=OBJECT_TYPE,
            object_id=OBJECT_ID,
            result=AuditResult.FAILURE,
            change_summary={
                "previous_mode": current.mode.value,
                "new_mode": target.mode.value,
                "checks": list(blockers),
            },
            reason=reason,
            occurred_at=occurred_at,
        )
        # 降级必须原子持久：任一失败整体回滚并向上传播（阻止服务启动），
        # 绝不伪称已降级。
        self._state_audit_repository.replace_with_audit(target, event)
        return target


def _require_explicit_aware(value: object, *, field: str) -> datetime:
    """必填显式时间：datetime 且 timezone-aware（naive 与既有 DTO 约定抛 ValueError）。"""
    if value is None or not isinstance(value, datetime):
        raise InvalidArgumentError(
            f"{field} must be a datetime",
            details={"field": field, "reason": "not_a_datetime"},
        )
    return ensure_aware_datetime(value, field=field)


def manifest_sha256(manifest: Mapping[str, str]) -> str:
    """证据 manifest 内容的确定性指纹（canonical JSON 的 sha256）。

    供读取侧/生产探针与（未来）S7-04 报告生成器共用同一派生；manifest 的
    canonical 编码与报告/artifact 约定一致（键排序、紧凑、UTF-8）。
    """
    return hashlib.sha256(canonical_dumps(dict(manifest))).hexdigest()
