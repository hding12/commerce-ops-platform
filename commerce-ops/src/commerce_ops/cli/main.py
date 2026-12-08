"""commerce_ops.cli.main —— 统一 ``commerce-ops`` CLI 根（S7-01 接线）。

定位与承诺:

- 通过 ``[project.scripts]`` 暴露 ``commerce-ops = commerce_ops.cli.main:main``；
  ``main`` 是唯一进程入口，可解析显式 ``argv``，支持注入 ``Registrar`` 与
  分派函数（``dispatch``）以支撑确定性单元测试。
- 提供窄面、确定性的命令注册机制（``Registrar`` / ``Command``）与**默认生产注册
  组合**（``register_default_commands``）：把当前已实现的 ``backup`` /
  ``credential`` / ``deploy`` / ``migration`` / ``restore`` / ``system`` /
  ``user``、**``web``（S7-01v 起）** 与 **``worker``（S7-01af 起）** 九个叶命令接入
  默认 Registrar；绝不创建 ``system enable-writes`` 叶。
  ``web`` 命令默认**不带任何 seams**：CSRF 由 ``cli.web.serve`` 在生产缺省下从
  secrets 根受控 CSRF 文件读取，Host allowlist / ``WEB_BIND`` 由分派从同一
  environ 解析（见 ``cli.web`` 契约面）；import/``--help``/``--version`` 零
  env/文件/网络副作用不变。
- **渠道账户配置（S7 channel account）**：``channel account list`` /
  ``channel account upsert`` 由 ``cli.channel_accounts`` 冻结面提供；生产
  ``main()`` 注册组合默认包含 ``channel``（``register_default_commands(...,
  include_channel=True)``）——注册零副作用，数据根只在首次实际执行叶时才解析。
  ``register_default_commands`` 的**默认**注册集保持冻结九叶不变（避免与既有
  ``DEFAULT_COMMAND_NAMES`` 冻结合同冲突），渠道接线由 ``main()`` 显式开启。
- **离线维护默认组合（S7-01f2）**：``backup`` / ``restore`` / ``migration``
  缺省时经 ``cli.maintenance_composition`` 接真实既有内核（不再
  ``dependency_unavailable``）：backup create 实际执行时才
  resolve_config/open_runtime 并装配 ``BackupCreateService``（paths / 维护门禁 /
  源全局锁 / audit）；restore 实际执行时按显式 ``target_data_root`` 的真实父目录
  + basename 动态构造恢复专用 ``GlobalWriteLock`` 再装配 ``RestoreService``（零
  env、零 Runtime）；migration dry-run/verify 纯只读，apply/report 执行器因缺
  生产 Port 实现保持精确 blocker（reason ``executor_unavailable``）。显式注入
  fake/真实 service/factory 的兼容面保持不变（注入优先）。
- 冻结公共退出码 ``0/1/2/3/130/143``：``CommerceOpsError`` 中 ``configuration_error``
  映射 ``3``，其余受控运行态错误映射 ``1``；argparse 用法错误保持 ``2``；未知异常
  不输出 traceback / 路径 / 异常 repr，只写固定安全文案。
- 正常输出到 ``stdout``，诊断与错误到 ``stderr``；错误只使用安全公共 ``message``。

无副作用约束：

- 导入本模块零环境变量/文件/网络副作用；``--version`` / ``-h`` / ``--help``、根帮助
  与各命令子树帮助**不解析 env、不触碰数据根/secrets、不初始化 SQLite、不联网、
  不执行 systemctl/Caddy**。每个命令的上下文（数据根解析 / 服务实例）一律在
  **实际执行**叶命令时才经惰性 handler/factory 构造；``--version`` 走无子命令的
  轻量根 parser，连叶子模块都不导入（见 ``_run_version_only``）。
"""

from __future__ import annotations

import argparse
import functools
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .. import __version__ as _PACKAGE_VERSION
from ..application.contracts import CommerceOpsError, ErrorCode
from ._errors import DuplicateCommandError, ExitCode

