# Paris Color Mapping Guide

## Overview

Paris平台要求颜色属性只能使用平台固定的 option 值（共约 289 个选项），不能自由填写自定义颜色。
本模块为 product-core 商品入库链路提供自动化的 Paris 颜色映射能力。

## Architecture

三层架构：

1. **Color Analysis Engine** — 从商品图片提取结构化颜色信号（主色占比、前景色、HSV 摘要）
2. **Paris Color Registry** — 加载并规范化 Paris 全量颜色 option（label → family/shade/alias）
3. **Paris Color Mapper** — 先规则粗筛候选，再由本地 LLM 在候选上做最终决策

## Data Storage

Paris 颜色映射存储在 `product.json → channel_mappings.paris`：

```json
{
  "channel_mappings": {
    "paris": {
      "color_mapping_version": "1",
      "color_options_snapshot": {...},
      "styles": [{
        "style_key": "style-1",
        "colors": [{
          "color_key": "azul",
          "color_label": "azul",
          "paris_color_mapping": {
            "status": "mapped",
            "selected": {"option_id": "...", "label": "Azul Marino"},
            "confidence": 0.89,
            "reason": "palette_blue_dominant + color_label_azul",
            "candidates": [...],
            "analysis": {...},
            "inference": {
              "engine": "local-llm",
              "model": "local-model-id",
              "inferred_at": "2026-07-08T10:05:00+08:00"
            }
          }
        }]
      }]
    }
  }
}
```

### Status Values

| Status | Meaning |
|--------|---------|
| `mapped` | 已选出默认 Paris 颜色，直接可用 |
| `needs_review` | 有建议值，但置信度低 |
| `unmapped` | 未能选出可用值 |
| `stale` | 图片已变更，需重推理 |

## CLI Commands

### Export Paris Color Options

```bash
# JSON format
product-core paris color-options export --format json

# CSV format
product-core paris color-options export --format csv
```

### Show Product Mapping

```bash
product-core product paris-color show --product-key <key>
```

### Re-Infer Paris Color Mapping

```bash
# All color nodes
product-core product paris-color infer --product-key <key>

# Specific style + color node only (uses raw color_key)
product-core product paris-color infer --product-key <key> --style-key style-1 --color-key azul
```

## Integration Points

- **draft infer**: 自动为每个 `style → color` 节点生成默认映射
- **approve**: 将映射写入 `product.json → channel_mappings.paris`
- **export channel-input**: 输出时包含 Paris 颜色映射

## Known Limitations

- 颜色分析基于 Pillow（Python Imaging Library），不使用 ImageMagick
- LLM 只消费结构化颜色分析摘要，不做全图推理
- LLM 不可用时自动回退到确定性最佳候选
- Meli 颜色逻辑不受影响
- 不支持 listing-level 颜色映射
