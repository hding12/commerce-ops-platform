# Paris Ops 协作说明

## 工作区定位
- 当前目录是 Paris Marketplace 渠道运营项目目录，包含探索与工具化两个并存阶段。
- 稳定工具代码位于 `tool-src/`，设计文档位于 `design/`，运行态数据位于 `workspace/`。
- 当前目录不是 Git 仓库。

## 目录规则
- `design/` 只放中文方案、探索记录、接口结论，不放可执行源码。
- `tool-src/` 只放正式 CLI 工具源码和测试。
- `workspace/` 只放运行态文件，例如凭据模板、接口原始响应、探测脚本、临时输出。
- `workspace/secrets/` 只放本地凭据文件或模板，不记录真实密钥到文档。
- `workspace/state/` 只放稳定的探测结果、接口摘要、样本响应。
- `workspace/tmp/` 只放临时脚本和一次性探索工具（不再新增长期工具）。
- `archive/` 只放历史实验脚本和一次性修复资产，不再作为正式操作入口。

## 当前阶段：探索 + 工具化并存

## 当前阶段：探索 + 工具化并存

当前已完成的工具化迁移：
- `tool-src/` 已建立，包含 17 个正式 CLI 命令
- 新增 `catalog build-create` — 从 product-core 渠道输入编译建品 payload
- 新增 `catalog validate-create` — 对建品 payload 执行注册表校验
- 新增 `clients/registry.py` — 注册表缓存层（families, attributes, color options）
- `catalog create` 新增 provenance 检查，默认只接受 build-create 产物
- 所有命令支持 `--store mingzhao|longsee`
- 所有写操作默认 dry-run，需显式 `--apply`
- 输出格式支持 `json|table|md`
- 所有旧脚本仍保留在 `workspace/tmp/`，尚未删除

## 当前默认上架路径
- Commerce Ops 的新内容更新与新刊登优先使用公开商品 API；图片由已确认发布任务授权的 HTTPS 来源提供。下述 BFF 补图描述仅保留为旧工具兼容路径，不作为平台新计划的默认恢复方式；详见 [切换方案](../plans/2026-11-21-paris-public-api.md)。
- 已验证的官方主写链优先级：
  - `POST /v1/auth/apiKey`
  - `POST /v2/products`
  - `GET /v2/products/{id}`
  - 若图片缺失：`POST /api/medias/upload-temp` -> `PATCH /api/products/{id}`（BFF full-context）
  - `POST /v2/stock`
  - `GET https://www.paris.cl/test-{parentSku}.html`
- 当前不再把 `POST /api/products/unit` 作为默认首选建品路径。

## 当前默认运营统计路径
- `POST /v1/auth/apiKey`
- `GET /v1/orders/simple`
- `GET /v1/orders`
- `GET /v1/orders/{originOrderNumber}`
- `GET /v3/sub-orders`

## 当前已知平台时序
- 新建 SKU 后立刻写库存，`POST /v2/stock` 可能短暂返回 `Sku not found`；应按秒级重试。
- `POST /v2/products` 首次成功回包后，`variants[].medias` 可能暂时为空；后续补图默认走 `upload-temp + PATCH /api/products/{id}`。
- 商品创建或更新后进入 `pending / DISABLED` 是常见审核态，不等于建品失败。
- 前台 PDP 是否可访问，必须单独探针验证。

## 新开发者指引
1. 先读 `tool-src/README.md` 了解命令用法
2. 代码入口：`tool-src/src/paris_ops/`
3. 运行时层：`runtime/` (paths, env, output)
4. 客户端层：`clients/` (public_api, pim_bff)
5. 命令层：`commands/` (13 个正式命令)
6. 迁移矩阵：`design/07-实施计划/2026-07-08-Paris-脚本迁移矩阵.md`

2026-11-23 内容 schema 只读投影额外保留官方 read_only 标志，供 Admin 限定 PPUM 补齐核验；普通编辑类型与机器权限不变。见 [拒审修复方案](../plans/2026-11-23-paris-rejection-repair.md)。
