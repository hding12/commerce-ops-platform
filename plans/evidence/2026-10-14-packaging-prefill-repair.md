# 包装发布资料复用与件数修复

根因：历史发布预填只在主线，前次应急部署未包含；类目搜索/Schema 重建会丢失包装属性但输入仍锁定。此次完整部署发布入口已有前后端及包装属性恢复修复，未增加业务写入权限。

补丁 1863f07（主线 1cd0ee3）。API/内容预填定向 95 passed；前端契约 66 passed；Node 语法和 diff 检查通过。真实 Chrome 合成 fixture 验证历史尺码表、逐 SKU 行、人工值保护、包装切换及错误 AI 数量不会覆盖两件装；无生产写请求。

仅更新 web/api/channel.py、web/static/js/channel.js、web/static/css/channel.css、web/templates/listing_plan.html，严格 patch fuzz=0。回滚备份 /var/lib/commerce-ops-evidence/packaging-prefill-20261014。Web/Worker/Caddy active，页面缓存标识 packaging-prefill-v2，write_enabled。指定商品历史上下文接口只读验证返回唯一来源计划及非空属性/SKU 行。未改正式商品、库存或渠道计划，未读取凭证正文。访问日志只有 AI HTTP 200，不能还原该次模型逐字段原始输出。
