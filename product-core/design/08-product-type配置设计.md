# `product_type` 配置设计

## 目的
通用商品管理不能依赖一个超大统一模板，否则每新增一个商品类别，都要修改核心代码和核心数据结构。

更稳的方式是：
- 核心实体稳定
- 商品差异下沉到 `product_type` 配置

本文件用于定义：
- `product_type` 的职责
- 配置结构
- 首批 `leggings` 与 `shawl` 样例

## 设计原则
- `product_type` 是内部商品原型，不是渠道类目。
- `product_type` 只描述“通用商品事实需要什么”，不描述“Mercado Libre 最终怎么发”。
- 不把 `category_id`、`listing_type_id`、`SIZE_GRID_ID` 这类渠道字段写进配置。

## `product_type` 的作用
每个 `product_type` 负责定义 4 件事：
- 最小必填槽位
- LLM 推断重点
- 审核重点
- 文案生成重点

这样 CLI 在运行时就知道：
- `draft intake` 至少要收什么
- `draft infer` 应重点看哪些事实
- `draft review` 哪些字段必须人工看

## 配置文件建议位置

```text
tool-src/src/runtime/product_types/
  leggings.json
  shawl.json
```

当前阶段先按 JSON 配置，不先做数据库或动态注册。

## 通用配置结构

```json
{
  "product_type": "shawl",
  "labels": {
    "zh-CN": "披肩",
    "es-CL": "chal"
  },
  "required_slots": [],
  "optional_slots": [],
  "llm_inference_focus": {
    "text": [],
    "image": []
  },
  "review_required_fields": [],
  "default_media_roles": [],
  "default_variant_strategy": "",
  "copy_profile": {
    "title_must_include": [],
    "description_focus": []
  }
}
```

## 字段说明

### `required_slots`
定义用户最小输入里必须出现的槽位。

说明：
- 这里是“输入槽位”，不是最终属性字段。
- 例如 `main_material` 可以是必填槽位，但最终可能落入 `attributes.main_material`。

### `optional_slots`
定义当前阶段可以先不收，但若有则应保留的槽位。

### `llm_inference_focus`
定义推断重点。

分为：
- `text`
- `image`

原因：
- 有些事实更适合从文字推断
- 有些事实更适合从图片推断

### `review_required_fields`
定义哪些字段即使 LLM 有结果，也必须人工审核。

### `default_media_roles`
定义该商品类型常见图片角色。

### `default_variant_strategy`
定义默认的业务变体处理策略。

可选值建议：
- `single_item`
- `color_variants`
- `size_variants`
- `color_size_variants`

注意：
- 这是业务变体策略，不是渠道 variation 策略。

### `copy_profile`
定义标题和描述生成时应强调的内容。

新增字段（design/15 标题模板工程化）：
- `title_template`：槽位序列定义，如 `["P", "T", "M", "Sz", "C"]`。有此字段时，标题由模板引擎确定性生成，不由 LLM 自由创作。
- `title_slot_mapping`：每个槽位的取值来源定义，支持 `product_type_label`/`field`/`intake_text`/`derived` 四种 source。

当 `title_template` 存在时，`title_must_include` 不再生效（模板已显式定义标题结构）。
详见 `design/15-标题模板工程化设计.md`。

## 首批样例一：`leggings`

```json
{
  "product_type": "leggings",
  "labels": {
    "zh-CN": "打底裤",
    "es-CL": "calza"
  },
  "required_slots": [
    "sale_format",
    "units_per_pack",
    "images",
    "target_gender",
    "main_material",
    "color_or_colors",
    "raw_user_description",
    "brand",
    "model"
  ],
  "optional_slots": [
    "size_hint",
    "body_fit_range",
    "secondary_material",
    "package_dimensions",
    "package_weight",
    "warranty_notes"
  ],
  "llm_inference_focus": {
    "text": [
      "season_usage",
      "size_scheme_hint",
      "thermal_hint"
    ],
    "image": [
      "waist_rise",
      "shape",
      "pattern",
      "has_pockets"
    ]
  },
  "review_required_fields": [
    "localized_texts.title.es-CL",
    "waist_rise",
    "shape",
    "pattern"
  ],
  "default_media_roles": [
    "hero",
    "detail"
  ],
  "default_variant_strategy": "color_variants",
  "copy_profile": {
    "title_must_include": [
      "product_type",
      "target_gender",
      "thermal_hint",
      "size_scheme_hint"
    ],
    "description_focus": [
      "material",
      "fit_range",
      "thermal_usage",
      "colors"
    ]
  }
}
```

