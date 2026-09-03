# Paris Color Mapping Design

## Goal

把 Paris 平台的固定颜色值映射能力正式固化到 `product-core` 商品入库链路中：

- 商品入库 / 推理时，自动为每个 `style -> color` 生成默认 Paris 颜色映射
- 映射依据不是拍脑袋的文本规则，而是“颜色占比分析 + 本地 LLM 决策”
- 映射结果持久化到 `product.json`
- 当图片更新后，可重新基于当前图片重推理 Paris 颜色
- Meli 颜色逻辑不受影响，仍可保留自定义颜色值

## Scope

本设计只覆盖 Paris 固定颜色值映射能力，不处理其他平台的强约束属性。

包含：

- 颜色占比分析引擎正式化
- Paris 颜色 option 全量导出与 registry 化
- 本地 LLM 决策映射
- `product.json` 持久化字段合同
- CLI 重推理能力
- 后续 UI 按钮的底层服务能力

不包含：

- 直接改 Paris 上架 payload
- 直接改 Browser UI
- style/listing 的平台拆分策略
- Meli 颜色逻辑改造

## Problem Statement

Paris 平台的颜色属性只能填平台固定 option 值，不能像 Meli 一样自由写自定义颜色。当前问题有两个：

1. 商品入库时没有稳定的 Paris 颜色默认映射
2. 图片更新后，没有能力按新图片重新推理颜色映射

现有临时脚本 [analyze_paris_colors.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/tmp/analyze_paris_colors.py) 证明了“量化颜色占比”这个方向是对的，但它仍是诊断脚本，不适合直接进入正式主链路。

## Existing Capability Assessment

### What The Current Script Does Well

现有脚本会：

- 下载 Paris 变体 hero 图
- 使用 ImageMagick 把图片量化成 8 色
- 统计主要颜色占比
- 输出类似 `Blanco:53.9% + Gris:35.2%` 的诊断结果

这一层对单色、低复杂度商品足够有价值，适合作为正式引擎的基础。

### Why It Is Not Sufficient As Final Decision Logic

现有脚本不够直接应对复杂商品颜色识别，原因是：

1. 仍位于 `paris-ops/workspace/tmp/`，且带有硬编码凭证，不可进入正式链路
2. 使用固定 RGB 阈值分类，难以稳定处理：
   - `Azul` / `Azul Marino`
   - `Rosado` / `Rosado Pastel` / `Palo Rosa` / `Rosado Nude`
   - `Gris` / `Ceniza` / `Gris Perla` / `Grafito`
3. 没有可靠的前景分离，白底图、阴影、边框会污染主色占比
4. 基本只看单张图，不会做多图聚合
5. 不会从 Paris 289 个固定颜色值中选最终 option，也没有候选 / 置信度 / 理由

结论：

- 当前脚本适合作为“颜色信号提取器”的原型
- 不适合作为最终 Paris 颜色决策器

## Chosen Approach

采用三层架构：

1. **Color Analysis Engine**
   - 负责从当前商品图片中提取结构化颜色信号
   - 不直接下平台颜色结论

2. **Paris Color Registry**
   - 负责加载、标准化 Paris 全量颜色 option
   - 供候选粗筛与运营导出使用

3. **Paris Color Mapper**
   - 先基于规则粗筛候选
   - 再由本地 LLM 在候选集合上做最终颜色映射决策

这比“让 LLM 直接看原图 + 从 289 个值盲选”更稳定，也比“纯规则直接映射”更能处理复杂花色与边界色。

## Canonical Storage Boundary

### Main Product Data Boundary

`product.json` 的平台无关商品主数据保持不变：

- `catalog_model`
- `catalog_structure`
- 通用 `attributes`
- 通用 `localized_texts`

### Paris Mapping Boundary

Paris 强约束颜色映射单独存储到渠道映射层：

- `channel_mappings.paris`

### Hierarchy Boundary

Paris 颜色映射按 `style -> color` 持久化。

原因：

- Paris 的颜色声明本质上是 color-level，而不是 size-level
- 同一 `style + color` 下的多个 size 应共享同一个 Paris 颜色值
- 避免同色不同尺码重复写入与重复重推理

## Field Contract

建议在 `product.json` 中新增如下结构：

