# 详情页文本工程化二期方案：既有事实层上的 SEO / GEO 表达增强

## 目标

在**不扩展事实层 schema** 的前提下，把现有 `product-core` 详情页文本系统从“结构正确、事实受控”提升到“表达颗粒度更细、SEO/GEO 更有效”。

本方案的边界非常明确：

- 不新增标准化 facts 字段
- 不要求 `product-ingest` 新增原始信息抽取规则
- 不要求渠道侧先实现 `description_platform`
- 只在既有 facts 之上，最大化：
  - 语义组合
  - section 粒度
  - FAQ 查询意图
  - SEO/GEO 投影质量

换句话说，本方案不是“补更多事实”，而是“把现有事实组织得更像一个搜索与 AI 可消费的知识表达系统”。

---

## 一、问题判断

当前详情页工程化一期已经解决：

- 结构计划先于正文生成
- detail block 有 `source_facts`
- review / approve / export / eval 已闭环
- unknown section / intent 与 required section 缺失会被结构合同拦截

但它仍存在一个明显上限：

- section 过粗
- FAQ intent 过泛
- SEO/GEO block 更像“摘要附属物”，还不像“搜索与问答投影层”
- 对“材质肤感”“使用场景”“体感差异”的表达，仍停留在粗粒度 facts 的直接展开

这会导致：

1. SEO 侧内容虽然正确，但**长尾查询覆盖度不足**
2. GEO 侧虽然有 `answer_summary` 和 `citation_facts`，但**问答意图不够细**
3. 同一组 facts 在不同 product type 上表达层次相似，**区分度不够**
4. 站点层即便拿到 `detail_content`，也较难进一步投影成更强的 query-answer 资产

因此，二期优化的核心不是“再放宽 LLM”，而是：

> 在不改 facts schema 的前提下，引入一层更细的**语义组合与查询意图工程**。

---

## 二、钱学森工程控制论下的二期目标

### 1. 一期与二期的分工

一期负责：

- 让详情页文本成为正式主数据状态
- 让结构、审核、导出、评估闭环

二期负责：

- 让既有 facts 在表达层被榨干
- 让 SEO/GEO 的“有效性”提升，而不仅是“正确性”

### 2. 二期的控制目标

详情页文本系统在二期需要增加三层增强：

- **语义组合层**
  - 把离散 facts 先组合成可复用语义单元
- **查询意图层**
  - 把 FAQ / GEO 从泛 intent 升级成 query-shaped intent
- **投影层**
  - 从完整 detail blocks 投影出更适合搜索和 AI 引用的派生资产

### 3. 不变的控制原则

二期仍严格遵守：

- 不允许绕过 facts 层自由发挥
- 不允许把 SEO/GEO 需求反向污染 facts schema
- 不允许因为想“写得更像人”而削弱可追溯性
- 不允许站点或渠道需求直接改写主数据正文结构

---

## 三、核心思路：在 facts 之上新增“语义组合层”

### 1. 为什么需要语义组合层

当前 facts 多为离散字段，例如：

- `main_material=acrylic`
- `season_usage=autumn_winter`
- `thermal_hint=True`
- `pattern=geometric`
- `shape=rectangular`

如果直接让 section 和 FAQ 基于这些原子字段写文案，就容易得到：

- 正确
- 但很薄
- 且不同 product type 的表达模式高度相似

因此，需要在 plan 阶段先把 facts 组合成更细的“语义簇”。

### 2. 二期新增的中间状态

新增非持久化、可重建的中间状态：

```json
{
  "detail_semantic_clusters": {
    "material_positioning": "acrylic_warm_fashion",
    "season_scene_cluster": "autumn_winter_daily",
    "visual_style_cluster": "geometric_rectangular",
    "bundle_value_cluster": "two_piece_bath_set"
  }
}
```

这些不是新 facts，不写回长期主数据 schema，只作为：

- detail plan 的输入增强
- detail copy 的结构语义增强
- eval 的中间解释层

### 3. cluster 的来源

cluster 只能由：

- 已有 normalized facts
- `detail_page_profile` 里的规则

确定性派生，不能由 LLM 自行命名。

---

## 四、把粗 section 改成更细的语义 block

### 1. 当前问题

当前 `detail_plan.py` 的 block 主要是：

- `summary`
- `material_use`
- `size_spec`
- `care`
- `scene`
- `set_content`

这在一期足够，但对 SEO/GEO 不够细。

### 2. 二期原则

不增加新 facts，但允许：

- 增加更细的 section id
- 为每个 section 定义更窄的语义角色
- 让不同 product type 使用不同 block taxonomy

### 3. 推荐的细化方向

#### `shawl`

从：

- `material_use`
- `scene`

细化为：

- `material_texture_positioning`
- `season_layering_scene`
- `size_and_drape`
- `visual_pattern_signal`

#### `cortina_bano`

从：

- `material_use`
- `scene`

细化为：

- `material_and_water_use`
- `bathroom_fit_scene`
- `size_and_coverage`
- `structure_feature`

#### `toalla-y-toallon`

从：

- `material_use`
- `set_content`

细化为：

- `cotton_touch_and_absorbency`
- `bath_use_scene`
- `set_composition`
- `size_and_daily_use`

### 4. 关键点

这不是要求新增字段，而是：

