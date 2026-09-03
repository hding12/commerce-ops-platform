# Paris 真实 UUID 解析二阶段任务指令

日期：2026-07-13

## 1. 任务目标

当前 Paris 新管线已经完成一半：

- `classification` 已替代 `family/category` 猜测
- `paris_compiled_attributes` 编译块已落地
- `build-create` 不再从 `facts` 猜测属性
- 内部语义字段已排除
- `build-create` 已支持条件认证与价格透传
- `validate-create` 在 `registry` 正常可读时，未知 attribute ID 已升级为 `issue`

但主链路还没有闭环：

- 只有颜色属性 UUID 是真实的
- `brand / model / main_material / size` 仍不是 Paris 平台真实 attribute UUID
- `validate-create` 在 `registry_unavailable` 时仍然 fail-open

本轮目标只有一个：

> 让 Paris create payload 中出现的所有 attribute ID 都来自真实 Paris registry，而不是本地生成值。

---

## 2. 当前准确状态

### 2.1 已完成

1. `product-core export channel-input --channel paris`
   - 会输出 `channel_mappings.paris.classification`
   - 会输出 `channel_mappings.paris.paris_compiled_attributes`

2. `paris-ops catalog build-create`
   - 会直接消费 `classification`
   - 不再从 `facts` 猜 `family/category`
   - 在编译块完整时可跳过认证

3. `validate-create`
   - 在 `registry.get_family_attributes()` 成功时，未知 attribute ID 记为 `issue`

### 2.2 未完成

1. 非 color 属性 UUID 不是真实平台值
2. `size` 轴 attribute UUID 也不是真实平台值
3. `validate-create` 在 `ParisRegistryError` 分支仍然只记 warning
4. `product-core` 没有 Paris registry 访问能力

---

## 3. 架构决策

本轮**不要**把 `product-core` 直接耦合到 `paris-ops` 客户端。

采用独立解析步骤：

1. `product-core export channel-input --channel paris`
   - 负责商品真源导出
   - 不负责访问 Paris registry

2. `paris-ops catalog resolve-uuids`
   - 负责把 Paris 导出中的语义属性编译块解析成**真实 attribute UUID**
   - 负责读取 Paris registry / family attributes / shared cache

3. `paris-ops catalog build-create`
   - 只接受已 resolve 的 UUID 输入
   - 不再容忍 synthetic/placeholder/uuid5 attribute ID

4. `paris-ops catalog validate-create`
   - 对 registry 不可用改为 fail-closed
   - 对未知 attribute ID 一律阻断

一句话：

> `product-core` 输出语义，`paris-ops` 解析 UUID，`build-create` 只编译，`validate-create` 只校验。

---

## 4. 禁止事项

本轮明确禁止：

1. 继续把 `uuid.uuid5(...)` 生成值当作“真实 UUID”
2. 继续让 `build-create` 直接接受 synthetic/placeholder attribute ID
3. 继续把 `registry_unavailable` 当 warning 放过
4. 把 `product-core` 直接改成依赖 `paris-ops` Python 客户端
5. 再引入 `product_type -> 硬编码属性 UUID` 常量表作为最终真源
6. 用模糊字符串匹配去“猜”真实 attribute UUID

---

## 5. 目标流程

修复后标准流程应为：

```text
product.json
  -> product-core export channel-input --channel paris
  -> paris-ops catalog resolve-uuids --channel-input ... --store ...
  -> paris-ops catalog build-create --channel-input ...resolved.json
  -> paris-ops catalog validate-create --payload ...
  -> paris-ops catalog create --payload ...
```

其中：

- `export` 输出语义编译块
- `resolve-uuids` 填入真实 Paris attribute UUID
- `build-create` 不再做 UUID 解析

---

## 6. 任务分解

### 6.1 `product-core` 任务

#### 任务 A1：调整 `paris_compiled_attributes` 语义

不要再把 `brand/model/main_material/size` 填成本地生成的 `uuid5`。

要求：

1. `paris_compiled_attributes` 中，未解析为真实 UUID 的属性必须以“语义待解析”形式表达。
2. 可接受两种方案，任选其一，但必须清晰稳定：
   - 方案 1：`attribute_id: null` + `source_key`
   - 方案 2：单独拆成 `unresolved_product_attributes` / `unresolved_variant_attribute_schemas`
3. 已知真实值的 `color` 可保留真实 UUID `705bb298-6558-425c-9a4c-3e1b65c73060`
4. 内部语义字段继续排除：
   - `usage_hint`
   - `size_scheme_hint`
   - `likely_product_form`

目标：

`product-core` 导出不能再伪造“看起来像真实 UUID”的值。

#### 任务 A2：更新导出合同文档

更新 Paris channel input contract：

1. 说明 `paris_compiled_attributes` 分为：
   - 已解析真实 UUID 的字段
   - 待 `resolve-uuids` 解析的字段
2. 文档中禁止把 synthetic uuid5 视为真实平台 ID
3. 明确 `build-create` 只接受 resolve 后输入

---

### 6.2 `paris-ops` 任务

#### 任务 B1：新增 `catalog resolve-uuids`

新增正式命令：

```bash
paris-ops --store <store> catalog resolve-uuids --channel-input <path>
```

职责：

