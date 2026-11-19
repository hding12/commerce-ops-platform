# Paris 按类目选择发布站点

用户要求：选择具体类目后，先核对该类目能发布到哪些站点，再提供 Paris / Easy 选项；账号存在店铺价目不代表所有类目可上该站点。两站均可用时默认双选、默认同价。此次不重新提交任何旧失败任务。

## 官方依据与受控核对

查阅日期：2026-10-18。

- [官方商品模块指南](https://ayuda.marketplace.paris.cl/conoce-modulo-productos/)的“Categorías y canales de venta”明确可用站点随所选类目变化；“Precios de venta”说明同价默认启用且允许分别定价。
- [官方公开 OpenAPI](https://back-dev-portal.ecomm.cencosud.cl/documentations)未描述类目到站点的完整关联。`/v2/store-prices` 只返回账号价目身份，不能作为类目资格。
- 用户提供的实际入口是 [新版单件创建页](https://marketplace.paris.cl/es/seller/products/unitLoad)。通过用户已登录的内置浏览器读取页面资源清单，再检查其[公开脚本](https://marketplace.paris.cl/_next/static/chunks/7024-2f2413c8c346cf58.js)：module 88215 对具体叶子调用 `GET /api/categories/category-sale-channel/{categoryId}`，读取 `channelIds`；module 61711 将其与渠道目录 ID 精确匹配。目录来自[渠道组件](https://marketplace.paris.cl/_next/static/chunks/7773-6199f0b2feb61c3e.js)中的 `GET /api/channels/`。这属于当日官方前端实现观察，**不是官方稳定公开 API 合同**。
- 官方前端在资格请求出错时显示默认 Paris。用户截图中的无袖上衣类目只有 Paris；受控 Application → Adapter 只读核对发现，该叶子返回明确“该类目没有配置”的 404。另一个厨房地毯叶子返回 200、匹配的 `categoryId` 和 Paris/Easy 两个 `channelIds`，这些 ID 与账号价目 `channel_id` 一致。
- 实测沿用已配置 BFF 客户端的正常鉴权和上下文，没有更换账号、提取浏览器凭据或修改业务数据。先前旧前端研究不作为新版接口合同；一次独立上下文尝试返回 403 后即停止，没有绕过。

## 兼容与错误边界

- 200 响应必须提供匹配的 `categoryId`、格式正确且不含重复的 `channelIds`；所有 ID 必须存在于官方渠道目录。明确空数组表示没有可用站点。
- 只对 HTTP 404 且结构化正文为 `Not Found` / 404、并明确指向请求类目的“没有配置”信息时，兼容官方默认 Paris。默认身份从当次官方 `/v2/store-prices` 的 `channel` 元数据中唯一 `Marketplace` 身份解析，不硬编码 UUID，不按网址或模糊名称猜测。价目只证明渠道身份和账号价格映射；类目资格仍来自前述精确 404 与既有默认规则，不能仅凭存在价目判定资格。
- 这个默认分支不证明类目存在；发布前仍先验证家族及其可选择叶子。返回来源 `official_default_paris`，页面明确显示“未配置多站发布，按官方页面默认规则仅开放 Paris”。
- 401/403、限流、5xx、超时、普通 404、身份错配或异常格式都不作为默认分支，不放开 Easy。未确认资格时保留填写内容、阻止依赖该结果的下一步并提供重读。
- 上述兼容范围是根据官方前端与只读证据确定的本地实施策略；不能解释为渠道对 404 无副作用或安全重发的保证。

### 2026-11-19 默认 Paris 的目录依赖修复

当前只读复现：公开家族、店铺价目和售价类型可读，叶子类目返回上述精确无配置 404，但私有 `/api/channels/` 返回 401。旧实现将这项额外目录依赖归为 `credential_unavailable`，阻止已能按默认规则确认的 Paris 发布。仅默认分支改用官方公开价目的渠道元数据，去掉其私有目录调用；结构化类目配置 200 的完整目录核对不变。

公开价目请求失败、缺失/歧义的 Marketplace、重复店铺价目、同渠道 ID 对应冲突名称、非规范身份均阻断。该修复不把任意 401/403 当资格通过，不开放 Easy，不沿用缓存身份；读取到的价目在本次结果内复用，避免二次请求产生不一致。发布预检仍实时核对家族、叶子可选择性、账号、所选价目和资格。官方公开字段依据为上述 OpenAPI `/v2/store-prices`（2026-11-19 重读）；历史前端脚本链接目前返回 HTTP 错误，不据此声称已验证最新版前端实现。

## 共用合同

现有 pricing-options 读取可带 `category_id`（具体叶子）。带参数时，成功结果附同一 `category_id`、`eligible_channel_ids` 及 `eligibility_source`；每个身份都使用渠道 ID，而不是店铺价目 ID。原 `stores` 保留账号价目，用 `store.channel_id` 关联资格。未带参数的旧只读调用保持兼容。无法确认资格时报可读错误，不解释为“全部允许”或“全部不支持”。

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

- 后端实现 `358d381`，Codex 验收发现首次 BFF 读取未注入认证，补丁 `8952849` 已修复：沿现有 Public 鉴权获得当前会话 token/seller，再注入同一 BFF；错误使用既有安全分类。新增真实 PIM 客户端配合合成 HTTP 的首次读取回归。
- UI 已集成 `5d5380c`、`164a55e`、`b46cca3`；资格来源贯穿 API 与页面。提交前新增固定安全中文提示，指出需要返回售价步骤调整站点。
- 后端定向测试 406/406（Paris adapter、PIM client、账号路由、平台读取服务、计划预检）；前端 Node 16/16。测试使用显式临时数据/凭证根与合成数据，未进行真实发布。
- 真实内置浏览器使用**合成 fixture** 验证：双站默认双选同价；切成单站移除/禁选 Easy 并保留售价；刷新恢复售价步骤并重查；资格读取失败显示重读入口且不能进入下一步；默认 Paris 分支文案可见。不是生产页面端到端验收。
- 2026-10-18 已合入主线并部署 `0b357f4` 对应的 12 个运行文件；逐文件旧/新哈希、语法和回滚备份校验通过。
- 新版正式服务 API 只读核对通过：无袖上衣仅 `Marketplace`（`official_default_paris`），厨房地毯 `Marketplace` + `Marketplace_Easy`（`category_config`）。无新增商品或价格写入。
- Admin 经既有证据门禁恢复 `write_enabled`；证据 bundle 为 `/var/lib/commerce-ops-evidence/paris-category-sites-20261018`。本地发布证据为 `/private/tmp/paris-category-sites-release/evidence/`；回滚备份位于服务器同名 `-rollback` 目录。
- 不重新提交任何渠道商品，不改变历史冻结 payload、UNKNOWN、账号权限和写门禁。
