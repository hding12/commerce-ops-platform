# 受控库存数量接口

平台 Application 审核目标，单 Worker 调用 `read_inventory_quantity` / `write_inventory_quantity`；不走通用内容更新。PUT 成功仅返回 accepted，平台精确回读后才能确认并更新占用。

只允许本地单 SKU 链接、远端同 seller/SKU、普通单库存模型。UP 需证明只有当前一个关联 item、一个 selling_address 库位；多仓、Full、共享 UP、套装、未知映射和多变体首版只读。0 为有效目标。发送前重新读取模型/数量，与冻结 observed quantity 比较，变化则拒绝；不可避免的远端无 CAS 窗口通过回读发现，不宣称原子。

官方依据：<https://developers.mercadolibre.com.ar/stock-distribuido>、<https://developers.mercadolibre.com.ar/es_ar/api-docs-es/precio-variacion>。不读取真实凭证/商品作测试，只用 fake transport。
