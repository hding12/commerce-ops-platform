"""S7-01 A2 生产 bootstrap：真实运行时依赖图（``commerce_ops.cli.bootstrap``）。

定位与边界（本文件即 S7-01 A2 契约）：

- 把已冻结的 ``RuntimeConfig`` → ``DataPaths`` → ``SQLiteDatabase`` → 真实
  Repository / Files / 锁 / 审计 / 维护门禁 / 启动恢复服务装配成 Web 与 Worker
  **可复用**的真实运行时依赖图。CLI ``web`` / ``worker`` / ``system`` / ``user`` /
  ``deploy`` 等命令叶（后续 S7 子项实现）经本模块取得同一数据根下的共享依赖；
  **本模块不实现任何命令叶、不实现进程生命周期、不启动线程/网络/Worker**。
- 只读 inspect 与显式 initialize 严格分离：``inspect_runtime`` 零写副作用（不创建
  文件、不迁移、不触碰 secrets_root）；``initialize_runtime`` 是唯一的新空引导写
  入口（幂等）。**绝不静默 enable-writes**：运行时模式只读自持久 ``system_state``
  （首启默认 ``MAINTENANCE_READ_ONLY``），切换仅能由 Admin 经 S1-05 门禁显式完成。
- 迁移纪律：schema 落后（``BEHIND``）只返回明确只读事实并拒绝打开/初始化
  （fail-closed，**绝不自动迁移既有 DB**）；只有新空数据根（无数据库文件、或
  文件无任何表且无业务内容）才允许显式初始化迁移到注册表尾部。
- secrets 纪律：**从不创建或写入 secrets_root**；CSRF secret 与渠道/AI 等 secret
  只接受调用方显式注入的窄 provider/value（本模块不发明、不读取任何 secrets 文件
  布局）。公开对象 ``repr`` / 错误公开面不暴露根路径、secret 或凭据。
- 导入本模块（以及构造 ``RuntimeFacts`` / ``Runtime``）零 env/文件/网络副作用；
  配置只在调用 ``resolve_config`` / ``open_runtime`` 等函数时才解析。

组合面（Web 与 Worker 复用同一 ``Runtime``）：

- ``Runtime.web_dependencies(...)`` → ``WebDependencies``：字段名与
  ``commerce_ops.web.create_app`` 的注入参数一一对应（身份解析 / CSRF / 可信
  代理 / 允许 Host / 四组服务 bundle），可直接
  ``create_app(**deps.to_create_app_kwargs())``。**四组均有生产实现**：media 与
  inventory 两组由生产代码默认装配（调用方未显式注入 ``media_services`` /
  ``inventory_services`` 时自动装配真实 bundle——``cli.media_composition`` /
  ``cli.inventory_composition`` 的 ``build_*_api_services``，零 IO/环境/网络
  副作用）；intake 组（``cli.intake_composition`` + ``cli.intake_settings``）与
  channel 组（``cli.channel_composition``）的默认真实装配需要**已解析的非敏感
  生产设置**（远端模型连接与派生 AI Profile），由生产 CLI 组合面（``cli.web``
  ``serve`` 在 ``open_runtime``/启动恢复后装配）提供——本模块**不读取任何环境
  变量**，因此不替调用方解析设置/装配这两组。``require_all_groups=True``
  （默认）下未注入这两组的 bundle → 稳定 ``configuration_error``（reason
  ``unavailable_dependencies``，details 带缺失 ``groups``），**绝不静默
  None/fake**、不放松四组完整性要求；只有显式 ``require_all_groups=False`` 才
  允许其余组部分/空 Web。已注入组按既有 bundle 类型（``IntakeApiServices`` /
  ``MediaApiServices`` / ``InventoryApiServices`` / ``ChannelApiServices``）窄
  校验，形状不符 fail-closed。
- ``Runtime.worker_bundle()`` → ``WorkerBundle``：复用同一 ``SQLiteDatabase`` /
  ``DataPaths`` / 全局锁 / 维护门禁 / 审计 / 用户存储与既有
  ``MutationRecoveryService`` 启动恢复服务；不创建任何新业务写入入口。

本模块只使用 Python 标准库 + 既有冻结合同/基础设施实现；web/FastAPI 依赖只在
需要时（构建 Web 依赖）惰性导入。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from commerce_ops.application.contracts.capabilities import Role, capabilities_for_role
from commerce_ops.application.contracts.context import ExecutionContext, Source
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import CommerceOpsError, ConfigurationError
from commerce_ops.application.mutation.recovery_service import (
    MutationRecoveryService,
    MutationRecoverySummary,
)
from commerce_ops.cli.inventory_composition import build_inventory_api_services
from commerce_ops.cli.media_composition import build_media_api_services
from commerce_ops.application.system import (
    MaintenanceWriteGate,
    StartupWriteAuthorizationService,
    SystemRuntimeMode,
)
from commerce_ops.application.system.contracts import SystemRuntimeState
from commerce_ops.application.system.write_authorization import ActiveAuthorization
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import MediaBlobFileRepository, RevisionFileRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMutationUnitOfWork,
    SQLiteUserRepository,
    current_schema_version,
)
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore
from commerce_ops.infrastructure.sqlite.gallery_repository import (
    SQLiteProductGalleryRepository,
)
from commerce_ops.infrastructure.sqlite.hero_repository import (
    SQLiteHeroVersionRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_repository import (
    SQLiteInventoryLedgerRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_cost_repository import (
    SQLitePurchaseCostRepository,
)
# S7 商品库修复：商品目录页面组的真实只读依赖（活动 Revision 列表 + 严格 Product
# 解码）。组合根是唯一装配点，Web 层只消费 Application 只读查询服务。
from commerce_ops.infrastructure.sqlite.product_catalog_repository import (
    SQLiteProductCatalogRepository,
)
from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.product.catalog import ProductCatalogQueryService
from commerce_ops.application.product.catalog_classification import CatalogClassificationService
from commerce_ops.infrastructure.system import (
    RuntimeHealthSource,
    RuntimeStartupEvidenceSource,
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore,
)
from commerce_ops.infrastructure.sqlite.catalog_classification import SQLiteCatalogClassificationStore

# ---------------------------------------------------------------------------
# S7-05B2 启动授权复验接线（依赖组合 + release 根推导；规则只在 Application 服务）
# ---------------------------------------------------------------------------
#
# Web/Worker 每次启动在 ``open_runtime``（与启动恢复）之后、任何业务服务构造/
# uvicorn/worker loop 之前调用 ``revalidate_writable_startup`` 一次：它只负责
# 依赖组合、当前 release repo 根推导/注入与调用 B1 ``StartupWriteAuthorization``
# ``Service.revalidate``。本模块**不出现** ``check_writable_authorization``、健康
# blocker 列表或降级状态构造——报告/健康/降级规则只有一处（Application 服务）。


def derive_release_root(*, module_path: str | None = None) -> str:
    """从复制后的 release 内模块路径向上确定当前 release 根（git root）。

    - ``module_path`` 缺省为本模块自身文件（生产 release 是含 ``commerce_ops``
      源码的复制树，模块文件即位于复制树内）；测试可注入任意绝对模块/目录路径。
    - 从该路径所在目录逐级向上，返回**最近的含 ``.git`` 的祖先目录**——普通
      ``.git`` 目录或 worktree ``gitdir:`` 指针文件都接受（与绑定探针
      ``_git_dir`` 支持的形态一致）；release 根与 ``enable-writes --source-root``
      的 repo 根同形态（含 ``.git`` + ``uv.lock``/``commerce-ops/uv.lock``，
      后者由证据源/绑定探针在采集时校验）。
    - 找不到 → 稳定 ``configuration_error``（details reason
      ``release_source_missing``；公开信息不含路径值）。只读探测、零写副作用。
    """
    anchor = os.path.abspath(module_path if module_path is not None else __file__)
    directory = anchor if os.path.isdir(anchor) else os.path.dirname(anchor)
    current = os.path.normpath(directory)
    while True:
        dot_git = os.path.join(current, ".git")
        try:
            info = os.lstat(dot_git)
        except OSError:
            info = None
        if info is not None and (
            stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
        ):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            raise ConfigurationError(
                "无法确定当前 release 根：从运行模块路径向上未找到含 .git 的源码"
                "发布根（启动复验需要 release 内的 git HEAD 与 uv.lock 来源）",
                details={
                    "field": "release_root",
                    "reason": _REASON_RELEASE_SOURCE_MISSING,
                },
            )
        current = parent


def _startup_revalidation_event_id(occurred_at: datetime) -> str:
    """默认启动复验审计事件 id（无空白/控制字符；时间戳唯一）。"""
    stamp = occurred_at.strftime("%Y%m%dT%H%M%S%f") + "Z"
    return f"cli-startup-revalidation:{stamp}"


class _LazyStartupEvidenceSource:
    """把 release 根推导与真实证据源构造**推迟到 ``collect`` 时刻**的惰性委托。

    只读启动（MAINTENANCE_READ_ONLY）按 B1 服务语义**从不采集证据**；若在复验
    前急切推导/构造证据源，release 根缺失（例如非复制树安装形态）会在只读首启
    上也报错。因此本接线只在服务判定需要证据（WRITE_ENABLED 启动）时才调用
    ``derive_release_root``（或使用注入的 ``release_root``）并构造真实
    ``RuntimeStartupEvidenceSource``。本类只做惰性依赖组合，**不携带任何判定/
    降级/健康规则**。
    """

    __slots__ = ("_config", "_release_root")

    def __init__(self, *, config: RuntimeConfig, release_root: str | None) -> None:
        if not isinstance(config, RuntimeConfig):
            raise TypeError("config must be a RuntimeConfig instance")
        if release_root is not None and (
            not isinstance(release_root, str)
            or not os.path.isabs(os.path.normpath(release_root))
        ):
            raise ConfigurationError(
                "release_root must be an absolute path",
                details={"field": "release_root", "reason": "not_absolute"},
            )
        self._config = config
        self._release_root = release_root

    def collect(self, authorization: ActiveAuthorization) -> Any:
        """委托真实证据源：release 根推导/校验只在此刻发生（只读启动零 IO）。"""
        repo_root = (
            self._release_root
            if self._release_root is not None
            else derive_release_root()
        )
        source = RuntimeStartupEvidenceSource(repo_root=repo_root, config=self._config)
        return source.collect(authorization)

    def __repr__(self) -> str:
        return "_LazyStartupEvidenceSource()"


def revalidate_writable_startup(
    runtime: "Runtime",
    *,
    actor: str,
    release_root: str | None = None,
    event_id: str | None = None,
    occurred_at: datetime | None = None,
) -> SystemRuntimeState:
    """Web/Worker 每次启动调用的启动授权复验接线（open_runtime 后、业务服务前）。

    本函数是 CLI 对 ``StartupWriteAuthorizationService`` 的唯一组合/调用面：

    - **依赖组合**：在同一 Runtime 的 SQLite/DataPaths 上构造写入授权存储、实时
      健康源与惰性证据源（复用 Runtime 的状态/状态审计仓库）；无 fake。
    - ``actor``：调用方（``cli.web``/``cli.worker`` 叶）传入的稳定系统身份，写
      入降级审计 actor / state.updated_by；经 ``ExecutionContext`` 逐项校验。
    - ``release_root``：可注入的当前 release 根（绝对路径）；缺省时只在需要证据
      的启动（WRITE_ENABLED）经 ``derive_release_root`` 从复制后的 release 内
      模块路径确定。
    - ``event_id``/``occurred_at`` 缺省自动生成（当前 UTC；时间戳唯一事件 id）。
    - **规则全部在 B1 Application 服务内**：只读状态零证据 IO/零写/零审计；
      WRITE_ENABLED 才复验并可原子降级；本函数不出现 ``check_writable_``
      ``authorization``、健康 blocker 列表或降级状态构造（不复制报告/健康/
      降级规则）。
    - 异常直接向上传播（如降级持久化失败）→ 阻止服务启动；不捕获、不伪称降级。
    """
    if not isinstance(runtime, Runtime):
        raise TypeError("runtime must be a Runtime instance")
    if occurred_at is None:
        occurred_at = utc_now()
    if event_id is None or not str(event_id).strip():
        event_id = _startup_revalidation_event_id(occurred_at)
    context = ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )
    paths = runtime.data_paths
    service = StartupWriteAuthorizationService(
        system_state_repository=runtime.system_state_repository,
        active_authorization_repository=SQLiteWriteAuthorizationStore(
            runtime.database
        ),
        evidence_source=_LazyStartupEvidenceSource(
            config=runtime.config, release_root=release_root
        ),
        health_source=RuntimeHealthSource(
            startup=True,
            database=runtime.database,
            lock_path=paths.db_path + _LOCK_SUFFIX,
            managed_dirs=paths.managed_dirs,
        ),
        state_audit_repository=runtime.system_state_audit_repository,
    )
    return service.revalidate(
        context, event_id=event_id, occurred_at=occurred_at
    )


# ---------------------------------------------------------------------------
# 稳定细节 reason token（本模块公开契约；新增须 Codex 审核）
# ---------------------------------------------------------------------------

_REASON_NOT_INITIALIZED = "not_initialized"
_REASON_MISSING_DATABASE = "missing_database"
_REASON_NEEDS_MIGRATION = "needs_migration"
_REASON_UNREADABLE_DATABASE = "unreadable_database"
_REASON_NONEMPTY_DATA_ROOT = "nonempty_data_root"
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
_REASON_INVALID_SECRET = "invalid_secret"
_REASON_CONFLICTING_SECRETS = "conflicting_secrets"
_REASON_UNAVAILABLE_GROUPS = "unavailable_dependencies"
#: 启动复验：当前 release 根无法从运行模块路径推导（与绑定探针缺源同一稳定 token）。
_REASON_RELEASE_SOURCE_MISSING = "release_source_missing"

#: 全局写锁文件约定：与数据库文件同目录、``<db file>.lock``（S1-04B 同规则）。
_LOCK_SUFFIX = ".lock"

# ---------------------------------------------------------------------------
# Web 四组服务 bundle 的生产组合现状（本模块只做注入窄校验与缺组 fail-closed）
# ---------------------------------------------------------------------------
#
# Web 依赖的四个组（intake/media/inventory/channel）**均有生产组合实现**：
# media/inventory 由 ``cli.media_composition`` / ``cli.inventory_composition``
# 的 ``build_*_api_services`` 默认装配（本模块在 ``web_dependencies`` 内完成，
# 零 IO/环境/网络副作用）；intake 由 ``cli.intake_composition`` +
# ``cli.intake_settings``（已解析的非敏感远端模型设置）装配、channel 由
# ``cli.channel_composition``（同一设置确定性派生的渠道 AI Profile）装配——
# 后两者由生产 CLI 组合面（``cli.web`` 的 ``serve``）在 ``open_runtime``/启动
# 恢复后完成，因为本模块**不读取任何环境变量/设置**，不会替调用方解析。
#
# 历史说明：早前版本曾维护“已核实缺失的生产 Port 实现”阻塞符号表
# （``web_group_blockers``）；随 S7-01 A2（media）、S7-01（inventory）、
# S7-01ac（intake）与 S7-01ad/S7-01ae（channel）真实组合落地，该表已全部
# 过时并整体删除——本模块不再声称任何组“生产实现缺失”，缺组诊断只报告缺失
# 组名并要求调用方显式注入或完成默认装配（四组完整性要求不放宽）。


class SchemaStatus(StrEnum):
    """数据库/数据根只读 schema 事实（稳定机器 token；本模块契约）。"""

    NOT_INITIALIZED = "not_initialized"  # 受管布局尚未创建（db 目录缺失）
    MISSING_DATABASE = "missing_database"  # 布局已就绪但数据库文件不存在
    FRESH = "fresh"  # 空/全新数据库（无任何表）：允许显式初始化迁移
    CURRENT = "current"  # schema 与注册表尾部一致
    BEHIND = "behind"  # schema 落后于注册表尾部：只读/needs_migration，绝不自动迁移
    UNREADABLE = "unreadable"  # 文件存在但无法读取/无法识别（损坏或版本超前）


class SystemClock:
    """真实系统 UTC 时钟（只读系统时间；无其它副作用）。

    结构 conform 执行器/恢复服务/各写动作的显式时钟 Port（``now()`` 返回
    tz-aware UTC），供未注入确定性时钟的组合使用；测试可注入确定性替身。
    """

    __slots__ = ()

    def now(self) -> datetime:
        return utc_now()

    def __repr__(self) -> str:
        return "SystemClock()"


def _content_dirs_have_entries(paths: DataPaths) -> bool:
    """只读检查受管内容目录是否含任何条目（判断数据根是否“非空在用”）。"""
    for directory in (
        paths.revisions_root,
        paths.media_blobs_root,
        paths.staging_revisions_root,
        paths.intake_staging_root,
    ):
        try:
            if next(iter(os.scandir(directory)), None) is not None:
                return True
        except FileNotFoundError:
            continue
        except OSError:
            # 只读探测失败按“保守不可判定”→ 视为有内容（fail-closed）
            return True
    return False


def _read_schema_version(database: SQLiteDatabase) -> int | None:
    """只读读取数据库 schema 版本；不可读（损坏/非 sqlite）返回 None。

    ``database.schema_version()`` 在文件存在时经只读连接读取；文件缺失返回 0
    （调用方以 ``os.path.isfile`` 先行判定）。
    """
    try:
        return database.schema_version()
    except CommerceOpsError:
        return None


def _database_has_tables(database: SQLiteDatabase) -> bool | None:
    """只读判定数据库是否存在业务/迁移表（不含台账表本身）。

    - 仅当文件已确认存在时调用（``sqlite3.connect`` 对缺失文件会即时创建空文件，
      本模块的 inspect/initialize 都以 ``os.path.isfile`` 先行保证存在）。
    - 读取失败（损坏/非 sqlite 内容）返回 ``None``（不可判定，fail-closed）。
    """
    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT count(*) AS n FROM sqlite_master"
            " WHERE type = 'table' AND name <> 'schema_migrations'"
        ).fetchone()
        return bool(row is not None and int(row[0]) > 0)
    except Exception:  # noqa: BLE001 —— 只读探测：失败即不可判定
        return None
    finally:
        conn.close()


def _classify_schema(
    database: SQLiteDatabase,
) -> tuple[SchemaStatus, int | None]:
    """把只读文件事实归一为稳定 ``SchemaStatus``（不创建/写入任何文件）。"""
    registry = current_schema_version()
    version = _read_schema_version(database)
    if version is None:
        return SchemaStatus.UNREADABLE, None
    if version == 0:
        has_tables = _database_has_tables(database)
        if has_tables is None:
            return SchemaStatus.UNREADABLE, version
        return (
            SchemaStatus.UNREADABLE if has_tables else SchemaStatus.FRESH,
            version,
        )
    if version < registry:
        return SchemaStatus.BEHIND, version
    if version == registry:
        return SchemaStatus.CURRENT, version
    return SchemaStatus.UNREADABLE, version


@dataclass(frozen=True, slots=True)
class RuntimeFacts:
    """一次数据根只读检查的结构化结果（零写副作用；repr 不含路径）。

    字段全部为稳定标量/枚举；``persisted_mode`` 只在 schema 为 ``CURRENT`` 且
    持久状态可读时提供（否则为 ``None``，表示未知——调用方须 fail-closed）。
    """

    schema_status: SchemaStatus
    database_version: int | None
    registry_version: int
    layout_ready: bool
    persisted_mode: SystemRuntimeMode | None = None

    @property
    def needs_initialize(self) -> bool:
        """True：数据根未初始化 / 缺少数据库（调用方须显式 initialize）。"""
        return self.schema_status in (
            SchemaStatus.NOT_INITIALIZED,
            SchemaStatus.MISSING_DATABASE,
        )

    @property
    def needs_migration(self) -> bool:
        """True：既有数据库 schema 落后（只读事实，绝不自动迁移）。"""
        return self.schema_status is SchemaStatus.BEHIND

    def __repr__(self) -> str:
        mode = None if self.persisted_mode is None else self.persisted_mode.value
        return (
            f"RuntimeFacts(schema_status={self.schema_status.value},"
            f" database_version={self.database_version},"
            f" registry_version={self.registry_version},"
            f" layout_ready={self.layout_ready},"
            f" persisted_mode={mode})"
        )


def _read_persisted_mode(
    database: SQLiteDatabase, *, status: SchemaStatus
) -> SystemRuntimeMode | None:
    """只读读取持久运行模式；schema 非 CURRENT / 读取失败返回 None（fail-closed）。"""
    if status is not SchemaStatus.CURRENT:
        return None
    try:
        state = SQLiteSystemStateRepository(database).get()
    except CommerceOpsError:
        return None
    mode = state.mode
    if not isinstance(mode, SystemRuntimeMode):
        return None
    return mode


def _managed_layout_ready(paths: DataPaths) -> bool:
    """只读：db 受管目录是否已创建（``DataPaths.initialize`` 跑过）。"""
    return os.path.isdir(os.path.dirname(paths.db_path))


def inspect_runtime(config: RuntimeConfig) -> RuntimeFacts:
    """只读检查一个已校验 ``RuntimeConfig`` 指向的数据根；**零写副作用**。

    - 不创建目录 / 文件、不迁移、不读取 secrets_root、不解析环境变量。
    - schema 判定只做存在性/只读查询；任何读取失败归一为稳定 ``UNREADABLE``
      事实，不抛错（fail-closed 语义由调用方按事实决定）。
    """
    if not isinstance(config, RuntimeConfig):
        raise TypeError("config must be a RuntimeConfig instance")
    paths = DataPaths(config)
    layout_ready = _managed_layout_ready(paths)
    database = SQLiteDatabase(paths.db_path)
    if not os.path.isfile(paths.db_path):
        status = (
            SchemaStatus.NOT_INITIALIZED
            if not layout_ready
            else SchemaStatus.MISSING_DATABASE
        )
        return RuntimeFacts(
            schema_status=status,
            database_version=None,
            registry_version=current_schema_version(),
            layout_ready=layout_ready,
            persisted_mode=None,
        )
    status, version = _classify_schema(database)
    persisted_mode = _read_persisted_mode(database, status=status)
    return RuntimeFacts(
        schema_status=status,
        database_version=version,
        registry_version=current_schema_version(),
        layout_ready=layout_ready,
        persisted_mode=persisted_mode,
    )


def _require_current_or_raise(facts: RuntimeFacts) -> None:
    """把只读事实转 fail-closed 打开/初始化错误（公开信息不含路径值）。"""
    if facts.schema_status is SchemaStatus.CURRENT:
        return
    if facts.schema_status is SchemaStatus.NOT_INITIALIZED:
        raise ConfigurationError(
            "data root is not initialized; run bootstrap.initialize_runtime first",
            details={"reason": _REASON_NOT_INITIALIZED},
        )
    if facts.schema_status is SchemaStatus.MISSING_DATABASE:
        raise ConfigurationError(
            "database file is missing; run bootstrap.initialize_runtime first",
            details={"reason": _REASON_MISSING_DATABASE},
        )
    if facts.schema_status is SchemaStatus.BEHIND:
        raise ConfigurationError(
            "database schema is behind the registry; an explicit migration is required"
            " (bootstrap never auto-migrates an existing database)",
            details={
                "reason": _REASON_NEEDS_MIGRATION,
                "database_version": facts.database_version,
                "registry_version": facts.registry_version,
            },
        )
    raise ConfigurationError(
        "database file is present but cannot be read or recognized",
        details={"reason": _REASON_UNREADABLE_DATABASE},
    )


def _reject_business_content(paths: DataPaths) -> None:
    """新空引导前 guard：受管内容目录已有条目 → fail-closed（禁止在在用数据根上
    造全新 DB，防止覆盖业务数据）。"""
    if _content_dirs_have_entries(paths):
        raise ConfigurationError(
            "data root contains content but its database is missing or empty; refusing"
            " to create a fresh database over existing content",
            details={"reason": _REASON_NONEMPTY_DATA_ROOT},
        )


def resolve_config(environ: Mapping[str, str] | None = None) -> RuntimeConfig:
    """解析数据根配置（显式调用时才读取环境变量）。

    ``environ`` 为 ``None`` 时读取进程环境（``COMMERCE_OPS_DATA_ROOT`` /
    ``COMMERCE_OPS_SECRETS_ROOT``）；也可注入任意 ``Mapping`` 以支持确定性装配。
    校验/错误语义全部委托 ``RuntimeConfig.from_env``（fail-closed，公开错误不含
    路径值）。导入本模块不解析任何配置。
    """
    return RuntimeConfig.from_env(environ)


def initialize_runtime(config: RuntimeConfig) -> RuntimeFacts:
    """显式初始化数据根（幂等；唯一的新空引导写入口）。

    语义：

    - 创建 data_root 受管布局（``DataPaths.initialize``，幂等、限制性权限）；
      **从不创建或写入 secrets_root**；绝不静默 enable-writes。
    - 数据库文件缺失、或文件为全新空数据库（无任何表）且数据根内容目录为空：
      迁移到注册表尾部（新空数据根允许的显式初始化）。
    - 既有数据库 schema 落后（``BEHIND``）→ 稳定 ``configuration_error`` /
      ``needs_migration``，**绝不自动迁移**；损坏/无法识别文件 → ``unreadable_``
      ``database`` fail-closed。
    - 返回初始化后的只读 ``RuntimeFacts``。
    """
    if not isinstance(config, RuntimeConfig):
        raise TypeError("config must be a RuntimeConfig instance")
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    if not os.path.isfile(paths.db_path):
        _reject_business_content(paths)
        database.migrate()
    else:
        status, version = _classify_schema(database)
        if status is SchemaStatus.FRESH:
            _reject_business_content(paths)
            database.migrate()
        elif status is SchemaStatus.CURRENT:
            pass  # 幂等：已初始化且 schema 一致，无操作
        else:
            facts = RuntimeFacts(
                schema_status=status,
                database_version=version,
                registry_version=current_schema_version(),
                layout_ready=True,
            )
            _require_current_or_raise(facts)
    return inspect_runtime(config)


def open_runtime(config: RuntimeConfig) -> "Runtime":
    """打开真实运行时依赖图（要求 schema 已 CURRENT；否则 fail-closed）。

    只接受已初始化且 schema 与注册表尾部一致的数据根；``BEHIND`` / 未初始化 /
    损坏一律抛稳定 ``configuration_error``（依赖不完整或坏 schema 时不构造任何
    Repository/服务图）。组装全部为真实实现（无 fake）；构造零 env/网络副作用。
    """
    if not isinstance(config, RuntimeConfig):
        raise TypeError("config must be a RuntimeConfig instance")
    facts = inspect_runtime(config)
    _require_current_or_raise(facts)
    return Runtime(config=config, facts=facts)


class DatabaseUserResolver:
    """只读 ``UserAccessResolver`` 适配（窄面：只暴露 ``resolve``）。

    包装 ``SQLiteUserRepository``（生产用户权威存储，migration 14），把写面
    （add/update/disable）与 Web 身份解析隔离：存在且 enabled 的合法用户返回
    ``Role``；未知/禁用/非法 actor 返回 ``None``（fail-closed）。Web 依赖只拿
    到本窄面；用户管理写操作由 CLI admin 叶经 ``Runtime.user_repository`` 执行。
    """

    __slots__ = ("_repository",)

    def __init__(self, repository: SQLiteUserRepository) -> None:
        if not isinstance(repository, SQLiteUserRepository):
            raise TypeError("resolver requires a SQLiteUserRepository")
        self._repository = repository

    def resolve(self, actor: object) -> Any:
        """把受信身份解析为角色（缺省/禁用/非法返回 None）。"""
        return self._repository.resolve(actor)

    def __repr__(self) -> str:
        return "DatabaseUserResolver()"


class Runtime:
    """Web 与 Worker 复用的真实运行时依赖图（每进程解析一次数据根）。

    - 唯一 ``DataPaths`` 与 ``SQLiteDatabase``；同一 ``Runtime`` 派生的 Web 依赖
      与 Worker bundle 共享同一 DB/数据根。
    - 全部 Repository/服务为真实实现（SQLite/Files/锁/审计/门禁/恢复），按既有
      Port 装配，**不复制任何领域规则**。
    - ``repr`` 不暴露根路径/数据库路径/secret/凭据；属性都是只读使用面。
    """

    __slots__ = (
        "_config",
        "_facts",
        "_paths",
        "_database",
        "_lock",
        "_revision_files",
        "_media_blob_files",
        "_journal_repository",
        "_revision_metadata_repository",
        "_product_catalog_repository",
        "_product_catalog_query",
        "_catalog_classification",
        "_mutation_unit_of_work",
        "_audit_repository",
        "_system_state_repository",
        "_system_state_audit_repository",
        "_user_repository",
        "_user_resolver",
        "_maintenance_gate",
        "_recovery_service",
        "_persisted_state",
        "_channel_store",
        "_hero_versions",
        "_product_gallery",
        "_inventory_ledger",
        "_purchase_costs",
        "_sales_packaging",
    )

    def __init__(self, *, config: RuntimeConfig, facts: RuntimeFacts) -> None:
        if not isinstance(config, RuntimeConfig):
            raise TypeError("config must be a RuntimeConfig instance")
        if facts.schema_status is not SchemaStatus.CURRENT:
            _require_current_or_raise(facts)
        paths = DataPaths(config)
        database = SQLiteDatabase(paths.db_path, reuse_point_reads=True)
        lock = GlobalWriteLock(Path(paths.db_path + _LOCK_SUFFIX))
        revision_files = RevisionFileRepository(paths)
        media_blob_files = MediaBlobFileRepository(paths)
        journal_repository = SQLiteMutationJournalRepository(database)
        revision_metadata_repository = SQLiteRevisionMetadataRepository(database)
        # S7 商品库修复：商品目录只读查询（活动 Revision 列表 + 严格 Product 解码）。
        # 构造零 IO 副作用；面向 Web 的 ``ProductCatalogQueryService`` 复用同一
        # Revision 元数据仓库与同一个文件侧 Revision 适配器。
        product_catalog_repository = SQLiteProductCatalogRepository(database)
        hero_versions = SQLiteHeroVersionRepository(database)
        from commerce_ops.infrastructure.sqlite.catalog_read_cache import CatalogReadCache
        product_catalog_query = ProductCatalogQueryService(
            summary_cache=CatalogReadCache(database, paths),
            metadata=revision_metadata_repository,
            catalog=product_catalog_repository,
            products=ProductCoreRevisionAdapter(revision_files),
            hero_versions=hero_versions,
        )
        mutation_unit_of_work = SQLiteMutationUnitOfWork(database)
        audit_repository = SQLiteAuditEventRepository(database)
        system_state_repository = SQLiteSystemStateRepository(database)
        system_state_audit_repository = SQLiteSystemStateAuditRepository(database)
        user_repository = SQLiteUserRepository(database)
        maintenance_gate = MaintenanceWriteGate(
            system_state_repository=system_state_repository,
            state_audit_repository=system_state_audit_repository,
            audit_repository=audit_repository,
        )
        catalog_classification = CatalogClassificationService(
            store=SQLiteCatalogClassificationStore(database, audit_repository),
            gate=maintenance_gate,
            write_lock=lock,
            product_catalog=product_catalog_query,
        )
        recovery_service = MutationRecoveryService(
            write_lock=lock,
            journal_repository=journal_repository,
            intent_repository=mutation_unit_of_work,
            revision_metadata_repository=revision_metadata_repository,
            snapshot_repository=revision_files,
            audit_event_repository=audit_repository,
            recovery_unit_of_work=mutation_unit_of_work,
            clock=SystemClock(),
        )
        persisted_state = system_state_repository.get()
        if not isinstance(persisted_state, SystemRuntimeState):
            raise ConfigurationError(
                "system state could not be read from the database",
                details={"reason": _REASON_UNREADABLE_DATABASE},
            )
        self._config = config
        self._facts = facts
        self._paths = paths
        self._database = database
        self._lock = lock
        self._revision_files = revision_files
        self._media_blob_files = media_blob_files
        self._journal_repository = journal_repository
        self._revision_metadata_repository = revision_metadata_repository
        self._product_catalog_repository = product_catalog_repository
        self._product_catalog_query = product_catalog_query
        self._catalog_classification = catalog_classification
        self._mutation_unit_of_work = mutation_unit_of_work
        self._audit_repository = audit_repository
        self._system_state_repository = system_state_repository
        self._system_state_audit_repository = system_state_audit_repository
        self._user_repository = user_repository
        self._user_resolver = DatabaseUserResolver(user_repository)
        self._maintenance_gate = maintenance_gate
        self._recovery_service = recovery_service
        self._persisted_state = persisted_state
        # —— 真实业务仓库单例（Web/Worker 复用同一实例；构造零 IO 副作用）——
        from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository
        self._channel_store = SQLiteChannelStore(
            database, binding_resolver=SQLiteExistingListingBindingRepository(database),
        )
        self._hero_versions = hero_versions
        self._product_gallery = SQLiteProductGalleryRepository(database)
        self._inventory_ledger = SQLiteInventoryLedgerRepository(database)
        self._purchase_costs = SQLitePurchaseCostRepository(database)
        from commerce_ops.cli.sales_packaging_composition import build_sales_packaging_service
        self._sales_packaging = build_sales_packaging_service(self)

    # ------------------------------------------------------------ 共享基础

    @property
    def config(self) -> RuntimeConfig:
        return self._config

    @property
    def facts(self) -> RuntimeFacts:
        return self._facts

    @property
    def data_paths(self) -> DataPaths:
        return self._paths

    @property
    def database(self) -> SQLiteDatabase:
        return self._database

    @property
    def lock(self) -> GlobalWriteLock:
        return self._lock

    # ------------------------------------------------------------ 文件侧

    @property
    def revision_files(self) -> RevisionFileRepository:
        return self._revision_files

    @property
    def media_blob_files(self) -> MediaBlobFileRepository:
        return self._media_blob_files

    # ------------------------------------------------------------ SQLite 仓库

    @property
    def journal_repository(self) -> SQLiteMutationJournalRepository:
        return self._journal_repository

    @property
    def revision_metadata_repository(self) -> SQLiteRevisionMetadataRepository:
        return self._revision_metadata_repository

    @property
    def product_catalog_repository(self) -> SQLiteProductCatalogRepository:
        """商品目录活动 Revision 只读查询仓库（``product_revisions``）。"""
        return self._product_catalog_repository

    @property
    def product_catalog_query(self) -> ProductCatalogQueryService:
        """商品列表 / 落地页的 Application 只读查询服务（Web 页面组注入）。"""
        return self._product_catalog_query

    @property
    def catalog_classification(self) -> CatalogClassificationService:
        return self._catalog_classification

    @property
    def sales_packaging(self):
        return self._sales_packaging

    @property
    def mutation_unit_of_work(self) -> SQLiteMutationUnitOfWork:
        return self._mutation_unit_of_work

    @property
    def audit_repository(self) -> SQLiteAuditEventRepository:
        return self._audit_repository

    @property
    def system_state_repository(self) -> SQLiteSystemStateRepository:
        return self._system_state_repository

    @property
    def system_state_audit_repository(self) -> SQLiteSystemStateAuditRepository:
        return self._system_state_audit_repository

    @property
    def user_repository(self) -> SQLiteUserRepository:
        """生产用户权威存储（migration 14；用户管理写操作入口，供 CLI admin 叶）。"""
        return self._user_repository

    # ------------------------------------------------------------ 领域仓库面

    @property
    def channel_store(self) -> SQLiteChannelStore:
        """渠道 Plan/Listing/Submission/Job/账号窄仓库（真实 SQLite 单例）。"""
        return self._channel_store

    @property
    def hero_versions(self) -> SQLiteHeroVersionRepository:
        return self._hero_versions

    @property
    def product_gallery(self) -> SQLiteProductGalleryRepository:
        return self._product_gallery

    @property
    def inventory_ledger(self) -> SQLiteInventoryLedgerRepository:
        return self._inventory_ledger

    @property
    def purchase_costs(self) -> SQLitePurchaseCostRepository:
        return self._purchase_costs

    # ------------------------------------------------------------ 服务面

    @property
    def user_resolver(self) -> DatabaseUserResolver:
        """Web 身份解析窄面（只读 resolve；未知/禁用 → None）。"""
        return self._user_resolver

    @property
    def maintenance_gate(self) -> MaintenanceWriteGate:
        """持久维护只读门禁（真实；模式切换只接受 CLI Admin 显式调用）。"""
        return self._maintenance_gate

    @property
    def recovery_service(self) -> MutationRecoveryService:
        """既有 ``MutationRecoveryService``（启动恢复；不创建新业务写入）。"""
        return self._recovery_service

    @property
    def runtime_mode(self) -> SystemRuntimeMode:
        """当前持久运行模式（首启默认 ``MAINTENANCE_READ_ONLY``；实时读）。"""
        mode = self._system_state_repository.get().mode
        if not isinstance(mode, SystemRuntimeMode):
            raise ConfigurationError(
                "system state could not be read from the database",
                details={"reason": _REASON_UNREADABLE_DATABASE},
            )
        return mode

    @property
    def persisted_state(self) -> SystemRuntimeState:
        """打开时读到的持久系统状态快照（只读事实；模式切换请走维护门禁）。"""
        return self._persisted_state

    # ------------------------------------------------------------ 组合面

    def web_dependencies(
        self,
        *,
        require_all_groups: bool = True,
        csrf_secret: str | bytes | None = None,
        csrf_secret_provider: Callable[[], str | bytes] | None = None,
        trusted_proxy_hosts: Iterable[str] | None = None,
        allowed_hosts: Iterable[str] = (),
        csrf_max_age_seconds: int | None = None,
        clock: Callable[[], float] | None = None,
        intake_services: Any | None = None,
        media_services: Any | None = None,
        inventory_services: Any | None = None,
        channel_services: Any | None = None,
        ads_services: Any | None = None,
        promotions_service: Any | None = None,
        costing_service: Any | None = None,
        sales_services: Any | None = None,
        sales_workbench: Any | None = None,
        finance_service: Any | None = None,
        product_catalog: Any | None = None,
        product_structure: Any | None = None,
        source_description: Any | None = None,
        size_measurements: Any | None = None,
        product_management: Any | None = None,
        intake_notes: Any | None = None,
        catalog_classification: Any | None = None,
        sales_packaging: Any | None = None,
    ) -> "WebDependencies":
        """构建可直接传给 ``create_app`` 的 Web 依赖（字段名一一对应）。

        **组依赖纪律（不静默关闭）**：四个组（intake/media/inventory/channel）
        均有生产组合实现（见模块顶部组合现状注释），**不放松四组完整性要求**。
        media/inventory 两组在本方法内默认真实装配；intake/channel 的默认真实
        装配需要调用方先解析非敏感生产设置（远端模型连接与派生 AI Profile，
        本模块不读取环境变量）——因此 ``require_all_groups=True`` 下未注入这两
        组时稳定 fail-closed（绝不返回静默 ``None`` / fake）。

        - ``media_services`` / ``inventory_services`` 缺省（``None``）→ 自动构造
          真实完整 ``MediaApiServices`` 与真实完整 ``InventoryApiServices``
          （真实组合工厂分别为 ``cli.media_composition`` 与
          ``cli.inventory_composition`` 的 ``build_media_api_services`` /
          ``build_inventory_api_services``；均零 IO/环境/secrets/网络副作用，不
          bypass 维护只读门禁）；显式注入仍优先并做 bundle 类型窄校验。
        - ``require_all_groups=True``（默认）：未显式注入的 intake/channel 组
          抛稳定 ``configuration_error``／``unavailable_dependencies``；
          ``details`` 携带 ``groups``（缺失组名）。诊断**不再声称任何组生产实现
          缺失**：intake/channel 组合（``cli.intake_composition`` +
          ``cli.intake_settings``；``cli.channel_composition``）已落地，调用方
          （生产 ``cli.web`` ``serve``）应完成默认装配或显式注入完整真实 bundle。
        - ``require_all_groups=False``：显式选择部分 Web（例如仅身份/CSRF/
          维护页面的部署形态，或测试只验证安全依赖）；未注入的 intake/channel
          组保持 ``None``（create_app 整组关闭语义），属**显式**而非静默缺省；
          media/inventory 组仍按上文缺省装配（生产可用）。
        - 无论哪种模式，media/inventory 组（注入或默认装配的）与其余已注入组
          bundle 都先经既有 bundle 类型窄校验，形状不符在构建期抛
          ``configuration_error``／``dependency_invalid``（字段级校验由
          ``create_app`` 在 FastAPI 构造前完成）。

        **CSRF secret 只接受显式注入**：``csrf_secret`` 值或 ``csrf_secret_``
        ``provider``（无参可调用，构建时恰好调用一次取回 secret）；两者都提供 →
        ``configuration_error``/``conflicting_secrets``；都缺省 → secret 为
        ``None``（写面 fail-closed：``create_app`` 不签发 CSRF token，写请求稳定
        ``csrf_unavailable``）。provider 返回值非 str/bytes →
        ``configuration_error``/``invalid_secret``。

        ``trusted_proxy_hosts`` / ``csrf_max_age_seconds`` 缺省取 ``web`` 冻结
        默认（只信回环 / 既有最大有效期；惰性导入避免污染本模块导入面）；
        ``allowed_hosts`` 缺省为空集（fail-closed，须调用方显式放行真实 Host）。
        渠道/AI secret 按任务合同只接受显式窄 provider/value，不在本模块读取
        任何 secrets 文件布局。
        """
        from commerce_ops.web.security.csrf import DEFAULT_CSRF_MAX_AGE_SECONDS
        from commerce_ops.web.security.gate import DEFAULT_TRUSTED_PROXY_HOSTS

        if csrf_secret is not None and csrf_secret_provider is not None:
            raise ConfigurationError(
                "provide either csrf_secret or csrf_secret_provider, not both",
                details={"reason": _REASON_CONFLICTING_SECRETS},
            )
        if csrf_secret_provider is not None:
            if not callable(csrf_secret_provider):
                raise ConfigurationError(
                    "csrf_secret_provider must be callable",
                    details={"reason": _REASON_DEPENDENCY_INVALID},
                )
            provided = csrf_secret_provider()
            if not isinstance(provided, (str, bytes)):
                raise ConfigurationError(
                    "csrf secret provider must return a string or bytes",
                    details={"reason": _REASON_INVALID_SECRET},
                )
            csrf_secret = provided
        if csrf_secret is not None and not isinstance(csrf_secret, (str, bytes)):
            raise ConfigurationError(
                "csrf_secret must be a string or bytes",
                details={"reason": _REASON_INVALID_SECRET},
            )
        if trusted_proxy_hosts is None:
            proxy_hosts = frozenset(DEFAULT_TRUSTED_PROXY_HOSTS)
        else:
            proxy_hosts = frozenset(
                value.strip().lower()
                for value in trusted_proxy_hosts
                if isinstance(value, str) and value.strip()
            )
        hosts = frozenset(
            value.strip().lower()
            for value in allowed_hosts
            if isinstance(value, str) and value.strip()
        )
        max_age = (
            DEFAULT_CSRF_MAX_AGE_SECONDS
            if csrf_max_age_seconds is None
            else csrf_max_age_seconds
        )
        if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
            raise ConfigurationError(
                "csrf_max_age_seconds must be a positive integer",
                details={"reason": _REASON_DEPENDENCY_INVALID},
            )

        # —— Media / Inventory 组默认生产装配 ——
        # 未显式注入 media_services / inventory_services 时，用同一 Runtime 的
        # 真实单例仓库/锁/门禁构造字段完整的真实 bundle（构造零 IO/环境/secrets/
        # 网络副作用；写模式仍由注入服务在请求时经 MaintenanceWriteGate 实时判定，
        # 不 bypass MAINTENANCE_READ_ONLY）。显式注入仍优先并走下方窄校验。缺组
        # 判定先于装配：require_all_groups=True 且 intake/channel 组缺失时直接
        # fail-closed，不先做无谓装配。

        # 四组 bundle 类型只在确有注入时惰性导入并做窄形状校验（不复制 web.app
        # 的字段级规则）；media/inventory 默认装配经各自 build_*_api_services 内
        # 部惰性导入 web.api（bootstrap 模块本身导入面仍不拉入 FastAPI）。
        group_values = (
            ("intake_services", intake_services),
            ("media_services", media_services),
            ("inventory_services", inventory_services),
            ("channel_services", channel_services),
        )
        provided_groups = tuple(
            (label, value) for label, value in group_values if value is not None
        )
        provided_labels = {label for label, _ in provided_groups}
        if require_all_groups:
            missing = sorted(
                group
                for group in (
                    "intake_services",
                    "channel_services",
                )
                # media/inventory 组由生产代码默认装配（下方），不在缺组集合；
                # intake/channel 的默认真实装配需要已解析设置（本模块不读环境）。
                if group not in provided_labels
            )
            if missing:
                raise ConfigurationError(
                    "web dependency groups are not provided; inject complete real"
                    " bundles or assemble the defaults from resolved production"
                    " settings (intake: cli.intake_composition/intake_settings;"
                    " channel: cli.channel_composition with a derived ai profile)",
                    details={
                        "reason": _REASON_UNAVAILABLE_GROUPS,
                        "groups": missing,
                    },
                )
        if provided_groups:
            from commerce_ops.web.api import (
                ChannelApiServices,
                IntakeApiServices,
                InventoryApiServices,
                MediaApiServices,
            )

            expected_by_label = {
                "intake_services": IntakeApiServices,
                "media_services": MediaApiServices,
                "inventory_services": InventoryApiServices,
                "channel_services": ChannelApiServices,
            }
            for label, value in provided_groups:
                expected = expected_by_label[label]
                if not isinstance(value, expected):
                    raise ConfigurationError(
                        f"{label} must be a {expected.__name__} bundle",
                        details={
                            "field": label,
                            "reason": _REASON_DEPENDENCY_INVALID,
                            "expected": expected.__name__,
                        },
                    )
        if sales_services is None and require_all_groups:
            from commerce_ops.cli.sales_composition import build_sales_service
            sales_services = build_sales_service(self)
        if sales_workbench is None and require_all_groups and sales_services is not None:
            from commerce_ops.cli.paris_sales_composition import build_sales_workbench
            sales_workbench = build_sales_workbench(self, sales_services)
        if finance_service is None and require_all_groups and sales_services is not None:
            from commerce_ops.cli.finance_composition import build_finance_service
            finance_service = build_finance_service(self, sales_service=sales_services)
        if promotions_service is None and require_all_groups:
            from commerce_ops.cli.promotions_composition import build_promotions_service
            promotions_service = build_promotions_service(self)
        if costing_service is None and require_all_groups:
            from commerce_ops.cli.costing_composition import build_costing_service
            costing_service = build_costing_service(self)
        if ads_services is None and require_all_groups:
            from commerce_ops.cli.ads_composition import build_ads_read_service
            ads_services = build_ads_read_service(self, costing_service=costing_service)
        if media_services is None:
            media_services = build_media_api_services(self)
        if inventory_services is None:
            inventory_services = build_inventory_api_services(self)
        if product_catalog is None:
            # S7 商品库修复：商品列表 / 落地页总是由组合根提供真实 Application
            # 只读查询服务（活动 Revision 由 Repository 判定；Web 层不扫数据根）。
            product_catalog = self._product_catalog_query
        if source_description is None:
            from commerce_ops.cli.source_description_composition import build_source_description_service
            source_description = build_source_description_service(self)
        if size_measurements is None:
            from commerce_ops.cli.size_measurements_composition import build_size_measurements_service
            size_measurements = build_size_measurements_service(self)
        if product_management is None:
            from commerce_ops.cli.product_management_composition import build_product_management_service
            product_management = build_product_management_service(self)
        if intake_notes is None:
            from commerce_ops.cli.intake_notes_composition import build_intake_notes_service
            intake_notes = build_intake_notes_service(self)
        if catalog_classification is None:
            catalog_classification = self._catalog_classification
        if sales_packaging is None:
            sales_packaging = self._sales_packaging
        from commerce_ops.application.system.machine_identity import MachineIdentityService
        from commerce_ops.infrastructure.sqlite.machine_identity import SQLiteMachineIdentityStore
        from commerce_ops.application.media.public_derived import PublicDerivedMediaService
        from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
        public_derived = PublicDerivedMediaService(SQLiteChannelStore(self.database),
            media_services.gallery_query, media_services.hero_query)
        from commerce_ops.application.media.public_publish import PublicPublishMediaService
        public_publish = PublicPublishMediaService(SQLiteChannelStore(self.database), media_services.gallery_query)
        from .usage_composition import usage_store
        from commerce_ops.application.api_usage import ApiUsageService
        return WebDependencies(
            api_usage_service=ApiUsageService(usage_store(self)) if require_all_groups else None,
            resolve_user_role=self._user_resolver,
            csrf_secret=csrf_secret,
            trusted_proxy_hosts=proxy_hosts,
            allowed_hosts=hosts,
            csrf_max_age_seconds=max_age,
            clock=clock,
            intake_services=intake_services,
            media_services=media_services,
            inventory_services=inventory_services,
            channel_services=channel_services,
            ads_services=ads_services,
            promotions_service=promotions_service,
            costing_service=costing_service,
            sales_services=sales_services,
            sales_workbench=sales_workbench,
            finance_service=finance_service,
            product_catalog=product_catalog,
            product_structure=product_structure,
            source_description=source_description,
            size_measurements=size_measurements,
            product_management=product_management,
            intake_notes=intake_notes,
            catalog_classification=catalog_classification,
            sales_packaging=sales_packaging,
            machine_identity=MachineIdentityService(SQLiteMachineIdentityStore(self.database), gate=self.maintenance_gate),
            public_derived_media_service=public_derived,
            public_publish_media_service=public_publish,
        )

    def worker_bundle(self) -> "WorkerBundle":
        """构建 Worker 组合 bundle（复用同一 DB/数据根与既有执行服务）。

        Worker 进程（后续 ``cli.worker`` 叶）以本 bundle 为唯一数据/服务来源：
        与 Web 依赖共享同一 ``SQLiteDatabase`` / ``DataPaths`` / 全局锁 /
        维护门禁 / 审计 / 用户存储与启动恢复服务；渠道/媒体等执行服务由 Worker
        叶在既有 Port 上显式装配（本模块不发明任何执行入口）。
        """
        return WorkerBundle(runtime=self)

    def __repr__(self) -> str:
        return "Runtime(schema_status=current)"


@dataclass(frozen=True, slots=True)
class WebDependencies:
    """可直接传给 ``create_app`` 的 Web 依赖（字段名与 ``create_app`` 参数一致）。

    通过 ``Runtime.web_dependencies`` 构建（本 dataclass 不独立做字段级校验，
    缺省值均为 fail-closed 安全值）；``repr`` 不暴露 CSRF secret / 根路径 /
    凭据。intake/channel 服务 bundle 只在调用方显式注入时非 None；media 与
    inventory 组未注入时由 ``Runtime.web_dependencies`` 默认装配真实 bundle
    （非 None，S7-01 A2 起），显式注入仍可覆盖。
    """

    resolve_user_role: Any
    csrf_secret: str | bytes | None = field(repr=False)
    trusted_proxy_hosts: frozenset[str] = frozenset()
    allowed_hosts: frozenset[str] = frozenset()
    csrf_max_age_seconds: int = 3600
    clock: Callable[[], float] | None = None
    intake_services: Any | None = None
    media_services: Any | None = None
    inventory_services: Any | None = None
    channel_services: Any | None = None
    ads_services: Any | None = None
    promotions_service: Any | None = None
    costing_service: Any | None = None
    api_usage_service: Any | None = None
    sales_services: Any | None = None
    sales_workbench: Any | None = None
    finance_service: Any | None = None
    # S7 商品库修复：商品目录页面组注入（production = ``Runtime.product_catalog_query``；
    # 确实注入时 ``create_app`` 同时注册列表页与 ``/products/{product_key}`` 落地页）。
    product_catalog: Any | None = None
    product_structure: Any | None = None
    source_description: Any | None = None
    product_management: Any | None = None
    intake_notes: Any | None = None
    catalog_classification: Any | None = None
    sales_packaging: Any | None = None
    machine_identity: Any | None = None
    public_derived_media_service: Any | None = None
    public_publish_media_service: Any | None = None
    size_measurements: Any | None = None

    def to_create_app_kwargs(self) -> dict[str, Any]:
        """返回可直接 ``create_app(**kwargs)`` 的参数字典（浅拷贝，安全标量）。"""
        return {
            "resolve_user_role": self.resolve_user_role,
            "csrf_secret": self.csrf_secret,
            "trusted_proxy_hosts": self.trusted_proxy_hosts,
            "allowed_hosts": self.allowed_hosts,
            "csrf_max_age_seconds": self.csrf_max_age_seconds,
            "clock": self.clock,
            "intake_services": self.intake_services,
            "media_services": self.media_services,
            "inventory_services": self.inventory_services,
            "channel_services": self.channel_services,
            "ads_services": self.ads_services,
            "promotions_service": self.promotions_service,
            "costing_service": self.costing_service,
            **({"api_usage_service": self.api_usage_service} if self.api_usage_service is not None else {}),
            "sales_services": self.sales_services,
            "sales_workbench": self.sales_workbench,
            "finance_service": self.finance_service,
            "product_catalog": self.product_catalog,
            "product_structure": self.product_structure,
            "source_description": self.source_description,
            "size_measurements": self.size_measurements,
            "product_management": self.product_management,
            "intake_notes": self.intake_notes,
            "catalog_classification": self.catalog_classification,
            "sales_packaging": self.sales_packaging,
            "machine_identity": self.machine_identity,
            "public_derived_media_service": self.public_derived_media_service,
            "public_publish_media_service": self.public_publish_media_service,
        }

    def __repr__(self) -> str:
        enabled = [
            label
            for label, value in (
                ("intake", self.intake_services),
                ("media", self.media_services),
                ("inventory", self.inventory_services),
                ("channel", self.channel_services),
                ("product_catalog", self.product_catalog),
                ("product_structure", self.product_structure),
                ("source_description", self.source_description),
                ("size_measurements", self.size_measurements),
            )
            if value is not None
        ]
        csrf = "<redacted>" if self.csrf_secret is not None else "<none>"
        return (
            f"WebDependencies(users=<redacted>, csrf_secret={csrf},"
            f" trusted_proxy_hosts={len(self.trusted_proxy_hosts)}"
            f", allowed_hosts={len(self.allowed_hosts)}"
            f", groups={enabled})"
        )


@dataclass(frozen=True, slots=True)
class WorkerBundle:
    """Worker 组合 bundle：复用 ``Runtime`` 的真实 DB/数据根与既有执行服务。

    与 Web 依赖共享同一批对象引用（``runtime.database is bundle.database`` 等）；
    不创建任何新业务写入入口。``repr`` 不含路径/凭据。
    """

    runtime: Runtime

    # ---- 便捷只读视图（与 Runtime 共享同一对象；不复制实现） ----

    @property
    def config(self) -> RuntimeConfig:
        return self.runtime.config

    @property
    def facts(self) -> RuntimeFacts:
        return self.runtime.facts

    @property
    def data_paths(self) -> DataPaths:
        return self.runtime.data_paths

    @property
    def database(self) -> SQLiteDatabase:
        return self.runtime.database

    @property
    def lock(self) -> GlobalWriteLock:
        return self.runtime.lock

    @property
    def recovery_service(self) -> MutationRecoveryService:
        return self.runtime.recovery_service

    @property
    def maintenance_gate(self) -> MaintenanceWriteGate:
        return self.runtime.maintenance_gate

    @property
    def user_repository(self) -> SQLiteUserRepository:
        return self.runtime.user_repository

    @property
    def revision_files(self) -> RevisionFileRepository:
        return self.runtime.revision_files

    @property
    def media_blob_files(self) -> MediaBlobFileRepository:
        return self.runtime.media_blob_files

    @property
    def audit_repository(self) -> SQLiteAuditEventRepository:
        return self.runtime.audit_repository

    @property
    def channel_store(self) -> "SQLiteChannelStore":
        """真实渠道窄仓库单例（与 Web 侧共享同一数据库实例）。"""
        return self.runtime.channel_store

    @property
    def hero_versions(self) -> "SQLiteHeroVersionRepository":
        return self.runtime.hero_versions

    @property
    def product_gallery(self) -> "SQLiteProductGalleryRepository":
        return self.runtime.product_gallery

    @property
    def inventory_ledger(self) -> "SQLiteInventoryLedgerRepository":
        return self.runtime.inventory_ledger

    @property
    def purchase_costs(self) -> "SQLitePurchaseCostRepository":
        return self.runtime.purchase_costs

    @property
    def runtime_mode(self) -> SystemRuntimeMode:
        return self.runtime.runtime_mode

    def recover_pending(self) -> MutationRecoverySummary:
        """启动恢复入口：委托既有 ``MutationRecoveryService.recover_pending``。"""
        return self.recovery_service.recover_pending()

    def __repr__(self) -> str:
        return "WorkerBundle(runtime=Runtime(schema_status=current))"


__all__ = [
    "SchemaStatus",
    "SystemClock",
    "DatabaseUserResolver",
    "RuntimeFacts",
    "Runtime",
    "WebDependencies",
    "WorkerBundle",
    "resolve_config",
    "inspect_runtime",
    "initialize_runtime",
    "open_runtime",
    "derive_release_root",
    "revalidate_writable_startup",
]
