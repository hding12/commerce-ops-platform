# Product-Core Canonical Catalog Structure 设计

日期：2026-07-03

## 1. 背景

当前 `product-core` 的正式事实源仍是：

- `workspace/state/products/<product_key>/product.json`

但在“商品层级表达”上，现状并不稳定：

- `product_type` 存在，但只是字段，不是正式层级入口
- `style` 当前没有正式字段，主要靠 `media_assets.source_path` 派生
- 顶层 `variants` 字段多数为空壳，不能稳定承载“颜色变体”结构
- `CLI`、`API`、`Web` 都可能各自从 `media_assets` 临时拼装层级

这会导致同一商品在不同读取入口下出现不同结构解释，使用者会混乱，后续结构演进也不可控。

本次目标是以**最小改动**的方式，把正式商品结构稳定为：

- `品类 -> 商品 -> style -> 颜色变体`

并保证：

- `product.json` 底层有正式映射
- `CLI/API/Web` 默认读取口径一致
- 后续加新维度时可扩，不推翻现有结构

## 2. 设计原则

### 2.1 钱学森工程控制论口径

本问题不是单纯 UI 设计问题，而是一个受控系统的状态收敛问题。

受控系统包含：

- `product.json`
- CLI 写入链路
- CLI 读取链路
- API
- Web 界面

必须满足以下控制条件：

1. **单一受控状态**
   - 使用者默认只能面对一个正式商品层级结构
2. **单一观测口径**
   - `CLI/API/Web` 默认都从同一结构读取
3. **单一结构解释器**
   - 系统内只能有一个正式层级生成器
4. **写后闭环重建**
   - 所有影响层级的写入后必须自动重建结构
5. **失效时 fail-fast**
   - 结构缺失或失效时，CLI 默认报错，不允许静默回退旧推理

### 2.2 最小改动原则

本次不做以下重构：

- 不改 `workspace/state/products/<product_key>/` 目录组织
- 不拆分 `product.json`
- 不删除既有 `localized_texts`、`attributes`、`media_assets`
- 不要求上游一次性提供完整显式 `style_key`

正式策略是：

- 保留现有 `product.json` 主体
- 新增一个唯一 canonical 结构块
- 让读侧统一切到该块

## 3. 方案选择

### 方案 A：只改界面和 API，不改 `product.json`

优点：

- 代码改动最小

缺点：

- 底层事实源没有正式层级
- CLI 与未来导出链路仍可能继续分裂
- 不满足“稳定、不让使用者混乱”

结论：不采用。

### 方案 B：在 `product.json` 中新增 canonical 结构块

优点：

- 底层有正式映射
- 不必重排现有字段
- `CLI/API/Web` 可统一收口
- 后续加新维度可扩展

缺点：

- 需要引入一层生成与校验逻辑

结论：采用。

### 方案 C：新增独立 `structure.json`

优点：

- 对旧字段侵入更低

缺点：

- 使用者会困惑“哪个才是正式结构”
- 增加额外文件管理复杂度
- 不利于单一事实源

结论：不采用。

## 4. 核心决策

### ADR-001：新增 `catalog_structure` 作为唯一 canonical 层级结构

状态：Accepted

决策：

- 在 `product.json` 新增 `catalog_structure`
- `catalog_structure` 成为 `品类 -> 商品 -> style -> 颜色变体` 的唯一正式结构入口

后果：

- `CLI/API/Web` 默认只读 `catalog_structure`
- 旧字段降级为兼容输入层

### ADR-002：`media_assets` 保留为资产注册表，不再承担最终层级语义

状态：Accepted

决策：

- `media_assets` 继续保留
- 但默认读侧不再直接从 `media_assets.variant_key` 或 `source_path` 现场拼层级
- `catalog_structure` 通过 `asset_key` 引用 `media_assets`

后果：

- 资产与层级解耦
- 后续替换层级规则时不必重写图片存储

### ADR-003：CLI 缺失或失效结构时默认直接失败

状态：Accepted

决策：

- 若 `catalog_structure` 缺失、无效、或 schema 不支持，则 CLI 默认报错
- 不允许静默回退到旧推理逻辑

后果：

- 使用者默认只会看到一个稳定结构
- 结构问题被及时暴露，而不是被隐藏

## 5. Canonical 结构合同

在每个 `product.json` 中新增：

