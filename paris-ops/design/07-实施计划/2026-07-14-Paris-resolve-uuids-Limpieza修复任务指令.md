# Paris resolve-uuids Limpieza 修复任务指令

日期：2026-07-14

## 1. 任务目标

本轮不是泛泛修一个报错，而是修复 `catalog resolve-uuids` 在生产实测中暴露出来的三层缺口。

目标：

1. 修正 `family attributes` 元数据读取链路，停止把 public metadata endpoint 打到 BFF 宿主。
2. 修正 registry cache / shared snapshot 机制，避免空缓存和未落地 snapshot 让 fallback 形同虚设。
3. 修正 `cleaning-wipes-80pcs-v2 / Limpieza` 这类商品的属性语义编译规则，避免 `resolve-uuids` 即使拿到 registry 也继续生成错误 payload。

一句话：

> 让 `product-core export -> resolve-uuids -> build-create -> validate-create -> create` 这条新管线，至少对 `Limpieza / cleaning-wipes-80pcs-v2` 真实闭环，而不是只把第一层 404 改成 200。

---

## 2. 当前已确认事实

以下结论已经用生产凭据和历史成功样本核实，不允许开发再按猜测实现。

### 2.1 family/category 没填错

商品：

- `cleaning-wipes-80pcs-v2`

当前分类：

- `family_id = 68a1b85e-eb07-11eb-8b78-0eee6dcb5895`
- `category_id = 93b131f4-8872-11ed-82a0-12fa4d1104fd`

这组值在历史成功建品记录中已存在，不是运营填错。

证据：

- `product-core/workspace/state/products/cleaning-wipes-80pcs-v2/product.json`
- `product-core/workspace/exports/paris/cleaning-wipes-80pcs-v2.json`
- `paris-ops/workspace/state/longsee/catalog-create/create.apply.20260711T144241Z.json`
- `paris-ops/workspace/state/longsee/catalog-create/create.apply.20260712T170843Z.json`

### 2.2 `GET /v2/attributes/product/family/{familyId}` 不能走 BFF 宿主

生产实测结果：

- Public Developers API base:
  - `GET /v2/attributes/product/family/68a1b85e-eb07-11eb-8b78-0eee6dcb5895`
  - `HTTP 200`
- PIM BFF base:
  - 同路径
  - `HTTP 404`
  - `Cannot GET /v2/attributes/product/family/...`

当前代码错误点：

- `paris-ops/tool-src/src/paris_ops/clients/registry.py`
- `get_family_attributes()` 当前通过 `PimBffClient.http.get()` 打 BFF base

这不是 longsee 权限问题，而是当前实现把 endpoint 打错宿主。

### 2.3 longsee 当前 fallback 没真正兜底

当前 longsee store cache 中存在：

- `paris-ops/workspace/state/longsee/pim/registry.family_attrs.68a1b85e-eb07-11eb-8b78-0eee6dcb5895.json`

但已确认：

- `payload = []`
- cache 已过期
- `workspace/state/shared/registry/` 没有可用 snapshot 资产

所以现在的 fallback 机制只是代码结构存在，运行时资产并没有闭环。

### 2.4 `cleaning-wipes-80pcs-v2` 当前语义编译仍然不对

当前导出中的 `paris_compiled_attributes`：

- `unresolved_product_attributes`
  - `brand`
  - `model`
  - `main_material`
- `unresolved_variant_attribute_schemas`
  - `size`

但经过 live registry 和历史成功 payload 对照，已确认：

1. 该商品当前实际 variant axes 只有 `color`，没有真正的 `size` 轴。
2. `Limpieza` family 下存在：
   - `Marca`
   - `Modelo`
   - `Material Supermercado`
3. `Limpieza` family 下不存在：
   - `Talla`
   - `Material principal`
4. 历史成功 payload 中：
   - `Marca` 用的是 option 型 attribute
   - value 用的是 option ID `66ee3cc8-2de9-11ed-bf2b-0a1ec9f7d167`（`GENERICA`）
   - 不是文本 `"Genérica"`
5. 历史成功 payload 中，没有发送当前工具想当然编译出的 `size` 属性。

结论：

- 现在不是只差 attribute UUID。
- 当前 recipe 本身也把 `cleaning-wipes` 这类商品过度通用化了。

---

## 3. 禁止事项

本轮明确禁止：

1. 只修 `registry.py` 的宿主地址就宣称完成。
2. 继续把 `brand` 一律当 text 直写。
3. 继续对无 `size` 轴商品强制生成 `unresolved_variant_attribute_schemas: size`。
4. 继续把 `main_material` 统一映射为 `Material principal`。
5. 允许空 `payload` family cache 被写入并当成“有效缓存”使用。
6. 只做 store-local cache，不落 shared snapshot。

