# 核心 JSON 契约

## 目的
把 `product-core/` 当前阶段最小可实现的数据契约先定下来，避免后续一边写 CLI、一边反复改商品结构。

当前契约遵循 4 个原则：
- 先文件化，不上数据库。
- 先覆盖最小主链路：最小输入、LLM 推断、审核、入库。
- 先保留字段来源与审核状态。
- 不把 Mercado Libre 字段名直接写入通用主数据。

## 契约范围
当前阶段只固定 5 类核心文件：
- `intake.json`
- `inference.json`
- `review.json`
- `approval.json`
- `product.json`

其余文件如：
- `variants.json`
- `media-index.json`
- `descriptions.json`
- `measurements.json`
- `attributes.json`

可以在下一阶段再拆分；本阶段先允许聚合在 `product.json` 中，避免过早切碎。

## 草稿目录结构

```text
workspace/state/drafts/<draft_id>/
  intake.json
  inference.json
  review.json
  approval.json
```

## 正式商品目录结构

```text
workspace/state/products/<product_key>/
  product.json
  media/
    raw/
    processed/
```

## 1. `intake.json`
表示用户最小输入快照。

### 作用
- 保留用户原始输入，不被 LLM 覆盖。
- 为后续重复推断提供原始依据。
- 让审核阶段能区分“用户明确给了什么”。

### 必填字段
- `draft_id`
- `created_at`
- `product_type`
- `sale_format`
- `units_per_pack`
- `source_language`
- `input_text`
- `media_inputs`

### 示例
```json
{
  "draft_id": "draft-20260505-leggings-001",
  "created_at": "2026-05-05T14:10:00+08:00",
  "product_type": "leggings",
  "sale_format": "unit",
  "units_per_pack": 1,
  "source_language": "zh-CN",
  "input_text": {
    "name_zh": "女士打底裤",
    "user_description": "仿羊绒女士打底裤，均码，深蓝和黑色，适合冬天穿。"
  },
  "hard_facts": {
    "main_material_hint": "spandex",
    "colors": ["azul_oscuro", "negro"],
    "target_gender": "female",
    "size_hint": "one_size"
  },
  "media_inputs": [
    {
      "asset_key": "img-b",
      "source_path": "workspace-import://leggings/b.png",
      "role_hint": "hero"
    },
    {
      "asset_key": "img-bk",
      "source_path": "workspace-import://leggings/bk.png",
      "role_hint": "hero"
    }
  ]
}
```

## 2. `inference.json`
表示本地 LLM 推断结果。

### 作用
- 保留 LLM 补全结果，不直接覆盖用户输入。
- 提供候选属性、候选文案、候选变体结构。

### 必填字段
- `draft_id`
- `generated_at`
- `model_info`
- `field_suggestions`
- `localized_text_suggestions`
- `missing_fields`

### 示例
```json
{
  "draft_id": "draft-20260505-leggings-001",
  "generated_at": "2026-05-05T14:15:00+08:00",
  "model_info": {
    "provider": "local-llm",
    "model": "qwen3-32b",
    "temperature": 0.2
  },
  "field_suggestions": {
    "shape": {
      "value": "full_length",
      "source": "llm",
      "confidence": 0.84,
      "evidence": ["img-b", "img-bk"]
    },
    "waist_rise": {
      "value": "high",
      "source": "llm",
      "confidence": 0.81,
      "evidence": ["img-b", "img-bk"]
    },
    "pattern": {
      "value": "solid",
      "source": "llm",
      "confidence": 0.93,
      "evidence": ["img-b", "img-bk"]
    },
    "has_pockets": {
      "value": false,
      "source": "llm",
      "confidence": 0.79,
      "evidence": ["img-b", "img-bk"]
    }
  },
  "localized_text_suggestions": {
    "title": {
      "zh-CN": "女士保暖打底裤均码",
      "es-CL": "Calza De Dama Térmica Talla Única"
    },
    "short_description": {
      "zh-CN": "适合冬季穿着的女士均码打底裤。",
      "es-CL": "Calza térmica de dama, talla única, ideal para temporada fría."
    }
  },
  "variant_suggestions": [
    {
      "variant_key": "azul-oscuro-unica",
      "variant_dimensions": {
        "color": "azul_oscuro",
        "size": "one_size"
      },
      "media_refs": ["img-b"]
    },
    {
      "variant_key": "negro-unica",
      "variant_dimensions": {
        "color": "negro",
        "size": "one_size"
      },
      "media_refs": ["img-bk"]
    }
  ],
  "missing_fields": [
    "package_weight",
    "package_dimensions"
  ]
}
```

## 3. `review.json`
表示待审核稿。

### 作用
- 聚合用户输入与 LLM 推断。
- 显式标记字段来源、置信度、当前建议值。
- 作为人工审核页面或 CLI 输出的直接来源。

### 必填字段
- `draft_id`
- `generated_at`
- `review_summary`
- `field_decisions`
- `blocking_missing_fields`

