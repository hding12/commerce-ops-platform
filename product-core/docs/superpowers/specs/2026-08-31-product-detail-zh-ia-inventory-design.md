# 商品详情中文信息架构与库存设计

## 1. 定位

- 日期：2026-08-31；类型：已确认的界面、领域和存储规格。
- 适用：通用商品管理模块的商品详情、素材、主图版本、详情图和总库存。
- 本阶段固化设计，不包含生产代码实现。
- UI 的页面名、按钮、状态、错误、帮助和校验全部使用中文。
- 商品标题、主图版本名、款式名、变体值、属性值等产品内容保留原语言。
- 商品库不绑定平台、店铺、Listing 或渠道。

## 2. 背景、目标与非目标

商品详情页曾将商品信息、图片、主图版本、诊断和库存混在一起；用户难以判断操作对象、影响范围和保存结果。素材是平台无关资源，不能用一个全局展示状态代表所有场景；库存是高频事实，也不应和商品主数据共同写入 product.json。

目标是让用户先识别商品，再进入一个明确的单一任务；让 Gallery 只读、主图版本独立、详情图独立编辑；按 canonical 变体记录实体总库存和可追溯流水；为未来渠道分配及 Agent 自动化保留接口。

非目标：本阶段不接入销售平台，不设计平台发布规则，不将商品主数据全量迁移到 SQLite，不提供负库存、预售、跨商品批量调整、自动采购预测或历史主图物理删除。

## 3. 页面骨架与身份栏

顶层导航固定为：**商品资料 → 库存管理 → 主图版本 → 详情图管理 → 商品属性 → 诊断**；默认进入商品资料。导航切换不改变商品、不复制数据，刷新后保持已保存事实和已选页面。

固定商品身份栏位于所有页面顶部：

| 信息 | 规则 |
| --- | --- |
| 后台管理封面 | 仅用于后台识别，不参与发布或投放 |
| 商品标题 | 显示原语言，过长时截断但保留完整可访问名称 |
| 状态 | 如草稿、可用、已归档 |
| 类型 | 产品内容保留原语言 |
| 紧凑统计 | 款式数、canonical 变体数、素材数、库存总数 |

- 后台管理封面解析优先级固定：先读取 product 中显式的 `management_cover_asset_key`（已有或将来提供）。
- 没有显式字段时，按 canonical 款式和变体顺序，取第一张可用且已注册的图片。
- 仍无可用且已注册图片时，显示中文占位图。
- 本阶段封面只读，不新增封面编辑、选择或上传操作。
- 本阶段若尚未实现显式字段，只能读取上述 fallback，不能将 fallback 写回 product.json。
- 管理封面只用于后台识别，不进入导出数据或任何渠道 payload。

库存总数来自库存服务的变体余额汇总；未初始化时显示“未初始化”，不伪造为零。身份栏不显示内部键、绝对路径或数据库路径，只提供进入商品资料的入口。

## 4. 商品资料

### 4.1 职责

商品资料只包含基础商品信息和只读 Gallery。基础信息用于识别和理解商品；需要编辑的基础字段通过明确的商品信息编辑入口承载。商品资料提供到库存管理、主图版本、详情图管理、商品属性和诊断的跳转。

禁止项：Gallery 不允许替换、删除或排序，不提供主图版本创建、激活、归档，不提供详情图上传或替换；不使用术语“当前商品图片”，统一称“商品素材库”。

### 4.2 基础信息与 Gallery

- 基础信息显示标题、类型、描述摘要、状态、创建时间、更新时间、变体数量和管理封面。
- 管理封面明确标记“仅后台识别”；本页不显示库存调整或主图激活按钮。
- Gallery 使用缩略图网格，支持筛选：全部素材、主图素材、详情素材、其他素材。
- Gallery 支持按款式分组、按变体筛选；款式和变体值保留原语言。
- 卡片显示缩略图、用途、所属款式、所属变体和主图版本引用次数。
- 点击卡片只打开大图查看器及素材元数据，不进入编辑。
- 空态说明原因并提供素材管理跳转；内部键、注册素材键和路径只在诊断显示。

## 5. 库存管理

### 5.1 业务规则

