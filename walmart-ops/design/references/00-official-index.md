# Walmart Chile 官方文档索引

更新时间：2026-05-26

本文件不是官网镜像，而是 `walmart-ops/` 当前集成所需的官方页面索引。
每条记录都带：

- `状态`：`verified` / `partial` / `unresolved` / `rejected`
- `来源`：`official-doc` / `live-verified`
- `备注`：当前工程和 live 验证结论

## 核心认证

| 标题 | URL | 状态 | 来源 | 备注 |
|---|---|---|---|---|
| Token API | [developer.walmart.com/cl-marketplace/reference/tokenapi](https://developer.walmart.com/cl-marketplace/reference/tokenapi) | `verified` | `official-doc` + `live-verified` | Token endpoint 可用；live 已验证需要 `WM_MARKET` 与 `WM_QOS.CORRELATION_ID`。 |
| Chile Marketplace Auth | [developer.walmart.com/doc/cl/cl-mp/cl-mp-auth/](https://developer.walmart.com/doc/cl/cl-mp/cl-mp-auth/) | `partial` | `official-doc` + `live-verified` | 文档与部分旧实现不一致，但已确认业务 API 不能走 Bearer-only。 |

## Catalog / Taxonomy / Spec

| 标题 | URL | 状态 | 来源 | 备注 |
|---|---|---|---|---|
| Item management API overview | [developer.walmart.com/cl-marketplace/docs/item-management-api-overview](https://developer.walmart.com/cl-marketplace/docs/item-management-api-overview) | `partial` | `official-doc` | 说明 item setup 与 feed 驱动流程。 |
| Set up and manage items | [developer.walmart.com/cl-marketplace/docs/set-up-and-manage-items](https://developer.walmart.com/cl-marketplace/docs/set-up-and-manage-items) | `partial` | `official-doc` | 描述 item setup、description 约束和异步 publish。 |
| Feeds overview | [developer.walmart.com/cl-marketplace/docs/feeds-overview](https://developer.walmart.com/cl-marketplace/docs/feeds-overview) | `partial` | `official-doc` | 轮询节奏和 feed 状态机参考。 |
| Item spec v4.X | [developer.walmart.com/cl-marketplace/docs/item-spec-v4x](https://developer.walmart.com/cl-marketplace/docs/item-spec-v4x) | `unresolved` | `official-doc` | 版本、feedType 信息有价值，但当前 taxonomy/spec 的 live path 仍未完全对齐。 |

## Offer / Orders

| 标题 | URL | 状态 | 来源 | 备注 |
|---|---|---|---|---|
| Inventory overview | [developer.walmart.com/doc/cl/cl-mp/cl-mp-inventory/](https://developer.walmart.com/doc/cl/cl-mp/cl-mp-inventory/) | `partial` | `official-doc` | 本地 builder 已完成，尚未做 live write smoke。 |
| Price overview | [developer.walmart.com/cl-marketplace/docs/price-overview](https://developer.walmart.com/cl-marketplace/docs/price-overview) | `partial` | `official-doc` | 本地 loop 已完成，尚未做 live write smoke。 |
| Order management API overview | [developer.walmart.com/cl-marketplace/docs/order-management-api-overview](https://developer.walmart.com/cl-marketplace/docs/order-management-api-overview) | `partial` | `official-doc` | 本地 loop 已完成，尚未做 live pull/ack smoke。 |

## 当前工程结论

1. `auth/header` 已经进入 `live-verified` 阶段。
2. `taxonomy/spec` 仍处于 `unresolved`，必须继续通过 `debug probe` 与官方文档对齐 path/params。
3. `feed / inventory / price / orders` 当前只可视为 `local-implemented`，尚未完成 live smoke。
