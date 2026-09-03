# BFF PATCH storePrice 验证问题记录

## 现象

对部分商品进行 BFF PATCH 时，返回 400 错误：
```
"prices.0.El storePrice debe ser un texto."
"El identificador de tienda no es válido"
```

## 影响

- 图片更新：**非阻塞** —— PATCH 返回 400，但图片仍被写入（已验证 hero diff=0.0）
- Stock 更新：**阻塞** —— stock 无法通过 PATCH 设置
- 状态变更（ENABLED/LOCKED）：**受影响** —— 部分变体因 PATCH 被标记为 LOCKED

## 受影响的商品

| 商品 | Paris Listing | storePrice |
|------|--------------|------------|
| cortina-bano-doble-capa | MKR498OJT1 | null |
| cortina-bano-regular | MKFKNESP1A | null |

## 原因

storePrice 为 `null` 表示该商品未关联有效的店铺 ID（store ID）。正确的 storePrice 是一个 UUID 字符串，代表 Cencosud 系统中的店铺实例。

其他正常商品使用的 storePrice UUID：`8678fdf5-86f9-4530-aaee-dd67b9843976`，但该 ID 可能因商品品类/系列不同而不同。

## 临时绕过方案

PATCH 时使用 `"storePrice": ""`（空字符串），配合 `--data-binary @-`（stdin 传 body）：

```python
payload = {
    "product": { "id": PID, "sellerSku": "...", "name": "...",
                 "familyId": "...", "category": "...",
                 "attributes": [...], "schPublish": {...} },
    "variants": [{
        "id": v["id"], "sku": v["sku"], "skuSeller": "...",
        "status": "ENABLED",
        "attributes": v.get("attributes", []),
        "medias": [...],
        "prices": [{"storePrice": "", "type": "...", "value": 4900}],
    }],
}
body = json.dumps(payload).encode("utf-8")
subprocess.run(["curl", "-sS", "-X", "PATCH", url,
    "--data-binary", "@-"], input=body.decode("utf-8"), ...)
```

⚠️ 注意关键点：
- 必须用 `--data-binary @-` + `input=body.decode("utf-8")`，不能用 `-d`
- 每个 variant 必须包含 `attributes`（从 GET 响应中原样传入）
- storePrice 传 `""` 而非 `null`
- 返回 400 的 price 错误是**非阻塞的**——需下载线上 hero 图验证

## 长期修复

需要在 Seller Center 中为对应商品配置 storePrice（店铺价格模板），然后 storePrice 就会有有效的 UUID。配置后在 BFF GET 响应中可见。

## 相关文件

- `fix_mk9ua948gz_portrait_patch.py` — 已验证的 PATCH 脚本（MK9UA948GZ 无此问题，因其 storePrice 已配置）
- `patch_azul_v2.py` — 本次验证的 PATCH 脚本（含 storePrice="" 方案）
