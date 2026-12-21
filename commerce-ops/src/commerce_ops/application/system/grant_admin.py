"""仅供已登录的网页管理员管理自营应用；不注册为机器操作。"""
from .machine_identity import validate_scopes
from .product_access import MCP_EDITS, GLOBAL, SCOPED, READ_V2, SHOP, shop_scope
from ..contracts import Capability, InvalidArgumentError, PermissionDeniedError, Source
from ..contracts.capabilities import ROLE_ORDER

# 显式清单。新增 scope 必须单独审查后才可在网页授予。
GROUPS = {
    "商品": {
        READ_V2: "查看商品（含来源备注）", "product.read": "查看商品（不含备注）", "catalog.read": "查询商品目录", "catalog.classify": "商品分类", "catalog.manage": "管理类目",
        "product.structure.read": "查看结构", "product.structure.write": "修改结构",
        "product.facts.read": "查看商品资料", "product.facts.write": "修改商品资料",
        "product.dimensions.write": "修改变体颜色和尺码", "product.sizes.write": "修改尺码",
        "product.media.write": "管理图片", "product.text.write": "修改文本属性",
        "product.source.read": "查看内部备注", "product.source.write": "修改内部备注",
        "product.packaging.read": "查看包装", "product.packaging.write": "修改包装",
        "product.archive": "归档商品", "intake.read": "查看入库", "intake.write": "操作入库",
    },
    "MCP 商品编辑（含基础查询）": MCP_EDITS,
    "商品经营": {**GLOBAL, **SCOPED},
    "渠道": {
        "channel.read": "查询刊登", "channel.sync": "同步渠道", "channel.ai": "调用 AI",
        "channel.draft": "编辑草稿", "channel.price": "修改售价", "channel.publish": "发布商品",
        "channel.link.read": "查看关联", "channel.link.write": "修改关联",
        "size_grid.read": "查看尺码表", "size_grid.draft": "编辑尺码表", "size_grid.publish": "发布尺码表",
        **{f"channel.{key}.{action}": verb + title
           for key, title in (("family_append", "商品族追加"), ("content", "ML 文案"),
                              ("paris_content", "Paris 文案"), ("hero", "主图更新"))
           for action, verb in (("read", "查看"), ("draft", "准备"), ("execute", "执行"))},
    },
    "库存": {
        "inventory.read": "库存工作区（含成本）", "inventory.write": "修改库存", "inventory.allocate": "分配库存",
        "inventory.sync": "同步库存", "inventory.closed_release": "释放关闭刊登占用",
        "inventory.cost.write": "修改成本", "channel.stock.read": "查询渠道库存",
        "channel.stock.draft": "准备渠道库存调整", "channel.stock.execute": "执行渠道库存调整",
    },
}


def _minimum(scopes):
    for role in ROLE_ORDER:
        try:
            validate_scopes(scopes, role, continuous=True)
        except InvalidArgumentError:
            continue
        return role
    raise InvalidArgumentError("请选择有效的业务权限")


def require_admin(ctx, *, write=False):
    if (ctx.source != Source.WEB or not ctx.has_capability(Capability.ADMIN)
            or ctx.actor.startswith(("machine:", "system:")) or (write and not ctx.idempotency_key)):
        raise PermissionDeniedError("仅限网页登录的管理员")
    return ctx.actor


class WebGrantAdmin:
    def __init__(self, grants, channels=None):
        self.grants = grants
        self.channels = channels

    def _groups(self, ctx):
        if self.channels is None:
            return GROUPS
        stores = {SHOP + a.channel_account_key: f"{a.display_name} · {a.channel.value}" for a in self.channels.list_accounts(ctx)
                  if a.status.value == "enabled" and shop_scope(SHOP + a.channel_account_key)}
        return {**GROUPS, "授权店铺": stores}

    def overview(self, ctx):
        actor = require_admin(ctx)
        owners, grants = self.grants.store.overview(actor)
        return dict(owners=owners, grants=[g.to_public() for g in grants],
                    groups=[dict(label=label, options=[
                        dict(scope=scope, label=text, level=ROLE_ORDER.index(_minimum([scope])))
                        for scope, text in items.items()]) for label, items in self._groups(ctx).items()])

    def create(self, ctx, body):
        actor = require_admin(ctx, write=True)
        if not isinstance(body, dict) or set(body) != {"name", "owner", "scopes", "days"}:
            raise InvalidArgumentError("请确认授权信息")
        scopes = body["scopes"]
        groups = self._groups(ctx)
        if (not isinstance(scopes, list) or not scopes or len(scopes)>64
                or not all(isinstance(s, str) and any(s in group for group in groups.values()) for s in scopes)
                or len(set(scopes)) != len(scopes)):
            raise InvalidArgumentError("请选择有效的业务权限")
        days = body["days"]
        if type(days) is not int or days not in (7, 30, 90, 180, 365):
            raise InvalidArgumentError("请选择有效期限")
        return self.grants._issue(context=ctx, name=body["name"], owner=body["owner"],
            role=_minimum(scopes), scopes=scopes, expires_in_seconds=days*86400,
            actor=actor, reason="网页管理员创建应用授权", web_key=ctx.idempotency_key)

    def revoke(self, ctx, grant_id):
        actor = require_admin(ctx, write=True)
        return self.grants.store.revoke(grant_id, actor, "网页管理员撤销应用授权",
                                        self.grants._now(), web_key=ctx.idempotency_key)
