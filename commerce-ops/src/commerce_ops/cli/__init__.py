"""``commerce_ops.cli``：V2 组合根 CLI 子包。

Stage 7 起步：本子包承载统一 ``commerce-ops`` 命令行。S7-01 A1 先落地可组合
**骨架**（``main`` / ``Registrar`` / ``Command`` 与稳定退出码/安全错误面），
为后续 ``web``/``worker``/``system``/``user``/``deploy``/``backup``/``restore``/
``migration`` 命令接线做准备；本期不注册任何业务叶子。

仍保留 S2-04C4 非破坏迁移的**最小 dry-run CLI**（见 ``product_v1_migration``，
独立于统一根，经 ``python -m commerce_ops.cli.product_v1_migration`` 调用）。
正式 Apply CLI、备份/恢复与 ``system enable-writes`` 属后续 Stage 7 子项，
本骨架不创建、不注册。

导入本包（含 ``main`` 模块）只用 Python 标准库，无环境变量/文件/网络副作用。
"""

from __future__ import annotations

from ._errors import (
    RESERVED_EXIT_CODES,
    CliError,
    DuplicateCommandError,
    ExitCode,
)
from .main import PROG, Command, Registrar

# 说明：不在包级导出 ``main`` 函数名，以免与同名子模块 ``commerce_ops.cli.main``
# 的包属性冲突（``import commerce_ops.cli.main as m`` 应始终得到模块）。
# 可执行入口经 console script ``commerce_ops.cli.main:main`` 解析模块内的函数。
__all__ = [
    # 退出码与 CLI 错误面
    "ExitCode",
    "RESERVED_EXIT_CODES",
    "CliError",
    "DuplicateCommandError",
    # 命令注册
    "Command",
    "Registrar",
    "PROG",
]