### 解释
- 打底裤的颜色通常是业务变体。
- 腰型、裤长、是否有口袋更适合从图片推断。
- 西语标题必须人工看，因为它直接影响后续渠道展示。

## 首批样例二：`shawl`

```json
{
  "product_type": "shawl",
  "labels": {
    "zh-CN": "披肩",
    "es-CL": "chal"
  },
  "required_slots": [
    "sale_format",
    "units_per_pack",
    "images",
    "main_material",
    "color_or_colors",
    "raw_user_description"
  ],
  "optional_slots": [
    "shape_hint",
    "width",
    "length",
    "package_dimensions",
    "package_weight",
    "warranty_notes"
  ],
  "llm_inference_focus": {
    "text": [
      "season_usage",
      "target_gender",
      "softness_or_warmth_hint"
    ],
    "image": [
      "pattern",
      "shape",
      "with_fringes",
      "likely_product_form"
    ]
  },
  "review_required_fields": [
    "localized_texts.title.es-CL",
    "pattern",
    "shape",
    "with_fringes",
    "likely_product_form"
  ],
  "default_media_roles": [
    "hero",
    "front_flat",
    "back_flat"
  ],
  "default_variant_strategy": "single_item",
  "copy_profile": {
    "title_must_include": [
      "likely_product_form",
      "target_gender",
      "main_material",
      "color"
    ],
    "description_focus": [
      "material",
      "pattern",
      "shape",
      "season_usage"
    ]
  }
}
```

### 解释
- 披肩类单色单品经常不需要业务变体。
- 图案、流苏、矩形形状这类更适合从图片推断。
- `likely_product_form` 例如 `shawl`、`scarf`、`poncho`，不能直接自动入正式库。

## 未来新增品类的扩展方式

### 只新增配置，不动核心实体
例如未来新增：
- `towel`
- `underwear`
- `pillow`
- `blanket`

新增时只需要：
- 新建一个 `product_type` 配置文件
- 定义该类型最小输入槽位
- 定义 LLM 推断重点
- 定义审核重点

### 什么时候才需要改核心代码
只有在新增品类引入了全新流程类型时才改核心代码，例如：
- 必须 OCR 包装成分表
- 必须解析尺寸表图片
- 必须多图对比正反面差异

## 与 CLI 的配合关系

### `draft intake`
读取 `required_slots`，决定最少需要哪些参数或哪些交互问题。

### `draft infer`
读取 `llm_inference_focus`，决定：
- 文本 prompt 关注点
- 图片 prompt 关注点

### `draft review`
读取 `review_required_fields`，决定哪些字段必须打上 `pending-review`。

### `draft approve`
检查阻塞字段是否全部处理完成。

## 当前结论
`product_type` 配置是这套通用商品 CLI 能否长期扩展的关键。

后续新增商品类别时，优先新增配置，而不是修改：
- 核心 JSON 契约
- 核心 CLI 主链路
- 核心商品实体模型

这样才能保证：
- 主流程稳定
- 品类差异可扩展
- 新类别不会反向破坏已验证过的商品类型

## 业务关键字段规则（新增）
业务关键字段（如品牌、型号等）**不得**以 ad-hoc `--fact` 方式飘浮进入系统。它们必须进入 `product_type` 合同：

1. **在 `required_slots` 中声明**：品牌（`brand`）、型号（`model`）等业务核心字段应明确列为必填槽位。
2. **在 `allowed_text_fields` 中声明**：确保这些字段可以通过 `product_patch` 进行创建和修改。
3. **泛化验证**：`intake.py` 必须使用泛化槽位验证（见 intake 实现），而不是硬编码字段映射。只要在 `required_slots` 中声明，验证就自动生效。
4. **示例**：`leggings` 产品类型已包含 `brand` 和 `model` 为 `required_slots`，而 `secondary_material` 保持在 `optional_slots` 中，不强制录入。`,
