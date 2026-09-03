## Paris `Accesorios vestuario` `POST /v2/products` 500 分析

日期：2026-06-18

### 结论摘要

- 这次 `500 Internal Server Error` 的主因，不支持继续归因为“`Accesorios vestuario` family 没开通写权限”。
- 当前仓库里已经有同 family 的公开 API 建品成功证据，说明 family 本身不是全局阻塞。
- 这次失败 payload 与已验证成功的 `POST /v2/products` 请求结构不一致，当前最强嫌疑是 **请求 schema 用错**。
- 即使把 schema 修正，这个 `pañuelos` 商品当前的“设计 + 尺寸”售卖方式也 **不适合直接塞进 Paris 现有变体模型**。

### 已确认事实

#### 1. 同 family 已有公开 API 成功样本

成功样本：

- [create.payload.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/recreates-public-v2/chal-acrilico-blanco-negro-60x180-001/create.payload.json)
- [create.response.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/recreates-public-v2/chal-acrilico-blanco-negro-60x180-001/create.response.json)

关键信息：

- `familyId = bba41ca5-726b-4798-8641-7a7731eba3ef`
- family 名称：`Accesorios vestuario`
- `POST /v2/products` 返回 `201`

因此，“这个 family 在公开 API 上天然 500”这一判断不成立。

#### 2. 失败 payload 结构与成功样本不一致

失败尝试文件当前保留在本机 `/tmp`：

- `/tmp/paris_panuelo_create.json`
- `/tmp/paris_panuelo_v2.json`
- `/tmp/paris_panuelo_nocat.json`
- `/tmp/paris_panuelo_min.json`

这些失败 payload 的顶层结构都是：

```json
{
  "name": "...",
  "sellerSku": "...",
  "familyId": "...",
  "category": "...",
  "attributes": [],
  "variants": []
}
```

而当前已验证成功的 `POST /v2/products` 顶层结构是：

```json
{
  "product": {
    "name": "...",
    "sellerSku": "...",
    "familyId": "...",
    "category": "...",
    "attributes": []
  },
  "variants": [],
  "prices": []
}
```

这不是小差异，而是 **请求 schema 完全不同**。

#### 3. 成功样本与失败样本在价格/库存字段位置也不同

成功样本：

- 价格在顶层 `prices[]`
- 库存在 `variants[].quantity`

失败样本：

- 价格放在 `variants[].prices[]`
- 没有 `variants[].quantity`

这进一步说明失败 payload 更像是“另一套创建接口”的数据形状，不是当前已验证的 public `POST /v2/products` 形状。

#### 4. 失败 v1 自身还带有重复变体组合

`/tmp/paris_panuelo_create.json` 里有两个变体，但两者组合完全相同：

- `Talla = Talla Única`
- `Color = Blanco`

Paris 当前这条 family 的变体轴是 `Talla + Color`。  
如果两个变体组合完全一样，即使 schema 正确，也不能当成有效多变体商品。

#### 5. v1/v2 还使用了明显不匹配的类目

当前运营使用过的类目之一：

- `5f0f1413-7142-4063-adc2-64de1e0c2481`
- 路径：`Vestuario < Hombre < Accesorios hombre < Pañuelos MKP`

而这条商品当前文案和属性是女性向：

- `Género = Mujeres`
- 标题/描述都是女性配饰语义

这不是本次 `500` 的唯一解释，但它本身就是不合理建模。

### 进一步的 live 元数据验证

#### 1. `Accesorios vestuario` 不是“缺必填属性就必炸”的简单问题

我对该 family 的生产元数据做了只读校验，当前 `isRequired=true` 的产品属性并不多。  
其中 `Marca` 是明确必填；`Condición de Producto`、`Garantía`、PPUM 等并不是唯一的硬阻塞解释。

因此，“只要补一个 `Condición de Producto` 就能解决 500”目前也没有足够证据。

#### 2. 这条商品的尺寸并没有干净映射到 Paris `Talla` 选项

我对生产 BFF 的 `Talla` option 做了只读查询，结论是：

