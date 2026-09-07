"""Observed Snapshot 与渠道状态查询结果合同（S6-01，V2 12.6）。

ObservedSnapshot 只保存每个 Listing 的**最近一次成功观测值 + 时间**，不保留逐次
查询历史、不保存无关原始响应。它是**可丢弃的查询缓存、不是业务事实**：

- 不参与 Product/价格/库存计算，**不写回** Product/价格/库存（本模块不导入任何
  product/price/stock 符号，也没有任何写回入口）。
- 页面与 API 必须**独立返回** ``query_status`` 与 ``snapshot``（``ChannelQueryResult``
  同时携带两者）：**不能**用「是否存在数据」推断本次查询是否成功。
- 本次查询成功：``query_status=SUCCEEDED`` 且快照为实时数据（带查询时间）。
- 本次查询失败：``query_status=FAILED`` 且错误提示置顶可见；若携带旧快照必须明确
  ``stale``（标注「历史记录不代表当前渠道状态」与历史记录时间）；从未成功查询过则
  ``snapshot=None``（只显示失败信息，不展示空历史、不把历史伪装成实时）。
- 每次进入渠道状态页都执行一次新查询，不复用缓存作为本次结果；网络超时**不自动
  重试**（刷新/重进发起新查询）。

实时观测与本地期望不一致的差异处理（合并同账号+Listing+字段异常、双向显式修复）
属后续 S6 页面/服务阶段；本模块只冻结「观测快照 + 查询结果」的纯形状与语义。
本模块只用 Python 标准库与既有 ``application.contracts``；无 IO。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import (
    _invalid,
    clean_identity_token,
    normalize_scalar_mapping,
)
from .accounts import Channel, parse_channel
from .errors import ChannelError


class QueryStatus(StrEnum):
    """本次渠道查询结果状态（与 snapshot 独立返回；V2 12.6）。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


def parse_query_status(token: Any) -> QueryStatus:
    """解析查询状态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, QueryStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "query status must be a string",
            details={"field": "query_status", "reason": "invalid_type"},
        )
    try:
        return QueryStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown query status",
            details={"field": "query_status", "reason": "unknown_status"},
        ) from exc


@dataclass(frozen=True, slots=True)
class ObservedSnapshot:
    """一个 Listing 的最近一次**成功**观测快照（不可变；可丢弃查询缓存）。

    - ``listing_key``/``channel``/``channel_account_key``/``external_listing_id``：
      观测对象身份（外部 ID 存在时记录）。
    - ``values``：观测到的渠道侧状态值（键 → int/str 标量；如
      ``channel_status``/``price_clp``/``available_units`` 等展示字段）。本快照
      **不是业务事实**：不得写回 Product/价格/库存，不参与本地计算。
    - ``observed_at``：最近一次**成功**观测时间（历史记录时间语义）。
    """

    listing_key: str
    channel: Channel
    channel_account_key: str
    observed_at: datetime
    external_listing_id: str | None = None
    values: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        listing_key = clean_identity_token(self.listing_key, field="listing_key")
        channel = parse_channel(self.channel)
        account_key = clean_identity_token(self.channel_account_key, field="channel_account_key")
        observed_at = ensure_aware_datetime(self.observed_at, field="observed_at")
        external_listing_id = (
            clean_identity_token(self.external_listing_id, field="external_listing_id")
            if self.external_listing_id is not None
            else None
        )
        values = normalize_scalar_mapping(self.values or {}, field="values")
        # 观测值只允许 int（非 bool）/str 标量；bool/嵌套对象无展示语义，拒绝。
        for key, item in values.items():
            if isinstance(item, bool) or not isinstance(item, (int, str)):
                raise _invalid(
                    "values", "unsupported_value", "observed values must be int or str"
                )
        object.__setattr__(self, "listing_key", listing_key)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "channel_account_key", account_key)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "external_listing_id", external_listing_id)
        object.__setattr__(self, "values", values)

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（观测值原样返回，属渠道展示字段）。"""
        return {
            "listing_key": self.listing_key,
            "channel": self.channel.value,
            "channel_account_key": self.channel_account_key,
            "external_listing_id": self.external_listing_id,
            "observed_at": to_iso8601(self.observed_at),
            "values": dict(self.values),
        }


@dataclass(frozen=True, slots=True)
class ChannelQueryResult:
    """一次渠道状态查询的**独立**结果（query_status 与 snapshot 解耦；V2 12.6）。

    - ``query_status``：本次查询是否成功（**不**由 snapshot 是否存在推断）。
    - ``snapshot``：成功时为本次实时观测；失败时**至多**携带上次成功的历史快照
      （必须经 ``snapshot_is_stale`` 明确标注，不得伪装为实时）；从未成功查询过为
      ``None``。
    - ``failure``：查询失败的安全原因（``query_status=FAILED`` 时必须提供）。
    - ``queried_at``：本次查询发起/返回时间。
    """

    query_status: QueryStatus
    queried_at: datetime
    snapshot: ObservedSnapshot | None = None
    failure: ChannelError | None = None

    def __post_init__(self) -> None:
        query_status = parse_query_status(self.query_status)
        queried_at = ensure_aware_datetime(self.queried_at, field="queried_at")
        if self.snapshot is not None and not isinstance(self.snapshot, ObservedSnapshot):
            raise _invalid("snapshot", "invalid_snapshot", "snapshot must be an ObservedSnapshot")
        if self.failure is not None and not isinstance(self.failure, ChannelError):
            raise _invalid("failure", "invalid_failure", "failure must be a ChannelError")
        if query_status is QueryStatus.SUCCEEDED and self.failure is not None:
            raise InvalidArgumentError(
                "succeeded query must not carry a failure",
                details={"field": "failure", "reason": "invalid"},
            )
        if query_status is QueryStatus.FAILED and self.failure is None:
            raise InvalidArgumentError(
                "failed query requires a failure",
                details={"field": "failure", "reason": "missing"},
            )
        if (
            query_status is QueryStatus.SUCCEEDED
            and self.snapshot is None
        ):
            raise InvalidArgumentError(
                "succeeded query requires a snapshot",
                details={"field": "snapshot", "reason": "missing"},
            )
        object.__setattr__(self, "query_status", query_status)
        object.__setattr__(self, "queried_at", queried_at)
        object.__setattr__(self, "snapshot", self.snapshot)
        object.__setattr__(self, "failure", self.failure)

    @property
    def is_current(self) -> bool:
        """本次结果是否为实时数据（成功 + 快照存在）。"""
        return (
            self.query_status is QueryStatus.SUCCEEDED and self.snapshot is not None
        )

    @property
    def snapshot_is_stale(self) -> bool:
        """是否携带**旧**快照（本次失败 + 有历史快照）——不得当作当前渠道状态。"""
        return (
            self.query_status is QueryStatus.FAILED and self.snapshot is not None
        )

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构；失败时历史快照标记 ``snapshot_is_stale``。"""
        return {
            "query_status": self.query_status.value,
            "queried_at": to_iso8601(self.queried_at),
            "is_current": self.is_current,
            "snapshot_is_stale": self.snapshot_is_stale,
            "snapshot": self.snapshot.to_public() if self.snapshot is not None else None,
            "failure": self.failure.to_public() if self.failure is not None else None,
        }