# 未知异常的安全固定文案：不携带任何内部细节（无 traceback/路径/repr）。
_UNEXPECTED_ERROR_TEXT = "发生未预期的内部错误。"

__all__ = [
    "Command",
    "Registrar",
    "main",
    "PROG",
    "DEFAULT_COMMAND_NAMES",
    "register_default_commands",
]


PROG = "commerce-ops"
"""console script / argparse ``prog``（稳定固定值）。"""


@dataclass(frozen=True, slots=True)
class Command:
    """一条注册命令。

    - ``name``：顶层子命令名（非空、无空白）。
    - ``help``：帮助里展示的一行中文说明。
    - ``handler``：分派时执行；接收 parse 后的 ``argparse.Namespace``，返回退出码。
    - ``description``：子命令帮助正文（可选）。
    - ``configure``：可选；在 argparse 为该命令创建子 parser 后回调，用于追加参数。

    ``handler`` 返回整型退出码；为表达受控失败可抛出 ``CommerceOpsError``（由
    ``main`` 统一映射）。不得静默携带 repr/路径/秘密值到公开输出。
    """

    name: str
    help: str
    handler: Callable[[argparse.Namespace], int]
    description: str | None = None
    configure: Callable[[argparse.ArgumentParser], None] | None = None

    def __post_init__(self) -> None:
        for attr in ("name", "help"):
            value = getattr(self, attr)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{attr} must be a non-empty string")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "help", self.help.strip())
        if any(char.isspace() for char in self.name):
            raise ValueError("command name must not contain whitespace")
        if not callable(self.handler):
            raise TypeError("handler must be callable")
        if self.description is not None and (
            not isinstance(self.description, str) or not self.description.strip()
        ):
            raise ValueError("description must be a non-empty string or None")
        if self.configure is not None and not callable(self.configure):
            raise TypeError("configure must be callable or None")


class Registrar:
    """窄面命令注册表。

    - ``register(Command)``：注册一条命令；命令名重复即抛 ``DuplicateCommandError``。
    - ``command(...)``：装饰器便捷入口（供后续模块扁平注册）。
    - ``commands``：按名称排序的命令只读快照（确定性）。
    - ``build_parser(prog=...)``：从已注册命令构建 argparse 根 parser。

    本类是后续模块接线统一 CLI 的唯一入口；业务能力一律以冻结 ``Command`` 注册，
    不在这里内联实现业务逻辑。
    """

    def __init__(self) -> None:
        self._commands: dict[str, Command] = {}

    def register(self, command: Command) -> None:
        if not isinstance(command, Command):
            raise TypeError("expected a Command instance")
        if command.name in self._commands:
            raise DuplicateCommandError(
                f"命令 '{command.name}' 已注册，禁止重复注册。"
            )
        self._commands[command.name] = command

    def command(
        self,
        name: str,
        *,
        help: str,
        description: str | None = None,
        configure: Callable[[argparse.ArgumentParser], None] | None = None,
    ) -> Callable[[Callable[[argparse.Namespace], int]], Callable[[argparse.Namespace], int]]:
        """装饰器：把 ``handler`` 以给定名称注册为命令。"""

        def decorator(
            handler: Callable[[argparse.Namespace], int],
        ) -> Callable[[argparse.Namespace], int]:
            self.register(
                Command(
                    name=name,
                    help=help,
                    handler=handler,
                    description=description,
                    configure=configure,
                )
            )
            return handler

        return decorator

    @property
    def commands(self) -> tuple[Command, ...]:
        """按名称字典序排序的命令快照（确定性输出）。"""
        return tuple(
            self._commands[name] for name in sorted(self._commands)
        )

    def __len__(self) -> int:
        return len(self._commands)

    def build_parser(self, *, prog: str = PROG) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog=prog,
            description="Commerce Ops Platform 统一命令行工具（Stage 7）。",
        )
        parser.add_argument(
            "--version",
            action="version",
            version=f"{prog} {_PACKAGE_VERSION}",
        )
        subparsers = parser.add_subparsers(
            dest="command",
            metavar="COMMAND",
            title="命令",
            description="可用命令：当前已实现并接入的叶命令（离线维护与平台运维）。",
        )
        for command in self.commands:
            sub = subparsers.add_parser(
                command.name,
                help=command.help,
                description=command.description or command.help,
            )
            if command.configure is not None:
                command.configure(sub)
            sub.set_defaults(_commerce_cli_command=command)
        return parser


