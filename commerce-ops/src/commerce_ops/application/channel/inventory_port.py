"""最小 InventoryAvailability Port / DTO（S6-01，V2 13.3）。

发送前安全门禁只**检查、不修改** payload 与库存：门禁使用计划内用户确认值
（``PlanMember.publish_quantity × units_per_sale`` 基础件数），**不自动替换**为
最新总库存。本模块定义**最小**可用性 Port，仅供发送前检查某 SKU 的可分配基础件数：

- 不导入、不依赖 S5 库存具体模块（S5-01A 属并行/后续阶段，本模块自包含，字段只
  表达语义），也不定义任何库存写入口（不占用/不释放/不扣减）。
- ``InventoryAvailabilityPort`` 为 runtime_checkable Protocol；实际绑定由 S6-04
  Repository/服务阶段把 S5 库存读取实现接入本 Port。
- ``availability_has_enough``/``base_units_required`` 为纯函数，用于 preflight 与
  SENDING 前门禁的确定性计算（拒绝把实时总量当确认值）。

本模块只用 Python 标准库与既有 ``application.contracts``；无存储/IO。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Collection, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now

from ._common import _invalid, clean_identity_token, validate_nonnegative_int, validate_positive_int


@dataclass(frozen=True, slots=True)
class InventoryAvailability:
    """某 ``internal_sku`` 当前可分配基础件数（**只读查询结果**；非业务事实）。

    - ``available_base_units``：可用于渠道发布占用的基础库存件数（非负整数；
      渠道可售份数 = ``floor(可分配基础库存 / units_per_sale)``，库存分配与安全
      校验使用**基础件数**，V2 7.5）。
    - ``checked_at``：查询时间（tz-aware）。可用性可能因并发变化——门禁只把它当作
      发送前检查依据，最终占用在渠道成功后才由库存侧确认。
    """

    internal_sku: str
    available_base_units: int
    checked_at: datetime | None = None

    def __post_init__(self) -> None:
        sku = clean_identity_token(self.internal_sku, field="internal_sku")
        units = validate_nonnegative_int(self.available_base_units, field="available_base_units")
        checked_at = (
            ensure_aware_datetime(self.checked_at, field="checked_at")
            if self.checked_at is not None
            else utc_now()
        )
        object.__setattr__(self, "internal_sku", sku)
        object.__setattr__(self, "available_base_units", units)
        object.__setattr__(self, "checked_at", checked_at)

    def to_public(self) -> dict[str, object]:
        return {
            "internal_sku": self.internal_sku,
            "available_base_units": self.available_base_units,
            "checked_at": to_iso8601(self.checked_at),
        }


@runtime_checkable
class InventoryAvailabilityPort(Protocol):
    """发送前检查可分配基础件数的最小 Port（无任何写入口）。

    - ``check_available_units``：返回指定 ``internal_sku`` 的当前可用基础件数
      （只读；重复调用可能随时间变化）。
    - 实现不得把「不可用/未知」伪装成 0：SKU 不存在或来源不可用时应抛
      ``CommerceOpsError``（``not_found``/``configuration_error`` 等），由门禁
      fail-closed 拒绝发送。
    """

    def check_available_units(self, internal_sku: str) -> InventoryAvailability:
        """返回当前可分配基础件数（只读查询；供发送前检查）。"""


@runtime_checkable
class ProductSkuEligibilityPort(Protocol):
    """校验发布计划中的 SKU 仍属于当前活动商品结构的只读 Port。

    该检查只读取商品最新 Revision 与 SKU Registry，不读取库存余额或渠道占用。
    用于 ``channel_direct`` 计划：此策略跳过本地余额门禁，但不跳过 SKU 身份、
    商品 Revision 和活动状态校验。任何不确定或身份不符必须抛稳定
    ``CommerceOpsError``，调用方 fail-closed。
    """

    def require_product_skus(
        self,
        product_key: str,
        source_revision_id: str,
        sku_set: Collection[str],
    ) -> None:
        """要求所列 SKU 属于商品当前 Revision 中的活动 Variant。"""


def base_units_required(publish_quantity: int, units_per_sale: int) -> int:
    """一次发布占用的基础库存件数 = ``publish_quantity × units_per_sale``。

    使用计划内用户确认值（正整数），不自动替换为最新总库存（V2 13.1）。
    """
    publish_quantity = validate_positive_int(publish_quantity, field="publish_quantity")
    units_per_sale = validate_positive_int(units_per_sale, field="units_per_sale")
    return publish_quantity * units_per_sale


def availability_has_enough(
    availability: InventoryAvailability, requested_base_units: int
) -> bool:
    """判断可用基础件数是否满足请求件数（纯函数；仅检查、不修改任何状态）。"""
    if not isinstance(availability, InventoryAvailability):
        raise _invalid(
            "availability", "invalid_availability", "availability must be InventoryAvailability"
        )
    requested = validate_nonnegative_int(
        requested_base_units, field="requested_base_units"
    )
    return availability.available_base_units >= requested


def check_plan_member_available(
    availability: InventoryAvailability,
    *,
    publish_quantity: int,
    units_per_sale: int,
) -> bool:
    """按计划内用户确认的发布数量检查可用性（SENDING 前门禁的确定性依据）。

    拒绝把实时总库存/最新数量当作计划确认值；数量一律来自计划（正整数）。
    """
    needed = base_units_required(publish_quantity, units_per_sale)
    return availability_has_enough(availability, needed)
