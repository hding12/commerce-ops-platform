"""``commerce_ops.cli``：V2 组合根 CLI 子包（S2-04C4 起步）。

当前只提供非破坏迁移的**最小 dry-run CLI**（见 ``product_v1_migration``）；
正式 Apply CLI、备份/恢复与 ``enable-writes`` 属于 Stage 7，本子包不提供、不注册
任何可执行脚本（不修改 ``pyproject.toml`` 的 ``[project.scripts]``）。
"""

from __future__ import annotations

__all__: list[str] = []