# ---------------------------------------------------------------------------
# 默认生产注册组合（S7-01 接线；main 无显式 registrar 时使用）
# ---------------------------------------------------------------------------

#: 默认注册的冻结叶命令集（字典序；与 ``Registrar.commands`` 输出排序一致）。
#: S7-01v 起含 ``web``（serve 进程叶；生产默认 CSRF/Host/Bind 设置见 ``cli.web``）；
#: S7-01af 起含 ``worker``（``worker run`` 进程叶；注册零副作用，见 ``cli.worker``）。
#: 绝不注册 ``system enable-writes``。
DEFAULT_COMMAND_NAMES: tuple[str, ...] = (
    "backup",
    "credential",
    "deploy",
    "migration",
    "restore",
    "system",
    "user",
    "web",
    "worker",
)


def _register_offline_leaf(
    registrar: Registrar,
    module: Any,
    *,
    service: Any,
    service_kwarg: str,
) -> None:
    """注册一条 ``NAME/HELP/configure/dispatch`` 形态的离线维护叶命令。

    ``service`` 非 ``None`` 时以 ``functools.partial`` 把注入实例绑定到
    ``dispatch`` 的该关键字；``None`` 保持叶子自身默认（必需服务未接线时由叶子
    按既有 ``dependency_unavailable`` 语义 fail-closed，见各叶模块 docstring）。
    """
    handler: Callable[[argparse.Namespace], int]
    if service is None:
        handler = module.dispatch
    else:
        handler = functools.partial(module.dispatch, **{service_kwarg: service})
    registrar.register(
        Command(
            name=module.NAME,
            help=module.HELP,
            handler=handler,
            configure=module.configure,
        )
    )