- 存在 `Talla Única`
- 存在大量通用尺寸，如 `28`、`36`
- **没有**精确的 `28x28 cm`
- **没有**精确的 `36x36 cm`

这意味着当前商品里的真实尺寸表达，不能无损映射到 Paris 现成 size option。

### 更准确的根因拆分

#### A. 技术层：请求体结构错位

当前最强证据支持的问题是：

- 把不适用于 public `POST /v2/products` 的 payload 结构发给了 public API
- 同时把价格、库存位置也放成了另一套形状

这比“family 权限没开”更符合现有证据。

#### B. 商品层：当前售卖模型不适合 Paris 变体轴

这条 `pañuelos` 商品实际想卖的是：

- 3 种设计：`Baile de Cueca / Encaje / Copihue`
- 2 种尺寸：`28x28 / 36x36`
- 颜色实际固定是 `Blanco`

但 Paris 当前这条 family 可用的变体轴仍然是：

- `Talla`
- `Color`

因此：

- `设计` 不是可用变体轴
- `尺寸` 也没有精确到 `28x28 / 36x36` 的 option
- “下单时备注设计和尺寸”不属于标准化变体售卖方式

所以即使修好 `500`，当前商品建模也会继续留下审核和履约风险。

### 建议解决方案

#### 方案 1：先修接口调用，再决定商品拆分

如果继续走 public `POST /v2/products`，先统一改成已验证成功的请求形状：

```json
{
  "product": {
    "name": "...",
    "sellerSku": "...",
    "familyId": "bba41ca5-726b-4798-8641-7a7731eba3ef",
    "category": "...",
    "attributes": []
  },
  "variants": [
    {
      "skuSeller": "...",
      "attributes": [],
      "medias": [],
      "quantity": 10
    }
  ],
  "prices": [
    {
      "value": 2500,
      "storePrice": "8678fdf5-86f9-4530-aaee-dd67b9843976",
      "type": "6503baaf-16d0-4590-a4d6-494719593a12"
    }
  ]
}
```

#### 方案 2：不要把“3 个设计 + 2 个尺寸”硬塞成一个 Paris listing

更稳的做法是拆分：

- 按设计拆成独立 listing
- 尺寸如果没有精确 option，则按单规格商品处理
- 标题里直接写清 `28x28 cm` 或 `36x36 cm`

比起“让买家备注设计/尺寸”，这种做法更符合 Paris 的结构化模型。

#### 方案 3：类目改为女性向有效叶子

如果继续做女性向商品，优先考虑女性叶子类目，而不是：

- `Vestuario < Hombre < Accesorios hombre < Pañuelos MKP`

当前至少要避免继续复用明显的男性路径。

当前已查到的更合理候选是：

- `95b88bbe-3a1e-4cfe-8d35-8c0d784d6c55`
- 路径：`Vestuario < Mujer < Accesorios mujer < Pañuelos MKP`

这比 `5f0f1413-7142-4063-adc2-64de1e0c2481` 的男性路径更符合商品事实。

### 当前建议执行顺序

1. 停止把这次 `500` 继续归因为 family 权限问题。
2. 用已验证成功的 public payload schema 重组一个最小单变体请求。
3. 单变体先不承诺“买家可选设计/尺寸”。
4. 再决定这条商品是拆成 3 条设计 listing，还是拆到“设计 + 尺寸”更细粒度。

当前已给出一个仅用于技术验证的最小探针 payload：

- [paris_panuelo_public_probe.payload.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/tmp/paris_panuelo_public_probe.payload.json)

### 本次结论对应证据

- 同 family 成功建品样本：
  - [create.payload.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/recreates-public-v2/chal-acrilico-blanco-negro-60x180-001/create.payload.json)
  - [create.response.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/recreates-public-v2/chal-acrilico-blanco-negro-60x180-001/create.response.json)
- PIM/BFF 创建链反查：
  - [2026-06-09-Paris-PIM真实接口勘察.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/01-前期探索/2026-06-09-Paris-PIM真实接口勘察.md)
- 源商品结构：
  - [product.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products/panuelo-cueca-blanco-001/product.json)
