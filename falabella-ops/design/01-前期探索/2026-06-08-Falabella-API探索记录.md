# 2026-06-08 Falabella API 探索记录

## 目标
- 先通过官方 API 看店铺现状。
- 先做只读鉴权和商品状态探索，再逐步验证真实写入。

## 当前已确认
- 官方文档提供 Seller API 签名方式，使用 `UserID + API key + HMAC-SHA256`。
- 当前公开文档能直接看到商品、库存、订单、Webhooks 等模块。
- 用户已提供本地凭据文件，未写入本文档。

## 当前实践
- 已编写本地探测脚本，用于：
  - 读取 `.env` 凭据
  - 生成签名
  - 调用只读接口
  - 保存原始 XML 响应
  - 输出商品状态摘要
- 当前商品状态统一用下面脚本回查：
  - `falabella-ops/workspace/tmp/falabella_probe.py`

## 查看商品状态操作
- 运行方式：

```bash
python3 falabella-ops/workspace/tmp/falabella_probe.py \
  --env-file mercado-ops/workspace/secrets/falabella-explore/credentials.env \
  --output-dir falabella-ops/workspace/state/status-checks
```

- 运行结果会落到：
  - `falabella-ops/workspace/state/status-checks/<timestamp>/`
- 每次至少会生成：
  - `get_brands.xml`
  - `get_products_offset_0.xml`
  - `summary.json`
- `summary.json` 重点看：
  - `qc_status_breakdown`
  - `business_status_breakdown`
  - `published_count`
  - `recent_products`
- 当前状态判读口径：
  - `Status=active`：店铺侧启用
  - `QCStatus=pending`：进入审核但未完成
  - `QCStatus=rejected`：审核驳回，需要回头查类目枚举、内容分和图片
  - `IsPublished=0`：还不能当成已在前台可售

## 探测结果
- 联网后，`GetBrands` 已成功返回，说明凭据、签名和基础连通性正常。
- `GetProducts` 当前共拉到 1 个商品。
- 该商品 `sku=chal-001`。
- 商品 `QCStatus=rejected`，说明当前未通过质检。
- 商品业务状态 `Status=active`，说明店铺侧配置为启用。
- 商品 `IsPublished=0`，说明当前未正式发布。
- 商品库存 `Stock=100`，价格 `Price=9990.00`。
- 商品 `ContentScore=50`，内容完整度不高。

## 原始输出
- 本次成功探测结果目录：
  - `falabella-ops/workspace/state/probes/20260608T091445Z/`
- 关键文件：
  - `get_brands.xml`
  - `get_products_offset_0.xml`
  - `summary.json`

## 删除并重建结果
- 已对 `chal-001` 执行一次真实 `ProductRemove`。
- 删除后已成功执行 `ProductCreate`，创建 feed 完成，`ProcessedRecords=1`，`FailedRecords=0`。
- 随后已成功执行 `Image`，图片恢复 feed 完成，`ProcessedRecords=1`，`FailedRecords=0`。
- 重建后的商品当前状态：
  - `QCStatus=pending`
  - `IsPublished=0`
  - `Status=active`
  - `Stock=100`
  - `Price=9990.00`
- 这说明“删除后重建”已生效，商品从之前的 `rejected` 回到了 `pending`，但仍未正式发布，平台还在重新审核。

## 删除并重建输出
- 第一次重建运行目录：
  - `falabella-ops/workspace/state/relist/20260608T092401Z/`
- 图片恢复与最终状态回读目录：
  - `falabella-ops/workspace/state/relist/20260608T092749Z/`
- 关键文件：
  - `01_before_product.json`
  - `02_product_remove_response.xml`
  - `03_product_create_response.xml`
  - `03_create_feedstatus_*.xml`
  - `04_image_response.xml`
  - `04_image_feed_summary.json`
  - `05_get_after.xml`
  - `result.json`

## 类目属性结论
- 已成功调用 `GetCategoryAttributes`。
- `1436`（`Artículos de ropa para el cuello`）当前用于民族披风。
- `2091`（`Pantalones largos|cortos`）当前用于三护女裤。
- 两个类目都要求：
  - `ConditionType`
  - `PackageWidth`
  - `PackageLength`
  - `PackageHeight`
  - `PackageWeight`
  - `Name`
  - `Brand`
  - `Description`
  - `PrimaryCategory`
  - `ColorBasico`
  - `Color`
  - `Talla`
