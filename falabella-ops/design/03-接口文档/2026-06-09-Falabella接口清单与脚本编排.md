# 2026-06-09 Falabella 接口清单与脚本编排

## 目标
- 这份文档只收敛两类内容：
  - 当前工作区已经实际调用过的 Falabella / Cloudinary 接口
  - 当前脚本里已经封装好的接口能力
- 目标不是复述官网，而是给后续拆模块、拼流程、补自动化时直接复用。

## 范围结论
- 当前已经实际调用过的 Falabella Seller API：
  - `GetBrands`
  - `GetProducts`
  - `GetCategoryTree`
  - `GetCategoryAttributes`
  - `GetContentScore`
  - `ProductCreate`
  - `ProductRemove`
  - `Image`
  - `FeedStatus`
  - `UpdateStock`
- 当前已经实际调用过的外部图片托管接口：
  - Cloudinary `image/upload`
- 当前没有实际调用的官方接口：
  - `GetStock`
  - `ProductUpdate`
- 也就是说，当前库存回读仍然统一走 `GetProducts`，商品修复仍然统一走“删后重建”，还没有切到 `ProductUpdate`。

## 公共认证
### Falabella
- Base URL：
  - `https://sellercenter-api.falabella.com/`
- 当前脚本统一使用的公共查询参数：
  - `Action`
  - `Format=XML`
  - `Timestamp`
  - `UserID`
  - `Version=1.0`
  - `Signature`
- 当前签名规则已经在脚本里实测跑通：
  - 先把所有查询参数按 key 排序
  - 再做 URL encode
  - 再用 `API key` 对编码后的字符串做 `HMAC-SHA256`
  - 输出十六进制小写字符串作为 `Signature`
- 当前实现参考脚本：
  - `falabella-ops/workspace/tmp/falabella_probe.py`
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_relist.py`
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_update_stock.py`

### Cloudinary
- 当前使用 Basic Auth：
  - `Authorization: Basic <base64(api_key:api_secret)>`
- 当前上传接口：
  - `POST https://api.cloudinary.com/v1_1/{cloud_name}/image/upload`
- 当前实现参考脚本：
  - `falabella-ops/workspace/tmp/cloudinary_upload.py`

## 接口总表
| 接口 | 方法 | 作用 | 当前状态 | 已封装脚本 |
| --- | --- | --- | --- | --- |
| `GetBrands` | `GET` | 鉴权烟测，验证账号链路 | 已实调 | `falabella_probe.py` |
| `GetProducts` | `GET` | 读店铺商品、读状态、读库存、按 SKU 搜索 | 已实调 | `falabella_probe.py` `falabella_create_from_product_core.py` `falabella_relist.py` `falabella_rebuild_variants_from_product_core.py` `falabella_update_stock.py` |
| `GetCategoryTree` | `GET` | 拉全量类目树 | 已实调 | `falabella_catalog_probe.py` |
| `GetCategoryAttributes` | `GET` | 拉某类目属性和枚举 | 已实调，未脚本化 | 暂无独立脚本 |
| `GetContentScore` | `GET` | 拉类目内容分规则 | 已实调，未脚本化 | 暂无独立脚本 |
| `ProductCreate` | `POST` | 创建商品或变体 | 已实调 | `falabella_create_from_product_core.py` `falabella_relist.py` `falabella_rebuild_variants_from_product_core.py` |
| `ProductRemove` | `POST` | 按 `SellerSku` 删除商品 | 已实调 | `falabella_relist.py` `falabella_rebuild_variants_from_product_core.py` |
| `Image` | `POST` | 给 SKU 配图 | 已实调 | `falabella_create_from_product_core.py` `falabella_relist.py` `falabella_rebuild_variants_from_product_core.py` |
| `FeedStatus` | `GET` | 轮询异步 feed 结果 | 已实调 | `falabella_create_from_product_core.py` `falabella_relist.py` `falabella_rebuild_variants_from_product_core.py` |
| `UpdateStock` | `POST` | 更新库存 | 已实调 | `falabella_update_stock.py` |
| Cloudinary `image/upload` | `POST` | 先把本地图变成公网图 URL | 已实调 | `cloudinary_upload.py` |

## Falabella 接口清单
### 1. `GetBrands`
- 作用：
  - 最小只读鉴权烟测。
