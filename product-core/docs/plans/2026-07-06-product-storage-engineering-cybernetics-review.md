# Product-Core 商品存储系统工程控制论复盘与修复方案

日期：2026-07-06

## 1. 问题定义

当前 `product-core` 的商品主数据系统，已经暴露出一组同源问题：

- `style` 坍缩：`style_specs/style_codes`、磁盘目录、`media_assets`、`catalog_structure.styles` 之间不一致
- 变体维度丢失：颜色与尺寸、图案等维度被压扁进 `variant_key`
- hero 语义混乱：`listing-level` 图片与 `variant-level` 图片混存
- 孤儿文件泛滥：媒体物化后没有回收和一致性治理
- 浏览器可观测性不足：大量正式字段没有进入读模型或页面
- 重建链路不稳定：`rebuild` 依赖启发式推导，可能把已有好结构再次覆盖坏

这些问题不是独立 bug，而是同一个系统在“状态定义、观测、控制、反馈”四个环节同时失稳。

## 2. 用工程控制论建模

### 2.1 被控对象

被控对象不是页面，也不是单个 JSON，而是“商品正式主数据系统”：

```text
运营输入 -> draft/intake -> approve/materialize -> product.json
        -> catalog_structure/read-model -> API/Web/CLI
```

### 2.2 参考输入

系统真正要跟踪的参考输入是：

- 商品层级：`品类 -> 商品 -> style -> 颜色 -> 尺寸`
- 图片语义：`listing hero/detail` 与 `variant hero/detail/size_chart`
- 商品属性：标题、属性、详情、来源、版本
- 一致性要求：磁盘、JSON、导出、浏览器看到的是同一个结构

### 2.3 状态变量

当前系统里，状态被分散在多处：

- `media_assets`
- `style_codes`
- `style_specs`
- `catalog_structure`
- 磁盘 `media/style-*`
- 浏览器读模型

这意味着系统没有单一主状态，而是有多套并行状态。

### 2.4 观测器

当前观测器包括：

- `catalog_structure.validate`
- 浏览器 API / 页面
- 孤儿文件扫描

但观测器是失真的：

- 浏览器丢掉 `style_label / variant_label / variant_dimensions`
- 页面只看 `style_key / variant_key`
- `catalog_structure` 只表达 `style -> variant`，不能表达 `颜色 -> 尺寸`

### 2.5 控制器

当前控制器包括：

- `intake.py`
- `approve.py`
- `product_media_storage.py`
- `catalog_structure.py`

问题在于，控制器接收到的输入维度不足，却承担了过多“猜”的工作：

- `intake` 输入没有显式 `style_key`
- 没有 `asset_scope`
- 没有颜色、尺寸、图案的正式轴定义
- `catalog_structure.rebuild()` 又要从 `variant_key` 反推维度

这属于典型的“输入欠定，控制器启发式补全”。

### 2.6 扰动

主要扰动源：

- 历史商品脏数据
- 手工补图、重复归一化
- 原图命名不完全规范
- listing 图与 variant 图混存
- 不同阶段命令可反复覆盖同一状态

## 3. 根因复盘

## 3.1 根因一：系统没有单一真相源

当前至少有四套“谁代表 style”的真相：

1. `style_specs/style_codes`
2. `media_assets.style_key`
3. `catalog_structure.styles`
4. 磁盘 `media/style-*`

其中 [catalog_structure.py](../../tool-src/src/core/catalog_structure.py) 的重建逻辑只认 `media_assets`，不认 `style_specs`。  
所以一旦 `media_assets.style_key` 丢了，重建就会把整个商品坍缩为 1 个 style。

这解释了：

- `boxer-nino-001`
- `cojin-polyester-40x40-001`
- `alfombra-terciopelo-polyester-001`
- `cortina-bano-regular`

## 3.2 根因二：控制输入欠定，系统不可控

当前 `intake` 结构只支持：

- `source_path`
- `variant_key`
- `sub_role`

不支持：

- `asset_scope`: listing / style / color / size
- `style_key / style_code / style_label`
- `color`
- `size`
- `pattern`
- `sort_order`

这意味着多 style、多颜色、多尺寸商品，在进入正式主数据前就已经丢失控制维度。  
后续任何 `approve / normalize / rebuild` 都只能靠猜。

## 3.3 根因三：模型错配

系统真实业务层级应是：

```text
style -> color -> size
```

但当前正式结构是：

```text
style -> variant
```

