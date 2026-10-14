# 历史发布资料通用复用修复

根因：resolvePublishedContext 已恢复类目/属性后，onProductSelected 又执行自动类目建议；非空建议通过 applySuggestion 清空刚恢复的属性。此前浏览器验收未覆盖这条非空响应。另有固定组合文案/尺码表过度排除，以及确定性默认值阻止历史值替换。

修复 4879797（主线 4be88c9）：已有类目不启动自动建议，迟到的自动响应不得覆盖用户类目；历史文案原样复制，不追加包装文案；历史属性可覆盖商品/default预填但不覆盖manual。固定组合可带入商品级SIZE_GRID_ID，不冒用组件行或不同组合的颜色尺码。所有商品共用，无商品key特例。

最终定向85 passed；真实Chrome合成商品基线复现字段丢失，修复后三种销售方式逐项核对标题/描述与13属性通过。另一合成链路验证手工值、逐SKU不同尺码行、快速账号切换通过。没有真实发布、AI或库存测试写入。

仅上线channel.js与listing_plan.html，patch fuzz=0，备份 /var/lib/commerce-ops-evidence/historical-prefill-v3-20261014。Web/Worker/Caddy active，新版本 historical-prefill-v3，线上JS哈希与主线一致；写入保持开启。未读取凭证正文，未改业务数据。