1. 读取 `channel_mappings.paris.classification.family_id`
2. 获取该 family 的真实 attribute registry
3. 按显式规则把语义字段解析成真实 attribute UUID
4. 产出 resolved channel-input 或 resolved artifact

建议输出位置：

- `workspace/state/<store>/catalog-resolve/`
- 文件命名示例：
  - `resolved.<product_key>.<timestamp>.json`

#### 任务 B2：引入“语义键 -> Paris attribute”显式映射规则

不要再按 registry 名称自由碰撞匹配。

必须新增一层显式映射规则，至少支持：

- `brand` -> `Marca`
- `model` -> `Modelo`
- `main_material` -> family-specific material field
- `size` -> `Talla`

要求：

1. 规则必须可审计、可测试
2. 匹配只能 exact-match 已定义候选名/候选 code/候选 label
3. 不允许模糊包含匹配
4. 若某语义键：
   - 无规则
   - 匹配到 0 个 attribute
   - 匹配到 >1 个 attribute
   则直接 fail-fast

建议位置：

- `paris-ops/tool-src/src/paris_ops/runtime/paris_attribute_resolution.py`
- 或 JSON/py 规则表

#### 任务 B3：引入共享 registry snapshot

attribute UUID 是平台级，不应被单店铺能力绑死。

要求：

1. 建立 channel-level shared registry cache
2. `resolve-uuids` 优先顺序：
   - live registry
   - shared snapshot
3. 若当前 store 无法读取 live registry，但 shared snapshot 可用，允许继续
4. 若 live 与 snapshot 都不可用，直接 fail-closed

建议目录：

- `paris-ops/workspace/state/shared/registry/`

缓存粒度至少包括：

- families
- family attributes by `family_id`

#### 任务 B4：`build-create` 只接受 resolved 输入

`build-create` 必须收紧：

1. 如果输入仍含 unresolved attribute refs，直接报错
2. 如果输入中 attribute ID 仍带 synthetic/uuid5 标记，直接报错
3. 不再在 `build-create` 内做任何 attribute UUID 解析

目标：

把 `resolve-uuids` 和 `build-create` 职责彻底分开。

#### 任务 B5：`validate-create` 改为真正 fail-closed

当前主路径已收紧，但 `ParisRegistryError` 分支仍会放过。

要求：

1. `registry unavailable` 改为 `issue`
2. family attributes 无法读取时：
   - 不允许继续给出 “valid=true”
   - 不允许仅 warning
3. 当 payload 来自 resolved artifact 时：
   - 若 registry 可用，校验真实 UUID 是否属于 family
   - 若 registry 不可用，明确报 `registry_unavailable`

---

## 7. 推荐实现顺序

1. 先改 `product-core`，停止输出 synthetic uuid5 作为“已解析值”
2. 再实现 `catalog resolve-uuids`
3. 再收紧 `build-create`
4. 最后收紧 `validate-create`

不要反过来做。

原因：

- 如果先收紧 `build-create` / `validate-create`，现有输入会全部挂死
- 必须先有 resolved artifact，后面的 fail-closed 才能真正落地

---

## 8. 验收标准

### 8.1 真实样例验收

必须至少验以下样例：

1. `cleaning-wipes-80pcs-v2`
2. `shawl-acrylic-black-001`
3. 1 个带尺寸轴的商品

每个样例都要跑：

1. `product-core export channel-input --channel paris`
2. `paris-ops catalog resolve-uuids`
3. `paris-ops catalog build-create`
4. `paris-ops catalog validate-create`

### 8.2 必须满足的结果

1. `build-create` 产物中的所有 attribute ID 都是：
   - 真实 Paris attribute UUID
   - 不再含 uuid5 synthetic 值

2. `cleaning-wipes-80pcs-v2`
   - 价格必须保留 `3200`
   - 不再报 `Cannot resolve attribute 'brand'`

3. 当 registry 不可用时：
   - `resolve-uuids` 直接失败，或使用 shared snapshot 成功
   - `validate-create` 必须 issue，不得 warning 放过

4. `build-create` 对 unresolved 输入必须 fail-fast

### 8.3 测试要求

至少新增测试：

1. unresolved compiled block 不能进入 `build-create`
2. `resolve-uuids` 可把 `brand/model/main_material/size` 解析成真实 UUID
3. registry unavailable + no snapshot -> fail
4. registry unavailable + snapshot available -> pass
5. `validate-create` 在 `ParisRegistryError` 时返回 issue
6. 不再接受 synthetic uuid5 作为 resolved UUID

---

## 9. 交付要求

完成报告必须包含：

1. 新命令说明：
   - `catalog resolve-uuids`

2. 设计说明：
   - unresolved schema 长什么样
   - resolved schema 长什么样
   - shared registry snapshot 放在哪里

3. 真实样例输出：
   - `cleaning-wipes-80pcs-v2` 的 resolved artifact
   - `build-create` 产物
   - `validate-create` 结果

4. 测试结果：
   - 相关专项测试
   - `paris-ops` 全量
   - 若改了 `product-core`，则附 `product-core` 相关测试结果

5. 文档更新清单：
   - Paris channel input contract
   - `paris-ops` README
   - SOP / workflow 文档

---

## 10. 一句话验收口径

只有当以下条件同时成立时，本轮才算完成：

> `build-create` 不再产生任何 synthetic attribute ID，`validate-create` 在 registry 异常时也不会放过坏 payload。