- 当前调用方式：
  - `GET /?Action=GetBrands`
- 当前额外参数：
  - 无
- 当前输出用途：
  - 只验证凭据、签名、连通性是否正常。
- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_probe.py`
- 当前实物结果：
  - `falabella-ops/workspace/state/probes/20260608T091445Z/get_brands.xml`
- 官方文档：
  - `https://developers.falabella.com/v600/reference/getbrands`

### 2. `GetProducts`
- 作用：
  - 店铺现状回查
  - 按 SKU 搜商品
  - 回读创建后状态
  - 回读库存变更
- 当前调用方式：
  - `GET /?Action=GetProducts`
- 当前用过的查询参数：
  - `Filter=all`
  - `Search=<sku 或 product_key>`
  - `Limit=100` 或 `1000`
  - `Offset=<分页偏移>`
- 当前解析的核心字段：
  - `SellerSku`
  - `ParentSku`
  - `Name`
  - `Brand`
  - `PrimaryCategory`
  - `Variation`
  - `Color`
  - `ColorBasico`
  - `Talla`
  - `QCStatus`
  - `ContentScore`
  - `BusinessUnit/OperatorCode`
  - `BusinessUnit/Price`
  - `BusinessUnit/Stock`
  - `BusinessUnit/Status`
  - `BusinessUnit/IsPublished`
  - `Images/Image`
- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_probe.py`
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_relist.py`
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_update_stock.py`
- 当前实物结果：
  - 全店状态回查：
    - `falabella-ops/workspace/state/status-checks/20260609T022716Z/get_products_offset_0.xml`
  - 创建后回读：
    - `falabella-ops/workspace/state/listings/poncho-acrylic-ethnic-pattern-001/20260608T143339Z/04_get_after.xml`
- 当前判读口径：
  - `Status=active` 只代表店铺侧启用
  - `QCStatus=pending` 代表进入审核流
  - `QCStatus=rejected` 代表审核驳回
  - `IsPublished=0` 代表还没前台可售
- 官方文档：
  - `https://developers.falabella.com/v600.0.0/reference/getproducts`

### 3. `GetCategoryTree`
- 作用：
  - 拉全量类目树，给类目探索脚本做关键词匹配。
- 当前调用方式：
  - `GET /?Action=GetCategoryTree`
- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_catalog_probe.py`
- 当前实物结果：
  - `falabella-ops/workspace/state/catalog-probes/20260608T094145Z/get_category_tree.xml`
  - `falabella-ops/workspace/state/catalog-probes/20260608T094145Z/matches.json`
- 当前用途：
  - 先定位类目 ID，再继续查属性和分值规则。
- 官方文档：
  - `https://developers.falabella.com/v500/reference/getcategorytree`

### 4. `GetCategoryAttributes`
- 作用：
  - 拉某个类目的属性定义、必填项、枚举值和 `FeedName`。
- 当前调用方式：
  - `GET /?Action=GetCategoryAttributes`
- 当前关键参数：
  - `PrimaryCategory=<category_id>`
- 当前状态：
  - 已实调
  - 还没有独立脚本封装
- 当前实物结果：
  - `falabella-ops/workspace/state/catalog-probes/current-category-attrs-1436.xml`
  - `falabella-ops/workspace/state/catalog-probes/current-category-attrs-2091.xml`
- 当前怎么用：
  - 决定 `ProductData` 该写哪些字段
  - 决定哪些字段是 dropdown，不能自由写值
  - 判断类目是否支持真正的多变体
- 当前实战结论：
  - `1436` 和 `2091` 都存在严格枚举
  - `Unitalla`、`M-XXL` 不能直接照搬业务文本
- 官方文档：
  - `https://developers.falabella.com/v600/reference/getcategoryattributes`

### 5. `GetContentScore`
- 作用：
  - 拉类目内容分规则，反推为什么商品分数低、哪些字段还能提分。
- 当前调用方式：
  - `GET /?Action=GetContentScore`
- 当前关键参数：
  - `CategoryId=<category_id>`
  - `GetRulesOnly=true`
  - `Operator=facl`
- 当前状态：
  - 已实调
  - 还没有独立脚本封装
- 当前实物结果：
  - `falabella-ops/workspace/state/status-checks/content_score_1436.xml`
  - `falabella-ops/workspace/state/status-checks/content_score_2091.xml`
