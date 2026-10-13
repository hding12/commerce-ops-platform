# 类目多关键词推荐验收

## 范围

隔离集成分支 codex/promotions-authorized-retry，代码截至 de96b65；新增类目推荐、全部建议词逐项查询、按官方 ID 合并候选并保留来源、显式确认、切换商品清空旧关键词。市场参考探针只读无凭证资源；未取得可核验同品信息时明确显示缺失，不构造热销证据。未部署，未发布商品，未改正式库存或数据。

## 测试证据

- 组合测试：显式临时 COMMERCE_OPS_DATA_ROOT=/private/tmp/category-integration-data 与 COMMERCE_OPS_SECRETS_ROOT=/private/tmp/category-integration-secrets；全部源码路径 PYTHONPATH；运行 test_channel_category_recommendation.py、test_channel_api.py、test_channel_frontend_contracts.py、test_market_reference_probe.py。182 passed，退出码0（c998482）；后续前端修正各自复跑62 passed，node --check与diff检查退出码0。两条既有依赖弃用警告。
- 浏览器：真实 IAB，127.0.0.1:8958，隔离合成harness，仅fake渠道与fake模型，不启动Worker。验证全部两条搜索词自动进入可编辑列表；新增第三词并模拟失败，逐词返回两成功一失败，重复候选合并显示两来源词。
- 分析等待可见且候选/查询/推荐按钮禁用；结果不自动使用类目；明确确认后读取属性，按钮变为已使用且禁用；另选类目移除旧推荐确认；手填标题保持。
- 全部词失败时明确显示原因和无可靠推荐，无强行选择；返回上一步切换另一合成商品后，手填旧词 fallo 已清除，仅显示本次 fake 模型返回的新建议。

## 尚未完成/限制

没有真实模型效果验证，不把合成测试当作类目推荐准确率证据。公开市场同品采集仍缺可用来源。多词沿用既有串行查询接口；每词还包括类目详情读取，单HTTP超时不等于端到端deadline，网络慢时总等待可能较长。没有增加401/403重试或登录态采集。
