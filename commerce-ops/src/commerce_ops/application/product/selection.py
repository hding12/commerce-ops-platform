"""商品详情字段选择。调用方只能缩小已有授权。"""
from typing import Literal, get_args

from ..contracts import InvalidArgumentError
from ..system.product_access import READ_V2, EXTRA, SCOPED, SHOP

Section = Literal["details", "variants", "measurements", "media", "packaging", "inventory",
                  "cost", "prices", "channels", "sales", "performance", "ads", "profit"]
BUSINESS = {
    "inventory": ("stock", "stock"), "cost": ("cost", "cost"),
    "prices": ("price", "prices"), "channels": ("channel", "listings"),
    "sales": ("sales", "sales"), "performance": ("metrics", "traffic"),
    "ads": ("ads", "ads"), "profit": ("profit", "profit"),
}


def selected_details(query, business, keys, ctx, state, period=None, include=None):
    if (not 1 <= len(keys) <= 20 or len(keys) != len(set(keys))
            or any(not k or k.strip() != k or len(k) > 256 or "," in k for k in keys)):
        raise InvalidArgumentError("请提供 1 至 20 个不重复的商品键")
    scopes = state.machine_scopes
    if include is not None:
        wanted = set(include)
        if not wanted or len(wanted) != len(include) or not wanted <= set(get_args(Section)):
            raise InvalidArgumentError("无效的商品字段组")
        allowed = {"product." + BUSINESS[k][0] + ".read" for k in wanted if k in BUSINESS}
        scopes = scopes - (EXTRA - allowed)
        if not scopes.intersection(SCOPED):
            scopes = frozenset(s for s in scopes if not s.startswith(SHOP))
    data = query.details(keys, ctx)
    if include is None or "details" in wanted or scopes.intersection(EXTRA):
        data = business.enrich(data, ctx, scopes=scopes, owner=state.grant_owner,
                               admin_owner=state.grant_owner_admin, period=period)
    if include is None:
        return data
    items = []
    for item in data["items"]:
        product = item["product"]
        row = {"product_key": product["product_key"], "revision_id": item["revision_id"]}
        if "details" in wanted:
            row.update(category_id=item["category_id"], category_path=item["category_path"],
                       product={k:v for k,v in product.items() if k != "size_measurements"})
        if "measurements" in wanted:
            row["measurements"] = product["size_measurements"]
        if "variants" in wanted:
            row["styles"] = item["styles"]
        if "media" in wanted:
            row.update(gallery=item["gallery"], hero_versions=item["hero_versions"],
                       detail_images={v["variant_id"]:v["detail_sha256s"]
                                      for s in item["styles"] for v in s["variants"]})
        if "packaging" in wanted:
            row["packaging"] = item["packaging"]
        values = item.get("business", {})
        for name, (scope, field) in BUSINESS.items():
            if name not in wanted:
                continue
            if READ_V2 not in scopes or "product." + scope + ".read" not in scopes:
                row[name] = {"status": "forbidden"}
            elif field not in values:
                row[name] = {"status": "unavailable"}
            else:
                value = values[field]
                partial = (name == "profit" and not value["complete"]) or (
                    name in {"sales","performance","ads"} and values.get("partial"))
                missing = value is None or value == [] or value == {}
                row[name] = {"status": "partial" if partial else "missing" if missing else "ok",
                             "data": value}
        if "period" in values:
            row["period"] = values["period"]
        items.append(row)
    return {"items": items, "taxonomy_version": data["taxonomy_version"]}
