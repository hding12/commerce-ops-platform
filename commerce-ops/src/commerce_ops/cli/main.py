"""commerce_ops.cli.main —— 统一 ``commerce-ops`` CLI 根（S7-01 A1 骨架）。

定位：为后续 ``web`` / ``worker`` / ``system`` / ``user`` / ``deploy`` 以及
S7-02 及之后的命令建立**可组合接线骨架**；本文件不实现任何业务叶子。

骨架承诺（本期）:

- 通过 ``[project.scripts]`` 暴露 ``commerce-ops = commerce_ops.cli.main:main``。
- ``main`` 是唯一进程入口：可解析显式 ``argv``，支持注入 ``Registrar`` 与
  分派函数（``dispatch``）以支撑确定性单元测试。
- 提供窄面、确定性的命令注册机制（``Registrar`` / ``Command``）：后续模块把
  冻结命令（如 ``web``/``worker``/``system``/``user``/``deploy``/``backup``/
  ``restore``/``migration``）注册进根；本期**不注册**任何未实现叶子，不创建
  ``system enable-writes``，也不添加 product/intake/inventory/channel 运营叶子。
- 冻结公共退出码 ``0/1/2/3/130/143``：``CommerceOpsError`` 中 ``configuration_error``
  映射 ``3``，其余受控运行态错误映射 ``1``；argparse 用法错误保持 ``2``；未知异常
  不输出 traceback / 路径 / 异常 repr，只写固定安全文案。
- 正常输出到 ``stdout``，诊断与错误到 ``stderr``；错误只使用安全公共 ``message``。

无副作用约束：导入本模块与包（以及 ``--version``/``-h``/``--help`` 执行）不读取
环境变量、不触碰文件系统、不联网；数据根解析与正式能力留待后续接线阶段。
"""

from __future__ import annotations

import argparse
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
            description="可用命令（后续阶段将接入 web/worker/system/user/deploy 等）。",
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


def main(
    argv: list[str] | tuple[str, ...] | None = None,
    *,
    registrar: Registrar | None = None,
    dispatch: Callable[[argparse.Namespace], int] | None = None,
) -> int:
    """统一 ``commerce-ops`` 进程入口。

    - ``argv``：显式参数（含程序名时请传入其后的部分）；``None`` 时取 ``sys.argv[1:]``。
    - ``registrar``：命令注册表；``None`` 表示空注册表（本期不注册任何叶子）。
    - ``dispatch``：可选注入的分派函数，测试可借此绕过 ``Command`` 直接驱动错误面；
      ``None`` 时按解析出的命令分派到其 ``handler``。

    返回整型退出码（冻结集合见 ``_errors.ExitCode``）。无子命令时打印帮助到
    ``stdout`` 并返回 ``0``。
    """
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    registrar_impl = registrar if registrar is not None else Registrar()
    return _run(registrar_impl, effective_argv, dispatch)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