```json
{
  "product_key": "cortina-bano-regular",
  "product_type": "cortina_bano",
  "media_assets": [
    {
      "asset_key": "asset_001",
      "source_path": "/abs/path/style-1/Azul/hero.png",
      "variant_key": "Azul-1",
      "sub_role": "hero"
    }
  ],
  "catalog_structure": {
    "schema_version": "1",
    "category_key": "cortina_bano",
    "product_key": "cortina-bano-regular",
    "mapping_status": "ready",
    "mapping_source": "derived_from_media_assets_v1",
    "generated_at": "2026-07-03T18:00:00Z",
    "styles": [
      {
        "style_key": "style-1",
        "style_label": "style-1",
        "sort_order": 1,
        "variants": [
          {
            "variant_key": "azul-1",
            "variant_label": "Azul-1",
            "variant_dimensions": {
              "color": "Azul"
            },
            "hero_asset_keys": ["asset_001"],
            "detail_asset_keys": ["asset_002", "asset_003"],
            "sort_order": 1
          }
        ]
      }
    ],
    "listing_level_asset_keys": []
  }
}
```

### 5.1 顶层字段

`catalog_structure`

- 必填，对象

### 5.2 `catalog_structure` 字段

- `schema_version`
  - 必填
  - 字符串
  - 当前固定 `"1"`

- `category_key`
  - 必填
  - 字符串
  - 语义上等于顶层 `product_type`

- `product_key`
  - 必填
  - 字符串
  - 必须等于顶层 `product_key`

- `mapping_status`
  - 必填
  - 枚举：`ready | degraded | invalid`

- `mapping_source`
  - 必填
  - 字符串
  - 用于标识结构生成策略版本

- `generated_at`
  - 必填
  - UTC 时间戳字符串

- `styles`
  - 必填
  - 数组

- `listing_level_asset_keys`
  - 必填
  - 数组
  - 存放未归属到具体 variant 的 listing 级图片

### 5.3 `style` 字段

- `style_key`
  - 必填
  - 字符串
  - 稳定键

- `style_label`
  - 必填
  - 字符串
  - 展示值

- `sort_order`
  - 可选
  - 整数

- `variants`
  - 必填
  - 数组

### 5.4 `variant` 字段

- `variant_key`
  - 必填
  - 字符串
  - 稳定键

- `variant_label`
  - 必填
  - 字符串
  - 展示值

- `variant_dimensions`
  - 必填
  - 对象
  - 首期主语义为颜色变体，至少支持 `color`
  - 未来可扩 `size`、`pattern`、`material`

- `hero_asset_keys`
  - 必填
  - 数组
  - 每项必须引用 `media_assets[].asset_key`

- `detail_asset_keys`
  - 必填
  - 数组
  - 每项必须引用 `media_assets[].asset_key`

- `sort_order`
  - 可选
  - 整数

## 6. 生成规则

### 6.1 输入优先级

生成 `catalog_structure` 时，输入优先级如下：

1. 已存在且合法的 `catalog_structure`
2. `media_assets`
3. 顶层旧 `variants` 仅作为补充信息
4. 未来若增加 `media_assets[].style_key`，则优先于路径派生

### 6.2 `asset_key` 规则

- `media_assets[].asset_key` 已存在时保留
- 缺失时自动补齐稳定键
- 首期建议算法：
  - `sha1(source_path + "|" + variant_key + "|" + sub_role)` 截断后生成

### 6.3 `style_key` 规则

- 优先使用未来显式字段 `media_assets[].style_key`
- 否则从 `source_path` 路径段中识别 `style-\d+`
- 无法识别时回退为 `default-style`

### 6.4 `variant_key` 规则

- 优先使用 `media_assets[].variant_key`
- 缺失时回退为 `default-variant`

### 6.5 `variant_label` 与 `variant_dimensions` 规则

- `variant_label` 首期默认等于原始 `variant_key` 的展示值
- `variant_dimensions.color`
  - 首期优先从 `variant_key` 推断
  - 若顶层旧 `variants` 含颜色信息，可用于补充
- 无法稳定补出颜色时允许 `variant_dimensions = {}`

### 6.6 hero/detail 归类规则

- `sub_role == hero` 优先归入 `hero_asset_keys`
- 否则回退到 `roles` 中的 `hero`
- 其余归入 `detail_asset_keys`

### 6.7 listing 级图片规则

无法稳定归属到具体 variant 的图片：

- 不丢弃
- 写入 `listing_level_asset_keys`
- 同时将 `mapping_status` 降级为 `degraded`

## 7. 状态与校验口径

### 7.1 `mapping_status`

- `ready`
  - 结构完整
  - 引用完整
  - 不需要依赖默认退化键

- `degraded`
  - 使用了 `default-style` 或 `default-variant`
  - 或存在 listing 级未归类图片

- `invalid`
  - 缺关键字段
  - key 冲突
  - 资产引用失效
  - schema 不被支持

### 7.2 校验规则

每个商品至少校验：

