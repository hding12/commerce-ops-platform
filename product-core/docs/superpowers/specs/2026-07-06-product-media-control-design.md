# Product-Core Media Control Plane 设计

日期：2026-07-06

## 1. 背景

`product-core` 当前已经完成两项关键演进：

1. 引入 `catalog_model` 作为正式商品层级真相源
2. 引入 `catalog_structure` 作为读侧统一投影

但媒体链路仍然缺少正式控制面。现状表现为：

- draft 入库与 approved product 修复使用的操作口径不一致
- `media/` 磁盘文件、`media_assets`、`catalog_model`、`catalog_structure` 之间没有统一写入控制器
- hero 更新、detail 补图、颜色归属调整、尺寸图挂载、孤儿清理等，都只能依赖手工修复或一次性脚本
- `product patch` 明确禁止修改 `media_assets` / `catalog_structure`，这是正确限制，但也暴露了系统缺少正式媒体操作入口

这意味着系统虽然已有稳定读模型，但写侧仍不稳定。问题不在“少一个 set-hero 命令”，而在“缺少一套媒体控制系统”。

本次目标是补齐这一系统，使 `product-core` 在媒体入库与媒体增删改查上具备正式、可审计、可回滚、可扩展的控制能力。

## 2. 需求定义

### 2.1 功能需求

系统必须支持以下正式能力：

1. draft 阶段结构化媒体入库
2. approved product 阶段媒体增删改查
3. hero / detail / size_chart 等语义更新
4. listing-level、color-level、size-level 归属管理
5. 颜色和尺寸并存时的稳定层级表达
6. 文件替换、归档、恢复
7. 一致性诊断与失败阻断
8. 浏览器、CLI、未来 API 共享同一媒体真相

说明：

- 本期正式支持的资产归属层级只有 `listing / color / size`
- `style` 是结构节点，但本期不引入独立 `style-level asset bucket`
- 若未来出现“同一 style 下跨颜色共享资产”的稳定业务需求，再通过 `catalog_model` schema 升级显式引入

### 2.2 非功能需求

#### 性能

- 单商品媒体读操作：本地 CLI p95 < 300ms
- 单商品媒体写操作：20 张图以内 p95 < 2s
- 批量诊断：25 个商品内 30s 可完成

#### 可靠性

- 所有写操作必须支持 `--dry-run`
- 所有 destructive 操作先归档再删除
- 写失败必须具备单商品事务级回滚

#### 可维护性

- 媒体操作逻辑只能收敛到一套控制服务
- `catalog_structure` 继续保持只读编译产物
- 禁止 UI、CLI、脚本各写一套媒体更新逻辑

#### 可观测性

- 每次写操作必须生成 audit 记录
- 每次写操作后必须触发 validate / doctor
- 失败信息必须是可操作的，不允许静默降级

## 3. 钱学森工程控制论建模

### 3.1 被控对象

被控对象不是单个文件，而是“商品媒体正式状态”：

- 磁盘媒体文件
- `media_assets`
- `catalog_model`
- `catalog_structure`
- 浏览器 / CLI / 导出读口径

### 3.2 参考输入

系统需要逼近的目标状态为：

```text
品类 -> 商品 -> style -> 颜色 -> 尺寸
```

并同时满足：

- listing asset 与 variant asset 分离
- hero / detail / size_chart 语义清晰
- 所有资产可回溯到真实文件
- 任何读入口观察到的结构一致

### 3.3 状态变量

正式状态变量定义为：

1. `catalog_model`
2. `media_assets`

派生状态定义为：

1. `catalog_structure`
2. 浏览器读模型
3. 导出 payload 中的媒体视图

磁盘文件是物理执行层，不是层级真相源。

### 3.4 观测器

观测器包含：

- `product structure doctor`
- 新增 `product media doctor`
- 新增 `product media inspect/tree/orphans`
- `catalog_structure.validate`
- 浏览器详情页与媒体 API

观测原则：

- 读侧永远从 `catalog_structure` 观测层级
- 运维诊断同时观测 `media_assets` 与磁盘实际文件

### 3.5 控制器

新增统一媒体控制器 `media_control`，负责：

1. 读取当前正式状态
2. 验证操作前提
3. 生成目标状态
4. 执行文件物化/替换/归档
5. 更新 `media_assets`
6. 更新 `catalog_model`
7. 编译 `catalog_structure`
8. 执行校验与审计

### 3.6 扰动源

主要扰动源包括：

- 手工修改 `product.json`
- 手工改 `media/` 目录文件
- 历史 flat intake 数据
- 多 style 商品使用普通 `--image`
- 重复 normalize / rebuild
- 同名图片覆盖与 PNG/JPG 双份残留

### 3.7 稳定性判据

系统稳定当且仅当满足：

