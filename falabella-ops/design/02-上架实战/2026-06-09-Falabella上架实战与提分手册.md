# 2026-06-09 Falabella 上架实战与提分手册

## 适用范围
- 本文只记录已经在当前店铺和当前代码工作区里实际验证过的 Falabella 上架经验。
- 目标不是讲官方文档，而是沉淀一份后续可直接复用的操作手册。
- 当前覆盖的真实商品：
  - `chal-001`
  - `poncho-acrylic-ethnic-pattern-001`
  - `leggings-spandex-acrylic-pads-pink-purple-001`
- 如果要看接口层和脚本编排总表，另见：
  - `falabella-ops/design/03-接口文档/2026-06-09-Falabella接口清单与脚本编排.md`

## 当前店铺快照
- 最近一次全店只读回查目录：
  - `falabella-ops/workspace/state/status-checks/20260609T022716Z/`
- 截至北京时间 `2026-06-09` 的状态：
  - 店铺共 `9` 个 SKU
  - `QCStatus=pending`：`9`
  - `Status=active`：`9`
  - `IsPublished=0`：`9`
- 其中：
  - `chal-001`：`ContentScore=90`
  - 民族披风 5 个子 SKU：`ContentScore=90`
  - 三护女裤 3 个子 SKU：`ContentScore=90`

## 工作区和关键脚本
- Falabella 凭据：
  - `mercado-ops/workspace/secrets/falabella-explore/credentials.env`
- Cloudinary 凭据：
  - `falabella-ops/workspace/secrets/cloudinary/credentials.env`
- 商品状态探测：
  - `falabella-ops/workspace/tmp/falabella_probe.py`
- 类目探索：
  - `falabella-ops/workspace/tmp/falabella_catalog_probe.py`
- Cloudinary 上传：
  - `falabella-ops/workspace/tmp/cloudinary_upload.py`
- 从 `product-core` 单 SKU 上架：
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
- 从 `product-core` 重建多变体：
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
- `rejected` 商品删除重建：
  - `falabella-ops/workspace/tmp/falabella_relist.py`
- 批量库存更新：
  - `falabella-ops/workspace/tmp/falabella_update_stock.py`

## 查看商品状态
### 目标
- 这一步只做只读调用，不改商品。
- 目的有三个：
  - 看店里现在到底有多少 SKU
  - 看每个 SKU 是 `pending`、`rejected` 还是别的审核状态
  - 看 `Status`、`IsPublished`、`ContentScore` 是否和预期一致

### 入口脚本
- 当前统一使用：
  - `falabella-ops/workspace/tmp/falabella_probe.py`
- 脚本职责：
  - 读取本地 `.env`
  - 先跑 `GetBrands`
  - 再分页跑 `GetProducts`
  - 落原始 XML
  - 输出汇总 `summary.json`

### 运行方式
- 在仓库根目录执行：

```bash
python3 falabella-ops/workspace/tmp/falabella_probe.py \
  --env-file mercado-ops/workspace/secrets/falabella-explore/credentials.env \
  --output-dir falabella-ops/workspace/state/status-checks
```

### 输出目录
- 每次运行都会生成一个 UTC 时间戳目录：
  - `falabella-ops/workspace/state/status-checks/<timestamp>/`
- 当前一次真实样例：
  - `falabella-ops/workspace/state/status-checks/20260609T022716Z/`
- 关键文件：
  - `get_brands.xml`
  - `get_products_offset_0.xml`
  - `summary.json`

### `summary.json` 怎么看
- `total_products_seen`
  - 本次一共读到了多少个 SKU
- `qc_status_breakdown`
  - 审核状态统计；当前最常见的是：
    - `pending`：已进入审核，但还没通过
    - `rejected`：被驳回，通常要回头看类目枚举、内容分和图片
- `business_status_breakdown`
  - 店铺业务状态统计；当前实战里最常见的是：
    - `active`：店铺侧启用
- `published_count` / `unpublished_count`
  - 是否已经真正进入发布状态
- `with_stock_count` / `zero_stock_count`
  - 有货和无货的数量统计
- `recent_products`
  - 最近更新的 SKU 明细，字段最值得看的是：
    - `sku`
    - `qc_status`
    - `business_unit_status`
    - `quantity`
    - `price`
    - `is_published`
    - `content_score`

### 字段判读规则
- `Status=active` 不等于已经上架成功。
- `QCStatus=pending` 的意思是：
  - 商品主体已经进系统
  - 但还在平台审核流里
- `QCStatus=rejected` 的意思是：
  - 当前商品没有通过平台侧审核
  - 优先检查 `Color` / `ColorBasico` / `Talla` 等枚举值
  - 再检查 `ContentScore`、描述长度、图片数量和图片可读性
