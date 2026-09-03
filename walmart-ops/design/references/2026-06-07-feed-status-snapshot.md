# Walmart Feed 状态记录 — 2026-06-07

## 环境
- store_key: longsee
- environment: production
- 已修复: WM_CONSUMER.CHANNEL.TYPE header + urllib3 代替 requests

## 最新状态 2026-06-07

| 状态 | 数量 | 说明 |
|:----:|:----:|------|
| ✅ INPROGRESS | 16 | 全部正常处理中 |

> 注意：`watch-feed` 读的是本地持久化的 feed_state 文件，不是实时 API 状态。
> 如果重新提交后直接 watch-feed，本地文件还是旧状态，需先重新 submit-feed 更新本地状态。

## ✅ 已提交（16）

| # | product_key | feedId |
|---|------------|--------|
| 1 | cortina-bano-regular | 18B6D70CBBF55CFFA11C66BDDC81E4AE@Ae0BBwA |
| 2 | cortina-bano-doble-capa | 18B6D74DA8A656FDAD0F8B131A0C86@Ae0BBwA |
| 3 | shawl-acrylic-black-001 | 18B6D7159FE15CC09BA66581F6C65E8F@Ae0BBwA |
| 4 | cojin-polyester-40x40-001 | 18B6D74D3CD05B04B1616C577A8231@Ae0BBgA |
| 5 | leggings-spandex-black-001 | 18B6D7166197527296A03D85512AC9A6@Ae0BBwA |
| 6 | alfombra-terciopelo-estampado-001 | 18B6D74BEF1A5495B76937168E16CD@Ae0BBwA |
| 7 | alfombra-terciopelo-polyester-001 | 18B6D74C4277509D87751F6A1633A8@Ae0BBwA |
| 8 | alfombras-pvc-fiestas-patrias-mat1-mat7-001 | 18B6D74CA344564C9576E143E68029@Ae0BBwA |
| 9 | cleaning-wipes-80pcs | 18B6D74CEF495C1094207EEB537C11@Ae0BBwA |
| 10 | cubre-wc-3piezas-001 | 18B6D74EBF10532A830A8FD69A003D@Ae0BBwA |
| 11 | cubre-wc-u-shape-polyester-001 | 18B6D74F0D585493B38B9803994670@Ae0BBwA |
| 12 | furniture-leather-wipes-80pcs | 18B6D74F731B50A49536C04A1AF0CA@Ae0BBwA |
| 13 | girls-briefs-cotton-style8-001 | 18B6D74FB73F5EED9B4C9C81824F18@Ae0BBwA |
| 14 | girls-briefs-pattern-variants | 18B6D7509CD8504A88528909E56656@Ae0BBwA |
| 15 | toalla-y-toallon-cotton-set-001 | 18B6D74CEF495C1094207EEB537C11 (先批次) |
| 16 | toalla-y-toallon-cotton-set-002 | 18B6D77D67135496AA58C4F4A5C5FA@Ae0BBwA |

## ⏳ 待提交（11，HTTP 429 限流中）

sh: 
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src
.venv/bin/python3 -m walmart_ops.cli.main publish submit-feed \
  --store-key longsee --product-key <product_key> \
  --environment production --confirm-live-write

| product_key | 建议价格 |
|------------|:-------:|
| girls-briefs-style-1-001 | 2,500 |
| girls-briefs-style-2-001 | 2,500 |
| girls-briefs-style-3-001 | 2,500 |
| girls-briefs-style-4-001 | 2,500 |
| girls-briefs-style-5-001 | 2,500 |
| girls-briefs-style-6-001 | 2,500 |
| girls-briefs-style-7-001 | 2,500 |
| girls-briefs-style-8-001 | 2,500 |
| leggings-spandex-acrylic-pads-pink-purple-001 | 4,400 |
| poncho-acrylic-ethnic-pattern-001 | 25,000 |
| pijamas-mujer-polar | 6,300 |

## 草稿中未提交

| product_key | 状态 | 说明 |
|------------|:----:|------|
| pijamas-mujer-polar-trenza-osito | ❌ trash | 脏数据，与 pijamas-mujer-polar 重复 |

## 后续步骤

1. 等待限流恢复后，对 11 个待提交商品跑上面的 submit-feed 命令
2. 等 INPROGRESS 的 feed 收敛到 PROCESSED/PUBLISHED 后检查 Walmart Seller Center
3. Meli listing MLC1986990069（厨房湿巾 active）和 MLC1986964769（家具湿巾 active）已正常
