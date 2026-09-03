# product-ingest 设计索引

## 项目定位

`product-ingest/` 是原始商品素材归一入口，不再是单纯的图片预处理工具。

当前正式职责：

- `Raw Ingest`
- `Media Pipeline`
- `Manifest Builder`

当前正式入口：

- `ingest_pipeline.py`

当前运行态：

- `workspace/runs/`

当前输入语义：

- `product / group / leaf`

当前输出语义：

- `output/style/color`
- `output/metadata.manifest.json`

语义边界：

- raw 输入侧不要求目录名已经是 `style-N`、纯数字或其他有业务含义的名字。
- `style-N` 只属于输出侧稳定编号。
- Stage 0 的目录改名逻辑仅为兼容旧批次，不是当前正式输入合同。

## 正式文档

1. [01-架构设计方案.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/design/01-架构设计方案.md)
   - 项目定位、三段式架构、跨项目分工。

2. [06-原始目录元信息与manifest方案.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/design/06-原始目录元信息与manifest方案.md)
   - 原始目录作用域、候选文本文件、manifest 合同与案例映射。

3. [2026-05-24-product-ingest-重构实施计划.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/docs/plans/2026-05-24-product-ingest-重构实施计划.md)
   - 交给开发执行的 batch 化实施计划。

## 历史文档

以下文档保留历史背景，只供回溯，不再代表当前正式方案：

- `02-上架策略分析.md`
- `03-对接断裂分析.md`
- `04-桥接实现计划.md`
- `05-上架实施计划.md`

使用原则：

- 新架构、新入口、新 manifest 合同，以 `01`、`06` 和实施计划为准。
- 历史文档中出现的 `image-prep`、`image_prep.py`、`workspace/batches/`、`export_adapter.py` 路径，均视为过时路径。
