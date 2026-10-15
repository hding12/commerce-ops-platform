# Paris 发布能力补齐

状态：用户批准继续实施；开发中，未部署，未执行正式发布。

## 目标与边界

复用 Paris 旧工具已验证的分类、属性、变体、建品、图片和库存能力，通过现有 Application、冻结发布计划、Worker、审计及 UNKNOWN 保护接入四步向导。不调用旧 CLI，不读取旧 workspace 正式缓存作为规则，不复制截断 SKU 或固定属性 ID 的兼容实现。测试只使用临时数据根、合成媒体与 fake server。上线后真实发布另以用户确认的账号、价格、数量和内容执行。

## 已确认交互

1. 发布目标：账号、商品、销售包装与缩略图；只读验证账号，不自动创建商品。
2. 类目与资料：推荐家族并展示家族下完整可选类目路径；用户确认后加载名称、类型、必填条件及官方值域。先复用商品事实，无法映射的明确补充；商品属性与逐销售项属性分区，技术 ID 放详情。
3. 售价与库存：沿用明确输入的渠道售价和发布数量、本地占用保护，不从模型推断数值。
4. 检查并发布：错误可定位到对应字段；建品、图片、库存、审核分别回读展示，不把建品请求成功当作可售完成。

沿用既有中文密集工作台视觉。Impeccable 关注下一步可理解、少跳页、加载禁用、失败保留输入；ui-ux-pro-max/frontend-design 审查主要交互。使用 writing-plans 将任务拆为可验收部分，不重复要求用户批准已确认四步设计。

## 实施顺序与验收

- 分类/规则：对照旧 registry/public/BFF 客户端及官方资料补齐家族、叶子类别、字段名称/类型/枚举；明确分页、失败与不完整规则，不能把缺失默认成不必填。先读操作、后冻结接口。
- 发布合同：保存明确的 Paris 分类映射，保持旧已确认计划及美客多序列化兼容；完整编译商品/销售项身份与属性，严格校验所选叶子属于家族、选项属于字段。
- 执行恢复：复用独立 Submission/Job 的持久化模式，新版官方建品请求可携带每变体 quantity，先在冻结请求中提交该明确数量，并独立回读核对；若图片/库存未生效，另走受控修复，不能重建商品或擅自释放占用。UNKNOWN 只读核对。
- 页面：接入同一规则与服务；支持编辑、刷新恢复、明确冲突和角色边界。未实现阶段不展示为已完成。
- 验收：相关合同/适配器单元测试、fake server 的失败/部分成功/UNKNOWN/重复提交；真实浏览器完成四步与刷新恢复。不得以测试通过代替真实渠道验收。

## 当前调查结论

官方家族查询经受控入口成功；当前平台属性投影缺名称/类型/值域，类目推荐服务仅支持美客多。当前 Paris composer 缺旧工具已有的叶子类别、父级 SKU 和变体信息，Adapter 创建后不写库存。旧文档对 V2 未实现状态已过期，实施以代码、测试与当次只读实测为准。官方开发者门户为 JavaScript 页面，未据旧文档猜测当前服务字段。

此文档不保存真实店铺、商品、凭证、平台响应或生产日志；只记录通用能力与实施边界。

## 当前官方合同核对（2026-10-15）

公开开发者门户 https://developers.ecomm.cencosud.com/marketplace.paris.cl 引用的 OpenAPI 为 https://back-dev-portal.ecomm.cencosud.com/documentations 。本轮仅 GET 公开说明，无凭证。

- `POST /v2/products`：`product` 使用 `name/sellerSku/familyId/attributes/category`；`variants` 使用 `skuSeller/attributes/medias/quantity`，属性 `{id,value}`。不把 BFF 更新字段混入 public 创建字段。
- `prices` 为产品级价格计划数组，`value` 为整数；`storePrice` 来自 `GET /v2/store-prices`，`type` 来自 `GET /v2/price-types`。首版同一 Paris 产品要求同价，不重复生成按 SKU 价格条目。
- `GET /v2/categories/family/{familyId}` 返回 `id/name/path/isSelectable`；以官方可选标志决定可选类目，不能仅猜是否叶子。
- 商品与变体属性接口分别读取并处理分页，提供 `name/type/attributeOptions`；未提供的必填语义保持未知，不宣称完整。
- 新计划 `paris.publish.v2`，内容增加可选 `paris_classification` 和 `paris_pricing`；缺失仍可保存草稿，但不可确认新发布。已确认历史 payload 不重编译，保留 v1 执行/对账兼容。
