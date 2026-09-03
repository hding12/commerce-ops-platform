# Walmart Chile Taxonomy / Spec 契约

更新时间：2026-05-26

本文件记录 `walmart-ops` 当前对 taxonomy/spec 的官方依据、live 结果和待确认点。

## 1. 当前代码位置

- [taxonomy.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/walmart/taxonomy.py:12)
- [category_search.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/category_search.py:1)
- [spec_lookup.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/spec_lookup.py:1)
- [probe.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/probe.py:81)
- [spec_registry.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/runtime/spec_registry.py:1)

## 2. taxonomy

### 2.1 当前实现

```text
GET /v3/items/taxonomy?version=v3&feedType=MP_ITEM_INTL
```

状态：`unresolved`（experimental / probe-only）

### 2.2 Live 结果

认证头正确后，当前 path 不再返回 `401`，而是：

```text
404 CONTENT_NOT_FOUND.GMP_ITEM_QUERY_API
NoItemsfoundfortheinputparameters
```

这说明：
1. auth 已通过
2. path 或参数仍未对齐

### 2.3 已排除路径

- `GET /v3/taxonomy` → `404 No static resource`

### 2.4 当前最可能的方向

- `GET /v3/items/taxonomy` 比 `/v3/taxonomy` 更接近真实资源，但参数组合仍需探索

待验证变量：
- `version`
- `feedType`
- 可能的 seller/market-specific 限定参数

## 3. spec

### 3.1 当前实现 — 本地 schema registry（默认）

默认不再调用 live API。改为从本地静态 schema 文件加载：

| feed_type | 文件 |
|---|---|
| `MP_ITEM_INTL` | `resources/specs/cl/CL_MP_ITEM_INTL_SPEC.json` |
| `MP_MAINTENANCE` | `resources/specs/cl/CL_MP_MAINTENANCE_SPEC.json` |
| `MP_ITEM_MATCH` | `resources/specs/cl/CL_MP_SETBY_MATCH_SPEC.json` |

live API 路径保留在 `taxonomy.py` 中作为 probe-only / experimental 能力，仅通过 `--live-probe` 触发。

状态：`local_registry (placeholder — replace with official schemas)`

### 3.2 Live 结果（probe-only）

```text
GET /v3/items/item-spec/shawl/4.1 -> 404 No static resource
GET /v3/items/walmart/item-spec/shawl/4.1 -> 404 No static resource
POST /v3/items/item-spec -> 404 No static resource
```

live endpoint 尚未对齐。等官方文档确认后替换本地 registry 的 placeholder 文件即可。

### 3.3 已试探但未确认的 live 路径

- `GET /v3/items/item-spec/{productType}/{specVersion}` — 404
- `GET /v3/items/walmart/item-spec/{productType}/{specVersion}` — 404
- `POST /v3/items/item-spec` — 404
- `POST /v3/items/walmart/item-spec` — 404

## 4. 开发协作规则

在 taxonomy/spec 未对齐前：

1. `taxonomy.py` 继续标记为 `experimental / probe-driven`
2. `spec_lookup.py` 默认从本地 registry 读，不调用网络
3. 任何新 live 路径都必须先通过 `debug discover-endpoints` 记录
4. 一旦确认正确 endpoint / schema，替换 `resources/specs/cl/` 下的 placeholder 文件即可
5. 未确认前不要把 spec 结果强耦合进 publish 主链

## 5. 当前建议

1. `debug discover-endpoints` 扩到了 4 path × 4 param combos（taxonomy）+ GET + POST+JSON（spec）
2. 用官方文档锁定正确的 taxonomy/spec path 后，更新 `taxonomy.py` 顶部的配置变量 + registry 文件
3. feeds / inventory / price / orders 的写入 smoke 可以开始了（auth 已通过，feeds endpoint 200）
