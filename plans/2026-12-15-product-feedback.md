# 商品评价与退货同步

2026-12-15 核对 [Paris 官方 OpenAPI 1.0.11](https://back-dev-portal.ecomm.cencosud.com/documentations) 的 60 个路径。GET /v2/returns 用 sellerId、offset、limit 按店铺分页，count 为总数。ReturnItemDto.arrivalDate 是单件到仓时间。按子订单号、行 ID 核对，SKU 冲突不计零。申请、审批、退款不能替代到仓证据。未找到读取商品评价的路径。[Paris 评价指南](https://ayuda.marketplace.paris.cl/por-que-es-importante-que-los-productos-tengan-resenas/)说明向平台导入评价。

[ML 商品评价](https://developers.mercadolibre.com.ar/en_us/manage-sales/products-reviews) 仅采集可分页的已发布评价，目录商品传 catalog_product_id，按评价 ID 去重。仅保存星级、标题、正文、日期、评价 ID 和目录标记，不落买家账号及评价关联订单 ID。

D 类发布，版本 61 新增 sales_feedback 表，无历史数据改写。按既有数据发布流程完成备份及恢复验证。销售定时任务在订单处理后轮询，Paris 每店间隔至少 30 分钟，ML 按最早尝试时间轮转，每轮每店最多 12 条，间隔至少 12 小时。每轮 45 秒预算，到期停止发起新任务。失败保留上次快照，结果见 sales sync 输出 feedback 字段。不要为了刷新评价手工触发库存核对。页面刷新仅查询本地，按在售或历史关联与当前账号权限限定范围。Paris 退货失败或超过两小时标未知。退货率按已计入销量的订单行归属下单日，不用于财务冲销或回库。回滚代码保留新表。

## 2026-12-16 同步失败隔离

- D 类升级至 SQLite v62。保留快照和尝试时间，增加 last_error_code、failure_count、retry_not_before。旧失败标为 legacy_unknown，不推断历史原因。成功清除失败标记。
- ML 每轮最多 12 条，正常刷新周期 12 小时。失败重试预留四分之一名额，空位互用。普通失败按 5、10、20、40、80 分钟退避。401、403、429 停止该店本轮请求，失败项至少等待 60 分钟，账号冷却尊重 Retry-After。按店分别报告正常到期、重试到期和等待数量。
- [Paris 官方 OpenAPI](https://back-dev-portal.ecomm.cencosud.com/documentations) 1.0.11 仅列出 staging。生产只读核对 /v2/returns、/v2/returns/summary 返回 404，/v2/returns/full 返回 401。生产路由及所需权限尚待确认。保持原有 30 分钟采集周期，失败不计为零，不用汇总替代逐行到仓证据。
