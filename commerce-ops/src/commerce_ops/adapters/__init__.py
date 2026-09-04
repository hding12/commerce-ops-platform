"""commerce-ops Adapters 包（V2 分层中的 Adapters 层）。

本包承载跨包/跨层装配适配；当前只含 product-core 商品领域与文件侧
Revision 持久化的稳定适配层（``commerce_ops.adapters.product_core``）。
Adapters 只做装配与边界转换，不直接读写路径、环境、SQLite 或媒体 Blob。
"""

from __future__ import annotations

__all__: list[str] = []