- 每个 canonical 变体有一个实体总库存 `on_hand`。
- 商品总库存是当前所有 canonical 变体 `on_hand` 的非负整数之和，只派生不可手工编辑。
- 余额调整录入正整数 `delta`、方向、受控原因、可选备注、`actor` 和 `idempotency_key`。
- 调整后不得小于零；输入无效或结果为负数时拒绝，余额和流水均不改变。
- 同一幂等键重试返回原结果，不重复加减；同键不同内容返回冲突。
- 页面不出现平台、渠道、店铺或 Listing 字段。

### 5.2 页面区块

库存页严格分为：

1. **库存概览**：商品总库存、canonical 变体数、有库存数、缺货数、最近调整时间和数据源说明。
2. **变体余额**：缩略图、款式、变体值、`on_hand`、更新时间和“调整库存”。
3. **调整库存抽屉**：对象确认、delta、增加/减少、原因、备注、调整前后预览和提交结果。
4. **库存流水**：变体、方向、delta、前后数量、原因、备注、actor、时间、流水号和幂等摘要。

抽屉打开后焦点进入抽屉；提交成功关闭并刷新余额、汇总和流水；失败保留输入。流水追加不可编辑、不可删除，并与余额在同一事务中提交。

## 6. 主图版本

主图版本页只管理商品级的完整变体主图方案，不引入平台概念。每个版本必须为全部当前 canonical 变体各提供一张图；创建后默认非启用。

三步新建：

1. **填写名称**：名称必填，保留用户录入语言，不能为空。
2. **全变体选图**：按款式和变体分组，每个变体恰好选择一个文件；选择后立即预览。
3. **核对创建**：展示版本名、覆盖数量、全量变体和文件；未完整覆盖时按钮禁用，服务端仍须复核。

创建成功显示非启用状态。历史区支持查看、重命名、原子激活和归档；重命名不改变不可变 `version_id`；启用一次切换全部变体；已启用版本不能归档；归档保留历史和素材引用。当前变体集合变化后，旧版本可查看和重命名但不可激活，并提示“变体集合已变化”。

## 7. 详情图管理

详情图管理页按款式和 canonical 变体编辑详情图集合，不属于主图版本，也不提供主图版本操作。

- 先选择款式和变体，再管理该变体的详情图。
- 选择文件后立即替换，不需要再次点击 Replace 或替换按钮。
- 图片本体和顶部拖拽手柄均可使用 Pointer 事件拖拽。
- 松手后立即保存基础展示顺序，刷新后从服务端读取并保持。
- 失败时不改变列表顺序，显示中文错误；页面不依赖透明图命中才能完成拖拽。
- 被有效主图版本引用的素材不能被破坏性替换或删除。

## 8. 商品属性与诊断

商品属性页按必填、自然语言和结构化属性分组；属性名使用中文界面标签，属性值保留产品语言。属性页不承载素材上传、库存调整或版本状态操作，并显示缺失和格式错误。

诊断页只读显示结构、映射、媒体引用和库存一致性结果；这里才展示 `product_key`、`style_key`、`variant_key`、素材键、版本 ID、文件路径和数据库路径。诊断区分阻断问题、警告、检查时间、错误码和修复建议，不自动修复。

## 9. 库存存储

库存唯一正式源为：

```text
${PRODUCT_CORE_WORKSPACE_DIR}/state/inventory/inventory.sqlite3
```

- 不迁移、不写 product.json；商品标题、属性、素材注册表和版本记录仍由商品 JSON 管理。
- SQLite 使用 WAL；运行文件为 `inventory.sqlite3-wal` 和 `inventory.sqlite3-shm`。
- 备份：`backups/inventory/<timestamp>/inventory.sqlite3` 与 `manifest.json`。
- 日志：`logs/inventory/`。
- 临时导入和恢复预演：`tmp/inventory/<operation_id>/`。
- 人工查看或交换导出：`exports/inventory/<timestamp>/`。
- 路径由 workspace 配置派生，不能写死开发机绝对路径。

## 10. 数据表与约束

### 10.1 inventory_balances

| 字段 | 规则 |
| --- | --- |
 | `product_key`、`style_key`、`variant_key` | 非空文本；三者为复合主键 |
 | `on_hand` | 非空整数，CHECK `on_hand >= 0` |
