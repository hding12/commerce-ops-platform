# product-ingest — 原始商品素材归一入口

负责把原始商品目录、图片素材和分散备注归一成稳定运行态，再输出给 `product-core` 与渠道工具消费。

## 项目定位

- 当前目录是多项目工作区中的“原始商品素材归一”项目。
- 当前目录不再定位为单纯“图片预处理工具”。
- 当前正式职责包括：
  - `raw ingest`
  - `media pipeline`
  - `manifest builder`

## 最小闭环

```text
原始商品目录
  ↓
ingest_pipeline.py
  ├── raw_ingest.py
  ├── document_readers.py
  ├── media_pipeline.py
  ├── manifest_builder.py
  └── product_core_adapter.py
  ↓
workspace/runs/<run_id>/
  ├── metadata-scan.json
  └── output/
      ├── style-N/<color>/hero.png + detail-*.png
      └── metadata.manifest.json
```

## 目录规则

- `design/` 只放中文方案文档。
- `docs/plans/` 只放实施计划文档。
- `scripts/legacy/` 只放历史脚本，不作为新批次默认入口。
- `workspace/runs/` 只放运行态，不放正式源码和方案。

## 输入语义

原始输入侧正式语义固定为：

- `product`：CLI 传入的输入根目录
- `group`：输入根目录下一层目录
- `leaf`：每个 group 下直接含图片的最内层目录

说明：

- 原始目录名可以无语义，不要求是 `style/color`。
- 原始目录名也不要求是 `style-N` 或纯数字；`未命名文件夹`、`未命名文件夹 2`、深层 leaf 目录都属于正式支持范围。
- 原始元信息文件名不固定。
- 正式支持的候选格式是 `.md`、`.txt`、`.docx`。

兼容说明：

- `ingest_pipeline.py` Stage 0 仍保留 `新建文件夹* -> style-N` 的自动改名逻辑。
- 这只是历史兼容层，不是正式输入合同。
- Stage 2-4 必须基于 `ScopeTree(product/group/leaf)` 工作，不能依赖原始目录已经被改名成 `style-N`。

## 输出语义

图片处理后的稳定输出仍使用：

- `output/style-N/<color>/hero.png`
- `output/style-N/<color>/detail-*.png`

说明：

- `style-N` 只属于输出侧稳定语义。
- 它由 `scan_scopes()` 返回的 image-bearing group 顺序生成，不是原始目录命名要求。

但下游正式消费不再直接读取这些目录，而是优先读取：

- `output/metadata.manifest.json`

## manifest 规则

- `metadata.manifest.json` 是 `product-ingest` 对下游的唯一正式合同。
- 后续 `product-core`、渠道输入构建、渠道工具不应重复直接解析原始目录。
- 缺少 manifest 时，兼容回退属于历史行为，不是长期正式路径。

## 与 product-core 的边界

- `product-ingest` 负责原始目录归一、文本采集、图片整理与 manifest 产出。
- `product-core` 负责通用商品主数据 intake、推断、审核、导出。
- 不把原始脏目录理解逻辑继续堆回 `product-core`。

## 与 mercado-ops 的边界

- `product-ingest` 不负责 Mercado Libre OAuth、授权和店铺运营动作。
- `product-ingest` 不直接生成最终平台 API payload。
- 渠道特有约束留在 `mercado-ops/`。

## 文档索引

- 正式索引：`design/README.md`
- 架构总览：`design/01-架构设计方案.md`
- 元信息与 manifest：`design/06-原始目录元信息与manifest方案.md`
- 实施计划：`docs/plans/2026-05-24-product-ingest-重构实施计划.md`

## 已知纪律

1. 原始目录名可以很脏，但 manifest 必须稳定。
2. `.md` 是唯一结构化来源；`.txt/.docx` 只做正文保真。
3. legacy 脚本只保留历史用途，后续新增批次不再复制这种路径。
4. 任何目录结构、职责边界、manifest 合同变化，必须同步更新本文件与 `design/README.md`。