### 示例
```json
{
  "draft_id": "draft-20260505-leggings-001",
  "generated_at": "2026-05-05T14:18:00+08:00",
  "review_summary": {
    "product_type": "leggings",
    "is_ready_for_approval": true
  },
  "field_decisions": {
    "main_material": {
      "value": "spandex",
      "source": "user",
      "confidence": 1.0,
      "review_status": "accepted"
    },
    "waist_rise": {
      "value": "high",
      "source": "llm",
      "confidence": 0.81,
      "review_status": "pending"
    },
    "pattern": {
      "value": "solid",
      "source": "llm",
      "confidence": 0.93,
      "review_status": "pending"
    },
    "title.es-CL": {
      "value": "Calza De Dama Térmica Talla Única",
      "source": "llm",
      "confidence": 0.77,
      "review_status": "pending"
    }
  },
  "blocking_missing_fields": [],
  "non_blocking_missing_fields": [
    "package_weight",
    "package_dimensions"
  ]
}
```

## 4. `approval.json`
表示审核结果快照。

### 作用
- 记录哪些字段被接受、修改或拒绝。
- 为正式入库提供可追溯审批记录。

### 必填字段
- `draft_id`
- `approved_at`
- `approved_by`
- `approval_result`
- `field_decisions`

### 示例
```json
{
  "draft_id": "draft-20260505-leggings-001",
  "approved_at": "2026-05-05T14:25:00+08:00",
  "approved_by": "huangweiding",
  "approval_result": "approved",
  "notes": "确认高腰、纯色和西语标题候选可入库。",
  "field_decisions": {
    "waist_rise": {
      "final_value": "high",
      "decision": "accepted"
    },
    "pattern": {
      "final_value": "solid",
      "decision": "accepted"
    },
    "title.es-CL": {
      "final_value": "Calza De Dama Térmica Talla Única",
      "decision": "edited"
    }
  }
}
```

## 5. `product.json`
表示正式入库后的通用商品主数据。

### 作用
- 作为渠道工具消费的稳定商品事实入口。
- 只保存已审核通过的数据。
- 不再保留“待确认”的字段值。

### 必填字段
- `product_key`
- `version`
- `product_type`
- `status`
- `sale_format`
- `units_per_pack`
- `source_language`
- `localized_texts`
- `attributes`
- `variants`
- `media_assets`

### 示例
```json
{
  "product_key": "leggings-basic-thermal-women-001",
  "version": 1,
  "status": "active",
  "product_type": "leggings",
  "sale_format": "unit",
  "units_per_pack": 1,
  "source_language": "zh-CN",
  "origin": {
    "draft_id": "draft-20260505-leggings-001",
    "approved_by": "huangweiding",
    "approved_at": "2026-05-05T14:25:00+08:00"
  },
  "localized_texts": {
    "title": {
      "zh-CN": "女士保暖打底裤均码",
      "es-CL": "Calza De Dama Térmica Talla Única"
    },
    "short_description": {
      "zh-CN": "适合冬季穿着的女士均码打底裤。",
      "es-CL": "Calza térmica de dama, talla única, ideal para temporada fría."
    }
  },
  "attributes": {
    "target_gender": {
      "value": "female"
    },
    "main_material": {
      "value": "spandex"
    },
    "waist_rise": {
      "value": "high"
    },
    "pattern": {
      "value": "solid"
    },
    "size_scheme": {
      "value": "one_size"
    }
  },
  "variants": [
    {
      "variant_key": "azul-oscuro-unica",
      "variant_dimensions": {
        "color": "azul_oscuro",
        "size": "one_size"
      },
      "media_refs": ["img-b"]
    },
    {
      "variant_key": "negro-unica",
      "variant_dimensions": {
        "color": "negro",
        "size": "one_size"
      },
      "media_refs": ["img-bk"]
    }
  ],
  "media_assets": [
    {
      "asset_key": "img-b",
      "source_path": "workspace/state/products/leggings-basic-thermal-women-001/media/raw/b.png",
      "roles": ["hero"],
      "linked_variant_keys": ["azul-oscuro-unica"]
    },
    {
      "asset_key": "img-bk",
      "source_path": "workspace/state/products/leggings-basic-thermal-women-001/media/raw/bk.png",
      "roles": ["hero"],
      "linked_variant_keys": ["negro-unica"]
    }
  ]
}
```

## 字段约束建议

### `product_key`
- 使用稳定 slug。
- 不包含渠道前缀。
- 不使用 Mercado Libre item id。

### `product_type`
- 使用内部商品原型码。
- 当前建议先从小集合开始：
  - `leggings`
  - `shawl`
  - `towel`

### `sale_format`
- 建议固定内部枚举：
  - `unit`
  - `pack`
  - `set`

### `units_per_pack`
- 永远显式存储。
- 即使 `sale_format = unit`，也要求保存为 `1`。

### `localized_texts`
- 只保存已审核通过的文案。
- 草稿阶段的西语候选不要直接覆盖正式文本。

### `attributes`
- 使用内部属性码。
- 结构上不出现 `category_id`、`listing_type_id`、`picture_id` 等渠道字段。

## 后续扩展方向

### 下一阶段可拆分的稳定文件
当 `product.json` 变大后，可拆为：
- `variants.json`
- `attributes.json`
- `descriptions.json`
- `media-index.json`
- `measurements.json`

### 下一阶段可补的统一字典
- `attribute-definitions.json`
- `product-type-profiles.json`
- `localized-enum-labels.json`

## 当前结论
这套契约的重点不是“一次建模到完美”，而是：
- 先让 CLI 能从最小输入走到正式入库
- 先让审核链路闭环
- 先把语言、来源、审核状态这三类关键元信息固定下来

这样后续无论增加多少新商品类型，还是对接多少渠道，都不必推翻当前主模型。
