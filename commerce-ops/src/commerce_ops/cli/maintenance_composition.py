"""``commerce_ops.cli.maintenance_composition`` —— S7-01f2 离线维护命令默认生产组合。

定位与边界（本文件即 ``backup`` / ``restore`` / ``migration`` 命令的**默认生产
组合面**；与 ``cli.media_composition`` / ``cli.inventory_composition`` 同一纪律）：

- 把默认 registrar 已注册的三个离线维护命令族从 ``dependency_unavailable`` 空壳
  接到既有真实 Application 内核，全部构造/打开延迟到**实际执行动作**：
  - **backup create**：默认 ``backup_create_service`` 只在实际执行 ``create`` 时
    经 ``cli.bootstrap.resolve_config``（此时才读环境）→ ``open_runtime`` 打开源
    Runtime，并以真实 ``DataPaths`` 读面（``paths``）、持久维护门禁（``gate``）、
    源数据根全局写锁（``write_lock``）与管理审计 Repository（``audit_repository``）
    构造既有 ``BackupCreateService``；
  - **restore**：默认 ``restore_service`` **不读取环境、不打开/初始化任何 Runtime
    （源或目标）**；每次实际执行 ``restore`` 依据 CLI 显式 ``target_data_root`` 的
    **真实父目录与 basename** 动态构造恢复内核合同（§5.1）要求的专用
    ``GlobalWriteLock``（``<realpath(parent)>/.restore-lock-<basename>``；见
    ``application/backup/restore`` 模块 docstring），再构造既有 ``RestoreService``
    （不注入审计——证据由确定性 restore-report/stdout 承担）；**绝不复用源 Runtime
    锁**；
  - **migration**：dry-run / verify 保持纯只读真实编排（不需要注入依赖）；
    apply / report 经 ``default_migration_executor_factory`` 对**每个显式
    ``target_data_root``** 装配目标专用执行器：先对目标做**只读三审**，放行
    「新空目标 / 既有合法 V2 目标」两类（落后/未知/损坏/写启用目标 fail-closed），
    再以**同一** ``DataPaths`` + ``SQLiteDatabase`` 装配既有
    ``ProductV1MigrationApplyService``——真实 target guard、目标专用全局写锁、
    journal/UoW、Revision 文件、media Blob、SKU registry（真实 fail-closed 写门
    禁适配）、审计、持久系统状态与新空引导 bootstrapper，schema 初始化只遵循既有
    迁移服务允许的新空引导，**不复制迁移领域逻辑**；media Blob 之外另注入
    ``SQLiteProductGalleryRepository``（S7-04f Gallery seed：逐商品把迁移媒体经
    register 冲突校验登记为正式素材——mapping media_metadata + 源 basename，不写
    媒体台账/审计、不绕过 Gallery 冲突语义）；
    ``ProductApplyPreconditionChecker`` 由真实 ``MigrationTargetReadOnlyPreconditionChecker``
    满足（逐商品首次 Apply 复核同一目标持久 ``SystemRuntimeMode`` 仍为
    ``MAINTENANCE_READ_ONLY``，source/latest/计划约束由既有迁移内核核验），绝不
    注入 fake / unconditional allow、不改变目标只读语义、不调用 enable-writes。
    工厂对象构造零副作用；工厂/执行器**绝不读取进程 ``COMMERCE_OPS_DATA_ROOT``
    决定目标**（``secrets_root`` 由显式目标惰性派生，永不创建/读取）。
- **注册/帮助/版本零副作用**：模块顶层只 import Python 标准库与 typing；被
  ``cli.main.register_default_commands`` 在缺省注入时引用——构造默认适配对象零
  env / 文件 / SQLite / 网络副作用；真实依赖只在**对应动作实际执行**时解析。帮助/
  版本/其它命令不解析 env、不触碰数据根/secrets、不初始化目标。
- **显式注入优先**：``register_default_commands`` 显式传入 fake/真实
  service/factory 时本模块不替换注入对象（注入缝与既有调用面/测试保持不变）。
- 错误纪律：环境解析/Runtime 打开/服务构造失败原样传播既有受控
  ``CommerceOpsError``（CLI 叶输出单行安全错误 JSON，不回显路径/凭证/异常 repr）；
  本模块不吞错、不打印、不写任何运行态。公开对象 ``repr`` 不含根路径。
"""

