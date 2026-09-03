# 商品主数据 CLI 与审核入库设计

## 背景
当前已经完成两类 Mercado Libre 实测：
- 服饰底装类：`MLC440654`
- 披肩围巾类：`MLC440256`

实测证明了两件事：
- 用户掌握的往往是少量硬事实与自然语言描述，而不是完整的结构化商品档案。
- 渠道最终要求的字段很多，但其中大量字段并不适合让用户手填，更适合由本地 LLM 基于图片、自然语言和少量硬事实先补全成待审核稿。

因此，`product-core/` 不应要求用户一开始就维护完整商品 JSON，而应先提供一个“最小输入 -> LLM 补全 -> 人工审核 -> 入库”的主链路。

## 目标
- 用户只输入必填信息或自然语言描述。
- 本地 LLM 自动补全非必填字段，生成结构化待审核稿。
- 审核通过后，再写入通用商品主数据。
- 通用商品主数据保持渠道无关，由 `mercado-ops/` 等渠道工具消费。

## 不做的事
- 不在本模块里直接调用 Mercado Libre 创建商品。
- 不在本模块里管理 OAuth、token、店铺库存、店铺价格、店铺订单。
- 不要求当前阶段引入数据库、服务端或中心化后台。

## 设计原则
- 先文件化落地，再考虑数据库。
- 先支持人工审核，不让 LLM 直接入正式库。
- 先保存“用户原始输入”和“LLM 推断结果”，不只保存最终值。
- 属性名与实体关系保持渠道无关，不把 Mercado Libre 字段名直接写进主模型。
- 文本存储采用“语言无关事实 + 多语言文案层”双层模型。

## 核心能力

### 1. 最小输入采集
CLI 只要求用户提供最少必要信息。

当前建议分两层：
- 全局最小输入
- 商品类型最小输入

全局最小输入包括：
- 商品类型线索
- 至少一张图片
- 售卖形态
- 已知硬事实
- 自然语言补充说明

商品类型最小输入不按渠道类目定义，而按内部商品原型定义，例如：
- `leggings`
- `shawl`
- `towel`
- `underwear`

这样做的原因是：
- 渠道类目会变，但内部商品原型更稳定。
- 渠道类目由后续适配层再映射。

### 2. 本地 LLM 补全
本地 LLM 负责补全非必填信息，但不直接写正式主数据。

LLM 主要负责：
- 从图片推断颜色、图案、形状、是否有流苏、是否高腰、是否有口袋
- 从自然语言归纳材质、用途、卖点、适用人群
- 生成候选标题素材
- 生成候选描述素材
- 推断缺失但可合理推断的属性候选

LLM 不直接决定：
- 渠道类目
- 渠道刊登类型
- 渠道价格
- 渠道 variation 结构

### 3. 审核稿生成
CLI 生成一份待审核稿，显式区分字段来源：
- `user_confirmed`
- `llm_suggested`
- `derived`
- `missing`

审核稿必须能回答三件事：
- 哪些值是用户明确给的
- 哪些值是 LLM 推断的
- 哪些值仍然缺失，不能入库

### 4. 审核入库
只有人工确认后，审核稿才提升为正式商品主数据。

入库时需要保留：
- 原始输入快照
- LLM 推断快照
- 审核记录
- 最终入库版本

这样后续才能追溯：
- 某个字段为什么是这个值
- 是谁确认的
- 哪个版本生效

## CLI 主链路

### 推荐命令
- `product-core draft intake`
- `product-core draft infer`
- `product-core draft review`
- `product-core draft approve`
- `product-core product show`
- `product-core export channel-input`

### 命令职责

#### `draft intake`
作用：
- 收集最小输入
- 写入草稿目录
- 建立图片引用

输入来源可以是：
- 命令参数
- 交互式录入
- 一个 YAML/JSON 表单
- 一段自然语言描述

#### `draft infer`
作用：
- 调本地 LLM 读取草稿、图片和自然语言
- 产出结构化推断稿

输出不覆盖原始输入，只新增推断层。

#### `draft review`
作用：
- 生成待审核稿
- 按字段显示来源、置信度、缺失项

#### `draft approve`
作用：
- 把审核通过的草稿提升为正式商品主数据
- 写入产品目录
- 记录审批人与审批时间

#### `export channel-input`
作用：
- 输出给渠道工具消费的中间输入
- 例如给 `mercado-ops/` 导出一个 Mercado Libre 发布前输入包

## 通用实体设计

### 1. `Product`
表示一个通用商品主实体，接近 SPU。

负责承载：
- 商品身份
- 商品原型
- 通用属性
- 文案素材
- 图片资产引用

关键字段建议：
- `product_key`
- `product_type`
- `status`
- `source_language`
- `origin_inputs`
- `localized_texts`
- `attributes`
- `media_refs`
- `variant_schema`

### 2. `SellableUnit`
表示一个可售单元定义。