- `IsPublished=0` 的意思是：
  - 当前还不能把它当成已在前台可售
  - 即使 `Status=active`、`QCStatus=pending` 也是一样
- `ContentScore`
  - 不是审核结果本身
  - 但它是定位问题最快的辅助指标
  - 当前实战里：
    - `50` 往往意味着信息明显不完整
    - `69` 说明基础文案过了，但缺少类目加分项
    - `90` 说明主体字段已经比较完整，但不保证立刻 `published`

### 当前真实样例
- 最新一次全店回查结果：
  - 共 `9` 个 SKU
  - 全部 `QCStatus=pending`
  - 全部 `Status=active`
  - 全部 `IsPublished=0`
- 代表文件：
  - `falabella-ops/workspace/state/status-checks/20260609T022716Z/summary.json`

### 推荐使用节奏
- 每次大动作之后都跑一次状态检查：
  - 新建商品后
  - 补图后
  - 重建变体后
  - 修 `rejected` 后
- 如果只是想看店铺整体，不需要再打写接口：
  - 先跑 `falabella_probe.py`
  - 先看 `summary.json`
  - 只有发现 `rejected` 或明显异常时，再回头查具体 payload 和类目规则

## 实战流程
### 1. 先做只读鉴权，不要直接写商品
- 第一轮先验证：
  - `GetBrands`
  - `GetProducts`
- 目的：
  - 确认 `UserID`
  - 确认 `API key`
  - 确认 HMAC-SHA256 签名实现
  - 确认 Base URL 可用
- 只要 `GetBrands` 能返回，就说明最底层链路没问题。

### 2. 先看店铺现状，再决定修还是重建
- 当前实战里，第一个真实商品 `chal-001` 初始状态是：
  - `QCStatus=rejected`
  - `Status=active`
  - `IsPublished=0`
  - `ContentScore=50`
- 这一步非常关键，因为 Falabella 的“业务启用”和“审核通过”不是一回事。

### 3. 先探类目，再写 payload
- 已实际探过的类目：
  - `1436`：民族披风、围脖类
  - `2091`：女裤、打底裤类
- 当前类目属性回查文件：
  - `falabella-ops/workspace/state/catalog-probes/current-category-attrs-1436.xml`
  - `falabella-ops/workspace/state/catalog-probes/current-category-attrs-2091.xml`
- 这个步骤的作用不是看“必填项列表”这么简单，而是确认：
  - `FeedName` 精确字段名
  - 枚举值是不是平台限定值
  - 哪些值只是业务语义正确，但 API 枚举不接受

### 4. 图片不能直接拿本地路径
- `product-core` 里的图片是本地 `source_path`。
- Falabella `Image` 接口实际要的是公网 URL。
- 当前最快的落地链路是：
  - 本地图
  - `Cloudinary`
  - 得到 `secure_url`
  - 再调 Falabella `Image`
- Cloudinary 当前运行状态：
  - 上传 manifest 保存在 `falabella-ops/workspace/state/cloudinary/manifests/`

### 5. 商品主体和图片要分两步处理
- 实战证明最稳的链路是：
  - 先 `ProductCreate`
  - 再 `Image`
- 不要假设创建商品时图片就会自动处理。
- 每个步骤都要保留：
  - request XML
  - response XML
  - feed status XML
  - 最终回读结果

### 6. 变体不要一开始就偷懒压成 simple listing
- 前两件商品第一次上架时，我为了先打通流程，把多颜色商品压成了：
  - `Multicolor + XL`
- 这样能快速进审核，但不是合理变体结构。
- 后续真实重建证明：
  - Falabella 能接受按颜色拆分的多个子 SKU
  - `ParentSku` 可以直接用根 SKU
  - 根 SKU 自己也可以是一个真实可售子项

## 类目和枚举经验
### 1436
- 已验证有用字段：
  - `ColorBasico`
  - `Color`
  - `Talla`
  - `GeneroDeVestuario`
  - `TipoDeRopaParaElCuello`
  - `Ancho`
  - `Largo`
  - `Composicion`
  - `MaterialDeVestuario`
- 实战中有效的颜色映射：
  - `Negro`
  - `Rojo`
  - `Azul`
  - `Azul marino`
  - `Turquesa`
  - `Multicolor`
- `Talla` 的重要结论：
  - `8` 这种业务值会出问题
  - `XL` 可以通过
  - `Talla única` 在类目枚举里存在，但没有在当前商品上实测写入成功
  - `Unitalla` 这种自由写法不要直接发