from __future__ import annotations

import os
import pathlib
import stat
from collections.abc import Callable
from typing import Any

#: 恢复专用锁文件前缀（内核合同 §5.1：``<parent>/.restore-lock-<目标 basename>``，
#: 0o600、无业务内容、激活后保留）。锁由目标数据根决定，与源 Runtime 锁隔离。
RESTORE_LOCK_PREFIX: str = ".restore-lock-"

#: 迁移目标合成 secrets root 前缀：``<realpath(parent)>/.migration-secrets-<basename>``
#: （见 ``migration_target_secrets_root``；惰性、永不创建/读取）。
MIGRATION_TARGET_SECRETS_PREFIX: str = ".migration-secrets-"

#: 迁移目标受管顶层目录（与 migration target guard ``_ROOT_DIRS`` 一致）。
_MANAGED_ROOT_DIRS: frozenset[str] = frozenset(
    {"db", "revisions", "media-blobs", "staging"}
)

#: 迁移目标持久运行模式必须保持的值（与既有迁移内核同语义，见
#: ``_preflight_target`` 与 ``MigrationTargetReadOnlyPreconditionChecker``）。
_TARGET_MAINTENANCE_REASON: str = "target_runtime_mode_not_read_only"

__all__ = [
    "RESTORE_LOCK_PREFIX",
    "MIGRATION_TARGET_SECRETS_PREFIX",
    "DefaultBackupCreateService",
    "DefaultRestoreService",
    "MigrationTargetExecutor",
    "MigrationTargetReadOnlyPreconditionChecker",
    "default_backup_create_service",
    "default_restore_service",
    "default_migration_executor_factory",
    "migration_target_secrets_root",
    "restore_lock_path",
]


# ---------------------------------------------------------------------------
# backup create：惰性打开源 Runtime 的真实服务适配
# ---------------------------------------------------------------------------


class DefaultBackupCreateService:
    """默认 ``backup create`` 服务适配：真实 ``BackupCreateService`` + 惰性源 Runtime。

    构造零副作用；首次实际 ``create`` 才调用 ``bootstrap.resolve_config``（读环境）
    与 ``bootstrap.open_runtime``（要求 schema CURRENT，否则 fail-closed），并以
    Runtime 持有的真实 ``DataPaths`` / ``MaintenanceWriteGate`` / 源数据根全局写锁
    / 管理审计 Repository 装配既有 ``BackupCreateService``（同一 Runtime 复用）。

    环境/运行态错误（缺失 env、数据根未初始化、schema 落后、损坏等）原样传播既有
    受控错误，由 CLI 叶输出安全错误 JSON；本类不回显路径/凭证/异常 repr。
    """

    __slots__ = ("_runtime",)

    def __init__(self) -> None:
        self._runtime: Any = None

    def _open_runtime(self) -> Any:
        """实际执行时才解析配置并打开源 Runtime（每次进程首个动作做一次）。"""
        if self._runtime is None:
            from commerce_ops.cli import bootstrap

            config = bootstrap.resolve_config(None)
            self._runtime = bootstrap.open_runtime(config)
        return self._runtime

    def create(
        self,
        context: object,
        *,
        backup_dir: str,
        backup_id: str,
        occurred_at: object,
        event_id: object | None = None,
    ) -> object:
        """真实一致备份入口：委托既有 ``BackupCreateService.create``。

        源数据根依赖（paths / maintenance gate / 全局写锁 / audit）来自惰性打开的
        Runtime；备份只写显式 ``backup_dir`` 与源数据根审计表，语义由内核保证。
        """
        runtime = self._open_runtime()
        from commerce_ops.application.backup import BackupCreateService

        service = BackupCreateService(
            paths=runtime.data_paths,
            gate=runtime.maintenance_gate,
            write_lock=runtime.lock,
            audit_repository=runtime.audit_repository,
        )
        return service.create(
            context,
            backup_dir=backup_dir,
            backup_id=backup_id,
            occurred_at=occurred_at,
            event_id=event_id,
        )

    def __repr__(self) -> str:
        return "DefaultBackupCreateService(source-runtime-lazy)"


