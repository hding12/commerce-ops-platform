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
    apply / report 需要的 ``executor_factory`` 本应按既有
    ``ProductV1MigrationApplyService`` 的真实目标依赖装配，但**当前仓库 src 缺失
    必要 Port 的生产实现**——``ProductApplyPreconditionChecker``（产品首次 Apply
    业务前置检查注入 Port；``src`` 中只有 Protocol 定义，无实现类，既有测试只注入
    fake）——导致真实执行器无法安全构造；此时对应动作保留**精确 blocker**
    （稳定 reason ``executor_unavailable``、``details.blockers`` 给出已核实的缺失
    符号，见 ``migration_executor_blockers()``），绝不注入 fake / 放行全部 checker、
    不改变目标 ``MAINTENANCE_READ_ONLY`` 语义、不 enable-writes。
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
from collections.abc import Callable
from typing import Any

#: 恢复专用锁文件前缀（内核合同 §5.1：``<parent>/.restore-lock-<目标 basename>``，
#: 0o600、无业务内容、激活后保留）。锁由目标数据根决定，与源 Runtime 锁隔离。
RESTORE_LOCK_PREFIX: str = ".restore-lock-"

#: 迁移 apply/report 默认执行器生产组合未就绪的稳定 reason token（冻结；追加须
#: Codex 审核）。CLI 叶错误 JSON 的 ``reason`` 即此值。
REASON_MIGRATION_EXECUTOR_UNAVAILABLE: str = "executor_unavailable"

#: 已核实的迁移 apply 真实执行器组合缺失符号（全仓库 ``src`` 无生产实现；判定
#: 依据与 ``cli.bootstrap.web_group_blockers`` 同方法：只搜到 Protocol 定义、
#: 实现仅存在于 tests/fixtures 的判为阻塞）。新增须 Codex 审核。
_MIGRATION_EXECUTOR_BLOCKERS: tuple[str, ...] = (
    "ProductApplyPreconditionChecker"
    "（ProductApply 业务前置检查注入 Port：逐商品首次 Apply 无条件调用，"
    "src 仅存 Protocol 定义，无生产实现）",
)

__all__ = [
    "RESTORE_LOCK_PREFIX",
    "REASON_MIGRATION_EXECUTOR_UNAVAILABLE",
    "DefaultBackupCreateService",
    "DefaultRestoreService",
    "default_backup_create_service",
    "default_restore_service",
    "default_migration_executor_factory",
    "migration_executor_blockers",
    "restore_lock_path",
]


def migration_executor_blockers() -> tuple[str, ...]:
    """迁移 apply/report 执行器生产组合的**已核实缺失符号表**（只读、确定性）。

    为空时表示真实执行器可安全构造；当前返回
    ``("ProductApplyPreconditionChecker ...",)``（见模块 docstring）。
    """
    return _MIGRATION_EXECUTOR_BLOCKERS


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
# migration：dry-run/verify 纯只读；apply/report 执行器保持精确 blocker
# ---------------------------------------------------------------------------


class _MigrationExecutorFactory:
    """默认迁移 executor 工厂：当前因必要 Port 缺生产实现而精确阻断。

    只在实际 ``apply`` / ``report`` 动作要求绑定目标执行器时被调用；dry-run /
    verify 不经过本工厂。阻断抛稳定 ``ConfigurationError``（reason
    ``executor_unavailable``、details.blockers 为已核实缺失符号表），绝不返回
    fake / None 执行器、不改目标运行模式。
    """

    __slots__ = ()

    def __call__(self, target_data_root: str) -> Any:
        from commerce_ops.application.contracts.errors import ConfigurationError

        raise ConfigurationError(
            "迁移执行器生产组合未就绪：必要 Port 无生产实现（见 details.blockers）。",
            details={
                "reason": REASON_MIGRATION_EXECUTOR_UNAVAILABLE,
                "blockers": list(migration_executor_blockers()),
            },
        )

    def __repr__(self) -> str:
        return "MigrationExecutorFactory(blocked: missing production ports)"


def default_migration_executor_factory() -> Callable[[str], Any]:
    """构造默认迁移 executor 工厂（零副作用；见 ``_MigrationExecutorFactory``）。"""
    return _MigrationExecutorFactory()
