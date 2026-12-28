# 市场趋势 · MLC

2026-12-23 核对 [ML 官方说明](https://developers.mercadolibre.cl/es_cl/tendencias)。GET /trends/MLC/{category_id} 的 keyword 和 url 不含热度指数。完整 50 条按原数组的一基位置解释，1–10 搜索增长最快，11–30 最近一周搜索量最高，31–50 最近一周较两周前搜索显著增长。短榜不外推。原始位置不可解释为搜索量或百分位。文档未说明短榜分组。

React /market 仅 Web。通过平台授权店铺调用既有凭证供应器并核对卖家和站点。按有外部刊登 ID 的记录关联发布计划类目，非远端实时分类。默认展示有 active 刊登的类目。汇总按店铺逐项查询，一小时内复用前端结果，失败停止。单项更新可手动重取。生产六类目与过期授权恢复尚待验收。

本机关注及公开词表缓存由同一浏览器的同源用户共享。每次成功读取覆盖智利本周记录，保留最近 52 周，仅比较相邻周。无后台调度、共享历史库、MCP 或新增权限。当前仅开发验收。

## 2026-12-23 生产验收

版本 `84deea1f` 已按 C 类切换，报告 market-84deea1f，维护 362 秒，总计 368 秒。Web 与 Worker 正常，重启后 write_enabled，健康检查 200，维护解除，deploy doctor 通过。公网未登录访问 /market 与 /api/market/accounts 均为 401。切换前后通过授权 Application 查询已发布关联共 40 类，缺少类目 0 条。MLC47740、MLC47781、MLC179777、MLC174442、MLC457530、MLC161360 分别返回 17、50、21、40、1、50 条，179 条链接均通过域名校验。未执行生产登录浏览器验收或令牌过期演练。浏览器合成验收与前端 32 项、后端 56 项测试通过。后续部署应通过 AWS 现有实例标识核实当前地址和可信 SSH 主机密钥，不沿用历史公网 IP。

## 2026-12-23 热词 MCP 验收

生产 c7c6f6ff，报告 market-c7c6f6ff，维护 290 秒，切换 399 秒，健康检查 200，恢复可写。root OAuth 仅新增 market.trends.read，保留店铺范围和原到期上限，旧授权已撤销。刷新后 SDK 确认 32 个工具，原 S1.1–S1.8 权限和只读调用通过。category_trends 六类目共返回 179 条，完整榜两组、短榜四组，非法类目拒绝。未修改商品或渠道数据。接入见 [Agent 指南](machine-access/agent-mcp-oauth.md)。

## 2026-12-26 周榜与类目规模

核对 [ML Trends](https://developers.mercadolibre.cl/es_cl/tendencias)、[类目结构](https://developers.mercadolibre.cl/es_cl/categoriza-productos)、[API 限流](https://developers.mercadolibre.cl/rate-limit-error-429) 和 [智利卖家中心](https://vendedores.mercadolibre.cl/nota/explora-oportunidades-de-venta-y-potencia-tus-resultados)。站点榜来自 /trends/MLC，按周更新，50 条是三组信号。类目榜可能短缺。/sites/MLC/categories 提供一级类目，/categories/{id} 按需补路径、下级与 total_items_in_this_category。该数只反映刊登供给。趋势 API 没有暴露跨类目成交总额或销售件数。卖家后台可查看成交数据并下载 Excel，仍需核对报表统计对象和期间。仅同一周期完整类目汇总可录入规模比较，页面本地计算并明确确认，不上传或生成虚构规模。

- 入口 /market。默认在售类目，支持历史刊登、商品和刊登跳转。市场探索覆盖全站、已发现类目与任意合法 MLC 编号。我的关注按用户和账号分开。智利周一换周，近 8 周并支持选择过去 104 周。相邻非空周规范去重，缺口和空榜不算新增。缺少相邻完整榜时看点退回展示榜单构成。旧 localStorage 不静默导入。
- Web GET /api/market/overview 只读已授权账号范围，POST /api/market/monitor 受现有 CSRF、身份、幂等与维护门禁控制。可访问账号的交互用户管理本人关注。仅 Admin 设置每周采集和单项刷新。沿用原 MCP 只读单类目合同及权限，优先复用同一智利周的公开结果，缺失时沿用实时读取。未添加机器权限。
- 仅明确启用的店铺参与。Worker 空闲时调起一条后台任务，复核触发管理员和账号，按全站、在售、关注及一级类目顺序采集，按站点类目去重。不自动扫描整棵树。一次采样最多三次 GET，含卖家身份、榜单和目录。每 30 秒至多启动一次，手动成功冷却一小时，每周总预算 600 次采样，不包含原有实时查询。429 后全局至少暂停半小时，失败自动重试最多三次尝试，授权异常或缺榜不在本周自动重试该类。未确认官方具体配额。
- D 类增量数据边界。平台自管数据根内独立 .market-v1/history.sqlite3，首次明确写入才建，版本 1。目录 0700，文件 0600，拒绝符号链接，使用主库 BEGIN IMMEDIATE 保护门禁，网络请求不跨事务。观察、尝试、目录与个人设置及变更记录由独立 SQLite 原子提交。无正式主库迁移，不读写商品、库存和订单。新建前无旧库，回滚保留新文件。后续介质恢复需单独纳入 SQLite 在线备份和完整性检验，不能把市场 JSON 导出当成完整备份。当前不自动删除历史。

## 2026-12-26 生产核验

生产代码 97968458，报告 market-97968458。维护 332 秒，发布流程 340 秒。开写绑定核验、重启后 write_enabled、healthz 200、deploy doctor 和原调度恢复均已检查。/market、/api/market/overview、/api/market/accounts 公网匿名访问均为 401。全站真实读回 50 条，分组 10 / 20 / 20，发现 32 个一级类目。三个一级类目各取得 50 个词且返回刊登数。初始连续三个后台观测间隔为 33 秒，额外刷新触发冷却。首轮仍在后台执行，未据此认定全部类目可用。未取得市场成交总量报表。无生产登录态浏览器验收，界面用隔离 Chromium 五档窗口验证。

定向后端 104 项、前端 12 项、安全扫描 49 项通过。额外 297 项中旧精确依赖检查首轮遗漏已锁定的 FastMCP，独立测试提交 e6af6cc6 修正并全部重跑通过。该提交未修改生产运行包。

## 2026-12-27 无公开趋势榜单

[ML Trends](https://developers.mercadolibre.cl/en_us/manage-project-apps/trends) 按周更新。实测趋势端点在部分分类返回 HTTP 404 和消息 `Not found public trends.`。仅这项明确响应记录为 `no_public`，不推断原因，不创建空榜。普通 404、限流、授权和其他失败分别处理。旧 failed 记录未保存响应正文，不能批量推断为无榜。

周榜采集确认无榜后，同一智利周内该站点类目的自动和手动采集不再发起请求。Web 和 MCP 只读查询复用该结论，有成功快照时保留快照。智利周一重新进入采集范围。人工和机器只读查询不写周榜归档。