### 2091
- 已验证有用字段：
  - `ColorBasico`
  - `Color`
  - `Talla`
  - `GeneroDeVestuario`
  - `MaterialDeVestuario`
  - `TipoDePantalonLargoCorto`
  - `Fit`
  - `TiroParaPrendas`
  - `Composicion`
- 通过类目回查确认的可提分字段：
  - `EstiloDeVestuario`
  - `MedidasDelModelo`
  - `LargoDelPantalon`
- 其中：
  - `LargoDelPantalon` 是下拉值，当前类目可选至少包含 `Capri`、`Corto`、`Largo`、`Medio`、`Pescador`、`Tobillero`
  - `EstiloDeVestuario` 是下拉值，当前类目可选至少包含 `Casual`、`Deportivo`、`Dormir`、`Fiesta`、`Playa`、`Urbano`、`Vestir`
  - `MedidasDelModelo` 是文本值
- `TipoDePantalonLargoCorto` 的一个实战细节：
  - 请求里发 `Calzas`
  - Falabella 回读时可能归一成 `Calza`
- `Talla` 的重要结论：
  - `M-XXL` 不能直接用
  - `XL` 已验证可通过
  - `Talla única` 在类目枚举里存在，但当前商品还没切过去验证

## 图片经验
### Cloudinary 是最快的落地方案
- 当前最快的免费方案是 `Cloudinary`，不需要先做对象存储基础设施。
- 实战里已经成功把两件商品图片托管成公网 URL，再被 Falabella 抓取。

### 公网可访问不等于 Falabella 一定接受
- 三护女裤第一次补图时，第 `4`、`5` 张 Cloudinary 图被 Falabella 认定为：
  - `Invalid image format or broken image`
- 后续修复策略：
  - 用本地 `sips` 重新规范化成 JPEG
  - 重新上传 Cloudinary
  - 再单独发对应子 SKU 的 `Image`
- 修复后 `darkpurple` 变体图片已通过。
- 继续验证后可以进一步确认：
  - 原始生成的白底图，即使能在 Cloudinary 正常打开，也可能继续被 Falabella 判坏图
  - 将这些白底图重新保存为规范 JPEG 后，再上传 Cloudinary，成功率明显更高
  - Cloudinary `public_id` 最好只保留 ASCII，避免把中文文件名直接带到图片 URL

### 图片数量直接影响内容分
- `1436`、`2091` 两个类目都要求：
  - 至少 `4` 张图才拿到图片分
- 当前状态：
  - `chal-001` 和民族披风虽然达到了 `90`，但还没拿到图片分
  - 三护女裤现在每个子 SKU 已经补到 `4` 张图

## `chal-001` 的 rejected 修复经验
### 初始状态
- `QCStatus=rejected`
- `ContentScore=50`

### 实际修复动作
- `ColorBasico: Blanco -> Negro`
- `Talla: 8 -> XL`
- 新增 `MaterialDeVestuario=Acrílico`
- 描述改成大于 `50` 词的西语长描述
- 删除旧商品后重新 `ProductCreate`
- 最后补 `Image`

### 修复结果
- 运行目录：
  - `falabella-ops/workspace/state/rejected-fixes/runs/20260608T145441Z/`
- 结果：
  - `QCStatus: rejected -> pending`
  - `ContentScore: 50 -> 90`
- 这说明：
  - `rejected` 不一定要靠人工盲修
  - 用 `GetProducts + GetCategoryAttributes + GetContentScore` 三者对照，能快速锁定高概率问题

## 民族披风变体实战
### 来源
- `product_key=poncho-acrylic-ethnic-pattern-001`
- `ProductId=000000202651560181`
- 变体运行目录：
  - `falabella-ops/workspace/state/variant-rebuilds/poncho-acrylic-ethnic-pattern-001/20260608T151157Z/`

### 最终变体结构
- 根 SKU：
  - `poncho-acrylic-ethnic-pattern-001`
- 兄弟 SKU：
  - `poncho-acrylic-ethnic-pattern-001--azul`
  - `poncho-acrylic-ethnic-pattern-001--azul-marino`
  - `poncho-acrylic-ethnic-pattern-001--negro-turquesa`
  - `poncho-acrylic-ethnic-pattern-001--rojo`

### 结果
- 5 个 `ProductCreate` 成功
- 5 个 `Image` 成功
- 当前 5 个 SKU 全部：
  - `QCStatus=pending`
  - `ContentScore=90`
  - `IsPublished=0`

