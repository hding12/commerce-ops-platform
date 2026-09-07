"""Paris/Cencosud 渠道 V2 Adapter（S6-03；S6-03E 独立镜像）。

本包**结构化实现** S6-01 冻结的窄 ChannelAdapter Port 的 8 方法面：
``check_account`` / ``search_categories`` / ``get_attribute_schema`` /
``preflight`` / ``publish`` / ``update`` / ``sync_status`` / ``read_listing``。
S6-03E 起**不反向依赖** ``commerce_ops``：输入按同名字段只读 Protocol/duck
typing 读取（组合根注入的平台 DTO 结构上直接可用），结果/错误/脱敏合同用本包
``contracts`` 镜像（``to_public`` 与 S6-01 冻结结构精确兼容，供 Bridge 重建平台
DTO）。**不修改** Port 合同，也不决定组合方式、售价、库存或发布动作——只执行
冻结载荷并把渠道侧结果/失败确定性归一（分类错误 → ``ChannelError``；不确定传输
→ ``ParisTransportError``，由 Worker 映射 ``UncertainReason`` → Submission
UNKNOWN，禁止自动重发）。

固化并确定性处理的 Paris 已知平台行为（源自 paris-ops 设计记录与既有实现）：

- **主写链**：``POST /v1/auth/apiKey`` → ``POST /v2/products`` → 创建后只读回查
  ``GET /v2/products/{id}``；建品成功后不写库存（Adapter 不决定库存）；媒体补图/
  修图只经**显式** ``update`` Submission（冻结的 BFF full-context PATCH 载荷）执行。
- **创建后库存短暂不可见 / 审核态**：新商品创建后公共读接口可能短暂看不到商品或
  SKU（``pending``/``DISABLED``/``LOCKED`` 均为常见**审核/传播态**，不是失败）。
  只读查询把这类状态放入 ``ListingStatusResult.values`` 观测值
  （``approval``/``channel_status``/``stock_visible`` 等），**绝不误报失败、绝不
  自动重发**；明确 pending/observed 状态供 Worker 后续只读对账。
- **Public API 与 PIM BFF 差异**：公共 ``GET /v2/products/{id}`` 是稳定回查源；
  BFF 只用于显式 full-context PATCH 与类别/属性官方查询；HTTP 200 不等于变更落库
  （补图静默丢弃/传播延迟），写后必须做只读收敛校验，未收敛 → 明确 ``pending``
  观测态而不是伪报成功或抛失败。
- **补图链与完整 PATCH 上下文**：BFF PATCH 默认要求 full-context（``product`` +
  全量 ``variants[]`` 覆盖现存变体且携带既有变体 id），拒绝会删除/重建未携带变体
  的局部上下文；多 SKU 媒体变更默认阻断（串行逐 SKU 是安全路径）。受控实验可按
  构造策略显式放宽。
- **平台 UUID 解析**：``sellerid`` 标准值 = 公共鉴权 ``jwtPayload.seller_id``
  （UUID）；商品外部 id 从创建/读回响应的 ``id``/``productId`` 确定性解析；变体
  外部 id 按 ``sellerSku`` ↔ 成员 ``effective_seller_sku`` 映射回填。
- **脱敏**：每次渠道交互（如注入 recorder）只记录白名单 header（content-type/
  accept/x-request-id）与结构化脱敏 body（敏感键占位）；authorization/x-api-key/
  cookie 等一律不进入快照。

测试只使用 fake clients 与脱敏 fixture（``paris-ops/tool-src/tests/fixtures/v2/``），
禁止调用生产 API、不读取真实凭据。本包不读 Repository、不做本地 IO、不读取
``workspace/``/secrets/state（真实 client 由组合根注入，凭据解析在包外）。
"""

from __future__ import annotations

from .adapter import ParisV2Adapter
from .capture import capture_exchange
from .errors import ParisTransportError
from .parse import (
    extract_product_external_id,
    normalize_platform_status,
    parse_frozen_payload_document,
    worst_approval,
)
from .session import ParisSession

__all__ = [
    "ParisV2Adapter",
    "ParisSession",
    "ParisTransportError",
    "capture_exchange",
    "extract_product_external_id",
    "normalize_platform_status",
    "parse_frozen_payload_document",
    "worst_approval",
]
