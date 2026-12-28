# Commerce Ops Platform V2 组合根协作说明

ML 正式传输由组合根接入 [请求调度与计量](../plans/2026-12-28-api-usage.md)。Web、Worker 和 CLI 共享同一数据根下的调度库。不得私建发送通道、无配额放行或自动重放写入。

Paris 新内容计划和正常发布图片的官方 API 切换遵循 [2026-11-21 方案](../plans/2026-11-21-paris-public-api.md)：公开图片入口只读取已确认发布载荷授权的精确图片，不创建伪上传回执；原冻结计划与 UNKNOWN 不自动迁移或重发。

2026-10-09 用户批准已有渠道商品的查询预览与确认关联：独立 `channel.link.read` / `channel.link.write` scope 首版仅 Admin，旧凭证不扩权；共用 Application 权限、门禁、CAS、幂等与审计。界面统一展示，后台保留真实来源，不伪造发布记录、不修改渠道商品；库存及历史补扣另经用户确认。见 [合同](../plans/machine-access/2026-10-09-existing-listing-link.md)。

先遵循根 [AGENTS.md](../AGENTS.md)；本文件只补充平台包约束。根文件的隔离、安全、分层测试和最终验收规则同样适用，不在此重复。用户已授权的运营任务按受控 Application/机机入口执行，无需重复授权；共同入口见 [机机运营说明](../plans/machine-access/operations.md)。已加载且未变化的指令不重复全文读取。

## 职责与不变量

- 本包为 Application / Infrastructure / Web / CLI / Worker / Adapters 组合根，直接导入 product-core、product-ingest 与渠道包，不经 shell 调旧 CLI。
- Web / CLI / Worker 经同一 Application 校验、Mutation、Revision、审计和幂等链路，不得直接操作 Repository、product.json 或平台 API。Repository/DTO 不直接向入口暴露 Domain Model。
- 合同层仅用 Python 标准库，Repository Port 仅描述接口；Application 只依赖 Port，不依赖具体 SQLite、文件布局或 shell。
- 确定性代码优先；AI 只产出 Proposal / Derived Data，不直接修改成本、售价、库存、删除商品或执行渠道 Publish / Resubmit / Update。
- `Product.source_description` 仅作为用户授权的多语内部来源备注：由 Intake 写入首个 Product Revision，后续编辑经独立 Application Mutation/Revision；不得把它当正式西语 description、AI 提示输入或渠道 payload。 2026-10-04 用户批准的受控例外：渠道属性文本辅助可在本地按允许清单提取短属性证据，用户逐次预览并选择后才发送所选证据；必须绑定当前 Product Revision、校验作用域和证据引用，不发送整段原文、内部身份或敏感信息，不自动用于渠道 payload。未批准的原始描述仍不得进入 AI。
- Viewer 不得发布；公开异常不得泄漏凭证、路径或内部异常。数据根、迁移、恢复与写入门禁不得通过环境变量或入口绕过。
- 任何冻结合同变更须审查影响，不得改变用户已确认的 V2 决策。任务合同不能静默扩展架构、安全边界或写集。


- 商品库多级导航分类使用独立 SQLite 运营元数据与原子审计；单件/批量归类须经 Application、PRODUCT_WRITE 与维护门禁，类目树管理须 ADMIN。分类调整不改 Product Revision/渠道计划；只读查询可返回保守确定性建议但不得落库或调用模型。
- 用户批准的商品分类机器入口见 [合同](../plans/machine-access/2026-10-04-catalog-v1.md) 和 [界面对照](../plans/machine-access/catalog-ui-machine-parity.md)。机器只能调用显式注册的操作，共用上述业务限制；2026-10-05 用户批准的渠道发布与库存扩展见 [合同](../plans/machine-access/2026-10-05-channel-inventory-v1.md) 及 [界面对照](../plans/machine-access/channel-inventory-ui-machine-parity.md)，旧分类凭证不扩权；独立凭证与 scope 只能收窄权限。 商品尺码配置受限机器例外见 [2026-10-07 合同](../plans/machine-access/2026-10-07-product-sizes-v1.md)，仅复用结构读取和 configure-sizes 两个 handler；旧凭证不扩权。远程 `ops` 客户端不直连 Repository；签发/撤销仍属 Admin 维护，不能把 scope 解释为其它业务权限。

## 按任务读取

- 渠道能力与排障先执行根 AGENTS.md 的「渠道能力与排障：官方文档优先」：先核对官方合同，文档缺口才进入受控验证；前端恢复按钮和 Worker 重试/对账条件同样适用。

- 架构、包边界、授权或数据合同：读取根 `plans/2026-09-02-commerce-ops-platform-v2-design.md` 对应章节；阶段验收读取 `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`。
- 内核授权/DTO/错误/Revision/Journal：读取 [合同参考](agent-contract-reference.md) §3 对应小节；路径、文件原子性与 Blob 读取 §2、§3.6–3.7；迁移 Apply / 恢复读取 §2.1。这些冻结约束仍必须遵守，不要求无关页面修复通读。
- 阶段进度参考 `plans/evidence/v2-global-progress.md`（仓库根相对路径），核对日期、提交与证据。AGENTS.md 不维护动态进度，不由历史记录推断当前部署版本或写入模式。
- 跨项目字段合同或目录职责变化，同步更新受影响的入口或对应合同文档。

## 测试入口

- 所有开发与自动测试显式设置任务临时 `COMMERCE_OPS_DATA_ROOT` 与 `COMMERCE_OPS_SECRETS_ROOT`；仅使用测试自建 fixture，禁止复制正式数据或凭证。
- 从仓库根执行平台全量测试：`uv run --project commerce-ops pytest -q commerce-ops/tests`；定向测试将末尾路径换成受影响的明确测试文件。`--project` 不会替 pytest 切换工作目录，禁止省略测试路径。
- 使用现有只读 Python 环境时设置 `PYTHONDONTWRITEBYTECODE=1`，pytest 加 `-p no:cacheprovider`；其他缓存限定任务临时目录。
- 执行范围、证据复用、扩大回归的条件及浏览器验收统一遵循根 AGENTS.md。V2 阶段合同指定检查仍必须完成。

按业务主题查阅[运营决策与平台包补充](../plans/operating-decisions.md)，核对适用合同和后续修订。

MCP 原生 OAuth 按 [Auth0 合同](../plans/machine-access/oauth-component-review.md) 实施：外部 access token 只在原 MCP 路径验签，显式绑定既有应用授权并逐请求复查，不增加转发网关、不兑换第二套令牌、不扩大旧 scope；元数据仅开放精确标准路径。

市场趋势周榜、受控采样与独立历史库见 [市场趋势](../plans/market-trends.md)。供给、搜索、成交口径分开，严禁用榜单词数或刊登数代替成交规模。
