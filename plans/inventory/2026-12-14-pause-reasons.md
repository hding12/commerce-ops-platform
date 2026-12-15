# 商品库存中的美客多暂停操作

2026-12-14 查阅用户提供的官方 PDF [同步与修改刊登](https://developers.mercadolibre.com.ar/producto-sincroniza-modifica-publicaciones) 第 5–7 页及库存章节、[User Products](https://developers.mercadolibre.com.ar/es_ar/user-products)。缺货暂停补至正数会自动开售，卖家手动暂停补货仍暂停，恢复需单独修改状态。共享库存不能据单条刊登判断影响范围。文档未保证写后立即可见。

仅 Web 单目标预览和确认可传相同的 paused_action。仅对经核实的独立、单销售地址、手动暂停的 ML User Product 开放。keep_paused 只改正数库存，resume 要求已有正库存且不改数量。回读同时核验状态和数量，结果不明保留对账保护。2026-12-14 只读核验发现 out_of_stock 与 paused_by_seller 可同时出现。仅这两个标记并存时按手动暂停处理，零库存另标缺货。官方资料未说明双标记顺序，按两种顺序测试；不假定补货后状态，回读仍须确认手动暂停。其他多重或未知暂停原因不猜测，不扩展机器权限。

沿用计划 JSON，无表变更。先部署兼容后端再切前端。回退旧后端前先停止新操作，核清含上述动作的未完成计划，避免旧代码忽略动作。