用于表达：
- 单件卖
- 多件装
- 礼盒装

关键字段建议：
- `unit_key`
- `sale_format`
- `units_per_pack`
- `packaging_profile_ref`

说明：
- 这层是商品商业包装定义，不是店铺库存。
- 店铺库存、店铺售价仍属于渠道运营层。

### 3. `Variant`
表示业务变体，而不是渠道 variation。

关键字段建议：
- `variant_key`
- `variant_dimensions`
- `attribute_overrides`
- `media_refs`

例如：
- 打底裤：颜色
- 披肩：单色时可没有变体

### 4. `MediaAsset`
表示图片或视频资源。

关键字段建议：
- `asset_key`
- `source_path`
- `asset_type`
- `roles`
- `linked_variant_keys`
- `checksum`
- `review_status`

`roles` 可包括：
- `hero`
- `front_flat`
- `back_flat`
- `detail`
- `lifestyle`

### 5. `DescriptionBundle`
表示商品文案素材集合。

关键字段建议：
- `highlights`
- `feature_bullets`
- `care_notes`
- `size_notes`
- `warranty_notes`
- `localized_texts`

### 6. `MeasurementProfile`
表示规格与测量信息。

关键字段建议：
- `size_label`
- `body_fit_range`
- `product_dimensions`
- `package_dimensions`
- `weight`
- `unit_system`

说明：
- 服饰、披肩、家居类都可复用，不绑定服装尺码表。

### 7. `AttributeDefinition`
表示内部标准属性定义。

关键字段建议：
- `attribute_code`
- `value_type`
- `is_required_by_product_type`
- `allowed_values`
- `labels`

### 8. `AttributeValue`
表示具体属性值。

关键字段建议：
- `attribute_code`
- `value`
- `value_unit`
- `source`
- `confidence`
- `review_status`

### 9. `Draft`
表示待审核草稿。

关键字段建议：
- `draft_id`
- `product_type`
- `input_snapshot`
- `inference_snapshot`
- `review_snapshot`
- `approval_status`

### 10. `ApprovalRecord`
表示审核入库记录。

关键字段建议：
- `approval_id`
- `draft_id`
- `approved_by`
- `approved_at`
- `field_decisions`
- `notes`

## 实体关系

```text
Draft
  -> Product
  -> ApprovalRecord

Product
  -> SellableUnit
  -> Variant
  -> MediaAsset
  -> DescriptionBundle
  -> MeasurementProfile
  -> AttributeValue

AttributeDefinition
  -> AttributeValue
```

关系说明：
- `Draft` 是入库前态。
- `Product` 是入库后主实体。
- `Variant` 是业务变体表达，不等于渠道 variation。
- `AttributeDefinition` 是标准字典，`AttributeValue` 是商品实例值。

## 必填信息策略

### 不建议做成“全站统一超大必填表”
因为不同商品类别差异很大，未实测品类还很多。

更稳的做法是：
- 保留一组全局必填
- 每个 `product_type` 再定义自己的最小必填槽位

### 全局必填槽位
- `product_type`
- `sale_format`
- `units_per_pack`
- `images`
- `raw_user_description`

### 服饰类常见附加必填槽位
- `target_gender`
- `main_material`
- `color`

### 披肩围巾类常见附加必填槽位
- `product_shape_hint`
- `main_material`
- `color`

### 未实测品类的扩展方式
为每个新 `product_type` 定义一个 `required_slots` 配置，而不是修改核心实体。

例如：
- `product-type/leggings.json`
- `product-type/shawl.json`
- `product-type/towel.json`

## 字段来源与审核机制

每个字段都建议带元信息：
- `source`
- `confidence`
- `review_status`
- `evidence`

### `source`
可选值：
- `user`
- `llm`
- `derived`
- `imported`

### `review_status`
可选值：
- `pending`
- `accepted`
- `rejected`
- `edited`

### `evidence`
可以引用：
- 用户原始描述片段
- 图片文件名
- 已知硬事实字段

这一步很重要，因为后续新类别很多，LLM 可能会误判。只有把来源与证据保留下来，审核才稳。

## 语言存储策略

这是当前设计里的关键点。

### 结论
通用商品信息不应只用中文存，也不应直接只用西班牙语存。

建议采用三层表达：
- 语言无关结构层
- 原始输入层
- 多语言文本层

### 1. 语言无关结构层
用于存放：
- 属性代码
- 数值
- 枚举内部码
- 关系结构
- 尺寸重量

例如：
- `main_material = acrylic`
- `pattern = geometric`
- `color_family = black`
- `sale_format = unit`

这一层不直接依赖中文或西班牙语。

### 2. 原始输入层
保留用户原始输入语言，当前大概率是中文。

例如：
- `raw_user_description_zh`
- `source_notes`

这一层的作用是：
- 可追溯
- 方便后续重新推理

### 3. 多语言文本层
专门保存面向展示或渠道的语言文本。

