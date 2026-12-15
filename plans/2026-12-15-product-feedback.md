# 商品评价与退货同步

2026-12-15 核对 [Paris 官方 OpenAPI 1.0.11](https://back-dev-portal.ecomm.cencosud.com/documentations) 的 60 个路径。GET /v2/returns 用 sellerId、offset、limit 按店铺分页，count 为总数。ReturnItemDto.arrivalDate 是单件到仓时间。按子订单号、行 ID 核对，SKU 冲突不计零。申请、审批、退款不能替代到仓证据。未找到读取商品评价的路径。[Paris 评价指南](https://ayuda.marketplace.paris.cl/por-que-es-importante-que-los-productos-tengan-resenas/)说明向平台导入评价。

[ML 商品评价](https://developers.mercadolibre.com.ar/en_us/manage-sales/products-reviews) 仅采集可分页的已发布评价，目录商品传 catalog_product_id，按评价 ID 去重。仅保存星级、标题、正文、日期、评价 ID 和目录标记，不落买家账号及评价关联订单 ID。

D 类发布，版本 61 新增 sales_feedback 表，无历史数据改写。按既有数据发布流程完成备份及恢复验证。销售定时任务在订单处理后轮询，Paris 每店间隔至少 30 分钟，ML 按最早尝试时间轮转，每轮每店最多 12 条，间隔至少 12 小时。每轮 45 秒预算，到期停止发起新任务。失败保留上次快照，结果见 sales sync 输出 feedback 字段。不要为了刷新评价手工触发库存核对。页面刷新仅查询本地，按在售或历史关联与当前账号权限限定范围。Paris 退货失败或超过两小时标未知。退货率按已计入销量的订单行归属下单日，不用于财务冲销或回库。回滚代码保留新表。
