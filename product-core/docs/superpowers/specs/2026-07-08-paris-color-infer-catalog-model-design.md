# Paris Color Infer Catalog Model Realignment Design

## Goal

根治 `product paris-color infer` 对历史 `media_assets` 字段口径的依赖，把 Paris 颜色推理输入统一收敛到 `catalog_model`，并让命令在发现结构问题时输出完整问题清单后整体失败。

## Problem

当前 `product paris-color infer` 虽然枚举的是 `catalog_model.styles[].colors[]`，但真正取图时仍回头扫描 `media_assets`，并假设：

- `media_assets[*].color_key == catalog_model.styles[].colors[].color_key`
- `asset_scope` / `color_key` / `sub_role` 在历史商品上完整存在

这对新商品通常成立，但对已迁移到 `catalog_model`、却仍保留旧媒体元数据的商品不成立。结果是：

- 商品明明已有 `catalog_model`
- color/size 节点下也有 hero/detail 绑定
- 但 `infer` 仍报 `No hero images ... skipping`
- 命令表面成功，实际未生成任何 `channel_mappings.paris`

`cortina-bano-doble-capa` 就是该类问题的实证样本。

## Chosen Approach

采用四条硬约束：

1. `catalog_model` 是 Paris 颜色推理唯一真源
2. 不再从 `media_assets.color_key` 反推颜色归属
3. 不再 `skip` 单个坏节点，而是扫描完全部节点后整体失败
4. `channel_mappings.paris.styles[].colors[].color_key` 统一使用产品域原生 `color_key`

## Field Contract

### Source Of Truth

Paris 颜色推理只允许读取：

- `catalog_model.styles[].style_key`
- `catalog_model.styles[].style_label`
- `catalog_model.styles[].colors[].color_key`
- `catalog_model.styles[].colors[].color_label`
- `catalog_model.styles[].colors[].hero_asset_keys`
- `catalog_model.styles[].colors[].detail_asset_keys`
- `catalog_model.styles[].colors[].sizes[].hero_asset_keys`
- `catalog_model.styles[].colors[].sizes[].detail_asset_keys`

`media_assets` 只允许承担 `asset_key -> source_path` 的字典作用，不再承担层级归属语义。

### Paris Mapping Key Contract

统一后：

- `catalog_model.styles[].colors[].color_key` 例：`azul`
- `channel_mappings.paris.styles[].colors[].color_key` 也写 `azul`

不再写 `style-1--azul` 这种复合 key。

原因：

- style 维度已经由 `styles[].style_key` 隔离
- 复合 key 会导致 `get` / `upsert` / `show` / `infer` / stale 检查之间出现双口径

## Media Resolution Rules

新增共享读层，把 `style/color` 节点解析成稳定的推理输入：

1. 读取 color-level `hero_asset_keys` / `detail_asset_keys`
2. 再读取该 color 下所有 size-level `hero_asset_keys` / `detail_asset_keys`
3. 保持首次出现顺序做稳定去重
4. 用 `asset_key` 回查 `media_assets`
5. 从对应资产读取 `source_path`

输出形状：

```json
{
  "style_key": "style-1",
  "style_label": "style-1",
  "color_key": "azul",
  "color_label": "Azul",
  "hero_asset_keys": ["asset_1"],
  "detail_asset_keys": ["asset_2", "asset_3"],
  "hero_paths": ["/abs/path/hero.jpg"],
  "detail_paths": ["/abs/path/detail-1.jpg", "/abs/path/detail-2.jpg"]
}
```

## Failure Model

`product paris-color infer` 改为“两阶段”：

### Phase 1: Full Validation Scan

扫描目标商品全部 `style/color` 节点，收集问题但不写回。

问题码至少包括：

- `missing_catalog_model`
- `invalid_catalog_model`
- `missing_hero_assets`
- `asset_key_not_found_in_media_assets`
- `source_path_missing`
- `source_file_not_found`
- `duplicate_style_color_node`

### Phase 2: All-Or-Nothing Inference

- 如果 Phase 1 有任意问题：输出完整问题清单，`exit 2`，且不写任何 `channel_mappings.paris`
- 如果全部通过：才执行颜色分析、候选筛选、LLM/确定性决策、写回

## CLI Behavior

`product paris-color infer --product-key <key>`

新行为：

- 成功：逐节点打印 `mapped` / `needs_review`，最后写回 product
- 失败：打印完整结构问题清单，最后 `exit 2`
- 不再出现 `WARNING: ... skipping` 后命令仍成功的假阳性

## Shared Code Boundary

新增共享模块，例如：

- `product-core/tool-src/src/core/paris_color_node_reader.py`

职责：

- 校验 `catalog_model`
- 解析全部 `style/color` 节点
- 聚合 color/size 资产
- 把 `asset_key` 映射为真实图片路径
- 返回结构问题报告

调用方：

- `cli/main.py` 的 `product paris-color infer`
- `core/approve.py` 的 Paris fallback

这样两条链路使用完全相同的输入口径。

## Compatibility Strategy

本次不做旧 `media_assets` 口径兜底。

原因：

- 用户已明确要求“遇到问题才能发现”
- 继续兜底只会把历史脏契约留在主链路
- 失败暴露出来后，才能系统修商品数据或结构生成器

兼容策略仅保留一条：

- 旧商品只要 `catalog_model` 和 `media_assets(asset_key -> source_path)` 自洽，就能跑

## Testing Strategy

至少补四类测试：

1. color-level hero/detail 节点可推理
2. 只有 size-level hero/detail 的节点也可推理
3. 缺 hero 的多个颜色节点会汇总报错并整体失败
4. `channel_mappings.paris` 写回使用原生 `color_key`

## Non-Goals

本轮不处理：

- Paris 上架 payload 改造
- Browser UI 按钮
- catalog_model 自动修复历史商品
- media_assets 大规模 backfill

## Success Criteria

满足以下条件即视为完成：

1. `cortina-bano-doble-capa` 可直接跑 `product paris-color infer`
2. 没有任何 `skip`
3. 若商品存在结构问题，命令输出完整问题清单并 `exit 2`
4. `approve` fallback 与 CLI infer 使用同一读层
5. `channel_mappings.paris.styles[].colors[].color_key == catalog_model.styles[].colors[].color_key`
