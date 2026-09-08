"""``commerce_ops.adapters.channel`` ChannelAdapter Bridge / 只读服务子包。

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

- ``read_services``（S6-05D）：基于已归一 Bridge 的**渠道只读服务**
  ``ChannelReadServices``——账号轻量检查 / 官方类目查询 / 单 Listing 实时读取，
  含 strict channel→Bridge 注册/分派、请求身份漂移拒绝、失败归一与最近成功
  Observed Snapshot 保存/历史回退语义；``SnapshotStore`` 为模块内声明的
  runtime_checkable 最小 Port。

- ``production_support``（S7-01y）：生产 Channel 组合的**确定性薄适配层**
  ``ChannelAccountReader`` / ``CurrentPriceReader`` / ``ChannelAdapterRegistry`` /
  ``ProductCoreHeroSelectionChecker``——把组合注入的真实只读仓库/服务转成带严格
  复核（账号 / 售价 / 渠道 Adapter 注册表 / SKU+Hero 主图覆盖）的稳定只读面；
  不引入 Web / CLI / 网络 / 凭证读取。本模块只依赖平台纯合同层（channel /
  media.hero / contracts）与标准库，顶层不导入任何渠道包。

- ``production_payload``（S7-01aa）：生产 PlanPayloadComposer 与只读媒体检查
  Port（``MediaPreparationInspector``）——从已通过确认前校验的 DRAFT（或已确认）
  ListingPlan + 只读 READY 媒体映射确定性编译整组逐 Listing payload
  （``ComposedPlanPayloads``）；复用既有 Mercado/Paris composer 的 document 级
  纯入口（不复制字段映射），不修改计划、不写库、不上传、不读凭证、不访问网络。
  本模块只依赖平台纯合同层、标准库与同包两个 composer 模块（同样只依赖纯合同），
  顶层不导入任何渠道包。

每渠道的接线子模块（``mercado.py`` / ``paris.py``）只做「导入渠道包并注册其真实
异常类型 + 固定渠道 token」的最小装配，不包含业务规则；本包 ``__init__`` 刻意不
导入接线子模块，避免在渠道包缺失时拖垮本包导入。

``credential_injection``（S7-01c4b）是**窄凭证注入适配**：把统一
``FileCredentialResolver`` 适配为 Mercado V2 string ``TokenProvider``、提供 Paris
显式 key client/session 构造的只读解析面（不注册 bootstrap、不读真实凭证、不调
真实网络）。它**顶层不导入任何渠道包**（paris client 在 builder 内延迟导入），
因此可由本包 ``__init__`` 无条件再导出而不改变「渠道包缺失可导入」的隔离属性。
"""

from __future__ import annotations

from .bridge import (
    ChannelAdapterBridge,
    ChannelBridgeError,
    ChannelBridgeTransportError,
)
from .credential_injection import MercadoStringTokenProvider, build_paris_session
from .production_payload import (
    MediaPreparationInspector,
    ProductionPlanPayloadComposer,
)
from .production_support import (
    ChannelAccountReader,
    ChannelAccountSource,
    ChannelAdapterRegistry,
    ChannelPriceSource,
    CurrentPriceReader,
    HeroVersionSource,
    ProductCoreHeroSelectionChecker,
    SkuAssignmentSource,
)
from .read_services import ChannelReadServices, SnapshotStore

__all__ = [
    "ChannelAdapterBridge",
    "ChannelBridgeError",
    "ChannelBridgeTransportError",
    "ChannelReadServices",
    "SnapshotStore",
    "MercadoStringTokenProvider",
    "build_paris_session",
    # S7-01y 生产 Channel 组合薄适配层
    "ChannelAccountReader",
    "ChannelAccountSource",
    "CurrentPriceReader",
    "ChannelPriceSource",
    "ChannelAdapterRegistry",
    "ProductCoreHeroSelectionChecker",
    "SkuAssignmentSource",
    "HeroVersionSource",
    # S7-01aa 生产 PlanPayloadComposer
    "MediaPreparationInspector",
    "ProductionPlanPayloadComposer",
]