- 当前怎么用：
  - 查 `1436` 时，定位到：
    - 描述词数
    - `MaterialDeVestuario`
    - `Ancho`
    - `Largo`
    - `Composicion`
    - 图片数
  - 查 `2091` 时，定位到：
    - `EstiloDeVestuario`
    - `MedidasDelModelo`
    - `LargoDelPantalon`
    - 图片数
- 当前实战用途：
  - `chal-001` 从 `50 -> 90`
  - 三护女裤从 `69 -> 90`
- 官方文档：
  - `https://developers.falabella.com/v600.0.0/reference/get-content-score`

### 6. `ProductCreate`
- 作用：
  - 创建单 SKU 商品
  - 创建多 SKU 变体组
- 当前调用方式：
  - `POST /?Action=ProductCreate`
- 当前接口特性：
  - 异步
  - 返回 `RequestId`
  - 必须后续用 `FeedStatus` 回查
- 当前请求体结构：

```xml
<Request>
  <Product>
    <SellerSku>...</SellerSku>
    <ParentSku>...</ParentSku>
    <Name>...</Name>
    <Variation>...</Variation>
    <Color>...</Color>
    <ColorBasico>...</ColorBasico>
    <Talla>...</Talla>
    <ProductId>...</ProductId>
    <Description>...</Description>
    <Brand>...</Brand>
    <PrimaryCategory>...</PrimaryCategory>
    <TaxClass>...</TaxClass>
    <BusinessUnits>
      <BusinessUnit>
        <OperatorCode>facl</OperatorCode>
        <Price>...</Price>
        <SpecialPrice>...</SpecialPrice>
        <SpecialFromDate>...</SpecialFromDate>
        <SpecialToDate>...</SpecialToDate>
        <Stock>...</Stock>
        <Status>active</Status>
      </BusinessUnit>
    </BusinessUnits>
    <ProductData>
      <ConditionType>Nuevo</ConditionType>
      <PackageWidth>...</PackageWidth>
      <PackageLength>...</PackageLength>
      <PackageHeight>...</PackageHeight>
      <PackageWeight>...</PackageWeight>
      <...类目属性...>...</...类目属性...>
    </ProductData>
  </Product>
</Request>
```

- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_relist.py`
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
- 当前实物请求：
  - 单 SKU：
    - `falabella-ops/workspace/state/listings/poncho-acrylic-ethnic-pattern-001/20260608T143339Z/02_product_create_request.xml`
  - 变体重建：
    - `falabella-ops/workspace/state/variant-rebuilds/poncho-acrylic-ethnic-pattern-001/20260608T151157Z/03_create_1_poncho-acrylic-ethnic-pattern-001_request.xml`
- 当前实战规则：
  - 多变体时，所有子 SKU 都绑同一个 `ParentSku`
  - 根 SKU 自己也可以是可售子项
  - 根 SKU 写条码 `ProductId`
  - 兄弟子 SKU 当前不重复写 `ProductId`
- 官方文档：
  - `https://developers.falabella.com/v600.0.0/reference/productcreate`

### 7. `ProductRemove`
- 作用：
  - 按 `SellerSku` 删除旧商品
  - 用于“删后重建”
  - 用于把 simple listing 重建成变体组
- 当前调用方式：
  - `POST /?Action=ProductRemove`
- 当前请求体结构：

```xml
<Request>
  <Product>
    <SellerSku>...</SellerSku>
  </Product>
</Request>
```

- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_relist.py`
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
- 当前实物请求：
  - `falabella-ops/workspace/state/relist/20260608T092401Z/02_product_remove_request.xml`
- 当前实战规则：
  - 删除后不能只信响应
  - 必须继续用 `GetProducts` 轮询，确认 SKU 已经消失
- 官方文档：
  - `https://developers.falabella.com/v600/reference/productremove`

### 8. `Image`
- 作用：
  - 给一个 SKU 绑定一组公网图片 URL
- 当前调用方式：
  - `POST /?Action=Image`
- 当前接口特性：
  - 异步
  - 返回 `RequestId`
  - 要继续用 `FeedStatus` 回查
  - 第一张图会成为主图
  - 会替换该 SKU 之前全部图片
  - 最多 `8` 张
