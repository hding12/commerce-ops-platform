"""commerce-ops Adapters 包（V2 分层中的 Adapters 层）。

本包承载跨包/跨层装配适配：

- ``product_core``：product-core 商品领域与文件侧 Revision 持久化的稳定适配层。
- ``channel``（S6-03D）：到 Mercado/Paris 独立渠道 v2 Adapter 的显式
  ``ChannelAdapter`` Bridge（成功 DTO 重建 + 错误/不确定传输归一；接线子模块
  只依赖组合根→渠道包的本地路径依赖，不反向引入渠道包业务）。

Adapters 只做装配与边界转换，不直接读写路径、环境、SQLite 或媒体 Blob，
不新增生产 API 写入口。
"""

from __future__ import annotations

__all__: list[str] = []
