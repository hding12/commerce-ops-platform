# Paris 按类目选择发布站点

用户要求：选择具体类目后，先核对该类目能发布到哪些站点，再提供 Paris / Easy 选项；账号存在店铺价目不代表所有类目可上该站点。两站均可用时默认双选、默认同价。此次不重新提交任何旧失败任务。

## 依据与缺口

查阅日期：2026-10-18。

- [官方商品模块指南](https://ayuda.marketplace.paris.cl/conoce-modulo-productos/)的“Categorías y canales de venta”明确可用站点随所选类目变化；“Precios de venta”说明同价默认启用且允许分别定价。
- [官方公开 OpenAPI](https://back-dev-portal.ecomm.cencosud.cl/documentations)中的 `/v2/categories/family/{familyId}` 与 `/v2/store-prices` 未描述类目到可售站点的完整关联。前者返回类目，后者返回账号的价目身份，不能直接作为资格。
- 历史官方前端 `GET /api/categories/{id}/channel-config` 的消费代码仅取 `minPrice/maxPrice`；不能把其中一个 `channelId` 当成全部可用站点。对照读取结果也不足以证明其它站点不可用。
- 当前公开[创建入口](https://cenco-pim-front-spa.ecomm.cencosud.com/cencoPimMicrofront/latest/60372.a790e5b947551d568dd5.js) → [步骤路由](https://cenco-pim-front-spa.ecomm.cencosud.com/cencoPimMicrofront/latest/60763.aecc3ab5578dcf4ff466.js) → [分类首步](https://cenco-pim-front-spa.ecomm.cencosud.com/cencoPimMicrofront/latest/24312.11331f4000dbc38cf145.js)仅维护 family/category/allowVariant；这不能证明已登录官方页面没有新版站点功能。
- 受控只读核对：公开 v2 类目仅有 id/name/path/isSelectable；BFF 逐层到叶子的元数据增加 webCategory/allowVariant，未返回站点资格。旧公开 v1 分类查询返回 503，属于不可用，不是“没有资格”。
- channel-config 的默认 Paris 上下文返回单条价格配置；试验性 `brand=mkp_easy` 上下文返回 200 空内容。该 brand 的语义未获确认，不能推断站点不可发布。
- 进一步核对[官方客户端包装器](https://cenco-pim-front-spa.ecomm.cencosud.com/cencoPimMicrofront/latest/17747.ad70bcd19394dd53fc97.js)及[初始化代码](https://cenco-pim-front-spa.ecomm.cencosud.com/cencoPimMicrofront/latest/20591.7a1f3d970c9c6449e725.js)：已有 `business_channel_id` 被作为 `businessChannel` header 传入，此时 brand 为空，否则 brand 为 mkp。公开资产没有找到该值的写入点或身份语义。没有读取浏览器存储或凭证。
- 使用已授权账号价目返回的 Easy channel 身份作一次有界只读验证，两类目均返回 403；已停止此路线，不绕过权限，不解释为该类目不支持 Easy。当前浏览器没有可接管的官方卖家页；等待官方页面类目选择触发的请求 URL 与脱敏响应，或官方资格接口说明。
- **未完成**：具体资格读取来源仍待已登录官方页面的请求证据或官方接口说明。未接通前不合入/部署；不能把全阻断的占位实现作为可用修复。
- 用户于 2026-10-18 提供官方分类首步截图：选择 `Tops < Vestuario < Moda Mujer < Poleras Sin Mangas Mujer` 后，`Canales de venta` 仅列出 Paris（Disponible），未列 Easy。这确认了该次官方界面的选择范围，并证明账号价目不能代替类别资格；不将单张截图硬编码为所有账号或未来日期的规则。截图中的新组件文案未出现在已查的旧公开 PIM bundle，待定位其实际页面入口与资格请求。
- 用户随后确认准确入口是 [新版单件创建页](https://marketplace.paris.cl/es/seller/products/unitLoad)，不是旧 cenco-pim 创建页。匿名访问重定向到登录页；公开登录入口及其 webpack runtime 明示的 41 个动态资源仍未包含截图组件或资格查询。没有绕过认证；已请求用户仅提供选择类目触发的站点查询 URL 与 Response，不提供任何请求头、凭证或完整 HAR。

## 共用合同

现有 pricing-options 读取可带 `category_id`（具体叶子）。带参数时，成功结果附同一 `category_id` 和 `eligible_channel_ids`；每个身份都使用渠道 ID，而不是店铺价目 ID。原 `stores` 保留账号价目，用 `store.channel_id` 关联资格。未带参数的旧只读调用保持兼容。无法确认资格时报可读错误，不解释为“全部允许”或“全部不支持”。

发布前预检使用当前具体类目重新读取资格，逐项核验所选价目关联站点；错误不触发发布。已确认 payload、历史任务、幂等、UNKNOWN、账号权限和写门禁保持。

## 页面交互

- 未选具体类目：提示先选类目，站点暂不可操作。
- 读取中：显示等待状态，禁用站点控件与依赖资格的下一步。
- 已确认：按资格显示可选站点；不可用站点明确禁选；两站均可用时保留默认双选与同价。
- 读取失败：保留商品和价格输入，显示重读入口，不沿用旧资格。
- 切换账号/类目：立即作废旧结果，丢弃晚到响应，重新判定。
- 恢复草稿：重读当前资格，剔除失效选择并提示，不清除文案、SKU和价格输入。

验证须覆盖仅一个站点、两个站点、无资格、身份错配、缺失/未知响应、读取失败、切换竞态、刷新恢复、旧只读调用兼容以及确认前拦截。浏览器验收使用明确合成 fixture，不以 HTML 字符串或后端通过替代真实点击验收。

## 当前补丁与验证状态

- UI 独立分支提交 `6243188`、`9bb45ca`；后端为待接通补丁，未合入主线，未部署。
- 前端定向 Node 测试 16/16；后端定向组 299/299（代理证据，最终集成验收待数据源补齐）。额外组合测试的两个既有媒体键断言失败未纳入此任务修复。
- 真实内置浏览器使用**合成 fixture** 验证：双站默认双选同价；切成单站移除/禁选 Easy 并保留售价；刷新恢复售价步骤并重查；资格读取失败显示重读入口且不能进入下一步。不是生产资格验收。
- 本次没有重新提交任何渠道商品，也没有把空响应视为可安全重发依据。