1. `catalog_model` 合法
2. `catalog_structure` 由 `catalog_model` 编译得到
3. 所有 `asset_key` 都能解析到真实文件
4. 所有真实文件都位于商品自有 `media/` 下
5. 无未审计的直接媒体改动
6. 删除采用归档语义，不直接硬删除

## 4. 方案选择

### 方案 A：继续在 `media_assets` 上做 patch 式操作

优点：

- 改动少

缺点：

- 状态仍分裂
- 仍会出现 `media_assets != catalog_model != catalog_structure`
- 无法保证结构稳定

结论：不采用。

### 方案 B：引入统一 Media Control Plane

优点：

- 最小化复用现有 `catalog_model -> catalog_structure` 主链
- 能把所有媒体写操作收敛到一个控制器
- 支持未来 Web/API 编辑能力扩展

缺点：

- 需要增加新的领域服务和 CLI 命令面

结论：采用。

### 方案 C：单独再造媒体 draft/staging 子系统

优点：

- 审核最强

缺点：

- 对当前本地单机开发态过重
- 实施成本高

结论：不作为本期方案。

## 5. 核心架构决策

### ADR-001：`catalog_model` 是唯一可编辑层级真相源

状态：Accepted

决策：

- 所有 style / color / size 层级编辑只改 `catalog_model`
- `catalog_structure` 永远只编译，不允许直改

后果：

- 一切读侧统一
- 一切写侧必须经由控制器

### ADR-002：`media_assets` 是唯一媒体注册表

状态：Accepted

决策：

- 每个媒体文件都必须先注册为 `media_assets` 条目
- `catalog_model` 仅通过 `asset_key` 引用资产

后果：

- 文件与层级解耦
- 更利于替换、归档、恢复

### ADR-003：文件系统是执行层，不是业务真相源

状态：Accepted

决策：

- 磁盘目录结构必须可预测
- 但 style/color/size 语义不再从路径推导

后果：

- 路径命名可以调整
- 真正语义由 `catalog_model` 承担

### ADR-004：所有媒体写操作必须是事务式控制

状态：Accepted

决策：

- 先预检
- 再文件操作
- 再 JSON 状态更新
- 再编译校验
- 任一步失败则回滚

后果：

- 写路径更复杂
- 但系统整体更稳定

## 6. 数据模型

### 6.1 `media_assets` 正式合同

每个资产条目要求具备以下字段：

```json
{
  "asset_key": "asset_abc123",
  "source_path": "/abs/path/to/product/media/style-1/azul/hero.jpg",
  "origin_source_path": "/abs/path/to/original/source.jpg",
  "asset_scope": "color",
  "style_key": "style-1",
  "style_code": "8137",
  "style_label": "Liso",
  "color_key": "azul",
  "color_label": "Azul",
  "size_key": null,
  "size_label": null,
  "variant_key": "azul-default",
  "sub_role": "hero",
  "sort_order": 1
}
```

字段规则：

- `asset_key`
  - 必填
  - 全商品唯一
- `source_path`
  - 必填
  - 绝对路径
  - 必须位于该商品 `media/` 根下
- `origin_source_path`
  - 选填
  - 保留原始来源
- `asset_scope`
  - 必填
  - 枚举：`listing | color | size`
- `style_key`
  - `listing` 资产可为空
  - `color/size` 资产必填
- `color_key`
  - `color/size` 资产必填
- `size_key`
  - `size` 资产必填
  - `listing/color` 资产为空
- `variant_key`
  - 兼容字段
  - 对 `size` 资产必须有稳定值
- `sub_role`
  - 枚举：`hero | detail | size_chart`
- `sort_order`
  - 必填整数

### 6.2 `catalog_model` 正式合同

继续沿用 schema v2，并固定层级为：

```text
styles[]
  -> colors[]
    -> sizes[]
```

原则：

- `listing_assets` 只挂 listing-level 资产
- `color.hero_asset_keys/detail_asset_keys` 只挂颜色级资产
- `size.hero_asset_keys/detail_asset_keys/size_chart_asset_keys` 只挂尺寸级资产

### 6.3 `catalog_structure` 读取合同

`catalog_structure` 继续作为读侧投影，但读取时必须保证：

- 页面/API 明确展示 `style_label`
- 页面/API 明确展示 `color_label`
- 页面/API 明确展示 `size_label`
- 页面/API 明确展示 `variant_dimensions`
- 页面/API 单独显示 `listing_assets`

## 7. 目录与模块设计

新增模块：

```text
tool-src/src/core/media_control/
  __init__.py
  models.py
  service.py
  validators.py
  materializer.py
  archive.py
  audit.py
  planner.py
```

职责划分：

- `models.py`
  - 请求/结果对象
- `service.py`
  - 主控制器，统一入口
- `validators.py`
  - 前置校验、结构阻断、冲突检查
