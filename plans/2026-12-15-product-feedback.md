# 商品评价与退货同步

2026-12-15 核对 [Paris 官方 OpenAPI 1.0.11](https://back-dev-portal.ecomm.cencosud.com/documentations) 的 60 个路径。GET /v2/returns 用 sellerId、offset、limit 按店铺分页，count 为总数。ReturnItemDto.arrivalDate 是单件到仓时间。按子订单号、行 ID 核对，SKU 冲突不计零。申请、审批、退款不能替代到仓证据。未找到读取商品评价的路径。[Paris 评价指南](https://ayuda.marketplace.paris.cl/por-que-es-importante-que-los-productos-tengan-resenas/)说明向平台导入评价。

[ML 商品评价](https://developers.mercadolibre.com.ar/en_us/manage-sales/products-reviews) 仅采集可分页的已发布评价，目录商品传 catalog_product_id，按评价 ID 去重。仅保存星级、标题、正文、日期、评价 ID 和目录标记，不落买家账号及评价关联订单 ID。

D 类发布，版本 61 新增 sales_feedback 表，无历史数据改写。按既有数据发布流程完成备份及恢复验证。销售定时任务在订单处理后轮询，Paris 每店间隔至少 30 分钟，ML 按最早尝试时间轮转，每轮每店最多 12 条，间隔至少 12 小时。每轮 45 秒预算，到期停止发起新任务。失败保留上次快照，结果见 sales sync 输出 feedback 字段。不要为了刷新评价手工触发库存核对。页面刷新仅查询本地，按在售或历史关联与当前账号权限限定范围。Paris 退货失败或超过两小时标未知。退货率按已计入销量的订单行归属下单日，不用于财务冲销或回库。回滚代码保留新表。

## 2026-12-16 同步失败隔离

- D 类升级至 SQLite v62。保留快照和尝试时间，增加 last_error_code、failure_count、retry_not_before。旧失败标为 legacy_unknown，不推断历史原因。成功清除失败标记。
- ML 每轮最多 12 条，正常刷新周期 12 小时。失败重试预留四分之一名额，空位互用。普通失败按 5、10、20、40、80 分钟退避。401、403、429 停止该店本轮请求，失败项至少等待 60 分钟，账号冷却尊重 Retry-After。按店分别报告正常到期、重试到期和等待数量。
- [Paris 官方 OpenAPI](https://back-dev-portal.ecomm.cencosud.com/documentations) 1.0.11 仅列出 staging。生产只读核对 /v2/returns、/v2/returns/summary 返回 404，/v2/returns/full 返回 401。生产路由及所需权限尚待确认。保持原有 30 分钟采集周期，失败不计为零，不用汇总替代逐行到仓证据。

## 2026-12-16 评分汇总和售后归属修订

- [ML 评价接口](https://developers.mercadolibre.com.ar/es_ar/pagos/opiniones-sobre-producto) 的 total 与 total_pageable 含义不同。保留原有公开明细，快照另外保存总数、可分页数、平均分、五档分布和分组键。按目录、商品族、单刊登依次确定分组键，同组只计一次。跨组明细 ID 重合或同组分布冲突时放弃合计。只有完整明细可在没有官方汇总时计算商品卡均分。评价页区分评分总数和可查明细，不生成缺失的正文或日期。
- 同步使用原有轮询和 JSON 快照。旧版不完整快照等下一次成功刷新，读取页面不调用渠道。无数据库结构变化或启动回填。
- ML 售后搜索在刷新期间可沿用两小时内完成的上次覆盖。单条详情不全仅影响关联订单的退回计算。详情或退货限流停止本轮，最少间隔五分钟，下一轮重试该位置一次，持续受限时继续后续位置。404 不推算为零。
- 按店铺、退货编号、订单、刊登及变体归属签收数量，数量不得超过原下单件数。已取消订单仍可有已签收退货，不增加销量和收入。退回包含此类订单或数据不全时隐藏比率。商品卡仅对所选期间有对应订单行的商品提示渠道缺口。星号为局部统计，缺失不显示为零。
- 验证覆盖旧快照、无明细评分、跨订单共用退货编号、退款关闭、单条失败隔离、刷新游标及账号边界。发布后观察原定时任务完成一轮，检查评分分布与可查明细。Paris 退货生产路径尚未解决，缺少到仓记录时不得推断退回件数。