```json
{
  "channel_mappings": {
    "paris": {
      "color_mapping_version": "1",
      "color_options_snapshot": {
        "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060",
        "source_path": "/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/longsee/pim/color-options.full.production.json",
        "snapshot_hash": "sha1:...",
        "loaded_at": "2026-07-08T10:00:00+08:00"
      },
      "styles": [
        {
          "style_key": "style-1",
          "colors": [
            {
              "color_key": "style-1--azul",
              "color_label": "azul",
              "paris_color_mapping": {
                "status": "mapped",
                "selected": {
                  "option_id": "f65e2cb9-d140-431b-bced-c557469d3840",
                  "label": "Azul Marino"
                },
                "confidence": 0.89,
                "reason": "palette_blue_dominant + color_label_azul + paris_option_match",
                "candidates": [
                  {
                    "option_id": "f65e2cb9-d140-431b-bced-c557469d3840",
                    "label": "Azul Marino",
                    "score": 0.89
                  },
                  {
                    "option_id": "4837c831-05b4-11ec-83c7-0242ac140002",
                    "label": "Azul [ 400 ]",
                    "score": 0.83
                  }
                ],
                "analysis": {
                  "hero_assets_used": ["a1"],
                  "detail_assets_used": ["a2", "a3"],
                  "background_white_pct": 34.1,
                  "dominant_colors": [
                    {"name": "Azul", "pct": 48.2},
                    {"name": "Blanco", "pct": 22.1},
                    {"name": "Gris", "pct": 14.7}
                  ],
                  "media_revision": "sha1:..."
                },
                "inference": {
                  "engine": "local-llm",
                  "model": "local-model-id",
                  "inferred_at": "2026-07-08T10:05:00+08:00"
                }
              }
            }
          ]
        }
      ]
    }
  }
}
```

### Status Values

`paris_color_mapping.status` 只保留以下四种：

- `mapped`
- `needs_review`
- `unmapped`
- `stale`

语义：

- `mapped`：已选出默认 Paris 颜色，可直接给下游使用
- `needs_review`：有建议值，但置信度低
- `unmapped`：当前未能选出可用值
- `stale`：图片已变更，旧映射需要重推理

## Paris Color Option Source

Paris 颜色属性事实：

- 颜色属性 ID：`705bb298-6558-425c-9a4c-3e1b65c73060`
- 生产 Seller Center 可查询到 `289` 个颜色 option
- 原始快照已存在于：
  [color-options.full.production.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/longsee/pim/color-options.full.production.json)

这份快照是正式 registry 的输入来源，不再要求运营反复翻历史文档。

## Architecture

### Layer 1: Color Analysis Engine

新模块：

- `product-core/tool-src/src/core/color_analysis_engine.py`

职责：

- 输入：`style_key + color_key` 对应的 hero/detail 资产
- 输出：结构化颜色信号

输出示例：

```json
{
  "background_white_pct": 31.5,
  "dominant_colors": [
    {"name": "Azul", "pct": 48.2},
    {"name": "Blanco", "pct": 22.1},
    {"name": "Gris", "pct": 14.7}
  ],
  "foreground_palette": [
    {"name": "Azul", "pct": 61.3},
    {"name": "Gris", "pct": 18.4}
  ],
  "hsv_summary": {
    "dominant_hue": 221.4,
    "mean_saturation": 72.1,
    "mean_value": 146.9
  },
  "hero_assets_used": ["a1"],
  "detail_assets_used": ["a2", "a3"],
  "media_revision": "sha1:..."
}
```

### Analysis Rules

- hero 权重大于 detail
- 推荐默认权重：
  - hero：`0.7`
  - detail 总权重：`0.3`
- 如果 hero 白底占比过高，自动降低 hero 权重
- 允许聚合多图，而不是只看第一张图
- 复杂花色输出多色占比，不强制收敛为单色标签

### Layer 2: Paris Color Registry

新模块：

- `product-core/tool-src/src/core/paris_color_registry.py`

职责：

- 读取原始 Paris 颜色快照
- 生成规范化 registry
- 支持：
  - 按 label 查找
  - 按 family 查找
  - 按 shade 查找
  - 输出 json/csv 给运营使用

推荐 registry 结构：

```json
{
  "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060",
  "options": [
    {
      "option_id": "f65e2cb9-d140-431b-bced-c557469d3840",
      "label": "Azul Marino",
      "normalized_tokens": ["azul", "marino"],
      "family": "blue",
      "shade": "dark",
      "aliases": ["navy", "azul oscuro"]
    }
  ]
}
```

### Layer 3: Paris Color Mapper

新模块：

- `product-core/tool-src/src/core/paris_color_mapper.py`

职责：

- 读取颜色分析结果
- 读取商品 `color_label` / 标题 / facts
- 基于 registry 先做规则粗筛
- 再让本地 LLM 在候选集合中做最终决策

输入：

- `product_type`
- `style_label`
- `color_label`
- `dominant_colors`
- `background_white_pct`
- `hsv_summary`
- `candidate_options`

输出：

- `selected`
- `candidates`
- `confidence`
- `reason`
- `status`

### Candidate Coarse Filtering

为了避免 LLM 在 289 个颜色值中盲选，必须先做候选粗筛。

示例：

- `azul` → 蓝色系优先
- `rosado` → 粉色系优先
- `gris` → 灰色系优先
- `verde` → 绿色系优先

复杂花色场景下，palette 信号优先于单纯文本标签。

## Ingestion Flow

### Draft Infer

在 `draft infer` 阶段：

1. 基于 draft 的 `media_inputs` 和推导出的 `catalog_model`
2. 对每个 `style -> color` 运行 `color_analysis_engine`
3. 运行 `paris_color_mapper`
4. 把中间结果写入 inference/review 产物

