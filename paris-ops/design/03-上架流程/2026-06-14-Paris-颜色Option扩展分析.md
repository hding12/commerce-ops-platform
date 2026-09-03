# Paris 颜色 Option 扩展分析

日期：2026-06-14

## 背景

`alfombra-terciopelo-polyester-001` 在 `product-core` 中有 18 个颜色变体。运营侧之前只掌握了 16 个 Paris `Color` Option ID，因此得出“单链接无法容纳 18 色”的结论。

这次通过生产 Seller Center 的真实接口重新核实后，结论已经修正：

- Paris `Color` 属性不是只有 16 个可用值。
- 运营当前拿到的 16 个，只是一个很小的已知子集。
- 生产 `Color` 属性当前可检索到 `289` 个 option。
- 因此这批 18 色商品不需要拆链接，也不需要复用错误颜色来硬塞。

## 已验证事实

- 颜色属性 ID：
  - `705bb298-6558-425c-9a4c-3e1b65c73060`
- Seller Center 查询口：
  - `GET /api/attribute-options/attribute/{attributeId}`
- 生产回包总数：
  - `289`
- 全量回包已落盘：
  - [color-options.full.production.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/pim/color-options.full.production.json)

这批新增确认到的关键颜色包括：

- `Fucsia`
- `Fucsia [ 670 ]`
- `Magenta`
- `Rosado Claro`
- `Rosado Pastel`
- `Rosado Pastel [ 680 ]`
- `Rosado Nude`
- `Rosado Nude [ 695 ]`
- `Rosado Oscuro`
- `Rosado Oscuro [ 651 ]`
- `Palo Rosa`
- `Coral`
- `Coral [ 660 ]`
- `Salmón`
- `Salmón [ 810 ]`
- `Ceniza`
- `Ceniza [ 50 ]`
- `Grafito`
- `Grafito [ 30 ]`
- `Marengo`
- `Marengo [ 21 ]`
- `Gris Perla`
- `Gris Perla [ 60 ]`

## 运营结论修正

原结论“16 个 ID 对 18 个变体，无论如何都差 1 个”不成立。

真实问题不是 Paris 颜色容量不足，而是：

- 颜色候选集取样不全
- 多个粉色/灰色变体被错误映射到 `Turquesa`、`Blanco/Negro`、`Azul`
- 为了“释放 ID”而做了一系列本不必要的错配

## 推荐映射

下面这版可以满足“单父商品 18 色、每个变体 Color 唯一”的要求，并且比现有映射更接近实际颜色。

| 源变体 | 推荐 Paris Color | Option ID |
|---|---|---|
| Verde Liso | Verde [ 300 ] | `488c38e0-05b4-11ec-83c7-0242ac140002` |
| Rosa Liso | Rosado [ 650 ] | `487fc3d7-05b4-11ec-83c7-0242ac140002` |
| Blanco Liso | Blanco | `a72ad9d0-f21b-4a6c-9031-f8a18bc69549` |
| Morado Liso | Morado [ 500 ] | `48725a0b-05b4-11ec-83c7-0242ac140002` |
| Morado-2 Liso | Morado Oscuro | `34133b49-2d40-414b-9588-7b79cfb60945` |
| Azul Liso | Azul [ 400 ] | `4837c831-05b4-11ec-83c7-0242ac140002` |
| Azul-2 Teñido | Azul Marino | `f65e2cb9-d140-431b-bced-c557469d3840` |
| Negro Liso | Negro | `d578892b-b766-43e8-88bf-f9a289b016a2` |
| Gris Liso | Gris [ 20 ] | `4868374f-05b4-11ec-83c7-0242ac140002` |
| Naranja Liso | Coral [ 660 ] | `485509f4-05b4-11ec-83c7-0242ac140002` |
| Gris-2 Teñido | Beige [ 250 ] | `483e9600-05b4-11ec-83c7-0242ac140002` |
| Gris-3 Teñido | Ceniza [ 50 ] | `4852db36-05b4-11ec-83c7-0242ac140002` |
| Rosa-2 Liso | Rosado Claro | `511e65c7-6de2-45e5-9e3a-ca25ca0a3107` |
| Rosa-3 Liso | Lavanda | `3909352c-b8a1-472a-9a70-eaec7d8e1df1` |
| Rosa-4 Teñido | Palo Rosa | `be960db5-0b7e-498d-b8c6-67c83e907f2f` |
| Rosa-5 Teñido | Rosado Nude [ 695 ] | `4880d5cc-05b4-11ec-83c7-0242ac140002` |
| Rosa-6 Teñido | Fucsia [ 670 ] | `4864ee70-05b4-11ec-83c7-0242ac140002` |
| Rosa-7 Teñido | Rosado Pastel [ 680 ] | `4882fd94-05b4-11ec-83c7-0242ac140002` |

## 这版比旧映射更合理的点

- `Rosa-6 Teñido` 不再错误占用不存在的“额外 ID”，直接用 `Fucsia [ 670 ]`
- `Rosa-7 Teñido` 直接用 `Rosado Pastel [ 680 ]`
- `Rosa-4 Teñido` 不再映射到 `Turquesa`
- `Rosa-5 Teñido` 不再映射到 `Blanco/Negro`
- `Gris-3 Teñido` 不再映射到 `Azul`

## 使用建议

- 默认按上表执行即可，不需要拆成第二个 listing。
- 如果运营最终肉眼确认：
  - `Naranja Liso` 更偏黄橙，可改成 `Amarillo Indio [ 701 ]`
  - `Gris-2 Teñido` 更偏冷灰，可改成 `Gris Perla [ 60 ]`
  - `Gris-3 Teñido` 更偏深灰，可改成 `Grafito [ 30 ]` 或 `Marengo [ 21 ]`
- 不建议再使用这些“为凑数而错配”的值：
  - `Turquesa`
  - `Blanco/Negro`
  - `Azul`
- `Único Color` 虽然存在，但这里只应视为兜底值，不建议用于多颜色地毯。

## 结论

这个问题已经从“平台能力不足”收敛成“映射表维护不足”。

对 `alfombra-terciopelo-polyester-001`，Paris 单链接 18 色是可行的；关键是改用完整的颜色 option 集，而不是继续在 16 个旧值里硬挪。
