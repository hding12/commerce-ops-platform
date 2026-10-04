# 商品分类 UI 与机器 API 合同对照

本文对应机器访问合同 v1。机器调用复用商品分类 Application 服务和 SQLite 分类元数据；浏览器与机器调用共享同一份分类状态、版本、写门禁、审计和幂等记录。机器 API 提供受限 JSON 能力，不提供商品/Product Revision、SKU、库存、图片或渠道写操作。

## 平台能力覆盖台账

| 平台能力 | 现有界面能力 | 第一版机器能力 |
| --- | --- | --- |
| 商品库分类 | 搜索、树导航、单件/批量归类、管理员维护类目 | 已覆盖对应业务操作；视觉展开状态不属于机器合同 |
| 商品卡片与图片 | 卡片主图、图片管理与查看 | 仅返回摘要和主图标识；不开放媒体读取/写入 |
| 商品资料、原始描述、结构、尺码与 SKU | 按现有界面权限和工作流操作 | 未开放 |
| 库存、成本与渠道分配 | 按现有界面权限、库存一致性和占用约束操作 | 未开放 |
| 入库与 AI 辅助 | 按现有确认、证据、Proposal/Apply 及恢复流程操作 | 未开放 |
| 渠道链接状态、上架计划与发布 | 商品卡片本地发布摘要；点击渠道读取链接实时状态；上架计划/发布按现有账号、角色和写门禁操作 | 未开放，包括商品卡片发布摘要和只读渠道查询 |

“未开放”表示机器白名单不提供该能力，不能凭 Admin 角色改 URL 调用。后续每次扩展都要把对应界面的具体限制补入本台账，并以共享服务及测试证明一致。

## 入口与身份

| 能力 | 浏览器 UI | 机器 API |
| --- | --- | --- |
| 商品分类读取 | `GET /api/v1/catalog/classifications`；页面使用同一响应展示树、来源和版本 | `GET /machine/v1/catalog/classifications`；返回同一分类快照 |
| 商品搜索与分页 | 商品库页面本地按商品名称/key搜索及按分类树过滤 | `GET /machine/v1/products?q=&category_id=&limit=&offset=`；服务端过滤并分页，类别匹配含后代，`__unclassified__` 表示未分类 |
| 建议 | Intake 分类建议只读，不保存分类 | `GET /machine/v1/catalog/classification-suggestion?name=&product_type_key=`，只读确定性建议 |
| 单件/批量分类 | 商品库勾选批量应用；商品详情页单件编辑 | `POST /machine/v1/catalog/classifications`，`updates` 与 UI 使用相同字段合同 |
| 类目树维护 | 管理员界面新建或调整名称、父类和排序 | `POST /machine/v1/catalog/categories`，管理员身份且有 `catalog.manage` scope |
| 合同发现 | 页面控件按当前 GET 返回的 `can_write` / `can_manage` 显示或禁用 | `GET /machine/v1/capabilities` 返回本身份可执行操作、输入模式及上限 |

后端机器请求必须来自显式配置的可信代理 peer，Host 为 `machine.internal`，并携带内部传输标记与 Bearer 认证。Host 和 `X-Commerce-Machine-Transport: loopback-proxy-v1` **由专用回环 Caddy 覆盖**，运营客户端只提供 Bearer，不直接访问后端或伪造代理头。真实 token 只能由管理员签发并从受限文件读取，不应写入文档或日志。机器请求拒绝 `Origin`、`Cookie`、`X-Authenticated-User`，也不会回退浏览器身份。除能力表列出的精确 method/path 组合外，其余机器路由均拒绝。浏览器仍使用原来的可信代理身份与 Host 校验；浏览器写操作仍需要 CSRF token，机器凭证不会绕过浏览器 CSRF。

## 业务约束

