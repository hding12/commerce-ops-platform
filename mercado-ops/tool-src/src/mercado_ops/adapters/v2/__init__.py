"""Mercado Libre V2 Channel Adapter（S6-02）。

实现 ``commerce_ops`` S6-01 冻结的窄 ``ChannelAdapter`` Port：

- ``MercadoChannelAdapter``：``check_account`` / ``search_categories`` /
  ``get_attribute_schema`` / ``preflight`` / ``publish`` / ``update`` /
  ``sync_status`` / ``read_listing``（见 ``adapter.py`` docstring 的契约边界）。
- ``contracts``：镜像冻结结果 DTO 与输入读面（Protocol）。
- ``rules``：历史失败确定性规则（warranty/图片/尺码表/GTIN/listing_type/发布后核对）。
- ``errors``：ChannelError（scope 分类）与 UncertainTransportError（UNKNOWN）。
- ``sanitize``：header 白名单 + body 敏感键占位脱敏。
- ``client`` / ``transport``：直连官方 REST 的薄执行面（无自动重试、注入式凭证；
  ``client`` 定义固定安全的 ``CredentialFailure`` 凭证解析失败边界）。

包边界：只改本目录；不读真实 token/凭证/运行态；Adapter 不决定组合、售价、库存
或是否发布；测试只用 fake HTTP 与脱敏 fixture。
"""

from __future__ import annotations

# Adapter 版本 token（与平台 ListingPlan.adapter_version 的约定值一致）。
MERCADO_ADAPTER_VERSION = "mercado.adapter.v1"

from .adapter import MercadoChannelAdapter  # noqa: E402
from .client import CredentialFailure, CredentialFailureReason  # noqa: E402
from .contracts import (  # noqa: E402
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryCandidate,
    CategorySearchResult,
    DESCRIPTION_PLAIN_TEXT_KEY,
    DescriptionStatusResult,
    DescriptionWriteResult,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    MAX_DESCRIPTION_LENGTH,
    PreflightItemResult,
    PreflightResult,
    SizeGrid,
    SizeGridResult,
    SizeGridRow,
)
from .errors import (  # noqa: E402
    AdapterInputError,
    ChannelError,
    ChannelFailureKind,
    ErrorScope,
    UncertainReasonKind,
    UncertainTransportError,
    classify_failure_scope,
)

__all__ = [
    "MERCADO_ADAPTER_VERSION",
    "MercadoChannelAdapter",
    "AccountCheckResult",
    "AttributeSchemaResult",
    "CategoryAttribute",
    "CategoryCandidate",
    "CategorySearchResult",
    "DESCRIPTION_PLAIN_TEXT_KEY",
    "MAX_DESCRIPTION_LENGTH",
    "DescriptionStatusResult",
    "DescriptionWriteResult",
    "ListingPublishResult",
    "ListingStatusResult",
    "ListingUpdateResult",
    "PreflightItemResult",
    "PreflightResult",
    "SizeGrid",
    "SizeGridResult",
    "SizeGridRow",
    "AdapterInputError",
    "ChannelError",
    "ChannelFailureKind",
    "CredentialFailure",
    "CredentialFailureReason",
    "ErrorScope",
    "UncertainReasonKind",
    "UncertainTransportError",
    "classify_failure_scope",
]
