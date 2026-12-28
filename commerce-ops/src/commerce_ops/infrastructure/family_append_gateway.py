"""Mercado User Product 缺失父属性归组网关；固定GET与单次PUT。"""
from commerce_ops.application.api_usage import metered
import json
from commerce_ops.application.contracts.errors import InvalidStateError
ATTRIBUTE = "AGE_GROUP"
class MercadoFamilyAppendGateway:
    """固定 Mercado endpoints；复用已配置 token provider 和 transport。"""
    def __init__(self, published_gateway):
        self.base = published_gateway

    @metered("商品族", "查询商品族")
    def inspect(self, account, *, item_id, user_product_id=None, target_item_id):
        import re
        if user_product_id is not None and not re.fullmatch(r"MLCU[0-9]{1,24}", user_product_id):
            raise InvalidStateError("无效 UP ID")
        headers, seller = self.base._identity(account)
        item = self.base._item(item_id, headers, seller)
        target_item = self.base._item(target_item_id, headers, seller)
        def up_for(i):
            uid = i.get("user_product_id", "")
            if not isinstance(uid, str) or not re.fullmatch(r"MLCU[0-9]{1,24}", uid):
                raise InvalidStateError("非 User Product 刊登")
            u = self.base._request("GET", "/user-products/" + uid, headers)
            if u.get("id") != uid or str(u.get("user_id")) != seller or u.get("site_id") != "MLC":
                raise InvalidStateError("UP 归属不符")
            fid = str(u.get("family_id", ""))
            if not re.fullmatch(r"[0-9]{1,30}", fid):
                raise InvalidStateError("Family ID 缺失")
            f = self.base._request("GET", "/user-products-families/" + fid, headers)
            if str(f.get("family_id")) != fid or str(f.get("user_id")) != seller:
                raise InvalidStateError("Family 归属不符")
            return u, f
        up, family = up_for(item)
        _, target = up_for(target_item)
        if user_product_id is not None and up["id"] != user_product_id:
            raise InvalidStateError("UP 身份变化")
        user_product_id = up["id"]
        def members(fid):
            r = self.base._request("GET", "/user-products-families/" + fid + "/user-products", headers)
            ids = r.get("user_products_ids")
            if str(r.get("family_id")) != fid or not isinstance(ids, list) or not ids or not all(isinstance(x,str) for x in ids):
                raise InvalidStateError("Family 成员不完整")
            return sorted(ids)
        source_ups = members(str(up["family_id"]))
        target_ups = members(str(target["family_id"]))
        found = self.base._request("GET", "/users/" + seller + "/items/search", headers,
            params={"user_product_id":user_product_id,"offset":0,"limit":100})
        ids = found.get("results")
        if not isinstance(ids,list) or found.get("paging",{}).get("total") != len(ids) or item_id not in ids:
            raise InvalidStateError("UP 刊登成员不完整")
        category = item.get("category_id", "")
        if not re.fullmatch(r"MLC[0-9]{1,24}", category):
            raise InvalidStateError("类目无效")
        reply = self.base._transport.request("GET", "https://api.mercadolibre.com/categories/"+category+"/attributes",
            headers=headers, body_bytes=None, timeout_seconds=15.0)
        if reply.status != 200 or len(reply.body_bytes) > 2*1024*1024:
            raise InvalidStateError("类目 schema 不可用")
        schema = json.loads(reply.body_bytes)
        if not isinstance(schema,list):
            raise InvalidStateError("类目 schema 格式不符")
        age_schema = next((a for a in schema if a.get("id") == ATTRIBUTE), {})
        tags = age_schema.get("tags", {})
        def attrs(f):
            rows = f.get("attributes")
            if not isinstance(rows,list) or not rows:
                raise InvalidStateError("Family 父属性缺失")
            return {a["id"]: [{"id":v.get("id"),"name":v.get("name")} for v in a["values"]] for a in rows}
        source_attrs, target_attrs = attrs(family), attrs(target)
        def age(a):
            values = a.get(ATTRIBUTE, [])
            return str(values[0]["id"]) if len(values)==1 and values[0].get("id") is not None else None
        ia = {a["id"]:a for a in item.get("attributes",[])}
        designs = [a for a in schema if a.get("id") == "FABRIC_DESIGN"]
        design = designs[0] if len(designs) == 1 else {}
        return {"design_schema":{k:design.get(k) for k in ("hierarchy","tags","value_type","value_max_length")},
            "design":ia.get("FABRIC_DESIGN",{}).get("value_name"),
            "target_design":next((a.get("value_name") for a in target_item.get("attributes",[]) if a.get("id")=="FABRIC_DESIGN"),None),
            "item_id":item_id,"user_product_id":user_product_id,"seller_id":seller,"site_id":item.get("site_id"),
            "source_family":str(up["family_id"]), "source_parents":source_attrs, "target_all_parents":target_attrs,
            "parent_schema":{a["id"]:{"tags":a.get("tags",{}),"hierarchy":a.get("hierarchy")} for a in schema if a.get("id") in target_attrs},"target_family":str(target["family_id"]),
            "source_ups":source_ups,"target_ups":target_ups,"source_members":sorted(ids),
            "source_name":family.get("family_name"),"target_name":target.get("family_name"),
            "source_domain":family.get("domain_id"),"target_domain":target.get("domain_id"),
            "sold":item.get("sold_quantity"),"status":item.get("status"),"catalog_listing":item.get("catalog_listing",False),
            "target_age_group":age(target_attrs),"new_age_group":age(source_attrs),
            "age_group":ia.get(ATTRIBUTE,{}).get("value_id"),
            "schema_hidden":bool(tags.get("hidden")),"schema_fixed":bool(tags.get("fixed")),
            "schema_read_only":bool(tags.get("read_only")),
            "source_parents_without_age":{k:v for k,v in source_attrs.items() if k!=ATTRIBUTE},
            "target_parents":{k:v for k,v in target_attrs.items() if k!=ATTRIBUTE},
            "price":item.get("price"),"quantity":item.get("available_quantity"),
            "pictures":[p.get("id") for p in item.get("pictures",[])],
            "sku":ia.get("SELLER_SKU",{}).get("value_name"),"category_id":category}

    @metered("商品族", "追加变体")
    def write(self, account, item_id, attributes):
        headers, seller = self.base._identity(account)
        self.base._item(item_id, headers, seller)
        try:
            self.base._request("PUT", "/items/" + item_id, headers, body={"attributes":attributes})
        except Exception:
            return {"status":"unknown"}
        return {"status":"accepted"}