- 当前请求体结构：

```xml
<Request>
  <ProductImage>
    <SellerSku>...</SellerSku>
    <Images>
      <Image>https://...</Image>
      <Image>https://...</Image>
    </Images>
  </ProductImage>
</Request>
```

- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_relist.py`
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
- 当前实物请求：
  - `falabella-ops/workspace/state/relist/20260608T092749Z/04_image_request.xml`
  - `falabella-ops/workspace/state/variant-rebuilds/leggings-spandex-acrylic-pads-pink-purple-001/20260608T172559Z/04_image_1_leggings-spandex-acrylic-pads-pink-purple-001_request.xml`
- 当前实战规则：
  - Falabella 不吃本地文件路径
  - 只吃公网可访问 URL
  - Cloudinary 图能打开，不代表 Falabella 一定接受
  - 白底生成图有时要先本地重存成规范 JPEG 再传
- 官方文档：
  - `https://developers.falabella.com/v600/reference/image`

### 9. `FeedStatus`
- 作用：
  - 看异步 feed 最终有没有成功
  - 看 `ProductCreate` / `Image` 有没有失败记录
- 当前调用方式：
  - `GET /?Action=FeedStatus`
- 当前关键参数：
  - `FeedID=<RequestId>`
- 当前解析字段：
  - `Feed`
  - `Status`
  - `Action`
  - `Source`
  - `TotalRecords`
  - `ProcessedRecords`
  - `FailedRecords`
  - `FeedErrors`
  - `FeedWarnings`
- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_create_from_product_core.py`
  - `falabella-ops/workspace/tmp/falabella_relist.py`
  - `falabella-ops/workspace/tmp/falabella_rebuild_variants_from_product_core.py`
- 当前实物结果：
  - `falabella-ops/workspace/state/relist/20260608T092401Z/03_create_feedstatus_1.xml`
- 当前实战规则：
  - `ProductCreate` 和 `Image` 都不能只看提交响应
  - 一定要继续轮询，直到：
    - `finished`
    - `error`
    - `canceled`
- 官方文档：
  - `https://developers.falabella.com/v600.0.0/reference/feedstatus`

### 10. `UpdateStock`
- 作用：
  - 更新 SKU 库存
- 当前调用方式：
  - `POST /?Action=UpdateStock`
- 当前请求体结构：

```xml
<Request>
  <Warehouse>
    <Stock>
      <SellerSku>...</SellerSku>
      <Quantity>10</Quantity>
    </Stock>
  </Warehouse>
</Request>
```

- 官方文档还支持的可选字段：
  - `GSCFacilityId`
  - `SellerWarehouseId`
- 当前脚本：
  - `falabella-ops/workspace/tmp/falabella_update_stock.py`
- 当前实物请求：
  - `falabella-ops/workspace/state/stock-updates/20260609T082334Z/02_update_request_01_chal-001.xml`
- 当前实战规则：
  - 当前库存回读仍统一走 `GetProducts`
  - 本轮已经实测把 9 个 SKU 全部改到 `10`
  - 库存改动不会自动改变 `QCStatus`
- 当前实物结果：
  - `falabella-ops/workspace/state/stock-updates/20260609T082334Z/result.json`
- 官方文档：
  - `https://developers.falabella.com/v500/reference/updatestock`

## Cloudinary 接口清单
### `POST /v1_1/{cloud_name}/image/upload`
- 作用：
  - 把 `product-core` 本地图先转成公网 URL
  - 给 Falabella `Image` 接口使用
- 当前请求方式：
  - `multipart/form-data`
- 当前关键字段：
  - `folder`
  - `public_id`
  - `overwrite=true`
  - `unique_filename=false`
  - `use_filename=false`
  - `resource_type=image`
  - `file=@<local path>`
- 当前脚本：
  - `falabella-ops/workspace/tmp/cloudinary_upload.py`
- 当前输出：
  - `falabella-ops/workspace/state/cloudinary/uploads/<product_key>/<run_id>/uploads.json`
  - `falabella-ops/workspace/state/cloudinary/manifests/<product_key>.json`
- 当前实战规则：
  - `public_id` 最好清洗成 ASCII
  - 变体图要按 `variant_key` 分组
  - 后续 Falabella 补图时只用 `secure_url`
