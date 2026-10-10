"""渠道售价合同（S6-01，V2 12.2）。

- 正式价格粒度：``(internal_sku, channel_account_key, currency)``；各 Channel
  Account 独立维护，**无隐式继承**。
- 首版统一 ``currency = CLP``：币种字段只接受 CLP，任何非 CLP 输入校验失败；
  CLP 为正整数币种，**售价只允许正整数、不接受小数**（拒绝 float/字符串/bool/0）。
- 保存即创建**新价格记录**、不覆盖历史：``PriceHistory`` 是追加式不可变容器
  （只有 ``append`` 返回新容器，**没有** update/delete/overwrite）。
- AI **不得**生成或修改价格：设置价格的操作必须经
  ``channel.operations.set_channel_price``（内部先 ``require_price_editor`` 校验
  ExecutionContext 的 ``pricing.write`` 能力）；AI 上下文只有 ``ai.invoke``，结构上
  无法通过该门禁。本模块不含任何价格推导/建议逻辑。
- 渠道售价属渠道层，不进入 Product Revision、不属于「库存与成本」页；修改售价
  不自动写入平台（生成「售价待同步」事项属后续服务阶段）。

本模块只用 Python 标准库与既有 ``application.contracts``；无存储/IO 实现。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Iterator, Sequence

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import (
    _invalid,
    clean_identity_token,
    clean_optional_free_text,
    clean_optional_identity_token,
    validate_positive_int,
)
from .accounts import Channel, parse_channel


class PriceCurrency(StrEnum):
    """售价币种固定 token（首版只允许 CLP，V2 12.2）。"""

    CLP = "CLP"


def parse_price_currency(token: Any) -> PriceCurrency:
    """解析售价币种；**精确匹配**：CLP 只接受原样 ``CLP``（不 strip/不 upper），
    其余任何输入（``usd``/``clp``/``CLP `` 等）一律校验失败（V2 12.2）。"""
    if isinstance(token, PriceCurrency):
        return token
    if isinstance(token, str) and token == PriceCurrency.CLP.value:
        return PriceCurrency.CLP
    raise InvalidArgumentError(
        "only CLP is supported for channel prices",
        details={"field": "currency", "reason": "unsupported_currency"},
    )


@dataclass(frozen=True, slots=True)
class ChannelPriceRecord:
    """一条渠道售价记录（不可变；V2 12.2）。

    粒度 = ``(channel, channel_account_key, internal_sku, currency=CLP)``；
    ``amount`` 必须是 CLP 正整数。``set_by`` 记录设置者（human actor token）；
    AI 不得生成/修改价格（见模块 docstring 的能力门禁）。
    """

    channel: Channel
    channel_account_key: str
    internal_sku: str
    amount: int
    currency: PriceCurrency = PriceCurrency.CLP
    set_by: str = ""
    occurred_at: datetime | None = None
    note: str | None = None
    packaging_id: str | None = None

    def __post_init__(self) -> None:
        channel = parse_channel(self.channel)
        account_key = clean_identity_token(self.channel_account_key, field="channel_account_key")
        sku = clean_identity_token(self.internal_sku, field="internal_sku")
        amount = validate_positive_int(self.amount, field="amount")
        currency = parse_price_currency(self.currency)
        set_by = clean_optional_identity_token(self.set_by, field="set_by") or ""
        occurred_at = (
            ensure_aware_datetime(self.occurred_at, field="occurred_at")
            if self.occurred_at is not None
            else utc_now()
        )
        note = clean_optional_free_text(self.note, field="note")
        packaging_id = clean_optional_identity_token(self.packaging_id, field="packaging_id")
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "channel_account_key", account_key)
        object.__setattr__(self, "internal_sku", sku)
        object.__setattr__(self, "amount", amount)
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "set_by", set_by)
        object.__setattr__(self, "occurred_at", occurred_at)
        object.__setattr__(self, "note", note)
        object.__setattr__(self, "packaging_id", packaging_id)

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（金额为正整数 CLP）。"""
        return {
            "channel": self.channel.value,
            "channel_account_key": self.channel_account_key,
            "internal_sku": self.internal_sku,
            "packaging_id": self.packaging_id,
            "amount": self.amount,
            "currency": self.currency.value,
            "set_by": self.set_by,
            "occurred_at": to_iso8601(self.occurred_at),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class PriceHistory:
    """一个 ``(channel_account_key, internal_sku)`` 的**追加式**售价历史。

    - ``records`` 为不可变 tuple；只有 ``append``（返回**新** ``PriceHistory``），
      **没有** update/delete/overwrite/replace——历史不可改写（V2 12.2「保存即创建
      新价格记录、不覆盖历史」）。
    - 单条记录构造即校验 CLP 正整数；容器不校验跨记录时间单调性（由 Repository
      与服务层按 occurred_at 保证，见后续 Infrastructure 阶段）。
    """

    records: tuple[ChannelPriceRecord, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.records, Sequence) or isinstance(self.records, (str, bytes)):
            raise _invalid("records", "not_a_sequence", "records must be a sequence")
        frozen = tuple(self.records)
        for record in frozen:
            if not isinstance(record, ChannelPriceRecord):
                raise _invalid(
                    "records", "invalid_record", "records must be ChannelPriceRecord"
                )
        object.__setattr__(self, "records", frozen)

    def append(self, record: ChannelPriceRecord) -> PriceHistory:
        """把新记录追加到历史末尾，返回**新** ``PriceHistory``（原容器不变）。"""
        if not isinstance(record, ChannelPriceRecord):
            raise _invalid("record", "invalid_record", "record must be a ChannelPriceRecord")
        return PriceHistory(records=self.records + (record,))

    @property
    def latest(self) -> ChannelPriceRecord | None:
        """最近一次保存的价格记录（无记录时 None；**不允许**用 0 表示缺失）。"""
        if not self.records:
            return None
        return self.records[-1]

    def __len__(self) -> int:
        return len(self.records)

    def __iter__(self) -> Iterator[ChannelPriceRecord]:
        return iter(self.records)

    def __getitem__(self, index: int) -> ChannelPriceRecord:
        return self.records[index]

    def to_public(self) -> list[dict[str, Any]]:
        """按保存顺序返回全部记录的公开结构（确定性）。"""
        return [record.to_public() for record in self.records]
