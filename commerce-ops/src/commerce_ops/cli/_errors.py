"""commerce_ops.cli 错误面与稳定退出码（S7-01 A1 骨架）。

稳定退出码语义（冻结；修改须 Codex 审核）：

- ``0``   成功。
- ``1``   受控运行态错误：业务/运行时的 ``CommerceOpsError``（非配置错误）。
- ``2``   argparse 用法错误（未知命令、缺参、非法参数）。
- ``3``   配置错误：``configuration_error``（数据根 / 维护门禁等）。
- ``130`` 收到 SIGINT（``KeyboardInterrupt``，128 + 2）。
- ``143`` 收到 SIGTERM（128 + 15；进程被终止时的自然退出码）。

安全错误面约定：

- 任何写向用户 / 上游入口的文本只允许**安全公开**内容：只输出错误对象提供的
  公开 ``message``，绝不自动输出 traceback / 文件路径 / 异常 ``repr`` / 内部细节
  或秘密值。``__cause__`` 链不进入面向用户的输出。
- CLI 层的**契约/编程错误**（如重复注册命令）使用 ``CliError`` 子类，与运行态
  用户错误区分：这类错误发生在构建/接线阶段而非业务分派阶段。

本模块只用 Python 标准库，可被 ``main`` 在无第三方依赖的上下文中安全导入。
"""

from __future__ import annotations

from enum import IntEnum

__all__ = [
    "ExitCode",
    "RESERVED_EXIT_CODES",
    "CliError",
    "DuplicateCommandError",
]


class ExitCode(IntEnum):
    """冻结的公共 CLI 退出码。

    ``USAGE`` 保持 argparse 用法错误约定（2）；``SIGINT``/``SIGTERM`` 为信号
    语义的 128 + 信号编号。新增退出码须 Codex 审核，不得改动既有值。
    """

    OK = 0
    ERROR = 1
    USAGE = 2
    CONFIGURATION = 3
    SIGINT = 130
    SIGTERM = 143


RESERVED_EXIT_CODES = frozenset(int(code) for code in ExitCode)


class CliError(Exception):
    """CLI 层契约/接线错误（注册、构建阶段），非用户运行态错误。

    公开 ``message`` 仍须安全，不得内嵌 repr / 路径 / 秘密值。
    """


class DuplicateCommandError(CliError):
    """同一命令名被重复注册。

    发生时机在命令注册/构建阶段（开发者接线错误），不是运行时业务错误。
    消息只携带重复的命令名（合法标识符，属安全文本）。
    """
