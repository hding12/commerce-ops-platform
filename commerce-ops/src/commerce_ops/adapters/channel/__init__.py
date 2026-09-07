"""``commerce_ops.adapters.channel`` ChannelAdapter Bridge 子包（S6-03D）。

把独立渠道包（``mercado-ops`` / ``paris-ops`` 的 v2 Adapter）显式接入平台
``commerce_ops.application.channel.ChannelAdapter`` Port：

- ``bridge.ChannelAdapterBridge``：通用 Bridge 基础（本包公共面核心）。它**包装
  任意已注入的渠道 Adapter 实例**并实现 Port 的全部 8 个方法；平台
  ``ChannelAccount``/``ListingPlan``/``ChannelListing``/``FrozenPayload``
  **只读透传**给渠道 Adapter（不读取 Repository、不重编译冻结 payload）。
- 成功结果一律经平台公共结构 **重新构造** 为 ``commerce_ops.application.channel``
  冻结 DTO（时间/枚举/Mapping 按平台构造器再次校验），渠道包镜像 DTO 永不泄漏
  给 Application/Worker。
- 渠道包**确定性已分类失败**（``kind``/``code``/安全 ``details``/``scope`` 语义）
  转换为平台 ``ChannelError`` 数据并包装为 ``ChannelBridgeError`` 抛出（Worker →
  Submission FAILED）；**不确定传输**失败转换为平台 ``UncertainReason`` 并抛出
  ``ChannelBridgeTransportError``（Worker → Submission UNKNOWN，禁止自动重试）。
- 未知渠道 / 未知异常 fail-closed：无法识别为渠道分类失败的异常**原样抛出**
  （不吞掉编程错误，也不把不确定写误报为 FAILED）。

每渠道的接线子模块（``mercado.py`` / ``paris.py``）只做「导入渠道包并注册其真实
异常类型 + 固定渠道 token」的最小装配，不包含业务规则；本包 ``__init__`` 刻意不
导入接线子模块，避免在渠道包缺失时拖垮本包导入。
"""

from __future__ import annotations

from .bridge import (
    ChannelAdapterBridge,
    ChannelBridgeError,
    ChannelBridgeTransportError,
)

__all__ = [
    "ChannelAdapterBridge",
    "ChannelBridgeError",
    "ChannelBridgeTransportError",
]