- 额外类目必填：
  - `1436` 还要求 `GeneroDeVestuario`、`TipoDeRopaParaElCuello`
  - `2091` 还要求 `Fit`、`GeneroDeVestuario`、`MaterialDeVestuario`、`TipoDePantalonLargoCorto`、`TiroParaPrendas`
- 实测枚举结论：
  - 两个类目的 `Talla` 当前有效值至少包含 `M`、`L`、`XL`
  - `Unitalla` 和 `M-XXL` 不能直接用于当前商品创建
  - `ColorBasico`/`Color` 均支持 `Multicolor`
  - `2091` 支持 `Acrílico`、`Calzas`、`Skinny`、`Alto`

## Cloudinary 结论
- 已在 `falabella-ops/workspace/secrets/cloudinary/` 建立本地凭据位。
- 已在 `falabella-ops/workspace/state/cloudinary/manifests/` 为两个商品生成公网图片 manifest。
- Falabella 图片接口消费公网 URL，不能直接消费 `product-core` 里的本地 `source_path`。

## 基于 product-core 的真实上架结果
- 已编写脚本：
  - `falabella-ops/workspace/tmp/cloudinary_upload.py`
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
- `民族披风`
  - `product_key=poncho-acrylic-ethnic-pattern-001`
  - 条码 `000000202651560181`
  - `ProductCreate` 成功
  - `Image` 成功
  - 当前状态：
    - `QCStatus=pending`
    - `IsPublished=0`
    - `Stock=1`
    - `Price=25000.00`
- `三护女裤`
  - `product_key=leggings-spandex-acrylic-pads-pink-purple-001`
  - 条码 `000000202651560182`
  - `ProductCreate` 成功
  - 首次 `Image` 失败，原因是第 4、5 张 Cloudinary 图被 Falabella 判定为 `Invalid image format or broken image`
  - 仅保留前 3 张图重发 `Image` 后成功
  - 当前状态：
    - `QCStatus=pending`
    - `IsPublished=0`
    - `Stock=1`
    - `Price=4400.00`

## `chal-001` rejected 修复结果
- 已通过 `GetContentScore` 读取 `1436` 类目的内容分规则。
- 该类目当前加分项包括：
  - 标题长度
  - 描述词数至少 `50`
  - `material_de_vestuario`
  - `ancho`
  - `largo`
  - `composicion`
  - 图片数量至少 `4`
- `chal-001` 原始问题可以明确归纳为两类：
  - 变体值明显异常：
    - `ColorBasico=Blanco`，但商品颜色是 `Negro`
    - `Talla=8`，不符合当前类目常用枚举；实测当前类目可用值至少有 `M`、`L`、`XL`
  - 内容分不足：
    - 原状态 `ContentScore=50`
    - 原描述是英文短文案，且未提供 `MaterialDeVestuario`
- 已执行一次修复性重建，核心修改：
  - `ColorBasico: Blanco -> Negro`
  - `Talla: 8 -> XL`
  - 新增 `MaterialDeVestuario=Acrílico`
  - 将描述改为大于 `50` 词的西语长描述
- 修复后结果：
  - `ProductCreate` 成功
  - `Image` 成功
  - `QCStatus: rejected -> pending`
  - `ContentScore: 50 -> 90`
  - `IsPublished=0`
  - `Stock=100`
  - `Price=9990.00`
- 修复运行目录：
  - `falabella-ops/workspace/state/rejected-fixes/runs/20260608T145441Z/`

## 经验结论
- Falabella 的 `ProductCreate` 可以先把主体商品建起来，再单独补 `Image`。
- `Variation value is wrong` 很可能不是主记录字段错误，而是类目下的 `Color` / `ColorBasico` / `Talla` 枚举值不合法。
- 对于当前两个类目，尺寸不要直接用业务侧范围描述，例如 `Unitalla`、`M-XXL`；先按 `GetCategoryAttributes` 的现有枚举落值。
- Cloudinary URL 即便能公网访问，也不代表 Falabella 全部接受；有问题的单张图需要单独排除后重发。
- `rejected` 并不一定只能靠人工判断；通过 `GetCategoryAttributes + GetContentScore + 当前商品快照` 三者对照，足以定位一类高概率问题并快速修复。