| `status` | NOT NULL 文本，只能为 `active` 或 `archived` |
| `archived_at` | 可空 UTC 时间；active 必须为空，archived 必须非空 |
| `revision` | 非空正整数；初始化为 `1`，每次成功调整加一 |
 | `updated_at` | 非空 UTC 时间 |

 复合主键保证一个 canonical 变体只有一条余额。新建余额初始化为 `status=active`、`on_hand=0`、`revision=1`、`archived_at=NULL`。商品总库存只汇总当前 canonical 模型对应的 active balance。服务层仍必须确认变体属于商品模型，不能仅依赖数据库约束。

### 10.2 inventory_movements

字段为：`movement_id` 主键、`product_key`、`style_key`、`variant_key`、正整数 `delta`、`direction`、`quantity_before`、`quantity_after`、受控 `reason`、可空 `note`、非空 `actor`、非空 `idempotency_key`、UTC `occurred_at`、`revision_after`。

- `(product_key, style_key, variant_key, idempotency_key)` 唯一。
- CHECK：delta 大于零、前后数量不小于零、方向只能为 `increase` 或 `decrease`。
- `increase` 必须满足 after = before + delta；`decrease` 必须满足 after = before - delta。
- movement 只追加，不允许业务 UPDATE 或 DELETE。
- schema 通过 `PRAGMA user_version` 和事务迁移记录管理。

### 10.3 事务

一次调整在同一 SQLite 事务内完成：校验商品和幂等键，读取余额及旧 revision，计算并校验非负结果，插入 movement，更新 balance 并增加 revision，最后提交。任一步失败全部回滚；旧 revision 返回并发冲突。同幂等键同内容返回既有结果，不重复写入。

## 11. 变体生命周期与 Doctor

- 新增 canonical 变体自动建立 `on_hand = 0` 的余额记录。
- 移除变体前检查余额；非零时禁止移除，零库存时将余额更新为 archived 并填写 archived_at，不删除余额记录。
- 变体移除后的流水永久保留，不能因余额归档而删除或改写。
- 同一变体键重新出现时必须通过 `inventory reconcile --product-key` 显式恢复 active，不得静默复用归档余额。
- reconcile 恢复前必须核对商品模型和余额状态，恢复后保留原流水与 revision。
- 商品模型改变后必须检查缺失余额和不属于模型的孤立余额。
- Doctor 检查缺失、孤立、负数、重复幂等键、流水连续性、方向公式、revision 和派生总数。
- Doctor 只读，输出稳定错误码、变体键、问题详情和修复建议。

## 12. 分层边界

| 层 | 职责 |
| --- | --- |
| domain | 余额、流水、版本、全量覆盖和不变量 |
| service | 校验、幂等、事务意图、并发和错误映射 |
| repository | 商品 JSON、素材文件和 SQLite 持久化接口 |
| API | HTTP 参数、上传、状态码和结构化响应 |
| CLI | 参数、中文提示、JSON 输出和退出码 |

App 只能通过 service/API 访问数据，不直写 SQLite 或绕过 service 修改 product.json。Agent 只能通过 CLI/API 接入；CLI 与 API 共用 domain、service、repository 和错误码。

## 13. 最小 CLI 与 API

 CLI：

 - `product-core inventory reconcile --product-key <key>`：处理新增、移除和同 key 重新出现的变体。
 - reconcile 默认 `dry-run`，只输出计划；只有显式传入 `--apply` 才写入余额状态；Doctor 仍只读。

 - `product-core inventory show --product-key <key>`：概览和变体余额。
- `product-core inventory adjust --product-key <key> --style-key <key> --variant-key <key>`：delta、方向、原因、备注、actor、幂等键。
- `product-core inventory movements --product-key <key>`：分页、变体和时间筛选。
- `product-core inventory doctor --product-key <key>`：只读检查；有阻断问题返回非零退出码。
- 默认中文输出；`--json` 输出稳定结构。

API：

- `GET /api/products/{product_key}/inventory/summary`。
- `GET /api/products/{product_key}/inventory/movements`。
- `POST /api/products/{product_key}/inventory/adjustments`。
- POST 请求包含 style_key、variant_key、delta、direction、reason、note、actor、idempotency_key。
- 成功返回 movement_id、前后数量、revision 和幂等结果标记。
- 错误统一包含 `code`、`message` 和可选 `details`。
- 错误码至少包括：`invalid_request`、`unknown_product`、`unknown_variant`、`invalid_delta`、`negative_inventory`、`invalid_reason`、`idempotency_conflict`、`concurrency_conflict`、`inventory_not_initialized`、`inventory_integrity_error`、`internal_error`。

