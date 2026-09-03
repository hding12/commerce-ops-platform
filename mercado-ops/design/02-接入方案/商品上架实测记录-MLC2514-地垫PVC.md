# 商品上架实测记录：`MLC2514` 智利国庆节图案地垫

## 目标
完整记录一次新品类（Alfombras）从 product-core 录入到 Mercado Libre 上架的完整实测过程，包含：
- 新品类型定义与字典扩展
- product-core 全链路（intake → infer → review → approve → export）
- Mercado Libre 上架全流程（publish prepare → 图片上传 → 创建商品）
- 品类特有分支与失败细节

## 实测对象
- 店铺：`jingjing-mlc`（智利）
- 站点：`MLC`
- 测试日期：`2026-05-11`
- 商品中文名：`智利国庆节图案地垫`
- 商品西语名：`ALFOMBRA LIMPIA PIE`
- 材质：`PVC sintético`（混纺合成）
- 尺寸：`40x60 cm`
- 变体数：`7 个花色`（mat1 ~ mat7）
- 最终类目：`MLC2514`（Alfombras）
- 最终商品：`MLC3960470710`
- 定价：`2,300 CLP`（净到手 `1,800`，`gold_pro` 20%）
- 刊登类型：`gold_pro`
- 运费策略：不包邮
- 链接：https://articulo.mercadolibre.cl/MLC-3960470710

## 人工输入信息
- 品牌：`Genérica`
- 型号：`Alfombra Fiestas Patrias`
- 目标净到手价：`1,800 CLP`
- 运费策略：不包邮（buyer pays）
- 刊登类型：`gold_pro`（Premium，20% 佣金）
- 颜色变体：7 个花色（Rojo, Azul, Blanco, Verde, Amarillo, Naranja, Violeta）
- 尺寸：`40x60 cm`（单一尺寸）
- 主材质：`PVC sintético`

## 品类特点（MLC2514 vs MLC440654/MLC417930）

| 项目 | Alfombras (MLC2514) | Calzas (MLC440654) | Toalla (MLC417930) |
|------|-------------------|-------------------|-------------------|
| 域名 | MLC-DECORATIVE_CARPETS | MLC-LEGGINGS | - |
| 尺码表 | ❌ 不需要 | ✅ 需要 (SIZE_GRID) | ❌ 不需要 |
| 必填属性 | BRAND, MODEL | BRAND, MODEL, GENDER | BRAND, MODEL, TOWEL_TYPE |
| 变体属性 | COLOR | COLOR, SIZE | COLOR |
| 最大图片 | 12 | 12 | 12 |
| 最大变体数 | 100 | - | - |
| 最低定价 | 1,100 CLP | - | - |
| 变体策略 | color_variants | color_variants | color_variants |

**关键差异：** Alfombras 是第一个不需要尺码表的品类。变体策略与服饰类一致（COLOR 作为变体属性）。

## product-core 操作记录

### 1. 字典扩展

新增条目：

| 字典 | 新增内容 | 说明 |
|------|---------|------|
| `materials.json` | `pvc_sintetico` | PVC 合成材质 |
| `product_forms.json` | `mat` | 地垫产品形态 |
| `size_schemes.json` | `40x60cm` | 尺寸规格 |

### 2. 新品类型定义（`alfombras.json`）

基于 `toalla-y-toallon.json` 模板修改：
- `default_variant_strategy`: `color_variants`
- `review_required_fields`: localized_texts.title.es-CL, color, pattern, brand, model
- `title_template`: P → M（产品类型 + 材质）
- `es_title_preferred_label`: "ALFOMBRA LIMPIA PIE"

### 3. Intake

使用 `--media` 结构化图片参数。共 29 张图片（1 组合图 + 7 花色 × 4 图各），通过 shell 脚本组装参数。

```bash
product-core draft intake \
  --product-type alfombras \
  --sale-format unit \
  --units-per-pack 1 \
  --name "智利国庆节图案地垫" \
  --description "..." \
  --fact main_material=pvc_sintetico \
  --fact brand=Genérica \
  --fact model="Alfombra Fiestas Patrias" \
  --fact color_or_colors=mat1,mat2,...,mat7 \
  --media "comb1.jpg||hero" \
  --media "mat1/main.png|mat1|hero" \
  ...
```

### 4. Infer（LLM 推断）— ⚠️ 已知问题

