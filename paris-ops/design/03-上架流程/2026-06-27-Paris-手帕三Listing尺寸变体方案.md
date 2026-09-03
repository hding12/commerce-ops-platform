# Paris 手帕三 Listing 尺寸变体方案

日期：2026-06-27

## 结论
- 不再按 `5` 条独立 SKU 处理。
- 推荐改为 `3` 条独立 listing：
  - `Baile de Cueca` `1` 条
  - `Encaje decorativo` `1` 条
  - `Flor de Copihue` `1` 条
- 其中：
  - `Baile` 挂 `2` 个尺寸变体
  - `Copihue` 挂 `2` 个尺寸变体
  - `Encaje` 挂 `1` 个尺寸变体

这比“拆 5 条”更接近商品事实，也比“硬塞成 1 条总 listing”更符合 Paris 当前的变体能力。

## 已确认的 Paris 事实

### 1. 该 family 支持尺寸变体
- `Family`: `bba41ca5-726b-4798-8641-7a7731eba3ef`
- 名称：`Accesorios vestuario`
- `GET /v2/attributes/variant/family/{familyId}` 当前返回两个必填变体轴：
  - `Talla`：`07fa21d9-3b74-48d8-b811-1faa3117fba4`
  - `Color`：`705bb298-6558-425c-9a4c-3e1b65c73060`

### 2. 手帕相关尺寸 option 当前可用性
- `28-28` 存在：
  - `67c87010-6b40-4dfd-ad9b-e7c5976c6015`
- `36` 存在：
  - `56d4c353-a25b-4ad1-ad64-162ddce01889`
- `36x36` / `36-36` / `36/36` 当前未查到精确 option。

### 3. 当前三条已上架 listing 的问题
- `MKEBZEKM88`
- `MK0BDLJ0H1`
- `MKG5ACY54R`

它们当前都只有 `1` 个 variant，且属性都是：
- `Talla = Talla Única`
- `Color = Blanco`

所以前台看不到尺寸切换，不是前台 bug，而是上架时没有真正创建尺寸变体。

## 推荐建模

### Listing 1：Baile de Cueca
- Parent sellerSku：`PAN-CUECA-BAILE-PACK3`
- 变体 1：
  - sellerSku：`PAN-CUECA-BAILE-PACK3-28X28`
  - `Talla = 28-28`
  - `Color = Blanco`
- 变体 2：
  - sellerSku：`PAN-CUECA-BAILE-PACK3-36X36`
  - `Talla = 36`
  - `Color = Blanco`

### Listing 2：Encaje decorativo
- Parent sellerSku：`PAN-CUECA-ENCAJE-PACK3`
- 变体 1：
  - sellerSku：`PAN-CUECA-ENCAJE-PACK3-28X28`
  - `Talla = 28-28`
  - `Color = Blanco`

### Listing 3：Flor de Copihue
- Parent sellerSku：`PAN-CUECA-COPIHUE-PACK3`
- 变体 1：
  - sellerSku：`PAN-CUECA-COPIHUE-PACK3-28X28`
  - `Talla = 28-28`
  - `Color = Blanco`
- 变体 2：
  - sellerSku：`PAN-CUECA-COPIHUE-PACK3-36X36`
  - `Talla = 36`
  - `Color = Blanco`

## 为什么这是当前最优解

### 1. 设计不适合继续塞进同一 listing
- Paris 该 family 的标准变体轴是 `Talla + Color`。
- 这组商品真正的第一维差异是 `设计`，不是 `颜色`。
- 虽然平台存在大量 `Diseño N` 选项，但把 `Color` 轴拿来表达设计，会让前台筛选和运营认知都变差。

### 2. 尺寸确实应该作为变体上传
- `Baile` 和 `Copihue` 都有两个真实尺寸。
- 如果继续做成单变体，就等于把真实规格压扁，只能写在描述里。
- 当前 Paris family 已确认支持 `Talla` 变体，应该使用。

### 3. 三条 listing 是最小失真
- 设计层面：按设计拆成 `3` 条
- 尺寸层面：在每条设计内保留真实尺寸变体
- 这样既避免把设计误当颜色，也避免把尺寸硬塞进标题文本而不建变体

## 前台展示预期
- `Baile` PDP：显示 `2` 个尺寸选项
- `Copihue` PDP：显示 `2` 个尺寸选项
- `Encaje` PDP：只有 `1` 个尺寸，不显示切换器或只显示单值

需要接受的现实限制：
- Paris 不存在精确的 `36x36` option
- 前台会更接近显示：
  - `28-28`
  - `36`

因此标题、描述、图片里要同步补足精确尺寸说明。

## 文案与图片修正建议

### 标题
- 标题里保留设计名
- 标题里写明存在的尺寸范围

示例：
- `Set de 3 Pañuelos Cueca Baile de Cueca Bordados 28x28 / 36x36 cm`
- `Set de 3 Pañuelos Cueca Flor de Copihue Bordados 28x28 / 36x36 cm`
- `Set de 3 Pañuelos Cueca Encaje Decorativo Bordados 28x28 cm`

### 描述
- 明确声明 Paris size option 与实际尺寸的对应关系：
  - `Talla 28-28 = 28x28 cm`
  - `Talla 36 = 36x36 cm`

### 图片
- 同一设计下若两种尺寸外观几乎一致，可复用同一组 hero/detail。
- 但至少要有一张 detail 图把实际尺寸文字打清楚，降低买家误解。

## 不推荐方案

### 1. 拆成 5 条独立 listing
- 缺点：
  - 失去尺寸聚合
  - 同设计的两个尺寸分散成两个 PDP
  - 运营维护成本更高

### 2. 合成 1 条总 listing
- 缺点：
  - 设计不是这个 family 的天然变体轴
  - 会被迫让 `Color` 承担设计含义
  - 前台语义和审核风险都更差

## 实操建议
1. 保留当前“三个设计一条一个 parent”的方向。
2. 重建或更新 `Baile`、`Copihue` 为双尺寸变体。
3. `Encaje` 保持单尺寸单变体。
4. 在 variant `sellerSku` 中把尺寸编码写清楚，避免后续库存、订单和补图对不齐。
5. 在描述和 detail 图里补上 `36 = 36x36 cm` 的解释，因为 Paris option 不够精确。