- `materializer.py`
  - 文件复制/替换/重命名/落位
- `archive.py`
  - 删除前归档、恢复
- `audit.py`
  - 变更日志
- `planner.py`
  - dry-run 计划与差异输出

## 8. CLI 设计

### 8.1 读取命令

```bash
product-core product media inspect --product-key <key>
product-core product media tree --product-key <key>
product-core product media doctor --product-key <key>
product-core product media orphans --product-key <key>
```

用途：

- `inspect`
  - 查看注册表与结构归属
- `tree`
  - 以 `style -> color -> size -> hero/detail` 树形输出
- `doctor`
  - 做一致性诊断
- `orphans`
  - 查看磁盘孤儿文件与未注册文件

### 8.2 写入命令

```bash
product-core product media import --product-key <key> --manifest media.json --patched-by <user>
product-core product media add --product-key <key> --file <path> --style-key ... --color-key ... --role detail --patched-by <user>
product-core product media replace --product-key <key> --asset-key <asset> --file <path> --patched-by <user>
product-core product media move --product-key <key> --asset-key <asset> --to-style-key ... --to-color-key ... --to-size-key ... --patched-by <user>
product-core product media set-role --product-key <key> --asset-key <asset> --role hero --patched-by <user>
product-core product media reorder --product-key <key> --asset-key <asset> --sort-order 3 --patched-by <user>
product-core product media remove --product-key <key> --asset-key <asset> --patched-by <user>
product-core product media restore --product-key <key> --archive-op-id <id> --asset-key <asset> --patched-by <user>
product-core product media gc --product-key <key> --apply --patched-by <user>
```

统一行为：

- 支持 `--dry-run`
- 支持 `--json`
- 必须要求 `--patched-by`
- `gc` 属于维护型写操作：只归档未注册磁盘文件，不改已注册资产
- 写完后自动：
  - rebuild compiled structure
  - validate
  - doctor
  - write audit log

### 8.3 Draft 侧命令

本期不再新造独立 draft 媒体 CRUD 子系统，只保留：

- `draft intake --media-json`

但要求其 manifest 与 approved 侧 `import --manifest` 共享同一字段合同，避免两套格式并存。

## 9. 操作语义设计

### 9.1 `import`

用途：

- 批量导入或重导入一组媒体

规则：

- manifest 中每项都必须带显式结构字段
- 多 style / 多颜色 / 多尺寸商品禁止 flat 导入
- 可选 `--replace-existing`
- 未引用旧资产不自动删除，需后续 `remove` 或 `gc`

### 9.2 `add`

用途：

- 给既有商品新增一个资产

规则：

- 文件先物化到 product-owned `media/`
- 新建 `media_assets`
- 将 `asset_key` 挂载到对应 `catalog_model` 节点

### 9.3 `replace`

用途：

- 替换某个既有资产的文件内容，但保留其业务归属

规则：

- `asset_key` 不变
- 归属节点不变
- 旧文件归档
- 新文件落到相同逻辑位置

### 9.4 `move`

用途：

- 改变资产归属

示例：

- 从 `listing` 移到 `color`
- 从 `color` 移到某个 `size`
- 从 `style-1/azul` 移到 `style-2/rojo`

规则：

- 先从旧节点解绑
- 再挂到新节点
- 若目标节点不存在，则拒绝并提示先补结构

### 9.5 `set-role`

用途：

- 在不换文件的前提下改 hero/detail/size_chart 语义

规则：

- 同一 color 或 size 节点允许多张 hero，但排序第一张为 primary
- size_chart 只能挂在 `size` 节点
- listing hero 与 color hero 不互相覆盖

### 9.6 `reorder`

用途：

- 调整 hero/detail 展示顺序

规则：

- 只改 `sort_order`
- 不改归属节点

### 9.7 `remove`

用途：

- 移除某个资产

规则：

- 从 `catalog_model` 解绑
- 从 `media_assets` 注销
- 文件先归档，不直接删除
- 若删除后某节点无 hero，不自动补 hero，由 doctor 标记风险

### 9.8 `restore`

用途：

- 从最近一次归档恢复资产

规则：

- 恢复原 `asset_key` 与原归属
- 若冲突则阻断，要求手工指定恢复策略

### 9.9 `gc`

用途：

- 治理磁盘孤儿文件

规则：

- 仅处理未被 `media_assets.source_path` 引用的文件
- 默认 `--dry-run`
- `--apply` 时将文件移入商品级 archive 目录并记录 manifest
- 不触碰已注册资产，不重写 `catalog_model`

## 10. 写入事务与回滚

统一写入事务：

1. 读取当前 product
2. validate current state
3. 生成 mutation plan
4. dry-run 输出
5. 物理文件操作
6. 更新 `media_assets`
7. 更新 `catalog_model`
8. 编译 `catalog_structure`
9. validate final state
10. write product
11. write audit log