def register_default_commands(
    registrar: Registrar,
    *,
    credential_context: Any = None,
    user_context: Any = None,
    deploy_runner: Any = None,
    deploy_prefix: str | None = None,
    backup_create_service: Any = None,
    restore_service: Any = None,
    migration_executor_factory: Any = None,
    include_channel: bool = False,
    channel_context: Any = None,
) -> Registrar:
    """把当前已实现的叶命令接入给定 Registrar（默认生产注册组合）。

    **注册零副作用**：只构造 ``Command`` / argparse 结构；不解析 env、不触碰
    数据根/secrets、不初始化 SQLite、不联网、不执行 systemctl/Caddy。各命令的
    上下文一律由命令自身的惰性 handler/factory 在**实际执行**时构造：

    - ``system``：叶子自带 ``register``；status/doctor 分派时才经 bootstrap
      解析数据根（只读评估）。
    - ``deploy``：``make_deploy_command`` 的 runner/roots 在首次分派时才解析
      （注入 ``deploy_runner`` / ``deploy_prefix`` 仅供测试；缺省走环境/生产默认
      且写动词自带 root 门禁与 ``--dry-run``）。
    - ``user`` / ``credential``：``context=None`` 时首次实际执行叶子动作才调用
      叶子 ``build_default_context()``（真实 OS 用户/root 门禁 + 数据根解析）；
      显式注入上下文的行为与既有测试一致。
    - ``backup`` / ``restore`` / ``migration``（S7-01f2 默认生产组合）：未显式注入
      时缺省绑定 ``cli.maintenance_composition`` 的默认适配对象/工厂（构造零副作用）
      ——backup create 实际执行时才 resolve_config/open_runtime 并装配真实
      ``BackupCreateService``；restore 实际执行时按显式目标动态构造恢复专用全局锁
      再装配真实 ``RestoreService``（不读 env、不打开 Runtime）；migration 的
      dry-run/verify 纯只读，apply/report 走目标专用真实执行器组合（S7-02c）。
      显式注入 fake/真实 service/factory 时**注入优先**，行为与既有测试一致。
    - ``web``（S7-01v 默认生产组合）：注册 ``cli.web`` 的 ``web serve`` 命令叶，
      不加任何 seams——CSRF 由 ``serve`` 在生产缺省下读取 secrets 根受控文件，
      ``WEB_BIND`` / ``WEB_ALLOWED_HOSTS`` 由分派从同一 environ 解析；注册本身零
      副作用（env/文件/网络/数据根一律只在 serve 实际分派时解析）。
    - ``worker``（S7-01af 默认生产组合）：注册 ``cli.worker`` 的 ``worker run`` 进程
      叶，经冻结 ``worker_command()`` 接入（不复制任何 worker 逻辑）；注册零副作用——
      env / 数据根 / 单实例锁 / 启动恢复 / 渠道组合只在 ``run`` 实际分派时解析，缺省
      worker_factory 惰性路由到真实生产组合工厂（``cli.worker_composition``）。

    ``registrar`` 上已存在的同名命令会触发 ``DuplicateCommandError``（与各叶模块
    既有语义一致）。返回同一 ``registrar`` 便于链式调用。

    ``include_channel``（缺省 ``False``，保持既有 ``DEFAULT_COMMAND_NAMES`` 冻结
    九叶默认注册集不变）：为 ``True`` 时额外注册 ``cli.channel_accounts`` 的
    ``channel`` 叶（``account list`` / ``account upsert``）；``channel_context``
    为该叶的可选注入上下文（``None`` = 首次实际执行时惰性构造真实数据根上下文）。
    生产 ``main()`` 以 ``include_channel=True`` 接入统一 CLI。
    """
    if not isinstance(registrar, Registrar):
        raise TypeError("registrar must be a Registrar instance")

    # 默认离线维护组合（S7-01f2）：构造零副作用；真实依赖只在动作执行时解析。
    from . import maintenance_composition as _maintenance

    if backup_create_service is None:
        backup_create_service = _maintenance.default_backup_create_service()
    if restore_service is None:
        restore_service = _maintenance.default_restore_service()
    if migration_executor_factory is None:
        migration_executor_factory = _maintenance.default_migration_executor_factory()

    # 惰性导入：本函数首次调用才加载叶模块（保持 cli.main 导入零副作用）。
    from . import backup as _backup
    from . import credential as _credential
    from . import deploy as _deploy
    from . import migration as _migration
    from . import restore as _restore
    from . import system as _system
    from . import user as _user
    from . import web as _web
    from . import worker as _worker

    _system.register(registrar)
    _deploy.register_deploy(
        registrar,
        runner=deploy_runner,
        prefix=deploy_prefix,
    )
    registrar.register(_credential.credential_command(credential_context))
    registrar.register(_user.user_command(user_context))
    _register_offline_leaf(
        registrar,
        _backup,
        service=backup_create_service,
        service_kwarg="create_service",
    )
    _register_offline_leaf(
        registrar,
        _restore,
        service=restore_service,
        service_kwarg="restore_service",
    )
    _register_offline_leaf(
        registrar,
        _migration,
        service=migration_executor_factory,
        service_kwarg="executor_factory",
    )
    _web.register(registrar)
    registrar.register(_worker.worker_command())
    if include_channel:
        from . import channel_accounts as _channel_accounts

        _channel_accounts.register(registrar, context=channel_context)
        from . import ads as _ads
        _ads.register(registrar)
        from . import sales as _sales
        _sales.register(registrar)
    return registrar


def _exit_value(code: Any) -> int:
    """把 argparse ``SystemExit`` 的 code 归一为 int 退出码。"""
    if isinstance(code, int):
        return code
    if code:
        return int(ExitCode.USAGE)
    return int(ExitCode.OK)