**模型选择：**
- 文本推断：`gemma-4-26b-a4b-it-ultra-uncensored-heretic`
- 图片推断：`qwen3-vl-4b-instruct`
- 文案生成：`gemma-4-e2b`（结构化 JSON 输出稳定）

**发现的问题：**
1. **LLM 输出值不稳定** — `sale_format` 每次输出不同值
   - 第 1 次：`"unidades individuales"` → 添加字典别名
   - 第 2 次：`"unidades"` → 再添加字典别名
   - 第 3 次：`"unidades"` → 成功映射
2. **图片推断输出描述性文本** — `pattern` 输出 `"illustration, flag, stars, confetti, text"` 而非结构化值，无法字典映射
3. **color 输出内部码** — `mat1,mat2,...` 非真实颜色名，无法字典映射

**处理方式：** 两次重跑 infer 后手动修 inference.json，将 `color` 和 `pattern` 的 `normalization_status` 改为 `"passthrough"`

### 5. Review

- 首次：5 个阻塞字段（color, pattern, sale_format, size_scheme_hint, likely_product_form）
- 添加字典别名 + 重跑 infer：减少到 3 个（color, pattern, size_scheme_hint）
- 补 size_schemes 字典 + 手动修 inference.json：0 阻塞 ✅

### 6. Approve

```bash
product-core draft approve \
  --draft-id draft-20260511-101607-alfombras \
  --product-key alfombras-pvc-fiestas-patrias-mat1-mat7-001 \
  --approved-by huangweiding \
  --accept brand --accept model --accept color --accept pattern \
  --accept "localized_texts.title.es-CL"
```

### 7. Export

```bash
product-core export channel-input \
  --channel mercado-libre \
  --product-key alfombras-pvc-fiestas-patrias-mat1-mat7-001
```

## Mercado Libre 上架操作记录

### 1. Publish Prepare

```bash
mercado-ops publish prepare \
  --store-key jingjing-mlc \
  --input <channel-input-path>
```

### 2. 图片上传（12 张）

| 图片 | Picture ID | 角色 |
|------|-----------|------|
| comb1.jpg | 952408-MLC110560965320_052026 | 组合主图 |
| mat1/main.png | 808338-MLC110560965514_052026 | mat1 主图 |
| mat2/main.png | 644363-MLC111505452151_052026 | mat2 主图 |
| mat3/main.png | 921258-MLC111505365465_052026 | mat3 主图 |
| mat4/main.png | 616394-MLC110560646402_052026 | mat4 主图 |
| mat5/main.png | 795155-MLC111505452765_052026 | mat5 主图 |
| mat6/main.png | 613280-MLC110560124520_052026 | mat6 主图 |
| mat7/main.png | 676740-MLC111505280473_052026 | mat7 主图 |
| mat1 detail | 609639-MLC110560967074_052026 | 细节图 |
| mat3 detail | 652141-MLC111506130613_052026 | 细节图 |
| mat5 detail | 749874-MLC111505367021_052026 | 细节图 |
| mat7 detail | 838552-MLC111506246013_052026 | 细节图 |

**注意：** MLC2514 最大 12 张图片，29 张原始图片中只能选 12 张上传。

### 3. 创建商品

**POST /items 参数：**
- `category_id`: MLC2514
- `listing_type_id`: gold_pro
- `price`: 2300 CLP（net 1800 / 0.80 = 2250 → 向上取整到 100 → 2300）
- `pictures`: 使用 `{"source": "<url>"}` 格式

**结果：** `MLC3960470710` — `active`（POST 的 status 被忽略）

### 4. 暂停 + 添加描述

- PUT `/items/MLC3960470710` → `{"status": "paused"}` ✅
- POST `/items/MLC3960470710/description` ✅

### 5. 变体结构

| 变体 | Meli COLOR 值 | 库存 | 价格 | 图片 |
|------|---------------|------|------|------|
| mat1 | Rojo | 5 | 2,300 | hero + detail |
| mat2 | Azul | 5 | 2,300 | hero |
| mat3 | Blanco | 5 | 2,300 | hero + detail |
| mat4 | Verde | 5 | 2,300 | hero |
| mat5 | Amarillo | 5 | 2,300 | hero + detail |
| mat6 | Naranja | 5 | 2,300 | hero |
| mat7 | Violeta | 5 | 2,300 | hero + detail |

**⚠️ 已知问题：** 颜色值（Rojo, Azul, Blanco...）是通用的 COLOR 预设值，可能与实际设计不符。建议卖家在卖家中心检查并调整每个变体的实际颜色名称。