失败回滚原则：

- 任何写 product 之前的失败，回滚文件操作
- 写 product 失败时，恢复 JSON 备份并回滚文件
- audit 写失败不影响主状态，但必须 stderr 报警

## 11. 验证与阻断规则

### 11.1 预检阻断

以下场景拒绝执行写操作：

- `catalog_model` 缺失或无效
- `catalog_structure.mapping_status == invalid`
- 存在 `style_metadata_mismatch`
- 存在外部路径
- 存在缺失 `asset_key` 引用
- 对多 style 商品尝试使用 flat 导入

### 11.2 写后校验

写后必须校验：

1. 所有 `asset_key` 唯一
2. 所有 `source_path` 绝对且落在商品目录下
3. 所有 `catalog_model` 引用的 `asset_key` 存在
4. `catalog_structure` 编译成功
5. `catalog_structure` 中引用都能回查到 `media_assets`

### 11.3 医生报告扩展

新增 `product media doctor` 检查项：

- missing_media_file
- unregistered_disk_file
- unbound_registered_asset
- duplicate_primary_hero_risk
- color_asset_promoted_to_listing
- size_chart_outside_size_node
- mixed_legacy_flat_media

## 12. 浏览器 / API / CLI 读取规则

### 12.1 统一读取规则

- 层级只从 `catalog_structure` 读
- 文件明细从 `media_assets` 回查
- 显示顺序以 `sort_order` 为准

### 12.2 页面展示规则

详情页必须展示：

- style label / code
- color label
- size label
- variant dimensions
- listing assets
- mapping status / schema version
- 每个资产的 role 与排序

### 12.3 API 规则

推荐新增或升级：

- `GET /api/products/{product_key}/media`
- `GET /api/products/{product_key}/media/assets`
- `GET /api/products/{product_key}/media/doctor`

未来写接口必须直接复用 `media_control.service`，不允许页面自己改 JSON。

## 13. 兼容策略

### 13.1 历史商品

对历史商品采用三态：

- `ready`
  - 允许媒体写操作
- `repair_required`
  - 只允许 `doctor` / `inspect` / 专项 repair
- `legacy_flat`
  - 只允许迁移到结构化模型后继续

### 13.2 旧字段兼容

保留但降级：

- 顶层 `variants`
- 基于路径推导 style 的旧逻辑
- 依赖 `variant_key` 猜颜色的逻辑

这些只能作为迁移输入，不再作为正式读写接口。

## 14. 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 历史脏数据过多 | 无法直接上线媒体写能力 | 先用 doctor + repair gate |
| 运营误删 hero | 页面缺主图 | 删除只归档，doctor 标风险 |
| 文件替换后路径变化 | 浏览器缓存错乱 | `replace` 默认 asset_key 不变，路径尽量稳定 |
| 多尺寸颜色共享图片 | 归属歧义 | 明确允许 color-level 挂图，并在 UI 标注 scope |
| UI/CLI 各自加写逻辑 | 状态再次分裂 | 统一只调 `media_control.service` |

## 15. 分阶段实施

### Phase 1：控制平面最小闭环

- 新增 `media_control` 核心模块
- 新增 `inspect/tree/doctor`
- 新增 `replace/set-role/reorder/remove`
- 完成审计与归档

### Phase 2：结构化导入与迁移

- 新增 `import/add/move/restore`
- doctor 增加 repair_required 阻断
- 历史商品迁移工具化

### Phase 3：浏览器/API 写接口

- 在 app-src 暴露只读诊断
- 再接入受控写接口

## 16. 验收标准

满足以下条件视为交付完成：

1. 可对 approved product 正式执行 hero 替换、detail 补图、删除、归属移动
2. 写操作全支持 `--dry-run`
3. 删除先归档再移除
4. 写后 `catalog_model` / `catalog_structure` / 浏览器表现一致
5. `doctor` 能阻断结构异常商品
6. 多 style、多颜色、多尺寸商品不再依赖路径猜测

## 17. 本期明确不做

- 不做浏览器直接上传图片
- 不做多人协作锁
- 不做远程对象存储
- 不把媒体写操作开放成无审计 JSON patch
- 不兼容“手改 product.json 后系统默默吸收”

## 18. 与现有设计的关系

本设计是以下两份文档的延续：

- [2026-07-03-product-catalog-structure-design.md](./2026-07-03-product-catalog-structure-design.md)
- [2026-07-06-product-storage-engineering-cybernetics-review.md](../../plans/2026-07-06-product-storage-engineering-cybernetics-review.md)

关系定义：

- `catalog_structure` 解决“统一读取”
- `catalog_model` 解决“统一结构真相”
- `media_control_plane` 解决“统一写入与控制闭环”

三者缺一不可。
