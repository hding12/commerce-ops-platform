# Paris Computación 类目解析

日期：2026-06-14

目标商品：

- `Pantalla Táctil Interactiva 21.5" con pedestal Android 12`

目标 family：

- `Computación`
- family UUID：`ab8305d3-8fc2-4980-9512-0208979dc806`

## 结论

这次阻塞不是“Paris API 无法查到 Computación 类目”，而是之前调用的接口路径不对。

当前已确认可用的真实类目解析链路是：

1. `GET /v2/categories/family/{familyId}`
2. `GET /api/categories/parent?familyId={familyId}`
3. `GET /api/categories?ids={parentId}&familyId={familyId}`
4. `GET /api/categories/search-categories-and-families?query={q}`

## 当前已确认的 Computación 可选叶子类目

通过生产接口实调，`Computación` family 下至少有这些可选叶子：

- `0d8cc8f8-7d76-4f72-85bc-1f496ff51c78`
  - `E-readers`
- `4892e6bb-7693-49fc-9ad5-ee070805bb05`
  - `Tablets`
- `c3c5794f-bca1-4f0b-9b89-4ee334f2e74d`
  - `iMac`
- `84bd4ebd-ada9-47ee-a3d4-e3aa37d723e9`
  - `Monitores MKP`
- `dca0391e-1ff9-11ee-9cc7-125b472e0465`
  - `Monitores`
- `5fb0efde-0367-4ce6-8a65-83d8ba2d8245`
  - `All In One MKP`
- `d3144182-a745-43ad-a911-229d02fdd455`
  - `Tablet Gráfica MKP`
- `d61258f1-afb6-42df-b3ed-2985ba61663a`
  - `Desktops MKP`
- `72bbd0ff-ee82-4046-b29e-28330cacce0a`
  - `Desktops Gamers MKP`
- `e0d78aa0-132f-414d-b342-8708f6bedb62`
  - `Notebooks Gamers MKP`

## 对触摸屏互动显示器的推荐类目

### 推荐

- `Monitores MKP`
- category UUID：`84bd4ebd-ada9-47ee-a3d4-e3aa37d723e9`

推荐原因：

- 商品本质是显示设备，而不是笔记本、平板、桌面主机或一体机
- 21.5 寸带支架的 Android 触摸屏更接近“互动显示器/商显显示终端”
- 当前 Computación 下没有更细的 `Pantalla táctil / Kiosco / Display interactivo` 子类
- 在已有可用叶子里，`Monitores MKP` 是最接近 marketplace 语义的叶子

### 备选

- `Monitores`
- category UUID：`dca0391e-1ff9-11ee-9cc7-125b472e0465`

适用：

- 如果后续实操发现 `Monitores MKP` 在 seller-center 前台表单里有额外限制
- 或运营更希望用更通用的“显示器”叶子

## 不推荐的类目

- `Tablets`
  - 尺寸和形态都不匹配
- `All In One MKP`
  - 商品不是完整桌面电脑
- `Tablet Gráfica MKP`
  - 商品不是绘图板
- `Desktops MKP`
  - 商品不是主机
- `iMac`
  - 品牌/形态都不匹配

## 为什么之前查不到

之前失败的几个调用，本质上都是路径或参数不对：

- `GET /api/categories`
  - 不能裸调
  - 正确形式是：
    - `GET /api/categories?ids={ids}&familyId={familyId}`
- `GET /api/categories/search?q=Computacion`
  - 路径不对
  - 正确是：
    - `GET /api/categories/search-categories-and-families?query=Computacion`
- `GET /v2/categories`
  - 公共 API 没有这个总表路径
  - 正确是：
    - `GET /v2/categories/family/{familyId}`

## 生产验证结果

### public API

- `GET /v2/categories/family/ab8305d3-8fc2-4980-9512-0208979dc806`

返回中明确包含：

- `84bd4ebd-ada9-47ee-a3d4-e3aa37d723e9`
  - `Tecnología < Computación < Monitores MKP`
- `dca0391e-1ff9-11ee-9cc7-125b472e0465`
  - `Tecnología < Computación < Monitores`

### seller-center BFF

顶层 parent：

- `GET /api/categories/parent?familyId=ab8305d3-8fc2-4980-9512-0208979dc806`
- 返回：
  - `Tecnología`
  - UUID：`2c3e208e-d821-433e-af17-5c0310b77601`

下一层：

- `GET /api/categories?ids=2c3e208e-d821-433e-af17-5c0310b77601&familyId=ab8305d3-8fc2-4980-9512-0208979dc806`
- 返回：
  - `Computación`
  - UUID：`4e4f7d65-7d44-42b6-89ba-b11fe828f5f8`

再下一层：

- `GET /api/categories?ids=4e4f7d65-7d44-42b6-89ba-b11fe828f5f8&familyId=ab8305d3-8fc2-4980-9512-0208979dc806`
- 返回叶子：
  - `Monitores MKP`
  - `Monitores`
  - 以及其他 Computación 子类

## 建议落地

如果当前目标是尽快完成这款触摸屏电视/互动显示器上架：

- 首选 category：
  - `84bd4ebd-ada9-47ee-a3d4-e3aa37d723e9`
- 即：
  - `Monitores MKP`

如果后续在审核或前台归类上出现偏差，再回退到：

- `dca0391e-1ff9-11ee-9cc7-125b472e0465`
- 即：
  - `Monitores`