def default_backup_create_service() -> DefaultBackupCreateService:
    """构造默认 backup create 服务适配（零副作用；见类 docstring）。"""
    return DefaultBackupCreateService()


# ---------------------------------------------------------------------------
# restore：按显式目标动态构造专用锁的真实服务适配（零 env / 零 Runtime）
# ---------------------------------------------------------------------------


def restore_lock_path(target_data_root: str) -> pathlib.Path:
    """恢复专用锁文件路径：``<realpath(parent)>/.restore-lock-<basename>``。

    - ``target_data_root`` 为 CLI 显式目标数据根（词法绝对路径已由叶校验）；
    - 父目录取 ``os.path.realpath`` 后的**真实父目录**（与恢复内核
      ``_require_target_parent`` 的 lstat 防护同收敛方向：父链含符号链接时内核
      会在写前拒绝；realpath 仅用于放置锁文件）；
    - basename 为目标的真实目录名；锁文件由 ``GlobalWriteLock`` 首次 acquire 时
      以 ``0o600`` 创建。
    - 纯路径计算，零文件系统写、零环境变量读取。
    """
    parent_real = os.path.realpath(os.path.dirname(target_data_root))
    basename = os.path.basename(target_data_root)
    return pathlib.Path(parent_real) / f"{RESTORE_LOCK_PREFIX}{basename}"


class DefaultRestoreService:
    """默认 ``restore`` 服务适配：真实 ``RestoreService``，专用锁按目标动态构造。

    构造与每次 ``restore`` 调用都**不读取环境、不打开/初始化任何 Runtime（源或
    目标）**；目标与备份等路径只由 CLI 显式给出。每次实际执行按
    ``target_data_root`` 的真实父目录 + basename 构造内核合同 §5.1 的专用
    ``GlobalWriteLock`` 后装配 ``RestoreService``（不注入审计）。恢复错误语义由
    内核保证（target_not_empty / 整树精确一致 already_restored / 重叠/符号链接
    fail-closed 等），CLI 叶输出安全错误 JSON。
    """

    __slots__ = ()

    def restore(
        self,
        context: object,
        *,
        backup_root: str,
        target_data_root: str,
        secrets_root: str | None = None,
        evidence_dir: str | None = None,
        occurred_at: object | None = None,
        event_id: object | None = None,
    ) -> object:
        """真实根级原子恢复入口：委托既有 ``RestoreService.restore``。"""
        from commerce_ops.application.backup.restore import RestoreService
        from commerce_ops.infrastructure.locking import GlobalWriteLock

        # 专用锁：目标父目录内固定文件（合同 §5.1）；绝不使用源 Runtime 锁。
        lock = GlobalWriteLock(restore_lock_path(target_data_root))
        service = RestoreService(write_lock=lock)
        return service.restore(
            context,
            backup_root=backup_root,
            target_data_root=target_data_root,
            secrets_root=secrets_root,
            evidence_dir=evidence_dir,
            occurred_at=occurred_at,
            event_id=event_id,
        )

    def __repr__(self) -> str:
        return "DefaultRestoreService(target-scoped-lock-lazy)"


def default_restore_service() -> DefaultRestoreService:
    """构造默认 restore 服务适配（零副作用；见类 docstring）。"""
    return DefaultRestoreService()


# ---------------------------------------------------------------------------
# migration：dry-run/verify 纯只读；apply/report 经真实目标专用执行器
# ---------------------------------------------------------------------------


def migration_target_secrets_root(target_data_root: str) -> str:
    """迁移目标专用 secrets root 派生（词法、惰性；见 ``DataPaths`` 构造需要）。

    迁移 apply/report CLI 只显式给出 ``target_data_root``；``DataPaths`` 只接受
    完整 ``RuntimeConfig``（data/secrets 两值须绝对、不同、不嵌套）。本函数按恢复
    锁同款纪律从显式目标派生一个**惰性** sibling
    （``<realpath(parent)>/.migration-secrets-<basename>``）：迁移组合全程不创建、
    不读取该路径（离线迁移不触碰 secrets），派生值只用于满足 ``RuntimeConfig`` /
    ``DataPaths`` 的相同/嵌套 fail-closed 校验。纯路径计算：零文件系统写、零环境
    变量读取。
    """
    parent_real = os.path.realpath(os.path.dirname(target_data_root))
    basename = os.path.basename(target_data_root)
    return os.path.join(parent_real, f"{MIGRATION_TARGET_SECRETS_PREFIX}{basename}")


