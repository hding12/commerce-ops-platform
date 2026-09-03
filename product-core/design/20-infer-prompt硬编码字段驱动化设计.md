# Infer Prompt 硬编码字段驱动化设计

## 问题

`_build_text_prompt`、`_build_image_prompt`、`_build_value_constraints` 中 LLM 的输出字段列表和品类特定规则全部硬编码，导致：

1. **噪声注入** — 每个品类看到所有字段，包含大量无关项（浴巾看到 `has_pockets`、`waist_rise`）
2. **缺失品类特有字段** — `style`、`usage_hint`、`softness_hint` 等品类特有字段不出现在 prompt 中
3. **品类规则混入通用代码** — shawl 特有规则（shape 优先 rectangular、标题用 chal）硬编码在 infer.py 中

## 设计

### 方案

三管齐下：字段列表动态化 + 品类规则提取 + 测试覆盖。方案 B（中等范围）。

## 配置 Schema 变更

`product_type.json` 新增 2 个可选数组字段：

```
image_prompt_rules: string[]
copy_prompt_rules: string[]
```

各品类变更：

| 品类 | image_prompt_rules | copy_prompt_rules |
|------|-------------------|-------------------|
| shawl | 1 条：shape 优先 rectangular 或 circular，不要 square | 2 条：品类尊重 + 标题用 chal 不用 chaqueta |
| leggings | [] | [] |
| toalla-y-toallon | [] | [] |
| alfombras | [] | [] |

字段可选，代码用 `.get("...", [])` 兜底。

### Prompt Builder 变更

#### `_build_text_prompt`

硬编码 L58-59 改为从 `allowed_text_fields` 动态读取：

```
输出字段只保留 {', '.join(allowed_text_fields)}。
```

#### `_build_image_prompt`

硬编码 L110 字段列表改为从 `allowed_image_fields` 读取；硬编码 L111 规则改为从 `image_prompt_rules` 追加：

```
输出字段只保留 {', '.join(allowed_image_fields)}。
{'\n'.join(image_rules)}
```

#### `_build_value_constraints`

硬编码 L74-77 字段列表改为从 `allowed_text_fields` 中过滤出有字典映射的字段：

```
output_fields = [f for f in allowed_text_fields if f in FIELD_TO_DICTIONARY]
```

#### `_build_copy_prompt`

L157-158 硬编码规则改为从 `copy_prompt_rules` 读取，融入已有的 `extra_rules` 流程：

```
extra_rules.extend(product_type_config.get("copy_prompt_rules", []))
```

### 效果对比

#### 文本 prompt

| 品类 | 旧 prompt | 新 prompt |
|------|----------|----------|
| leggings | 8 个字段（含 season_usage 等通用字段） | 9 个字段（+secondary_material） |
| toalla-y-toallon | 8 个字段（含无关 target_gender/thermal_hint） | 8 个品类字段（usage_hint, brand, model 等） |
| alfombras | 8 个字段（含无关 target_gender/thermal_hint） | 7 个品类字段（usage_hint, brand 等） |
| shawl | 8 个字段 | 8 个字段（不变） |

#### 图片 prompt

| 品类 | 旧 prompt（无关字段以 ❌ 标注） | 新 prompt |
|------|-------------------------------|----------|
| leggings | color, pattern, shape, with_fringes❌, has_pockets, waist_rise, likely_product_form | color, pattern, shape, has_pockets, waist_rise |
| shawl | color, pattern, shape, with_fringes, has_pockets❌, waist_rise❌, likely_product_form + shape 规则 | color, pattern, shape, with_fringes, likely_product_form + shape 规则 |
| toalla-y-toallon | color, pattern, shape❌, with_fringes❌, has_pockets❌, waist_rise❌, likely_product_form | color, pattern, style, likely_product_form |
| alfombras | color, pattern, shape❌, with_fringes❌, has_pockets❌, waist_rise❌, likely_product_form | color, pattern, style, likely_product_form |

#### 值约束