- 用现有 facts 组合出更细的表达骨架
- 让 block 更接近用户查询意图
- 让 SEO/GEO 可以从 block 直接投影，而不是再做二次猜测

---

## 五、把 FAQ 从泛 intent 升级为 query-shaped intent

### 1. 当前问题

当前 FAQ 主要围绕：

- `usage`
- `size`
- `care`
- `material`
- `quantity`

这能保证结构完整，但问答意图过粗。

### 2. 二期目标

FAQ intent 不再只表达“主题类别”，而要表达“用户会怎么问”。

### 3. 推荐 intent 方向

#### `shawl`

- `season_fit`
- `warmth_usage`
- `size_and_drape`
- `style_match`

#### `cortina_bano`

- `bathroom_fit`
- `water_use`
- `size_fit`
- `minimal_style_match`

#### `toalla-y-toallon`

- `daily_bath_use`
- `set_usage`
- `touch_absorbency`
- `washing_frequency`

### 4. FAQ 的工程化要求

每个 query intent 仍必须：

- 从既有 facts 派生
- 绑定 `source_facts`
- 经 `detail_plan` 先显式计划

不允许 LLM 临场发明新的问题类别。

---

## 六、把 SEO / GEO 从附属块升级为“投影层”

### 1. 当前问题

当前：

- `seo.meta_description`
- `seo.focus_terms`
- `geo.answer_summary`
- `geo.citation_facts`

已经存在，但仍偏“正文附属结果”。

### 2. 二期目标

二期要把 SEO / GEO 看成从完整 detail blocks 投影出来的**派生资产层**。

### 3. SEO projection

从完整 detail blocks 投影：

- `meta_description`
- `focus_terms`
- `long_tail_terms`
- `section_snippets`

要求：

- 不是单纯重复 `pdp_summary`
- 要覆盖更接近搜索查询的词组组合

### 4. GEO projection

从完整 detail blocks 投影：

- `answer_summary`
- `faq_answer_cards`
- `citation_statements`
- `fact_pairs_for_quote`

要求：

- 更接近 AI 搜索会直接抓取和引用的问答结构
- 每个可引用 statement 必须能追溯到明确 `source_facts`

---

## 七、`detail_page_profile` 二期扩展

在既有 `detail_page_profile` 上扩展以下能力：

```json
{
  "detail_page_profile": {
    "version": "v2",
    "semantic_clusters": {
      "material_positioning": ["main_material", "thermal_hint", "softness_hint"],
      "season_scene_cluster": ["season_usage", "usage_hint", "likely_product_form"]
    },
    "section_templates": {
      "material_texture_positioning": ["main_material", "softness_hint", "thermal_hint"],
      "season_layering_scene": ["season_usage", "likely_product_form", "target_gender"]
    },
    "faq_query_intents": [
      "season_fit",
      "touch_absorbency",
      "bathroom_fit"
    ],
    "seo_projection_rules": {
      "focus_term_pairs": [["main_material", "likely_product_form"], ["color", "pattern"]],
      "meta_description_blocks": ["summary", "material_texture_positioning"]
    },
    "geo_projection_rules": {
      "answer_source_blocks": ["summary", "material_texture_positioning"],
      "quote_fact_pairs": [["main_material", "softness_hint"], ["size_scheme_hint", "usage_hint"]]
    }
  }
}
```

### 必须注意

- 这是在现有 `detail_page_profile` 之上的二期扩展，不替代一期字段
- 所有新增配置都必须由规则驱动，不允许藏在 prompt 字符串里

---

## 八、评估体系也要升级

### 1. 当前评估够“安全”，不够“有效”

当前评估主要验证：

- grounding
- required sections
- FAQ quality
- GEO summary
- unsupported claims

这适合一期，但二期还需要衡量“表达是否足够细”。

### 2. 建议新增指标

- `scenario_coverage_ok`
- `material_expression_depth_ok`
- `query_intent_coverage_ok`
- `long_tail_term_coverage_ok`
- `quote_density_ok`
- `semantic_cluster_used_ok`

### 3. 评估逻辑

这些指标仍然不能依赖人工主观判断，而应尽量转化为：

- section presence
- fact-pair usage
- query-intent presence
- projection completeness

---

## 九、实施优先级

如果坚持“不扩 facts，只 maximize 工程化”，建议按这个顺序实施：

1. 新增 `semantic cluster` 派生层
2. 细化 section taxonomy
3. 细化 FAQ query intents
4. 新增 SEO/GEO projection rules
5. 补二期评估指标

原因很简单：

- facts 不变时，最大提升来自“怎样组织事实”
- 不来自“怎样把 prompt 写得更长”

---

## 十、结论

你之前判断“使用场景、材质肤感不够细，SEO/GEO 可能不够有效”，方向是对的。

更准确的说法是：

> 当前系统不是 facts 完全不够，而是还没有把既有 facts 的组合价值、查询价值和投影价值榨干。

二期方案的重点 therefore 是：

- 不扩 facts schema
- 扩表达工程层
- 把离散 facts 提升为：
  - semantic clusters
  - finer section taxonomy
  - query-shaped intents
  - SEO/GEO projections

这样可以在保持事实受控的前提下，把详情页文本系统从“结构正确”推到“搜索和 AI 引用更有效”。