- 分类是独立导航元数据，不等于 `Product Type` 或渠道类目。分类写入不创建 Product Revision，不改变 SKU、库存或渠道计划；未分类/未知建议不阻断商品入库或渠道发布。
- 两个入口的分类查询均需 `READ`，归类均需 `PRODUCT_WRITE` 和维护写门禁，类目维护均需 `ADMIN`。机器侧额外分别要求 `catalog.read`、`catalog.classify`、`catalog.manage` scope，角色本身不足以扩大 token scope。
- 每次分类更新对象精确包含 `product_key`、`category_id`（字符串或 `null`）和 `expected_version`（非负整数）。批次至少 1 条、最多 100 条；不得重复商品 key；商品必须存在；分类节点必须存在。`null` 是人工明确标记待分类。
- `change_reason` 必须是非空、去除两端空白后且不含控制字符的字符串。请求不接受额外字段。商品搜索参数只允许单次出现的 `q`、`category_id`、`limit`、`offset`；`limit` 为 1–100，默认 100，`offset` 为非负整数。搜索是商品 key 与名称的大小写不敏感子串匹配。
- 分类版本使用逐商品 CAS：当前版本必须等于 `expected_version`，写成功后加一。任一批次成员冲突时整批不写。未写过的分类版本为 0。
- 每个 POST 都要带 1–128 个合法 ASCII token 字符的 `Idempotency-Key`。相同 key 与相同请求（含 actor）返回原结果；相同 key 配不同请求返回冲突。客户端遇到结果未知时，必须用相同 key 和冻结请求体重试；分类冲突后刷新并重新选择。
- 类目维护请求精确包含 `category_id`、`parent_id`、`label`、`sort_order`、`expected_taxonomy_version`。类目树版本从 1 开始，必须精确匹配当前版本；成功后加一。维护操作为按 ID 新建或覆盖更新，不提供删除/合并。
- 类目 ID 与父 ID 使用稳定小写 token：`[a-z0-9][a-z0-9-]{0,63}`；父节点必须存在；名称去除两端空白后长度 1–120，不得含控制字符；同级名称忽略大小写后唯一；排序为非负整数；树不得有环，最多三级。
- 所有写入再次检查维护门禁，并在 SQLite 事务中协调 CAS、元数据、幂等结果与审计。只读建议由确定性规则生成，不调用模型、不保存分类。
- 分类结果按 `category_id` 保存；商品读取时根据当前类目树投影路径。因此调整父节点/名称会改变读取到的展示路径和树版本，但不会另行改写商品分类版本。`/machine/v1/products` 只返回商品摘要及分类投影，不返回 Product Revision 正文、内部来源描述、SKU 详情或媒体内容。

## UI 与机器入口的允许差异

| 项目 | 对照说明 |
| --- | --- |
| 批量大小 | UI 没有阻止选择超过 100 件的前端计数上限；Application 统一拒绝超限。机器客户端应按 100 条以内分批，但每批仍是独立原子操作。 |
| 输入校验 | UI 表单限制类目名称最多 120 字符，前端也检查返回快照的树深和引用；ID token、控制字符、重复兄弟名称等最终都由服务端 taxonomy 规则校验。机器客户端应读取 `capabilities` schema，但不可依赖客户端校验替代服务端校验。 |
| 结果未知 | UI 将冻结请求与幂等键保存在当前浏览器会话，提供原请求重试；机器客户端应自行可靠保存未决请求与 key。服务端语义相同。 |
| 分类树交互 | UI 可展开/收起树、展示计数、在树中筛选；机器接口返回路径与分页数据，不定义树视觉状态或选择交互。 |
| 商品展示顺序 | UI 各层级的卡片统一按首次入库时间倒序；“全部”显示总数。机器接口继续按商品 key 稳定分页，业务分类、权限和版本约束相同。 |
| 页面权限提示 | UI 以应用返回的能力字段辅助展示入口，仍由服务端强制校验。机器 API 也以 capabilities 响应辅助客户端，但每次请求仍重新鉴权。 |
| 跨请求防护 | 浏览器写依赖 CSRF；机器写使用机器认证、可信代理、传输标记、scope/role、必需幂等键，不接收浏览器 Cookie/Origin/身份别名。 |

## 代表性调用形状

以下为专用代理到后端的合成请求示意，不是让客户端直连后端的命令，不含任何真实 token。客户端操作见 [运行说明](operations.md)。

```http
GET /machine/v1/catalog/classifications HTTP/1.1
Host: machine.internal
X-Commerce-Machine-Transport: loopback-proxy-v1
Authorization: Bearer synthetic-token-placeholder-000000000000
```

```json
{
  "updates": [
    {"product_key": "synthetic-001", "category_id": "floor-mats", "expected_version": 0}
  ],
  "change_reason": "synthetic review"
}
```

POST 还需 `Idempotency-Key: synthetic-request-001`。成功结果包含每件商品的新分类版本和从根到节点的 ID 路径。调用方可用 `GET /machine/v1/products?category_id=home-textiles&limit=100&offset=0` 读取该分类及后代商品。

## 测试覆盖

`commerce-ops/tests/test_machine_catalog_api.py` 使用独立临时 SQLite 数据库、合成商品、合成身份与无效占位 token，覆盖 11 件批量归类、浏览器读取与 CSRF 写后机器重读、管理员类目维护与 Editor 拒绝、机器能力与商品搜索/分页、机器传输头和环境身份拒绝、重复认证头、未知操作、缺少 scope / 幂等键、未信任 peer、维护门禁、批量 CAS 全回滚、幂等重放及冲突、100 条上限和代表性树规则。

分类 Application、存储、纯 taxonomy 和 UI helper 的既有测试仍分别位于 `commerce-ops/tests/test_catalog_classification.py`、`test_catalog_classification_storage.py`、`test_catalog_classification_api.py`、`test_catalog_classification_ui.py` 与 `product-core/tool-src/tests/test_catalog_taxonomy.py`。机器端到端测试验证入口衔接，不替代这些领域测试。