### Approve

在 `approve` 阶段：

- 将最终 Paris 颜色映射持久化写入 `product.json -> channel_mappings.paris`

不改变其他平台逻辑，不影响 Meli。

## Re-Inference Flow

图片更新后，应支持基于当前图片重推理 Paris 颜色。

必须先做 CLI / service 能力，再考虑 UI 按钮。

### CLI

建议命令：

```bash
product-core product paris-color infer --product-key <key>
product-core product paris-color infer --product-key <key> --style-key <style> --color-key <color>
```

行为：

- 读取当前 `product.json`
- 按当前 `media_assets` 重新跑颜色分析
- 重新运行本地 LLM 映射
- 覆盖指定 color node 的 `paris_color_mapping`
- 更新 `analysis.media_revision`
- 写审计日志

### Future UI

后续 Browser 可在 color-level 视图增加：

- `Re-infer Paris Color`

但这只是 CLI/service 的前端触发器，不应自带一套独立逻辑。

## CLI And Tooling

### Paris Color Option Export

建议新增命令：

```bash
product-core paris color-options export --format json
product-core paris color-options export --format csv
product-core paris color-options normalize --source <snapshot.json>
```

用途：

- 运营查看全量 Paris 颜色值
- 推理器读取 registry
- 对齐历史颜色映射排查

### Product Mapping Commands

建议新增命令：

```bash
product-core product paris-color show --product-key <key>
product-core product paris-color infer --product-key <key>
product-core product paris-color infer --product-key <key> --style-key <s> --color-key <c>
```

## File Layout

建议新增 / 修改文件：

- Create: `product-core/tool-src/src/core/color_analysis_engine.py`
- Create: `product-core/tool-src/src/core/paris_color_registry.py`
- Create: `product-core/tool-src/src/core/paris_color_mapper.py`
- Create: `product-core/tool-src/src/core/paris_color_mapping_store.py`
- Modify: `product-core/tool-src/src/core/infer.py`
- Modify: `product-core/tool-src/src/core/approve.py`
- Modify: `product-core/tool-src/src/core/export_channel_input.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Create: `product-core/workspace/config/paris/color-options.registry.json` or generated equivalent

## Export / Projection Rule

对 Paris 下游导出时：

- 不按 size variant 重复寻找颜色值
- 只按 `style_key + color_key` 找 `paris_color_mapping.selected`
- size 维度自动继承 color-level 映射

这保证主数据稳定，避免同色多尺码颜色声明不一致。

## Error Handling

### Hard Fail

这些场景直接失败：

- Paris registry 不可加载
- 颜色快照格式非法
- 指定 `style_key/color_key` 不存在

### Soft Fail

这些场景不阻塞商品主数据，但会把颜色状态置为 `needs_review` 或 `unmapped`：

- 分析图片不足
- palette 与文本标签冲突
- LLM 候选分数接近
- 复杂花色难以收敛

## Testing Strategy

### Color Analysis Engine Tests

- 纯色商品
- 白底商品
- 花色 / 印花商品
- hero/detail 多图聚合
- 白底高占比 hero 自动降权

### Registry Tests

- 能读取 289 个 option
- json/csv 导出稳定
- family / shade / alias 归一化有效

### Mapper Tests

- 蓝色系映射
- 粉色系映射
- 灰色系映射
- 低置信度场景进入 `needs_review`

### Persistence Tests

- 写入 `style -> color`
- 不重复写入 size
- 图片 revision 变化后旧结果可标记 `stale`

### CLI Tests

- `product paris-color infer`
- `product paris-color show`
- `paris color-options export`

## Risks And Mitigations

### Risk 1: LLM Blind Choice

问题：

- 直接让 LLM 从 289 个值中盲选不稳定

措施：

- 必须先做候选粗筛

### Risk 2: White Background Pollution

问题：

- 白底图会冲淡真实主色

措施：

- 前景分离
- background white ratio 统计
- hero 高白底时降权

### Risk 3: Complex Pattern Ambiguity

问题：

- 花色商品难以强行收敛成唯一颜色

措施：

- 输出多色占比
- 允许 `needs_review`
- 保留候选列表与理由

### Risk 4: Coupling UI To Logic

问题：

- 如果先做 UI 按钮，容易形成第二套逻辑

措施：

- 先做 CLI / service
- UI 只做触发层

## Recommendation

采用以下正式方案：

1. 将临时颜色分析脚本吸收为正式 `color_analysis_engine`
2. 将 Paris 289 个固定颜色值导出并标准化成 registry
3. 在 `draft infer` 阶段自动生成默认 Paris 颜色映射
4. 在 `approve` 时写入 `product.json -> channel_mappings.paris`
5. 颜色映射按 `style -> color` 存储，size 继承
6. 提供 `product paris-color infer` CLI 做图片更新后的重推理
7. 后续 Browser 按钮只调用同一条底层能力