def _commerce_error_exit(error: CommerceOpsError) -> int:
    """把受控 ``CommerceOpsError`` 映射为稳定退出码。

    ``configuration_error`` → ``3``；其余受控运行态错误 → ``1``。
    """
    if error.code is ErrorCode.CONFIGURATION:
        return int(ExitCode.CONFIGURATION)
    return int(ExitCode.ERROR)


def _run(
    registrar: Registrar,
    argv: Iterable[str],
    dispatch: Callable[[argparse.Namespace], int] | None,
) -> int:
    parser = registrar.build_parser()
    try:
        namespace = parser.parse_args(list(argv))
    except SystemExit as exc:  # argparse 处理 -h/--help/--version/用法错误
        return _exit_value(exc.code)

    command = getattr(namespace, "_commerce_cli_command", None)

    if dispatch is not None:
        runner: Callable[[argparse.Namespace], int] = dispatch
    elif command is not None:
        runner = command.handler
    else:
        runner = None

    if runner is None:
        # 无子命令且未注入分派：打印帮助到 stdout，成功返回。
        parser.print_help(sys.stdout)
        return int(ExitCode.OK)

    try:
        result = runner(namespace)
    except CommerceOpsError as exc:
        # 只输出安全公共 message，不泄漏路径/细节。
        sys.stderr.write(exc.message + "\n")
        return _commerce_error_exit(exc)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except SystemExit as exc:
        return _exit_value(exc.code)
    except Exception:  # noqa: BLE001 —— 未知异常：安全面，禁止 traceback/路径/repr
        sys.stderr.write(_UNEXPECTED_ERROR_TEXT + "\n")
        return int(ExitCode.ERROR)

    return int(result)


def _run_version_only(argv: list[str]) -> int:
    """``--version`` 快速路径：版本输出不依赖子命令注册。

    用一个不含子命令的轻量根 parser 复刻 argparse 版本动作（stdout 文本与退出码
    同完整 parser 一致），使 ``--version`` 不导入任何叶子模块、不解析 env/文件/
    网络——维持统一 CLI 入口的零副作用面（A1 契约）。
    """
    parser = argparse.ArgumentParser(prog=PROG, add_help=False)
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROG} {_PACKAGE_VERSION}",
    )
    try:
        parser.parse_args(list(argv))
    except SystemExit as exc:
        return _exit_value(exc.code)
    return int(ExitCode.OK)


def main(
    argv: list[str] | tuple[str, ...] | None = None,
    *,
    registrar: Registrar | None = None,
    dispatch: Callable[[argparse.Namespace], int] | None = None,
) -> int:
    """统一 ``commerce-ops`` 进程入口。

    - ``argv``：显式参数（含程序名时请传入其后的部分）；``None`` 时取 ``sys.argv[1:]``。
    - ``registrar``：命令注册表；``None`` 时使用**默认生产注册组合**
      （经 ``register_default_commands`` 接入 ``DEFAULT_COMMAND_NAMES`` 的九个
      已实现叶命令——backup/credential/deploy/migration/restore/system/user/web/worker，
      另加渠道账户配置 ``channel``；见该函数）。
    - ``dispatch``：可选注入的分派函数，测试可借此绕过 ``Command`` 直接驱动错误面；
      ``None`` 时按解析出的命令分派到其 ``handler``。

    返回整型退出码（冻结集合见 ``_errors.ExitCode``）。无子命令时打印帮助到
    ``stdout`` 并返回 ``0``。
    """
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    if registrar is None and effective_argv and effective_argv[0] == "--version":
        return _run_version_only(effective_argv)
    registrar_impl: Registrar
    if registrar is None:
        registrar_impl = Registrar()
        register_default_commands(registrar_impl, include_channel=True)
        from .machine_identity import machine_identity_command
        from .ops_client import ops_client_command
        registrar_impl.register(machine_identity_command())
        registrar_impl.register(ops_client_command())
        from .channel_stock import channel_stock_command
        registrar_impl.register(channel_stock_command())
    else:
        registrar_impl = registrar
    return _run(registrar_impl, effective_argv, dispatch)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