## 14. UI 状态与可访问性

- 加载态显示中文骨架和“正在加载”；空态解释原因并给下一步入口。
- 成功态显示完成内容、更新时间和刷新后的事实；校验错误贴近字段并在提交区汇总。
- 并发冲突要求重新加载后再提交；网络和服务错误保留未提交输入且不假报成功。
- 创建中禁用重复提交并显示步骤；库存重复调整显示原流水结果。
- Tab 使用 aria-selected、键盘左右/Home/End；Tab 顺序符合阅读顺序。
- Enter/Space 触发控件；抽屉打开焦点进入，关闭返回触发按钮，Escape 关闭。
- 拖拽排序提供键盘替代和可访问状态提示，不只依赖颜色或透明图。
- 状态提供文字；图片有有意义的替代文本；对比度满足 WCAG AA；目标尺寸适合移动端。

## 15. 迁移、备份与恢复

- 不迁移商品 JSON 全量内容；只有既有库存字段时才做一次定向迁移。
- 迁移前保存商品 JSON、库存输入和清单 SHA256；先写临时目录，不覆盖正式库。
- 按 canonical 变体生成余额；缺失库存按零初始化并记录来源；重复键、负数和非法类型阻断。
- 迁移后运行 Doctor 和汇总校验；通过后读取只使用 SQLite，不长期双写旧字段。
- 备份必须使用 SQLite Backup API 或等价的一致性快照；不得直接复制活跃 WAL/SHM 文件作为备份事实。
- 备份 manifest 必须包含 schema 版本、备份时间、文件大小和 SHA256；校验失败的备份不得标记成功。
- 恢复先写 `tmp/inventory/<operation_id>/` 预演并运行 Doctor，确认后原子替换；替换前保留现库备份。
- 迁移、备份和恢复结果写入 `logs/inventory/`，不修改 product.json。

## 16. 测试矩阵

- Domain：增加、减少、恰好归零、负数拦截、非法 delta、缺失原因。
- Repository：复合主键、幂等唯一键、事务回滚、WAL、schema 版本。
- Service：相同幂等重试、幂等冲突、旧 revision、零余额建档、非零删除拦截。
- Doctor：缺失、孤立、负数、公式错误、revision 不连续、总数不一致。
- API/CLI：成功、参数错误、未知变体、幂等、并发、稳定 JSON 和退出码。
- UI：加载、空、成功、校验、冲突、错误、Gallery 只读、三步版本流程。
- UI：选文件即替换、Pointer 拖拽刷新保持、键盘焦点、抽屉 Escape、替代操作。

## 17. 浏览器验收

1. 打开商品详情，确认身份栏、中文导航和六个页面顺序。
2. 商品资料确认 Gallery 可筛选、分组、查看大图，且无编辑控件。
3. 库存确认总数由变体余额派生；调整、负数拦截、幂等和流水均可见。
4. 主图版本按三步创建全量变体，确认默认非启用；重命名、原子激活和归档符合状态规则。
5. 详情图选择文件即替换，Pointer 拖拽后顺序变化且刷新保持。
6. 商品属性确认属性分组；诊断确认内部键、路径和一致性结果仅在该页出现。
7. 用键盘完成导航、抽屉打开关闭和错误恢复，检查文字状态、焦点和替代文本。

## 18. 实施阶段与确认决策

阶段顺序：冻结中文 IA 和边界；建立 domain 与错误码；建立 SQLite、WAL 和 user_version；实现 repository、事务、幂等、revision；实现 service、Doctor、备份恢复；实现 API/CLI；接入库存页面；拆分商品资料 Gallery；独立主图版本；独立详情图编辑；补齐属性和诊断；按矩阵和浏览器清单验收。各阶段不得用临时双写绕过边界。

已确认：中文 UI、产品内容原文；固定身份栏；导航为商品资料、库存管理、主图版本、详情图管理、商品属性、诊断；商品资料为基础信息加只读 Gallery；主图版本三步创建、全量覆盖、非启用初始、重命名、原子激活、归档；详情图独立编辑、选文件即替换、Pointer 排序；库存按 canonical 变体维护、总数派生、delta 流水、不允许负数、幂等；库存唯一源为指定 SQLite；App 不直写 DB，Agent 走 CLI/API。

开放项：无。