## 品类特有分支总结

### Alfombras 类目特有的步骤/注意事项

1. **无尺码表要求** — 比 leggings 类目简单，跳过 SIZE_GRID 创建步骤
2. **最大 12 张图片** — 多变体产品需精选图片，无法上传所有细节图
3. **BRAND 有预设值** — MLC2514 的 BRAND 属性只允许 `Casaideas` 等值，但 Genérica 应可用于无品牌产品（未验证）
4. **MINIMUM_PRICE = 1,100 CLP** — 最低定价限制
5. **COLOR 可做变体** — 使用 `COLOR` 而非 `MAIN_COLOR` 作为变体属性（与 MLC417930 一致）
6. **无 GENDER 要求** — 中性产品，与 towels 一致，与 leggings 不同

### 与已有品类的差异

| 维度 | Alfombras | 披肩/打底裤 | 浴巾 |
|------|-----------|------------|------|
| 尺码表 | 不需要 | 披肩不需要，打底裤需要 | 不需要 |
| 图片上限 | 12 | 12 | 12 |
| 最低价 | 1,100 CLP | - | - |
| 变体属性 | COLOR | COLOR | COLOR |
| GENDER | 不需要 | 打底裤需要 | 不需要 |

## 结论

Alfombras 是第一个"家居装饰"品类（非服饰类）。整体流程与已有品类一致，主要差异：
1. 不需要尺码表（比打底裤简单）
2. 不需要 GENDER 字段
3. 图片上限 12 张对多花色产品有限制
4. LLM 输出不稳定问题跨品类存在（sale_format 值不稳定）

证据目录：`mercado-ops/workspace/state/jingjing-mlc/listing-tests/alfombras-mlc2514/`

## 遗留问题

以下问题在本轮实测中发现，尚未修复，按优先级排列。

### 最高优先级

- [ ] **图片上传与商品创建耦合** — 当前流程是"上传12张图→创建商品"合并在单一脚本中。120s超时导致已上传的图片全部丢失。应改为独立步骤：`upload → 结果落盘(tmp/results.json) → create(读取落盘结果)`。这是流程架构缺陷（闭环范式中采集与消费之间缺少持久化中间层），影响所有上架操作。由 product-core 批次 A-D 复盘触发，已确认不是 CLI 问题而是架构缺陷

### 高优先级

- [ ] **publish prepare CLI 缺少成功反馈** — `mercado-ops publish prepare` 返回 exit 0 但 stdout 无输出，无成功/失败信号。需手动检查文件是否存在确认。与 `cmd_insights`、`cmd_publish_prepare` 等其他命令不一致
- [ ] **COLOR 值是盲猜（与实际图案不匹配）** — mat1~mat7 实际是7种不同的智利国庆图案。当前分配 Rojo/Azul/Blanco/Verde/Amarillo/Naranja/Violeta 是猜测，买家看到的颜色标签几乎肯定与实际设计不符。需确认实际花色再修正 Meli 上的 COLOR 值

### 中优先级

- [ ] **max_pictures_per_item=12 对多变体产品的限制** — 原始 29 张图只能选 12 张上传，7 个花色中 4 个只能有 hero 无 detail。Intake 阶段不知道 Meli 限制（收了 29 张图），Meli 阶段又看不到全量图片。上下游信息不对称，图片预选策略需在 intake 前决策
- [ ] **BRAND=Genérica 在 MLC2514 的兼容性未验证** — MLC2514 的 BRAND 预设值列表中只有 `Casaideas`。使用 `Genérica` 创建时未报错，但不确认 Meli 是否会后续处理（触发审核/下架）
- [ ] **evidence 目录不自动创建** — `listing-tests/alfombras-mlc2514/` 目录需手动 `mkdir -p`，否则保存证据时报 FileNotFoundError
- [ ] **商品西班牙语描述未确认** — 描述内容由操作者自行编写（未翻译为专业西班牙语），需确认是否符合市场习惯

### 低优先级

- [ ] **大 PNG 文件上传速度慢** — 2048×2048 PNG 每张上传约 7-10s，12 张累计约 90s。考虑在上传前对超大 PNG 做压缩/JPEG 转换
- [ ] **文件名过长操作不便** — jimeng-2026-04-28-xxxx-中文描述._0.png 文件名 80+ 字符，shell 脚本中需处理空格和转义。建议上游产出文件时使用简短命名
