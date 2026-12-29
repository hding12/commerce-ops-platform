"""商品详情的附加读取范围，仅允许持续授权，沿用授权所有者及显式店铺交集。"""
from dataclasses import dataclass
import re

from ..contracts import ExecutionContext, Capability, Source, InvalidArgumentError

READ_V2 = "product.read.v2"
# 新持续授权专用。旧 HTTP 写权限不自动获得 MCP 写能力。
MCP_EDITS = {
    "product.mcp.copy": "名称、主描述与文本属性",
    "product.mcp.facts": "商品、款式与补充事实",
    "product.mcp.dimensions": "变体颜色和尺码",
    "product.mcp.source": "修改内部来源备注",
    "product.mcp.type": "纠正未分类商品类型",
    "product.mcp.status": "归档、取消归档与恢复运营",
}
SHOP = "product.shop:"
GLOBAL = {"product.stock.read": "库存", "product.cost.read": "成本"}
SCOPED = {
    "product.price.read": "售价", "product.channel.read": "刊登",
    "product.sales.read": "销售与售后", "product.metrics.read": "商品表现",
    "product.ads.read": "广告", "product.profit.read": "利润",
}
PRIVILEGED = frozenset({"product.sales.read", "product.metrics.read", "product.ads.read", "product.profit.read"})
EXTRA = frozenset(GLOBAL) | frozenset(SCOPED)


def shop_scope(value):
    return isinstance(value, str) and re.fullmatch(r"product\.shop:[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value) is not None


def check_bundle(scopes):
    shops = any(shop_scope(s) for s in scopes)
    if scopes & EXTRA and READ_V2 not in scopes:
        raise InvalidArgumentError("请同时选择查看商品（含来源备注）")
    if shops != bool(scopes & SCOPED.keys()):
        raise InvalidArgumentError("店铺经营权限和授权店铺须同时选择")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductReadContext(ExecutionContext):
    """只在本地商品投影内部使用，不传递写权限或替换机器身份。"""
    owner: str
    accounts: frozenset[str]
    sections: frozenset[str]
    admin_owner: bool = False

    def permits(self, section, account=None):
        return (self.source == Source.WEB and self.actor.startswith("machine:grant:mg_")
                and self.capabilities == {Capability.READ} and bool(self.owner)
                and section in self.sections and (account is None or account in self.accounts))


def sales_reader(ctx, account=None):
    return isinstance(ctx, ProductReadContext) and any(ctx.permits(s, account) for s in PRIVILEGED)


LISTING_PREFIX = "mcp.mlc.listing:"


def listing_accounts(scopes):
    """单独指定的 MLC 刊登店铺必须同时在现有商品店铺范围内。"""
    return {s[len(LISTING_PREFIX):] for s in scopes if isinstance(s, str)
            and s.startswith(LISTING_PREFIX) and shop_scope(SHOP + s[len(LISTING_PREFIX):])
            and SHOP + s[len(LISTING_PREFIX):] in scopes}


OPS_LEVELS = ("mcp.mlc.p0:", "mcp.mlc.p1:")
COST_WRITE = "mcp.sku.cost"
MOVEMENTS = "mcp.sku.movements"


def operations_scopes(scopes):
    return {s for s in scopes if isinstance(s, str) and (
        s in (COST_WRITE, MOVEMENTS) or any(
            s.startswith(prefix) and shop_scope(SHOP + s[len(prefix):]) for prefix in OPS_LEVELS
        )
    )}


def supplement_identity(base, extra):
    """OAuth 专属附加授权。只接纳同一有效管理员的运营范围，不能借此增加店铺。"""
    from dataclasses import replace
    from ..contracts import Role
    if (not extra or not base.owner or base.owner != extra.owner
            or not base.owner_admin or not extra.owner_admin
            or base.role is not Role.ADMIN or extra.role is not Role.ADMIN
            or operations_scopes(extra.scopes) != extra.scopes):
        return base
    allowed = {p + shop for p in OPS_LEVELS for shop in listing_accounts(base.scopes)}
    return replace(base, scopes=base.scopes | (extra.scopes & (allowed | {COST_WRITE, MOVEMENTS})))


@dataclass(frozen=True, slots=True, kw_only=True)
class CostingGrantContext(ExecutionContext):
    """仅由 MCP 确认账号与操作后构造，审计保留机器身份。"""
    account_key: str