| 品类 | 旧约束（含无关字段） | 新约束 |
|------|-------------------|--------|
| toalla-y-toallon | sale_format, target_gender, thermal_hint, main_material, season_usage, size_scheme_hint | sale_format, thermal_hint, main_material, size_scheme_hint |
| alfombras | sale_format, target_gender, thermal_hint, main_material, season_usage, size_scheme_hint | sale_format, thermal_hint, main_material, size_scheme_hint |

### 文件变更清单

| 文件 | 操作 | 说明 |
|------|------|------|
| `src/core/infer.py` | 修改 | 3 处字段列表动态化 + 2 处规则追加（图片 + copy） |
| `src/runtime/product_types/shawl.json` | 修改 | 新增 image_prompt_rules, copy_prompt_rules |
| `src/runtime/product_types/leggings.json` | 修改 | 新增 2 个字段为 [] |
| `src/runtime/product_types/toalla-y-toallon.json` | 修改 | 新增 2 个字段为 [] |
| `src/runtime/product_types/alfombras.json` | 修改 | 新增 2 个字段为 [] |
| `tests/test_infer_helpers.py` | 修改 | 新增 ~15 个单元测试 |
| `tests/fixtures/evals/` | 修改（可选） | eval runner 增加字段越界检查 |

## 测试设计

### 单元测试

在 `test_infer_helpers.py` 中新增，针对 prompt 构建函数输出做字符串断言，不调用 LLM。

#### 文本 prompt

| 用例 | 断言 |
|------|------|
| test_text_prompt_leggings_fields | prompt 含 secondary_material，不含 usage_hint |
| test_text_prompt_toalla_fields | prompt 含 usage_hint、softness_hint，不含 thermal_hint、target_gender |
| test_text_prompt_alfombras_fields | prompt 含 usage_hint、brand，不含 target_gender |
| test_text_prompt_shawl_fields | prompt 含 thermal_hint、size_scheme_hint |

#### 图片 prompt

| 用例 | 断言 |
|------|------|
| test_image_prompt_shawl_fields | prompt 含 with_fringes，不含 has_pockets、waist_rise |
| test_image_prompt_leggings_fields | prompt 含 has_pockets、waist_rise，不含 with_fringes |
| test_image_prompt_toalla_fields | prompt 含 style，不含 shape、with_fringes |
| test_image_prompt_alfombras_fields | prompt 含 style，不含 shape |

#### 规则追加

| 用例 | 断言 |
|------|------|
| test_image_rules_appended_for_shawl | shawl prompt 含 "shape 优先使用 rectangular" |
| test_image_rules_empty_for_leggings | leggings prompt 不含 shape 规则 |
| test_copy_rules_appended_for_shawl | shawl copy prompt 含 "不要使用 chaqueta" |
| test_copy_rules_empty_for_leggings | leggings copy prompt 不含 shawl 规则 |

#### 值约束

| 用例 | 断言 |
|------|------|
| test_value_constraints_toalla | toalla 约束不含 target_gender |
| test_value_constraints_shawl | shawl 约束含 thermal_hint |

#### 向后兼容

| 用例 | 断言 |
|------|------|
| test_backward_compat_no_image_rules | 无 image_prompt_rules 的配置调用不报错 |

### 评估测试

在 eval runner 的 `_assess_case` 中新增 `contract_success` 检查：

```
contract_success = all(field in allowed_text_fields for field in output_fields)
```

LLM 输出中出现 allowed_fields 之外的字段名 → 记录偏差，不阻塞流程。

### 回归

现有 52 个 copy 评估用例全部通过。

## 实施顺序

1. 更新 4 个 product type 配置（shawl 填入规则，其余写空数组）
2. 修改 `_build_text_prompt` 字段列表动态化
3. 修改 `_build_image_prompt` 字段列表动态化 + 规则追加
4. 修改 `_build_value_constraints` 字段列表动态化
5. 修改 `_build_copy_prompt` 规则追加
6. 编写单元测试
7. 全量运行测试套件
8. 运行 eval runner 验证回归