- `catalog_structure` 存在
- `schema_version` 可识别
- `category_key == product_type`
- `product_key == 顶层 product_key`
- `styles[].style_key` 唯一
- 同一 `style` 内 `variant_key` 唯一
- 所有 `hero_asset_keys/detail_asset_keys/listing_level_asset_keys` 均能在 `media_assets.asset_key` 中找到
- 同一 `asset_key` 不得同时归属多个 variant 的 hero/detail 集合
- `mapping_status` 与真实退化情况一致

## 8. 兼容策略

### 8.1 保留旧字段，但降级为兼容层

以下字段继续保留：

- `localized_texts`
- `attributes`
- `detail_content`
- `media_assets`
- 顶层旧 `variants`

但它们不再是默认层级阅读入口。

### 8.2 三阶段迁移

#### 阶段 1：回填

- 给所有商品补 `asset_key`
- 批量生成 `catalog_structure`

#### 阶段 2：切换默认读口径

默认读侧统一切换到 `catalog_structure`：

- CLI
- API
- Web

#### 阶段 3：收紧

- 所有结构相关写入都自动重建 `catalog_structure`
- 若结构缺失或失效，默认读侧不再静默回退旧逻辑

## 9. CLI 读取规则

### 9.1 默认规则

CLI 默认只读 `catalog_structure`。

不允许默认再从：

- `media_assets.variant_key`
- `source_path`
- 顶层旧 `variants`

临时拼层级。

### 9.2 默认失败规则

若出现以下情况，CLI 默认直接报错：

- `catalog_structure` 缺失
- `mapping_status == invalid`
- `schema_version` 不支持

错误文案应明确指向重建动作，例如：

- `catalog_structure missing or invalid; run product structure rebuild --product-key <key>`

### 9.3 调试例外

仅在显式调试/原始模式下允许看到旧层：

- `--raw`
- `--show-legacy`
- `--debug`

### 9.4 最小命令集

建议新增：

- `product structure rebuild --product-key <key>`
- `product structure rebuild --all`
- `product structure validate --product-key <key>`

## 10. CLI 写入规则

所有会影响层级结构的写入命令，统一执行顺序：

1. 写入旧事实源字段
2. 重建 `catalog_structure`
3. 校验
4. 落盘
5. 输出状态

应触发重建的写入包括：

- intake/create
- patch 改 `product_type`
- patch 改 `media_assets`
- 未来 patch 改显式 `style_key`
- 未来媒体替换或变体编辑命令

## 11. API 读取规则

### `GET /api/catalog`

- 摘要从 `catalog_structure` 计算
- `style_count`
- `variant_count`
- `media_count`

### `GET /api/products/{product_key}`

- 返回完整读模型
- 必须包含 `catalog_structure`

### `GET /api/products/{product_key}/media`

- 直接返回 `catalog_structure.styles`
- 不再现场调用旧的媒体分组推理

### `GET /api/products/{product_key}/raw`

- 仅 debug 模式
- 允许同时查看 canonical 与 legacy

## 12. Web 读取规则

Web 默认只读 `catalog_structure`：

- 品类：`category_key`
- 商品：`product_key` 与标题
- style：`styles[]`
- 颜色变体：`variants[]`
- 图片：通过 `hero_asset_keys/detail_asset_keys` 回查 `media_assets`

禁止在 Web 中继续：

- 从 `source_path` 临时推 style
- 从 `media_assets.variant_key` 临时推变体
- 直接展示旧 `variants`

## 13. 风险与控制

| 风险 | 影响 | 控制措施 |
|---|---|---|
| 历史商品缺显式 style | style 分组不稳定 | 允许 `default-style`，并标记 `degraded` |
| 顶层旧 `variants` 与媒体归属冲突 | 颜色变体解释不一致 | 以 `media_assets` 归属为主，旧 `variants` 仅补标签 |
| 部分历史图片缺 `asset_key` | 结构无法稳定引用图片 | 阶段 1 统一回填稳定 `asset_key` |
| 未来增加 size 维度 | schema 被迫重做 | 通过 `variant_dimensions` 扩展，不改树形骨架 |
| 读侧继续偷读旧字段 | 使用者看到多个结构口径 | 默认读侧统一只读 `catalog_structure`，缺失即失败 |

## 14. 结论

本次建议正式采纳：

- 在 `product.json` 中新增 `catalog_structure`
- `catalog_structure` 成为 `品类 -> 商品 -> style -> 颜色变体` 的唯一 canonical 结构
- `CLI/API/Web` 默认统一只读该结构
- 旧字段保留但退为兼容层
- 所有结构相关写入后自动重建该结构
- 结构缺失或失效时，CLI 默认直接报错，不允许静默回退

这是当前约束下改动最小、稳定性最高、最不容易让使用者混乱的方案。