建议至少支持：
- `zh-CN`
- `es-CL`

例如：
- `localized_texts.title.zh-CN`
- `localized_texts.title.es-CL`
- `localized_texts.short_description.zh-CN`
- `localized_texts.short_description.es-CL`

### 为什么不直接只存西班牙语
- 用户当前输入源主要是中文。
- 很多事实是中文供应链信息。
- 未来未必只有西班牙语渠道。

### 为什么不直接只存中文
- Mercado Libre 最终需要西班牙语输出。
- 如果不在主数据层保留西语文本，渠道工具每次都要重新翻译，不稳定。

### 推荐策略
- 事实层存语言无关编码和值。
- 原始输入层保留中文。
- LLM 生成西语候选文本。
- 审核通过后把西语文案写入 `localized_texts.es-CL`。

## 建议的文件化存储结构

当前阶段不引入数据库，先按文件落地。

```text
workspace/
  state/
    drafts/
      <draft_id>/
        intake.json
        inference.json
        review.json
        approval.json
    products/
      <product_key>/
        product.json
        sellable-units.json
        variants.json
        attributes.json
        descriptions.json
        measurements.json
        media-index.json
  exports/
    channel-inputs/
      <channel>/
        <product_key>.json
  tmp/
  logs/
```

### 图片文件建议
图片本体不放在 JSON 旁边直接散落，建议集中索引：

```text
workspace/state/products/<product_key>/media/
  raw/
  processed/
```

而 `media-index.json` 只保存：
- 文件路径
- 角色
- 校验值
- 关联变体

## 与渠道工具的协作方式

`product-core/` 输出的是：
- 商品事实
- 已审核属性
- 图片索引
- 多语言文案
- 可售单元与业务变体

`mercado-ops/` 消费后负责：
- 渠道类目映射
- 渠道属性映射
- 渠道标题最终约束
- 渠道价格与刊登类型
- 渠道图片上传
- 渠道创建与更新

## 对未实测品类的可扩展性设计

### 1. 不把品类差异写死在核心实体里
核心实体保持稳定，新增品类只新增：
- `product_type`
- `required_slots`
- `attribute presets`
- `llm prompt profile`

### 2. 为每个商品原型单独配置
例如：
- `leggings`
- `shawl`
- `scarf`
- `towel`
- `pillow`

每个原型定义：
- 必填槽位
- 常见推断字段
- 图片关注点
- 文案模板

### 3. LLM 提示词按商品原型分配置
不同类别看图重点不同：
- 打底裤更关注颜色、腰型、裤长、口袋
- 披肩更关注图案、形状、流苏、材质观感

因此不应共用一套粗糙 prompt。

## 结合当前实测的两个样例

### 打底裤
用户最小输入可只包括：
- 商品类型：`leggings`
- 图片
- 中文名称
- 主材质
- 颜色
- 尺码说明
- 自然语言描述

LLM 可补全：
- 高腰
- 长裤型
- 是否有口袋
- 图案为纯色
- 西语标题候选
- 西语描述候选

### 披肩
用户最小输入可只包括：
- 商品类型：`shawl`
- 图片
- 中文名称
- 材质
- 颜色
- 售卖形式
- 自然语言描述

LLM 可补全：
- 几何图案
- 矩形
- 有流苏
- `Chal` 候选类型
- 西语标题候选
- 西语描述候选

## 风险与约束

### 风险 1
LLM 可能把渠道概念误写回通用层。

约束：
- 通用层不出现 `category_id`、`listing_type_id`、`picture_id` 这类字段。

### 风险 2
LLM 对图片判断有误。

约束：
- 所有非用户字段必须走审核。
- 字段保留 `source/confidence/evidence`。

### 风险 3
后续新增品类导致模板频繁改动。

约束：
- 核心实体稳定。
- 品类差异下沉到 `product_type` 配置层。

## 当前建议的最小落地顺序
1. 先定义 `Draft`、`Product`、`MediaAsset`、`AttributeDefinition`、`AttributeValue` 五个核心 JSON 契约。
2. 先支持两个 `product_type`：
   - `leggings`
   - `shawl`
3. 先实现 4 个 CLI 命令：
   - `draft intake`
   - `draft infer`
   - `draft review`
   - `draft approve`
4. 先导出一个给 `mercado-ops/` 消费的中间输入包，不直接做更多渠道。

## 当前结论
`product-core/` 应该被设计成一个“最小输入、LLM 补全、人工审核、结构化入库”的通用商品主数据工具，而不是一个要求用户手填完整商品 JSON 的系统。

通用商品信息的最佳存储策略不是“全中文”或“全西语”，而是：
- 结构事实层：语言无关
- 原始输入层：保留中文
- 文案展示层：保留多语言，至少含 `es-CL`

这样既能服务当前 Mercado Libre 上架，也不会把通用商品主数据永久锁死在单一语言和单一渠道上。