尺寸、颜色、图案被塞入：

- `variant_key`
- `variant_dimensions`（且通常是从 `variant_key` 推导）

这导致：

- 无法稳定表达“尺寸属于颜色之下”
- 无法区分颜色 hero 和尺寸 leaf
- 无法稳定 round-trip

## 3.4 根因四：观测器失真

虽然工具层已经能写出：

- `style_label`
- `variant_label`
- `variant_dimensions`

但浏览器读模型在 [catalog_structure_reader.py](../../app-src/src/product_core_app/services/catalog_structure_reader.py) 中把这些信息丢掉了。  
页面模板 [product_detail.html](../../app-src/src/product_core_app/web/templates/product_detail.html) 只展示 `style_key / variant_key`。

这导致系统已经有的结构，运营也看不到，进而形成二次误操作和重复修复。

## 3.5 根因五：控制回路缺少一致性反馈与回收机制

现在没有正式闭环来回答：

- JSON 引用了什么
- 磁盘上存在什么
- 哪些是孤儿
- 哪些是歧义 hero
- 哪些 style 元数据和结构不一致

因此媒体每次迁移、转码、归一化后，系统都在积累残余误差。  
孤儿文件不是附带问题，而是系统没有回授整形。

## 4. 方案选择

### 方案 A：继续在现有 `media_assets + catalog_structure` 上打补丁

优点：

- 改动最小

缺点：

- 仍然没有单一主状态
- 仍然靠启发式 rebuild
- 无法稳定表达 `颜色 -> 尺寸`

结论：不采用。

### 方案 B：保留 `style -> variant`，只在 UI 上展示 `variant_dimensions`

优点：

- 浏览器问题可以快速缓解

缺点：

- 只改善可见性，不解决存储根因
- 多维变体关系仍是伪结构

结论：作为止血措施可以做，但不能作为终局。

### 方案 C：引入新的 canonical 商品结构作为唯一正式主状态

优点：

- 单一真相源
- 可稳定表达 `style -> color -> size`
- `media_assets`、`catalog_structure`、浏览器读模型都可改成派生层

缺点：

- 需要一次明确的 schema 升级和迁移

结论：采用。

## 5. 推荐架构

### ADR-001：引入 `catalog_model` 作为唯一正式结构真相

状态：Accepted

在 `product.json` 中新增：

```json
{
  "catalog_model": {
    "schema_version": "2",
    "axes_order": ["color", "size"],
    "listing_assets": {
      "hero_asset_keys": [],
      "detail_asset_keys": []
    },
    "styles": [
      {
        "style_key": "style-1",
        "style_code": "8137",
        "style_label": "Style 8137",
        "style_description": "男童平角内裤 8137 款",
        "sort_order": 1,
        "colors": [
          {
            "color_key": "azul",
            "color_label": "Azul",
            "sort_order": 1,
            "hero_asset_keys": [],
            "detail_asset_keys": [],
            "sizes": [
              {
                "size_key": "m",
                "size_label": "M",
                "variant_key": "azul-m",
                "axes": {
                  "color": "Azul",
                  "size": "M"
                },
                "hero_asset_keys": [],
                "detail_asset_keys": [],
                "size_chart_asset_keys": []
              }
            ]
          }
        ]
      }
    ]
  }
}
```

规则：

- `catalog_model` 是唯一可编辑正式结构
- `style_codes/style_specs` 废止为派生或迁移辅助字段
- `catalog_structure` 退化为浏览器/导出投影，不再是正式结构真相

### ADR-002：`media_assets` 退化为媒体注册表，不再承载层级语义

状态：Accepted

`media_assets` 只保存媒体注册信息：

- `asset_key`
- `source_path`
- `origin_source_path`
- `checksum`
- `width/height`
- `mime`
- `created_at`

不再把 `style_key / variant_key` 作为唯一层级真相。

层级关系一律放在 `catalog_model` 的节点里通过 `asset_key` 引用。

### ADR-003：区分 `listing asset` 与 `variant asset`

状态：Accepted

像 `toalla-y-toallon-cotton-set-002` 这类商品，必须允许：

- listing-level hero：如 `comb1.jpg`
- color-level hero：如每个颜色自己的折叠毛巾图

否则系统会把不同语义的图强行塞进一个 hero 概念里，导致混乱。

## 6. 修复方案

### Phase 0：止血

目标：在不继续扩大污染的前提下冻结系统。

