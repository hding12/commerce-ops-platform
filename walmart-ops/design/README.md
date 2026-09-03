# Walmart-ops 设计文档目录

本目录存放 `walmart-ops/` 的渠道架构与接入方案文档，全部使用中文。

## 目录说明
- `01-顶层架构/`：描述 Walmart Chile 渠道接入的总体结构、分层边界、运行空间和关键 ADR。
- `references/`：本地官方索引、工程化接口契约摘要、live 验证日志与机器可读状态文件。

## 当前文档
- `01-顶层架构/Walmart Chile渠道接入架构方案.md`
- `references/00-official-index.md`
- `references/01-auth-and-header-contract.md`
- `references/02-taxonomy-and-spec-contract.md`
- `references/03-feed-contract.md`
- `references/04-inventory-price-contract.md`
- `references/05-orders-contract.md`
- `references/06-live-validation-log.md`
- `references/07-known-gaps-and-open-questions.md`
- `references/08-operations-runbook.md`
- `references/09-progress-snapshot.md`
- `references/api-contract-status.yaml`

## 使用规则
- 先补方案，再写实现。
- `walmart-ops/` 只负责 Walmart Chile 渠道运行时，不承载通用商品主数据方案。
- 若涉及通用商品主数据、详情页文本工程或渠道导出契约，请改到同级项目 `../product-core/` 维护。
- 若涉及素材扫描、原始目录归一和 manifest 构建，请改到同级项目 `../product-ingest/` 维护。