---

## 4. 必读文件

开始前必须完整阅读以下文件。

### 4.1 实现文件

- `paris-ops/tool-src/src/paris_ops/clients/registry.py`
- `paris-ops/tool-src/src/paris_ops/clients/public_api.py`
- `paris-ops/tool-src/src/paris_ops/commands/catalog.py`
- `paris-ops/tool-src/src/paris_ops/runtime/paris_attribute_resolution.py`
- `product-core/tool-src/src/core/export_channel_input.py`

### 4.2 合同与流程文档

- `product-core/docs/contracts/paris-channel-input-contract.md`
- `paris-ops/tool-src/README.md`
- `paris-ops/design/02-接口编排/2026-06-09-Paris-接口清单与脚本映射.md`
- `paris-ops/design/07-实施计划/2026-07-13-Paris-真实UUID解析二阶段任务指令.md`

### 4.3 真实证据

- `product-core/workspace/exports/paris/cleaning-wipes-80pcs-v2.json`
- `paris-ops/workspace/state/longsee/catalog-create/create.apply.20260711T144241Z.json`
- `paris-ops/workspace/state/longsee/catalog-create/create.apply.20260712T170843Z.json`
- `paris-ops/workspace/state/longsee/pim/registry.family_attrs.68a1b85e-eb07-11eb-8b78-0eee6dcb5895.json`

---

## 5. 任务分解

### 5.1 第一层：修正 family attributes metadata 读取宿主

#### 任务 A1：`registry.get_family_attributes()` 改走 Public API

要求：

1. `GET /v2/attributes/product/family/{familyId}` 必须走 Public Developers API base。
2. 不允许再通过 `PimBffClient.http` 请求该 endpoint。
3. 若需要，给 registry 层显式注入 `PublicApiClient`。
4. `families`、`categories/family/{familyId}`、`attributes/product/family/{familyId}` 这类 metadata endpoint 必须重新审视，统一按真实宿主归类，不允许再混写“public endpoint + BFF base”的实现。

建议修改点：

- `paris-ops/tool-src/src/paris_ops/clients/registry.py`
- `paris-ops/tool-src/src/paris_ops/commands/catalog.py`

#### 任务 A2：补 live endpoint 回归测试

至少补以下测试：

1. `get_family_attributes()` 调用的是 public client，不是 BFF client。
2. 当 public endpoint 返回 `results` 时，能正常读到 attributes。
3. 当 BFF endpoint 404 时，不应该再成为主路径失败原因。

---

### 5.2 第二层：修正 cache / shared snapshot 闭环

#### 任务 B1：禁止写入空 family cache

要求：

1. `get_family_attributes()` 拉到空 `results` 时，不能直接写成正式 cache 成功结果。
2. 需要区分：
   - `HTTP error`
   - `empty payload`
   - `valid non-empty payload`
3. 对于 `family attributes`，空 payload 默认按异常处理，不进入成功 cache。

#### 任务 B2：补 shared snapshot 真正写入逻辑

当前只有读路径，没有可靠写路径。

要求：

1. live 读取成功后，同时写：
   - `workspace/state/<store>/pim/registry.family_attrs.<family_id>.json`
   - `workspace/state/shared/registry/family_attrs.<family_id>.json`
2. shared snapshot 写入条件必须是：
   - payload 非空
   - JSON 结构合法
3. fallback 顺序保持：
   - live
   - store cache
   - shared snapshot
4. 如果三者都不可用，明确 fail-closed。

#### 任务 B3：补 cache / snapshot 回归测试

至少覆盖：

1. 非空 live payload 会同时刷新 store cache 和 shared snapshot。
2. 空 payload 不会污染 cache。
3. live 异常时，store cache 可用则继续。
4. store cache 不可用时，shared snapshot 可用则继续。
5. 三者都不可用时明确报错。

---

### 5.3 第三层：修正 `cleaning-wipes` family-aware 语义编译

#### 任务 C1：不要为无 size 轴商品强制生成 unresolved `size`

当前 `cleaning-wipes-80pcs-v2` 的 `catalog_model` 没有真实 `size` 轴，但编译块仍然硬生成了：

- `unresolved_variant_attribute_schemas: [{axis: size, source_key: size}]`

要求：

1. `product-core` 侧或 `resolve-uuids` 前置规则必须以真实 `catalog_model.axes` 为准。
2. 只有商品确实存在该变体轴时，才生成对应 unresolved variant schema。
3. `color-only` 商品不能被强制要求解析 `size`。

建议修改点：

- `product-core/tool-src/src/core/export_channel_input.py`

#### 任务 C2：引入 family-aware attribute recipe，不再全局硬套