1. 禁止对带有 `style_specs/style_codes` 但 `media_assets.style_key` 不完整的商品执行通用 `product structure rebuild`
2. 新增 `product doctor` 报告：
   - style 元数据与结构不一致
   - listing-level 与 variant-level 图混存
   - 孤儿文件
   - 外部路径 / 非 media 目录路径
3. 浏览器立即补回只读展示：
   - `style_label`
   - `variant_label`
   - `variant_dimensions`
   - `listing_level_asset_keys`
   - `style_specs/style_codes`

### Phase 1：升级写入合同

目标：让系统可控。

把 `draft intake` 的媒体输入改为强结构化 manifest，至少支持：

```json
{
  "source_path": "...",
  "asset_scope": "listing|style|color|size",
  "style_key": "style-1",
  "style_code": "8137",
  "style_label": "Style 8137",
  "color_key": "azul",
  "color_label": "Azul",
  "size_key": "m",
  "size_label": "M",
  "pattern_key": "rayado",
  "pattern_label": "Rayado",
  "role": "hero|detail|size_chart",
  "sort_order": 1
}
```

规则：

- 多 style / 多颜色 / 多尺寸商品禁止使用扁平 `--image`
- 必须通过 manifest 或等价 JSON 文件导入
- `approve` 不再猜 style / color / size

### Phase 2：引入 canonical compiler

目标：把“正式真相”和“消费投影”分层。

编译链：

```text
catalog_model + media_registry
    -> compile_catalog_structure()
    -> compile_browser_read_model()
    -> compile_channel_export_input()
```

要求：

- 编译是纯函数
- 可重复
- 幂等
- 不得覆盖 `catalog_model`

### Phase 3：存量商品迁移

目标：把现有 21 个商品分级迁移。

分组：

- A 类：可自动迁移
  - 结构单一，命名清楚，style 未坍缩
- B 类：半自动迁移
  - 有磁盘 style 目录，但 JSON 已坍缩
  - 如 `boxer / cojin / alfombra / cortina`
- C 类：人工确认迁移
  - 存在 listing hero 与 variant hero 混存
  - 或存在图义歧义
  - 如 `toalla`

迁移器职责：

1. 从现有 `style_specs/style_codes`、目录结构、文件名、旧 `media_assets` 生成候选 `catalog_model`
2. 输出差异报告给运营确认
3. 确认后写入新结构
4. 重编译 `catalog_structure`

### Phase 4：浏览器重构

目标：让观测器不再失真。

界面规则：

- 第一层：style tabs
- 第二层：color tabs
- 第三层：size tabs（如果该颜色下存在多个尺寸）
- 单独展示：
  - listing hero/detail
  - style spec
  - color spec
  - size spec

页面必须展示：

- `style_code / style_label / style_description`
- `color_label`
- `size_label`
- `variant axes`
- `mapping_status`
- `listing assets`
- `orphan / warning / degraded diagnostics`

### Phase 5：闭环治理

目标：形成稳定反馈环。

新增命令：

- `product doctor --product-key ...`
- `product doctor --all`
- `product media gc --dry-run`
- `product media gc --apply`
- `product reconcile --product-key ...`

诊断项：

- style 元数据一致性
- color-size 层级完整性
- hero 冲突
- 孤儿文件
- 外部路径
- 编译幂等性

## 7. 成功判据

系统修复完成后，必须满足：

1. `style` 真相源只有一个：`catalog_model`
2. `catalog_structure` 为只读编译产物
3. 多维变体可以明确表达为 `style -> color -> size`
4. `listing hero` 与 `variant hero` 不再混淆
5. 浏览器展示的层级和正式主数据完全一致
6. `rebuild/normalize` 不会再把好结构压坏
7. 孤儿文件率降到可控：
   - 正式商品：0 孤儿或仅保留显式归档目录
8. 对同一商品重复运行编译：
   - 输出结构 hash 不变

## 8. 当前建议

推荐按以下顺序推进：

1. 先做 Phase 0 止血
2. 立即补浏览器读模型和模板，让运营能看见真实结构
3. 并行设计 `catalog_model` schema
4. 先迁移 `boxer / cojin / cortina / alfombra / toalla`
5. 最后统一上 `doctor + gc + reconcile`

## 9. 一句话结论

当前问题的根因，不是某几个商品录错图，而是系统把“商品层级结构”做成了派生猜测，而不是正式主状态。  
修复方向必须从“补兼容”转成“建立唯一正式结构真相，再让导出、浏览器、诊断都从它派生”。
