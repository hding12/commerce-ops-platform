# product-ingest 重构实施计划

> **目标：** 把旧的 `image-prep` 升级为 `product-ingest`，完成原始目录归一、图片处理与 manifest 合同输出。

**架构：** 三段式重构：`Raw Ingest`、`Media Pipeline`、`Manifest Builder`。  
**约束：** 本次不新增顶层项目，不保留 `image-prep` 兼容命名，manifest 成为唯一正式下游输入。

---

## Batch 1：项目改名与入口重构

**目标：**

- 把项目正式改名为 `product-ingest`
- 对齐目录、入口、运行态命名

**模块：**

- `product-ingest/`
- `ingest_pipeline.py`
- `product_core_adapter.py`
- `pyproject.toml`
- `workspace/runs/`

**运行态变化：**

- `workspace/batches/` → `workspace/runs/`

**测试点：**

- 入口脚本能启动
- 旧代码引用不会再写死 `image_prep.py`
- 文档引用全部切到新名字

**验收标准：**

- 目录、入口、Agent、设计索引命名一致
- 不再出现把当前项目称为 `image-prep` 的正式文档

## Batch 2：raw ingest 作用域识别

**目标：**

- 引入原始输入侧 `product/group/leaf` 作用域模型

**模块：**

- `raw_ingest.py`
- `ingest_pipeline.py`

**新增职责：**

- 识别输入根目录为 `product`
- 识别一层目录为 `group`
- 识别含图片的最内层目录为 `leaf`
- 处理 group 直挂图片、根目录直挂图片的退化规则

**测试点：**

- 标准服饰目录
- 马桶三件套
- 浴帘
- 根目录直挂图片
- group 直挂图片

**验收标准：**

- 作用域识别结果稳定输出
- 退化场景不需要人工补配置

## Batch 3：.md/.txt/.docx 候选采集与读取

**目标：**

- 支持不固定文件名的元信息候选归一

**模块：**

- `document_readers.py`
- `raw_ingest.py`

**新增职责：**

- 收集 `.md/.txt/.docx` 候选
- `.md` 解析 front matter + 正文
- `.txt` 读取正文
- `.docx` 提取纯文本正文
- 生成 `metadata-scan.json`

**运行态变化：**

- 新增 `workspace/runs/<run_id>/metadata-scan.json`

**测试点：**

- 多个候选文件共存
- 只有 `.docx`
- 隐藏文件和无关文件
- 多个 `.md` 的覆盖顺序

**验收标准：**

- 所有候选文件都被记录
- 结构字段只来自 `.md`
- `.txt/.docx` 只进入正文通道

## Batch 4：manifest 生成与落盘

**目标：**

- 形成下游唯一正式合同

**模块：**

- `manifest_builder.py`
- `ingest_pipeline.py`

**新增职责：**

- 计算 `leaf > group > product` 合并
- 生成 `group/leaf -> style/color` 映射
- 落盘 `output/metadata.manifest.json`

**运行态变化：**

- 新增 `workspace/runs/<run_id>/output/metadata.manifest.json`

**测试点：**

- 只有 product/group/leaf 的不同组合
- 合并优先级正确
- `merged_body` 顺序正确
- `merge_trace` 完整

**验收标准：**

- manifest 可独立解释最终输出节点
- 后续阶段不必再读取原始目录

## Batch 5：product_core_adapter manifest-first

**目标：**

- 让桥接层默认从 manifest 取数

**模块：**

- `product_core_adapter.py`

**新增职责：**

- 优先读取 `output/metadata.manifest.json`
- 使用 manifest 组装稳定输入
- 仅在 manifest 缺失时做兼容回退

**测试点：**

- manifest 存在时走新路径
- manifest 缺失时旧路径兼容

**验收标准：**

- adapter 不再重复解析 raw 目录
- manifest-first 行为稳定

## Batch 6：legacy 脚本归档与文档收口

**目标：**

- 把旧的“一批一脚本”做法下沉为历史兼容路径

**模块：**

- `scripts/legacy/`
- `design/README.md`
- 历史文档页头说明

**新增职责：**

- legacy 脚本保留但不再作为主路径
- 历史文档明确标记为非正式方案

**测试点：**

- 文档索引不会把旧脚本误导成当前主入口

**验收标准：**

- 新线程读取 README 时，不会再沿旧 `build_*` 路径工作

## 总体验收

开发完成后，必须至少交付：

- 代码改动
- 测试改动
- 文档改动
- 一段验收说明，明确：
  - 当前正式入口
  - 当前正式运行态路径
  - 当前正式输入语义
  - manifest 是否已成为唯一正式下游合同

## 默认约定

- 不保留 `image-prep` 兼容命名。
- 不新建顶层项目。
- `.md` 是唯一结构化来源。
- `.txt/.docx` 只做正文保真。
- output 侧继续沿用 `style/color`，本轮不推翻现有图片处理产物结构。