## 关键输出目录
- Cloudinary manifests：
  - `falabella-ops/workspace/state/cloudinary/manifests/`
- 商品创建运行目录：
  - `falabella-ops/workspace/state/listings/poncho-acrylic-ethnic-pattern-001/20260608T143339Z/`
  - `falabella-ops/workspace/state/listings/leggings-spandex-acrylic-pads-pink-purple-001/20260608T143824Z/`
- 三护女裤补图目录：
  - `falabella-ops/workspace/state/image-fixes/20260608T144109Z/`
- 店铺状态回查目录：
  - `falabella-ops/workspace/state/status-checks/20260609T022716Z/`

## 多变体重建结果
- 前面两件商品第一次上架时都被压成了单 SKU simple listing。
- 后续已编写变体重建脚本：
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
- 该脚本的核心策略：
  - 先读取 `product-core` 商品和 Cloudinary 图片 manifest
  - 先删除原 simple listing
  - 再按颜色拆成多个子 SKU
  - 根 SKU 同时充当 `ParentSku`
  - 只有根 SKU 携带用户给定的条码 `ProductId`
  - 兄弟子 SKU 不再重复写 `ProductId`
  - 每个子 SKU 单独跑 `ProductCreate`
  - 每个子 SKU 单独跑 `Image`

### 民族披风变体重建
- `product_key=poncho-acrylic-ethnic-pattern-001`
- 变体重建目录：
  - `falabella-ops/workspace/state/variant-rebuilds/poncho-acrylic-ethnic-pattern-001/20260608T151157Z/`
- 当前 5 个 SKU：
  - `poncho-acrylic-ethnic-pattern-001`
  - `poncho-acrylic-ethnic-pattern-001--azul`
  - `poncho-acrylic-ethnic-pattern-001--azul-marino`
  - `poncho-acrylic-ethnic-pattern-001--negro-turquesa`
  - `poncho-acrylic-ethnic-pattern-001--rojo`
- 颜色映射：
  - `negro -> ColorBasico=Negro, Color=Negro`
  - `azul -> ColorBasico=Azul, Color=Azul`
  - `azul_marino -> ColorBasico=Azul marino, Color=Azul`
  - `negro_turquesa -> ColorBasico=Multicolor, Color=Turquesa`
  - `rojo -> ColorBasico=Rojo, Color=Rojo`
- 结果：
  - 5 个 `ProductCreate` 均成功
  - 5 个 `Image` 均成功
  - 当前 5 个 SKU 全部 `pending`
  - 当前内容分全部 `90`

### 三护女裤变体重建
- `product_key=leggings-spandex-acrylic-pads-pink-purple-001`
- 变体重建目录：
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T152141Z/`
- 当前 3 个 SKU：
  - `leggings-spandex-acrylic-pads-pink-purple-001`
  - `leggings-spandex-acrylic-pads-pink-purple-001--darkpurple`
  - `leggings-spandex-acrylic-pads-pink-purple-001--pink`
- 颜色映射：
  - `purple -> ColorBasico=Morado, Color=Morado`
  - `darkpurple -> ColorBasico=Morado, Color=Púrpura`
  - `pink -> ColorBasico=Rosado, Color=Rosa`
- 特殊处理：
  - `darkpurple` 原始 Cloudinary 图曾被 Falabella 判定为 `Invalid image format or broken image`
  - 后续已用本地 `sips` 重新转成规范 JPEG，再重新上传 Cloudinary
  - 修复后 `darkpurple` 图片 feed 已成功
- 结果：
  - 3 个 `ProductCreate` 均成功
  - 3 个 `Image` 均成功
  - 当前 3 个 SKU 全部 `pending`
  - 当前内容分全部 `69`

### 三护女裤提分修复
- 第一轮提分重建目录：
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T170140Z/`
- 第一轮提分动作：
  - 新增 `EstiloDeVestuario=Casual`
  - 新增 `MedidasDelModelo=Referencia de calce: altura 155-170 cm, cintura 70-95 cm, cadera 92-120 cm`
  - 新增 `LargoDelPantalon=Largo`
  - 每个颜色尝试补到 `4` 张图
- 第一轮提分结果：
  - 3 个变体的 `ContentScore` 已提升到 `90`
  - 但 6 张白底生成图全部被 Falabella 判定为 `Invalid image format or broken image`
  - 根 SKU 一度在即时回读里显示为 `rejected`