- 当前实物结果：
  - `falabella-ops/workspace/state/cloudinary/manifests/poncho-acrylic-ethnic-pattern-001.json`
  - `falabella-ops/workspace/state/cloudinary/manifests/leggings-spandex-acrylic-pads-pink-purple-001.json`
- 官方文档：
  - `https://cloudinary.com/documentation/upload_images`

## 脚本能力总表
### `falabella_probe.py`
- 封装接口：
  - `GetBrands`
  - `GetProducts`
- 输入：
  - `--env-file`
  - `--output-dir`
- 输出：
  - `get_brands.xml`
  - `get_products_offset_*.xml`
  - `summary.json`
- 角色：
  - 店铺状态总入口

### `falabella_catalog_probe.py`
- 封装接口：
  - `GetCategoryTree`
- 输入：
  - `--env-file`
  - `--output-dir`
  - `--search`
- 输出：
  - `get_category_tree.xml`
  - `matches.json`
- 角色：
  - 类目树关键词搜索

### `falabella_create_from_product_core.py`
- 封装接口：
  - `GetProducts`
  - `ProductCreate`
  - `FeedStatus`
  - `Image`
- 角色：
  - 从 `product-core` 直接建一个 simple listing

### `falabella_relist.py`
- 封装接口：
  - `GetProducts`
  - `ProductRemove`
  - `ProductCreate`
  - `FeedStatus`
  - `Image`
- 角色：
  - 删除现有 SKU 再重建
  - 修复 `rejected`

### `falabella_rebuild_variants_from_product_core.py`
- 封装接口：
  - `GetProducts`
  - `ProductRemove`
  - `ProductCreate`
  - `FeedStatus`
  - `Image`
- 角色：
  - 把 `product-core` 商品拆成真实多变体

### `falabella_update_stock.py`
- 封装接口：
  - `GetProducts`
  - `UpdateStock`
- 角色：
  - 批量库存修改
  - 修改后回读确认

### `cloudinary_upload.py`
- 封装接口：
  - Cloudinary `image/upload`
- 角色：
  - 先解决图片公网托管，再把 `secure_url` 喂给 Falabella

## 推荐组合流程
### 1. 只读鉴权
- `GetBrands`
- `GetProducts`

### 2. 查类目和提分规则
- `GetCategoryTree`
- `GetCategoryAttributes`
- `GetContentScore`

### 3. 单 SKU 上架
- Cloudinary `image/upload`
- `ProductCreate`
- `FeedStatus`
- `Image`
- `FeedStatus`
- `GetProducts`

### 4. `rejected` 修复
- `GetProducts`
- `GetCategoryAttributes`
- `GetContentScore`
- `ProductRemove`
- `GetProducts` 轮询删除完成
- `ProductCreate`
- `FeedStatus`
- `Image`
- `FeedStatus`
- `GetProducts`

### 5. 多变体重建
- Cloudinary `image/upload`
- `GetProducts`
- `ProductRemove` 批量删旧 SKU
- `GetProducts` 轮询删除完成
- `ProductCreate` 批量建子 SKU
- `FeedStatus` 批量回查
- `Image` 批量补图
- `FeedStatus` 批量回查
- `GetProducts`

### 6. 批量改库存
- `GetProducts`
- `UpdateStock`
- `GetProducts`

## 当前缺口
- `GetCategoryAttributes` 还没有独立脚本，后续应该补一个 `falabella_category_attributes.py`
- `GetContentScore` 还没有独立脚本，后续应该补一个 `falabella_content_score.py`
- `GetStock` 还没有接，当前库存回读统一用 `GetProducts`
- `ProductUpdate` 还没有接，当前修复统一走“删后重建”

## 当前最适合后续抽离的模块边界
- `auth/signing`
  - 统一 HMAC 签名和 query 组装
- `catalog`
  - `GetCategoryTree`
  - `GetCategoryAttributes`
  - `GetContentScore`
- `products-read`
  - `GetBrands`
  - `GetProducts`
- `products-write`
  - `ProductCreate`
  - `ProductRemove`
  - `Image`
  - `FeedStatus`
  - `UpdateStock`
- `media-hosting`
  - Cloudinary 上传和 manifest 输出
- `flows`
  - probe
  - relist
  - create-from-product-core
  - rebuild-variants
  - bulk-stock-update
