"""MCP 公开结果结构。可选字段保留原响应的缺省语义。"""
def obj(properties, required):
    return dict(type="object", properties=properties, required=required, additionalProperties=True)
TEXT = {"type":"string"}
QUERY_ITEM = obj({
    "product_key":{**TEXT,"description":"稳定商品键，用于后续查询及修改"},
    "revision_id":{**TEXT,"description":"当前商品版本，修改时原样传 expected_revision_id"},
    "product":{"type":"object","description":"正式商品资料，含 name、fields、supplementary_facts；来源备注仅在获授权时出现"},
    "styles":{"type":"array","items":{"type":"object"},"description":"款式与变体，包括稳定 style_id、variant_id、SKU 及维度"},
    "gallery":{"type":"array","items":{"type":"object"},"description":"图片 sha256、宽高，sha256 可传 product_image"},
},["product_key","revision_id"])
for name in ["inventory","cost","prices","channels","sales","performance","ads","profit"]:
    QUERY_ITEM["properties"][name]=obj({
        "status":{"enum":["ok","partial","missing","unavailable","forbidden"],"description":"权限与数据完整性，见 product_help"},
        "data":{"description":"对应经营数据；数值 null 不等于零"},
    },["status"])
SEARCH=obj({
    "items":{"type":"array","items":obj({"product_key":TEXT,"revision_id":TEXT,"name":TEXT,"status":TEXT},["product_key","revision_id"])},
    "total":{"type":"integer"},"offset":{"type":"integer"},"limit":{"type":"integer"},
    "next_offset":{"type":["integer","null"],"description":"null 表示结束"},
    "categories":{"type":"array","items":{"type":"object"},"description":"导航分类目录，独立于 Product Type"},
},["items","total","offset","limit","next_offset","categories"])
BATCH=obj({"items":{"type":"array","items":QUERY_ITEM},"taxonomy_version":{"description":"分类版本"}},["items","taxonomy_version"])
PREVIEW=obj({"product_key":TEXT,"expected_revision_id":TEXT,
    "differences":{"type":"array","items":obj({"index":{"type":"integer"},"kind":TEXT,"before":{},"after":{}},["index","kind","before","after"])},
    "confirmation_id":{**TEXT,"description":"绑定身份与完整提案的短时编号，同级传入 apply"},
    "expires_in_seconds":{"type":"integer","description":"有效秒数，当前为300；进程重启也失效"}},
    ["product_key","expected_revision_id","differences","confirmation_id","expires_in_seconds"])
APPLY=obj({"product_key":TEXT,"revision_id":TEXT,"replayed":{"type":"boolean","description":"true 表示复用原提交结果"}},
          ["product_key","revision_id","replayed"])
CAPABILITIES=obj({"product_key":TEXT,"revision_id":TEXT,"product_type_key":TEXT,"adapter_version":TEXT,
    "fields":{"type":"array","items":obj({"key":TEXT,"style_id":{"type":["string","null"]},"actions":{"type":"array","items":{"enum":["set","clear","inherit"]}},"required_scope":TEXT},["key","style_id","actions","required_scope"])},
    "type_targets":{"type":"array","items":obj({"target_key":TEXT,"target_version":TEXT},["target_key","target_version"])},
    "status_candidates":{"type":"array","items":{"enum":["archive","restore","resume"]}},
    "permissions":{"type":"object","additionalProperties":{"type":"boolean"}},
    "editable":{"type":"boolean"},"definition_available":{"type":"boolean"},"note":TEXT},
    ["product_key","revision_id","fields","type_targets","status_candidates","permissions","editable","definition_available","note"])
ERRORS={
 "conflict":"重新查询商品版本并预览；若此前提交响应不确定，先核对是否已生效。",
 "idempotency_conflict":"同一提交标识不能用于不同内容，先核对原提交结果。",
 "permission_denied":"核对 product_help 的授权及维护状态，不要绕过权限。",
 "invalid_argument":"核对 inputSchema 与 product_edit_capabilities 的字段、动作及类型。",
 "invalid_state":"当前业务状态不允许，请检查类型定义、引用或归档状态并重新预览。",
 "not_found":"重新搜索确认商品或变体 ID，不要猜测标识。",
}