- 第二轮提分修复目录：
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T172559Z/`
- 第二轮提分修复动作：
  - 6 张白底生成图先用 `sips` 重新转成规范 JPEG
  - 生成目录：
    - `falabella-ops/workspace/tmp/normalized-images/leggings-scoreboost/`
  - Cloudinary 上传脚本增加 ASCII 安全 `public_id` 清洗
  - 新 manifest：
    - `falabella-ops/workspace/state/cloudinary/manifests/leggings-spandex-acrylic-pads-pink-purple-001-scoreboost-images.json`
- 第二轮提分修复结果：
  - 3 个 `ProductCreate` 成功
  - 3 个 `Image` feed 全部成功
  - 3 个 SKU 全部 `pending`
  - 3 个 SKU 全部 `ContentScore=90`
  - 每个 SKU 当前 `4` 张图

## 最近一次状态回查
- 回查目录：
  - `falabella-ops/workspace/state/status-checks/20260609T022716Z/`
- 回查结果：
  - 共 `9` 个 SKU
  - `QCStatus=pending`：`9`
  - `Status=active`：`9`
  - `IsPublished=0`：`9`
- 说明：
  - 当前 9 个 SKU 全部已进入审核流
  - 但还没有任何一个 SKU 进入前台可售状态

## 内容分补强结论
- `1436` 当前规则：
  - 标题 `20-100` 字符得 `32`
  - 描述至少 `50` 词得 `34`
  - `MaterialDeVestuario` 得 `6`
  - `Ancho` 得 `6`
  - `Largo` 得 `6`
  - `Composicion` 得 `6`
  - 图片至少 `4` 张得 `10`
- `2091` 当前规则：
  - 标题 `20-100` 字符得 `30`
  - 描述至少 `50` 词得 `32`
  - `Composicion` 得 `7`
  - `EstiloDeVestuario` 得 `7`
  - `MedidasDelModelo` 得 `7`
  - `LargoDelPantalon` 得 `7`
  - 图片至少 `4` 张得 `10`

### 当前 69 分是怎么来的
- 三护女裤当前 `69` 分不是黑盒结果，可以直接反推：
  - 标题命中 `30`
  - 描述命中 `32`
  - `Composicion` 命中 `7`
  - 合计正好 `69`
- 这说明当前缺失项是：
  - `EstiloDeVestuario`
  - `MedidasDelModelo`
  - `LargoDelPantalon`
  - 每个子 SKU 至少 `4` 张图

### 三护女裤 90 分是怎么来的
- 二次修复后，`2091` 类目当前已命中：
  - 标题 `30`
  - 描述 `32`
  - `Composicion` `7`
  - `EstiloDeVestuario` `7`
  - `MedidasDelModelo` `7`
  - `LargoDelPantalon` `7`
- 合计 `90`
- 这说明图片分 `10` 目前还没有体现在 `ContentScore` 上，或者平台仍在异步刷新。

### 当前 90 分是怎么来的
- `chal-001` 和民族披风类商品当前 `90` 分也可以反推：
  - 标题 `32`
  - 描述 `34`
  - `MaterialDeVestuario` `6`
  - `Ancho` `6`
  - `Largo` `6`
  - `Composicion` `6`
  - 合计 `90`
- 也就是说，当前 `90` 分是在没有拿到图片加分 `10` 分的情况下实现的。

## 今日状态回查
- 截至北京时间 `2026-06-09`，最新全店回查目录：
  - `falabella-ops/workspace/state/status-checks/20260608T172900Z/`
- 当前店铺共 `9` 个 SKU：
  - `chal-001`
  - 5 个民族披风子 SKU
  - 3 个三护女裤子 SKU
- 当前状态结论：
  - `QCStatus=pending`：`9`
  - `Status=active`：`9`
  - `IsPublished=0`：`9`
  - 三护女裤 3 个 SKU 当前全部 `ContentScore=90`
  - 说明 9 个商品都已进入审核队列，但尚未正式发布。

## 下一步
- 继续回读这两个 SKU 的审核状态，确认是否从 `pending` 进入可发布状态。
- 观察 `2091` 的 `90` 分会不会在平台后续异步刷新为更高分数。
- 把当前类目映射、枚举探测和图片重试逻辑收敛成可复用的 Falabella 运行流程。
- 后续再考虑从 `falabella-ops` 抽离通用图片托管层。