当前 `brand/model/main_material/size` 这套语义对 `Limpieza` 不成立。

要求：

1. `brand`
   - 需要支持 option 型解析，不是只解析 attribute UUID
   - 对 `Limpieza` 的 `Marca`，最终 value 应为 option ID
2. `model`
   - 若 family 允许且历史成功样本使用，才发
3. `main_material`
   - 不能统一映射成 `Material principal`
   - 对 `Limpieza` 必须使用 family-specific 字段，或明确不发
4. `size`
   - 只有真实存在 size 轴的商品才进入编译

必须新增一层更准确的建模：

- `product_type + family_id` 级别
- 或 `product_type + family_name` 级别

不能继续只靠全局：

- `brand -> Marca`
- `model -> Modelo`
- `main_material -> Material principal`
- `size -> Talla`

#### 任务 C3：brand option 解析能力

`resolve-uuids` 当前只做 attribute ID 解析，不做 option 解析。

要求：

1. 对 option 型 product attribute，必须能进一步把 value 从语义值解析到 option ID。
2. 至少先支持本次实测样例：
   - `Marca`
   - `GENERICA`
3. 需要处理同名 option 重复问题，不能仅凭 option name 全局首个命中。
4. 匹配逻辑必须可审计、可测试。

最少要求：

1. family attribute 确认是 option/list 型时，进入 option resolve 流程。
2. option 匹配至少支持 exact normalized match。
3. 多命中时 fail-fast，不允许静默选一个。

---

## 6. 交付定义

本轮交付必须同时包含：

1. 代码修复
2. 测试
3. 文档更新
4. 至少一个真实样例产物

### 6.1 代码

至少涉及：

- `paris-ops/tool-src/src/paris_ops/clients/registry.py`
- `paris-ops/tool-src/src/paris_ops/commands/catalog.py`
- `paris-ops/tool-src/src/paris_ops/runtime/paris_attribute_resolution.py`
- `product-core/tool-src/src/core/export_channel_input.py`

### 6.2 测试

至少新增或更新以下测试组：

1. metadata endpoint host routing tests
2. cache / shared snapshot tests
3. `cleaning-wipes-80pcs-v2` export / resolve regression tests
4. option-valued `Marca` resolution tests
5. no-size-axis product must not emit unresolved `size` tests

### 6.3 文档

至少更新：

- `product-core/docs/contracts/paris-channel-input-contract.md`
- `paris-ops/tool-src/README.md`

文档必须明确：

1. family attributes metadata endpoint 走 public API
2. shared snapshot 的生成与 fallback 顺序
3. `resolve-uuids` 不只是解析 attribute UUID，还可能解析 option value
4. 无 size 轴商品不会强制要求 size resolve

---

## 7. 严格验收标准

开发完成后，以下条件必须全部满足，缺一不可。

### 7.1 endpoint 层

1. `cleaning-wipes-80pcs-v2` 的 `resolve-uuids` 不再报：
   - `Failed to fetch attributes for family ...: Not Found`
2. `GET /v2/attributes/product/family/{familyId}` 主路径明确走 public API。

### 7.2 cache 层

1. `registry.family_attrs.<family>.json` 不再出现空 `payload` 被当成成功缓存。
2. shared snapshot 有真实文件落地。
3. 清空 store-local cache 后，若 shared snapshot 存在，`resolve-uuids` 仍可继续。

### 7.3 语义层

1. `cleaning-wipes-80pcs-v2` 导出不再包含无意义的 unresolved `size`。
2. `brand` 若走 `Marca`，最终 value 必须能解析到 option ID，而不是 `"Genérica"` 文本。
3. `main_material` 不得再盲目映射到 `Material principal`。
4. build 出来的 payload 要与历史成功样本在“字段集合层面”基本一致，不允许多出明显错误属性。

### 7.4 样例层

至少提供以下真实产物：

1. `cleaning-wipes-80pcs-v2` 的 resolved channel input
2. 对应 build-create payload
3. validate-create 报告

并说明：

1. 最终发出的 product attributes 列表
2. 哪些 attribute 是 option 型
3. 哪些 value 被解析成了 option ID

---

## 8. 最终完成口径

只有当以下陈述为真，才能对外说“修复完成”：

> `cleaning-wipes-80pcs-v2` 可以从最新 `product-core export` 出发，经 `resolve-uuids -> build-create -> validate-create` 成功走通，且不再依赖错误宿主、空缓存或错误的 size/material/brand 语义编译。

如果只是：

- 修掉了 BFF 404
- 但没有修 cache / snapshot
- 或没有修 `cleaning-wipes` 的 family-aware 语义

则不能宣称完成，只能说：

> 第一层 endpoint 路由已修复，主链路仍有 family-specific 编译缺口。