def _require_absolute_target(value: object, *, field: str) -> str:
    """迁移目标词法校验（与 ``cli.migration`` 叶同语义）：绝对、无控制字符。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(
            "参数缺失或为空", details={"field": field, "reason": "invalid_value"}
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ConfigurationError(
            "参数含非法控制字符", details={"field": field, "reason": "invalid_value"}
        )
    if not os.path.isabs(value):
        raise ConfigurationError(
            "路径参数必须是绝对路径", details={"field": field, "reason": "not_absolute"}
        )
    return os.path.normpath(value)


def _lstat_kind(path: str) -> str | None:
    """lstat 判定：'dir'/'file'/'symlink'/'other'；不存在 None；失败 'unreadable'。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def _schema_state(db_path: str) -> str:
    """只读判定既有 db 文件 schema：'empty'/'current'/'behind'/'corrupt'。

    - 空 sqlite（无任何表）→ 'empty'（既有迁移引导允许的新空形态）；
    - ``schema_migrations`` 版本序列与当前注册表**精确一致** → 'current'；
    - 其它（落后/缺表/未知表集）→ 'behind'；文件非可读 sqlite → 'corrupt'。
    全部经 ``mode=ro`` 只读连接：不创建文件、零写。
    """
    import sqlite3
    from urllib.parse import quote

    uri = f"file:{quote(os.path.abspath(db_path), safe='/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, autocommit=True)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()
        if int(row[0]) == 0:
            return "empty"
    except sqlite3.Error:
        return "corrupt"
    finally:
        if conn is not None:
            conn.close()
    try:
        conn = sqlite3.connect(uri, uri=True, autocommit=True)
        conn.row_factory = sqlite3.Row
        versions = [
            int(r[0])
            for r in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
    except sqlite3.Error:
        return "behind"
    finally:
        if conn is not None:
            conn.close()
    from commerce_ops.infrastructure.sqlite.migrations import get_migrations

    registered = [migration.version for migration in get_migrations()]
    return "current" if versions == registered else "behind"


def _preflight_target(paths: Any) -> None:
    """工厂侧真实目标三审（只读、零写；fail-closed）。

    只放行**新空目标**（目录不存在 / 空 sqlite 或尚未迁移的受管布局）与**既有合法
    V2 目标**（schema 与注册表精确一致，且持久 ``SystemRuntimeMode`` 仍为
    ``MAINTENANCE_READ_ONLY``）。落后/未知/损坏/写启用目标在此以稳定受控错误拒绝
    （reason token 与 target guard 同词表）；公开面不回显路径/正文/异常 repr。
    schema 之外的行级/文件级归属校验不在此复制——由执行内部的既有 target guard
    在**任何写入前**以同样语义零写拒绝。
    """
    from commerce_ops.application.contracts.errors import (
        ConfigurationError,
        InvalidStateError,
        PermissionDeniedError,
    )
    from commerce_ops.application.system import SystemRuntimeMode
    from commerce_ops.infrastructure.migration.product_v1.target_guard import (
        R_CORRUPT_TARGET,
        R_NOT_DIRECTORY,
        R_SCHEMA_MISMATCH,
        R_TARGET_SYMLINK,
        R_UNKNOWN_TARGET_CONTENT,
    )

    real_root = paths.real_data_root
    kind = _lstat_kind(real_root)
    if kind is None:
        return  # 新空目标：根目录尚不存在（执行内部引导创建）
    if kind != "dir":
        raise ConfigurationError(
            "迁移目标必须是空目录或已初始化数据根",
            details={"reason": R_NOT_DIRECTORY},
        )
    try:
        entries = list(os.scandir(real_root))
    except OSError:
        raise ConfigurationError(
            "迁移目标不可读", details={"reason": R_UNKNOWN_TARGET_CONTENT}
        ) from None
    for entry in entries:
        if entry.name not in _MANAGED_ROOT_DIRS:
            raise ConfigurationError(
                "迁移目标含未知内容", details={"reason": R_UNKNOWN_TARGET_CONTENT}
            )
        ekind = _lstat_kind(entry.path)
        if ekind == "symlink":
            raise ConfigurationError(
                "迁移目标含符号链接", details={"reason": R_TARGET_SYMLINK}
            )
        if ekind != "dir":
            raise ConfigurationError(
                "迁移目标布局非法", details={"reason": R_NOT_DIRECTORY}
            )
    db_path = paths.db_path
    db_kind = _lstat_kind(db_path)
    if db_kind is None:
        return  # 尚无数据库：新空目标（布局归属由执行内 guard 复核）
    if db_kind == "symlink":
        raise ConfigurationError(
            "迁移目标数据库是符号链接", details={"reason": R_TARGET_SYMLINK}
        )
    if db_kind != "file":
        raise ConfigurationError(
            "迁移目标数据库形态非法", details={"reason": R_CORRUPT_TARGET}
        )
    schema = _schema_state(db_path)
    if schema == "empty":
        return  # 空 sqlite：既有迁移引导允许的新空形态（幂等收敛）
    if schema == "corrupt":
        raise ConfigurationError(
            "迁移目标数据库损坏", details={"reason": R_CORRUPT_TARGET}
        )
    if schema == "behind":
        # 落后/缺表/未知表集：绝不自动迁移既有数据库（fail-closed）。
        raise ConfigurationError(
            "迁移目标数据库 schema 与当前软件不一致",
            details={"reason": R_SCHEMA_MISMATCH},
        )
    # 既有合法 V2 目标：持久运行模式必须仍为 MAINTENANCE_READ_ONLY（实时只读复核；
    # 与既有迁移内核同 token/类型，绝不 enable-writes）。
    from commerce_ops.infrastructure.sqlite import SQLiteDatabase
    from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

    try:
        state = SQLiteSystemStateRepository(SQLiteDatabase(db_path)).get()
    except Exception as exc:
        raise InvalidStateError(
            "the target system state could not be read",
            details={"reason": "system_state_unreadable"},
        ) from exc
    if state.mode is not SystemRuntimeMode.MAINTENANCE_READ_ONLY:
        raise PermissionDeniedError(
            "offline migration requires the target to remain in maintenance"
            " read-only mode",
            details={"reason": _TARGET_MAINTENANCE_REASON},
        )


class _SkuRegistryMigrationGate:
    """SKU Registry 写面（``allocate_batch``）的目标专用真实 fail-closed 门禁。

    离线迁移自身从不经 ``allocate_batch`` 写 SKU（分配只在迁移专用原子 UoW 内
    完成）；仓库构造要求注入无参 ``write_guard``。本适配每次调用实时读取同一目标
    SQLiteDatabase 的持久运行模式：非 ``WRITE_ENABLED`` 一律拒绝（与既有维护门禁
    语义一致，reason ``maintenance_read_only``）——绝不借迁移组合在维护期放行普通
    SKU 分配写。构造零 IO；公开错误不含路径/输入值。
    """

    __slots__ = ("_system_state_repository",)

    def __init__(self, database: Any) -> None:
        from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

        if database is None:
            raise TypeError("a SQLiteDatabase is required for the sku registry write guard")
        self._system_state_repository = SQLiteSystemStateRepository(database)

    def __call__(self) -> None:
        from commerce_ops.application.contracts.errors import PermissionDeniedError
        from commerce_ops.application.system import SystemRuntimeMode

        if self._system_state_repository.get().mode is not SystemRuntimeMode.WRITE_ENABLED:
            raise PermissionDeniedError(
                "sku allocation requires a write-enabled runtime mode",
                details={"reason": "maintenance_read_only"},
            )

    def __repr__(self) -> str:
        return "SkuRegistryMigrationGate(maintenance-fail-closed)"


class MigrationTargetReadOnlyPreconditionChecker:
    """真实 ``ProductApplyPreconditionChecker``：目标最终前置复核（只读、fail-closed）。

    由目标专用执行器注入既有 ``ProductV1MigrationApplyService``；逐商品首次 Apply
    无条件调用。source/latest/计划/幂等约束由既有迁移内核核验，本 checker 只复核
    真实目标状态：持久 ``SystemRuntimeMode`` 必须仍为 ``MAINTENANCE_READ_ONLY``
    （经**同一目标** SQLiteDatabase 的 ``SQLiteSystemStateRepository`` 实时读；
    不可读 fail-closed）。绝不 unconditional allow、绝不调用 enable-writes、绝
    不改变运行模式；失败抛稳定 ``CommerceOpsError``，公开面不含路径/正文/异常 repr。
    """

    __slots__ = ("_system_state_repository",)

    def __init__(self, system_state_repository: Any) -> None:
        if system_state_repository is None:
            raise TypeError("a system state repository is required")
        self._system_state_repository = system_state_repository

    def check(self, request: object, latest: object) -> None:
        """业务前置检查：目标持久运行模式仍为 MAINTENANCE_READ_ONLY（否则中止）。"""
        from commerce_ops.application.contracts.errors import (
            InvalidStateError,
            PermissionDeniedError,
        )
        from commerce_ops.application.system import SystemRuntimeMode

        try:
            state = self._system_state_repository.get()
        except Exception as exc:
            raise InvalidStateError(
                "the target system state could not be read",
                details={"reason": "system_state_unreadable"},
            ) from exc
        if state.mode is not SystemRuntimeMode.MAINTENANCE_READ_ONLY:
            raise PermissionDeniedError(
                "offline migration requires the target to remain in maintenance"
                " read-only mode",
                details={"reason": _TARGET_MAINTENANCE_REASON},
            )

    def __repr__(self) -> str:
        return "MigrationTargetReadOnlyPreconditionChecker(maintenance-read-only)"


class MigrationTargetExecutor:
    """绑定单一目标数据根的真实迁移执行器（``ApplyTargetExecutor`` 生产实现）。

    ``data_root`` 为显式目标数据根的真实路径（``DataPaths.real_data_root``）；
    ``execute`` 原样委托既有 ``ProductV1MigrationApplyService``（同一目标专用组合）。
    构造零 IO/环境/网络副作用；schema/业务约束由执行内部既有 guard/锁/前置复核
    保证，本类不复制任何迁移领域逻辑。
    """

    __slots__ = ("_data_root", "_service")

    def __init__(self, *, data_root: str, service: Any) -> None:
        if not isinstance(data_root, str) or not data_root:
            raise TypeError("data_root must be a non-empty string")
        if service is None:
            raise TypeError("a product v1 migration apply service is required")
        self._data_root = data_root
        self._service = service

    @property
    def data_root(self) -> str:
        return self._data_root

    def execute(self, request: Any) -> Any:
        return self._service.execute(request)

    def __repr__(self) -> str:
        return "MigrationTargetExecutor(target-bound real service)"


class _MigrationExecutorFactory:
    """默认迁移 executor 工厂：对每个显式 ``target_data_root`` 装配目标专用执行器。

    工厂对象构造零副作用；每次 ``__call__`` 才校验显式绝对目标、构造
    ``RuntimeConfig``/``DataPaths``、做只读目标三审（``_preflight_target``：只放行
    新空或既有合法 V2 目标），随后以**同一** ``SQLiteDatabase``/``DataPaths`` 装配
    既有 ``ProductV1MigrationApplyService``（真实 guard / 全局锁 / journal-UoW /
    Revision 文件 / media Blob / SKU registry / 审计 / 持久系统状态 + 真实
    ``MigrationTargetReadOnlyPreconditionChecker``）。dry-run / verify 不经过本工厂。
    """

    __slots__ = ()

    def __call__(self, target_data_root: str) -> MigrationTargetExecutor:
        target = _require_absolute_target(target_data_root, field="target_data_root")
        from commerce_ops.config import RuntimeConfig
        from commerce_ops.infrastructure.paths import DataPaths

        config = RuntimeConfig(
            data_root=target,
            secrets_root=migration_target_secrets_root(target),
        )
        paths = DataPaths(config)
        _preflight_target(paths)
        return _build_target_executor(paths)

    def __repr__(self) -> str:
        return "MigrationExecutorFactory(real target-bound service composition)"


def _build_target_executor(paths: Any) -> MigrationTargetExecutor:
    """以同一 DataPaths/SQLiteDatabase 装配真实目标专用执行器（零 IO/环境副作用）。

    依赖清单镜像既有迁移服务测试栈：target guard / 全局写锁 / journal / intent /
    product-apply SKU intent / Revision metadata / 完成审计 / Revision 文件 /
    media Blob / migration evidence / SKU registry（真实 fail-closed 写门禁）/
    持久系统状态 / 真实只读前置 checker。构造不打开数据库、不创建文件、不读环境。
    """
    from commerce_ops.application.contracts.dto import utc_now
    from commerce_ops.application.migration.product_v1.apply_service import (
        ProductV1MigrationApplyService,
    )
    from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
    from commerce_ops.infrastructure.files import (
        MediaBlobFileRepository,
        RevisionFileRepository,
    )
    from commerce_ops.infrastructure.locking import GlobalWriteLock
    from commerce_ops.infrastructure.migration.product_v1 import (
        MigrationTargetBootstrapperImpl,
        MigrationTargetSqliteFilesGuard,
    )
    from commerce_ops.infrastructure.sqlite import (
        SQLiteDatabase,
        SQLiteMigrationEvidenceRepository,
        SQLiteMutationUnitOfWork,
        SQLiteProductApplyIntentRepository,
        SQLiteSkuRegistryRepository,
    )
    from commerce_ops.infrastructure.sqlite.gallery_repository import (
        SQLiteProductGalleryRepository,
    )
    from commerce_ops.infrastructure.sqlite.repositories import (
        SQLiteMutationJournalRepository,
        SQLiteRevisionMetadataRepository,
    )
    from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

    database = SQLiteDatabase(paths.db_path)
    unit_of_work = SQLiteMutationUnitOfWork(database)
    system_state_repository = SQLiteSystemStateRepository(database)
    service = ProductV1MigrationApplyService(
        evidence_repository=SQLiteMigrationEvidenceRepository(database),
        journal_repository=SQLiteMutationJournalRepository(database),
        intent_repository=unit_of_work,
        product_apply_intent_repository=SQLiteProductApplyIntentRepository(database),
        revision_metadata_repository=SQLiteRevisionMetadataRepository(database),
        audit_event_repository=SQLiteAuditEventRepository(database),
        snapshot_repository=RevisionFileRepository(paths),
        media_blob_repository=MediaBlobFileRepository(paths),
        sku_registry=SQLiteSkuRegistryRepository(
            database,
            clock=utc_now,
            write_guard=_SkuRegistryMigrationGate(database),
        ),
        unit_of_work=unit_of_work,
        target_guard=MigrationTargetSqliteFilesGuard(paths, database),
        bootstrapper=MigrationTargetBootstrapperImpl(paths, database),
        write_lock=GlobalWriteLock(pathlib.Path(paths.db_path + ".lock")),
        system_state_repository=system_state_repository,
        precondition_checker=MigrationTargetReadOnlyPreconditionChecker(
            system_state_repository
        ),
        # S7-04f Gallery seed：逐商品把迁移媒体登记为正式素材（media_asset_facts +
        # product_gallery_assets；register 冲突校验/幂等由仓库保证，不写媒体台账/审计）。
        gallery_repository=SQLiteProductGalleryRepository(database),
        # S7-04k 初始主图 seed：默认生产组合**显式启用**——逐商品从确定性计划构造
        # ``InitialHeroVersionIntent`` 并经既有 Product Apply UoW 原子提交为 READY
        # Hero Version（每个活动 Variant 恰一条主图绑定；guard 按
        # ``hero_seed_required=True`` 精确验证本 run Hero 三表派生行）。
        # SQLiteProductApplyIntentRepository 提供 Hero intent 读取面（对账/重放
        # 读回持久 intent），满足服务构造要求。
        hero_seed_required=True,
    )
    return MigrationTargetExecutor(
        data_root=paths.real_data_root,
        service=service,
    )


def default_migration_executor_factory() -> Callable[[str], Any]:
    """构造默认迁移 executor 工厂（零副作用；见 ``_MigrationExecutorFactory``）。"""
    return _MigrationExecutorFactory()