## 三护女裤变体实战
### 来源
- `product_key=leggings-spandex-acrylic-pads-pink-purple-001`
- `ProductId=000000202651560182`
- 变体运行目录：
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T152141Z/`

### 最终变体结构
- 根 SKU：
  - `leggings-spandex-acrylic-pads-pink-purple-001`
- 兄弟 SKU：
  - `leggings-spandex-acrylic-pads-pink-purple-001--darkpurple`
  - `leggings-spandex-acrylic-pads-pink-purple-001--pink`

### 结果
- 3 个 `ProductCreate` 成功
- 3 个 `Image` 成功
- 当前 3 个 SKU 全部：
  - `QCStatus=pending`
  - `ContentScore=90`
  - `IsPublished=0`
  - `Stock=1`

### 二次提分和修图
- 第一次提分重建目录：
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T170140Z/`
- 第一次提分结果：
  - 3 个变体的内容分已经到 `90`
  - 但补充的 6 张白底生成图全部被 Falabella 判为坏图
  - 根 SKU 一度即时回读为 `rejected`
- 第二次提分重建目录：
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T172559Z/`
- 第二次修复动作：
  - 6 张白底生成图先本地重新转成规范 JPEG
  - Cloudinary `public_id` 改成 ASCII 安全命名
  - 再整组重建 3 个变体
- 第二次最终结果：
  - 3 个 `Image` feed 全部成功
  - 3 个 SKU 全部 `pending`
  - 3 个 SKU 全部 `90` 分
  - 每个 SKU 当前 `4` 张图

## 提分经验
### 1436 为什么能到 90
- 当前 `1436` 的分值结构是：
  - 标题 `32`
  - 描述 `34`
  - `MaterialDeVestuario` `6`
  - `Ancho` `6`
  - `Largo` `6`
  - `Composicion` `6`
  - 图片 `10`
- 目前 `chal-001` 和民族披风都是 `90`。
- 这基本说明它们命中了前 `6` 项，但还没有拿到图片分。

### 2091 第一次为什么只有 69
- 当前 `2091` 的分值结构是：
  - 标题 `30`
  - 描述 `32`
  - `Composicion` `7`
  - `EstiloDeVestuario` `7`
  - `MedidasDelModelo` `7`
  - `LargoDelPantalon` `7`
  - 图片 `10`
- 三护女裤第一次提分前是 `69`。
- 这恰好说明目前只命中了：
  - 标题 `30`
  - 描述 `32`
  - `Composicion` `7`

### 三护女裤下一步如何提到 90+
- 最直接的补法：
  - 新增 `EstiloDeVestuario`
  - 新增 `MedidasDelModelo`
  - 新增 `LargoDelPantalon`
- 这样理论上可以从 `69 -> 90`
- 如果每个子 SKU 再补到至少 `4` 张图，则理论上可以从 `90 -> 100`

### 三护女裤当前为什么已经到 90
- 当前 3 个变体已经命中：
  - 标题 `30`
  - 描述 `32`
  - `Composicion` `7`
  - `EstiloDeVestuario` `7`
  - `MedidasDelModelo` `7`
  - `LargoDelPantalon` `7`
- 合计 `90`
- 这说明图片虽然已经补到 `4` 张并通过了 `Image` feed，但平台侧 `ContentScore` 暂时还没有体现额外 `10` 分。

## 已验证的 payload 原则
- `OperatorCode` 当前使用：
  - `facl`
- `TaxClass` 当前使用：
  - `IVA 19%`
- 当前多变体策略：
  - 根 SKU = `ParentSku`
  - 根 SKU 本身也是真实商品
  - 根 SKU 写 `ProductId`
  - 兄弟 SKU 不写 `ProductId`
- 当前库存策略：
  - 没有可靠上游库存时，先保守发 `Stock=1`
- 当前价格策略：
  - 先用 `product-core` / `walmart` 导出的价格提示

## 踩坑清单
- 不要把 `product-core` 的本地图片路径直接发给 Falabella。
- 不要直接把业务文本值当成 Falabella 枚举值。
- 不要假设 `simple listing` 就等于“上架完成”。
- 不要只看 `Status=active`，还必须看：
  - `QCStatus`
  - `IsPublished`
  - `ContentScore`
- 不要看到 Cloudinary 图片公网可打开，就认为 Falabella 一定会接受。
- 不要把高压缩的原始生成白底图直接拿去补图，先重新转成规范 JPEG 更稳。
- 不要让 Cloudinary `public_id` 带中文文件名。
- 不要在没做类目探测前直接用 `Unitalla`、`M-XXL` 这种值。

## 当前最合理的下一步
- 持续回查 `pending` 是否转成可发布状态。
- 观察 `2091` 的 `90` 分会不会在平台后续异步刷新为更高分数。
- 等这一步稳定后，再把当前脚本从“探索脚本”收敛成真正的 `falabella-ops` 渠道运行流程。
