# Product Ingest 协作说明（V2 商品侧标准入口）

> 文档角色：`product-ingest` 的新标准协作说明，作为本目录代理工作的入口。权威架构与实施依据是根工作区 `plans/2026-09-02-commerce-ops-platform-v2-design.md`（V2 权威设计合同）与 `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`（分阶段实施计划）。与本文冲突的表述以 V2 权威设计为准。
>
> 旧 `Agent.md` 保留用于兼容尚未迁移的线程与历史上下文；其描述的是**当前 legacy 目录/manifest 能力**，属于迁移兼容，不代表 V2 目标架构，不得把 legacy 能力混写成目标主入口。

## 0. 读取顺序

- 任何代理先读根 `AGENTS.md`，再读本文件；本目录若有指定任务合同，以任务合同为准。
- 涉及 V2 入库/图片链路时，回读 V2 设计第 9（商品入库：AI Proposal/Review/Apply）与第 10（媒体/主图版本）章；本文件只做可执行边界摘要。
- 涉及与 product-core 的数据流向时，同步读 `product-core/AGENTS.md`。

## 1. 定位与 V2 演进方向

- 本目录现仍是多项目工作区中的“原始商品素材归一”项目（当前以目录扫描、文本归一、图片处理与 manifest 产出为主）。
- **V2 明确转向**：V2 将把商品入库从“目录文本解析 + manifest 手动编排”改为 **Web 网页自然语言 + 随机图片输入**，由 **远端模型推理产出 Proposal**、**人工可修正款式/变体**，最后统一 Apply。**目录文本解析不再作为 V2 主入口**（V2 设计 1.2、9.1；实施计划 Stage 3）。
- 在 V2 中 `product-ingest` 是模块化单体 `commerce-ops` 内的**独立入库内部模块**：不合并进 product-core、不独立成服务、不经 shell 调 CLI；由 Product Browser 经应用接口调用，Apply 后把采用结果提交给 product-core（V2 3.1、实施计划 S3-01）。
- V2 下 product-ingest 统一使用平台 AI Service / Model Provider Port 做远端推理，不单独实现模型客户端、不单独管理 API Key（V2 18.1）。

## 2. 当前能力（legacy / 迁移兼容，不是 V2 目标）

旧 `Agent.md` 与 `design/` 描述的当前正式入口仍以**迁移兼容与旧批次复现**名义保留（V2 20 延期项：目录导入 CLI 保留为迁移兼容工具）：

- `raw ingest`、`media pipeline`、`manifest builder`（当前最小闭环见旧 Agent.md）。
- 输入语义 `product / group / leaf`；输出侧 `output/style-N/<color>/hero.png + detail-*.png`；对下游唯一正式合同 `output/metadata.manifest.json`。
- `product_core_adapter.py` 作为到 product-core intake 的适配，不直接改 product-core 代码。
- `.md` 是结构化来源，`.txt/.docx` 做正文保真；legacy 脚本只保留历史用途。
- 职责边界（当前仍成立，须延续）：product-ingest 不承接 Mercado OAuth/授权/店铺运营，不生成最终平台 API payload，不把原始脏目录理解逻辑堆回 product-core。

这些 legacy 能力**不代表 V2 目标架构**；新批次不应再复制 legacy 目录路径作为长期主入口。

## 3. V2 职责与目标边界（权威方向，标注“V2”）

### 3.1 V2 入库链路

```text
无结构投递（自然语言 + 图片）→ 安全扫描与确定性解析
→ AI Intake Classification → Intake Proposal
→ 人工结构/内容审核编辑 → 严格 Normalized Manifest
→ product-ingest 确定性处理 → Product Apply（原子）
```

（V2 9.1；V2 下“严格目录/manifest”是**系统内部产物**，不是用户必须遵守的输入格式。）

- 用户不需要遵守预定目录结构；原始投递保留文件名、相对路径、类型、哈希。
- 一个 Intake Session 只对应一个 Product；混入的无关文件进“未采用素材”，Apply 成功后清理。
- Product 创建、Revision 提交、SKU 分配为一次原子操作；Apply 为整稿一次操作，禁止部分入库。
- V2 下 product-ingest 是内部模块，**不作为运营/CLI 独立入口**（V2 5.3、实施计划）。

### 3.2 product-ingest 在 V2 内的职责

- 临时上传、安全扫描、归一化、图片处理、manifest 产出（V2 3.1）。
- 确定性图片输入门禁与处理（V2 9.3）：格式仅 JPEG/PNG/WebP，拒绝 GIF/SVG/HEIC/TIFF 及无法完整解码文件；扩展名与实际 MIME/解码一致校验；按 EXIF 方向后要求 `width <= height` 且 `min(width,height) >= 800`；不自动裁剪/拉伸/放大；SHA-256 完全一致只留一份，感知哈希相近仅提示“可能重复”；发送远端前应用 EXIF 方向并移除定位/设备等元数据；不因请求过大自动降分辨率，超出 Provider 限制直接阻止并提示。
- 确定性能力与安全扫描（路径越权、类型/尺寸/最小边 800px 校验）先于/独立于 AI（实施计划 S3-01）。
- 把“采用结果”在 Apply 后提交给 product-core 建立正式商品/Revision（V2 3.1）。

### 3.3 V2 中 AI / Proposal / 人工修正边界

- 远端 AI 只生成可审核 **Proposal**（商品识别、属性、Variant、文案、媒体分类）；Proposal ≠ Product，必须人工 Review 后 **Apply**（V2 9、18.2）。
- **人工修正款式/变体是一等能力**：用户可新建/重命名/删除 Style 与 Variant、移动 Variant、拖拽/修改图片角色、显示未归属素材、合并/拆分变体、Apply 前重新校验（V2 9.2）。AI 产出的款式/变体名与临时 key 不是正式身份，Apply 时由系统生成稳定标识与 SKU。
- AI 不遍历文件系统，只接收 Application 提供的受控文件清单、缩略图、抽取文本；只输出结构化结果，不移动文件、不写正式数据、无平台凭据/shell/任意文件访问/写权限。
- AI 不决定价格/库存/成本/发布决定；这些只来自确定性数据与用户操作（V2 2.4、18.2；实施计划 1.3）。
- 正式入库语言为西语（es-CL），中文只做审核解释；AI Run 失败不自动重试、不切换备用模型；只永久保留最终成功 Apply 对应的那一次 AI Run（V2 9.4、9.5）。

## 4. 数据根、运行态与敏感边界

- V2 统一环境变量 `COMMERCE_OPS_DATA_ROOT`、`COMMERCE_OPS_SECRETS_ROOT` 是所有数据访问唯一入口；测试必须使用显式临时数据根（V2 4.2、16.2）。
- 源码与运行态分离；本目录开发与测试默认使用合成数据和临时数据根。用户明确授权的运营任务可在必要范围内经受控 Application/机机接口访问相应正式业务数据；不读取或输出凭证明文，不绕过 Application 直接访问数据库/文件/平台 API，不把敏感数据复制到日志、fixture、文档或交付物。详见根 [敏感与运行态边界](../AGENTS.md) 及 [机机运营共同入口](../plans/machine-access/operations.md)。
- 文档中不得出现真实店铺、凭据、密钥或生产值；示例一律脱敏。
- 旧的正式 `workspace/` 运行态属于迁移源；迁移目标为统一数据根，迁移前不把正式数据视为新根（V2 4.2）。

## 5. 目录与文档纪律

- `design/` 只放中文方案文档；`docs/plans/` 只放实施计划；`scripts/legacy/` 只放历史脚本；`workspace/runs/` 只放运行态，不放正式源码与方案。
- 目录/职责/manifest 合同变化必须同步更新根 `AGENTS.md`、本文件与受影响项目说明（含 product-core）。
- 方案、架构与交付说明统一中文；源码标识/命令/路径/平台字段保留原文。

## 6. 测试入口（依据本副本可见 pyproject/README）

> 本隔离副本只含 `pyproject.toml` 与 `design/README.md`，**不含**完整源码与测试，下列是副本中可见的真实依赖/入口信息，不得当作“在本副本已验证”。

- 副本内 `pyproject.toml` 声明项目 `product-ingest`、`requires-python >= 3.10`，运行依赖仅 `Pillow / numpy / scipy / PyYAML / python-docx`；该文件**未**声明测试运行器或 dev 依赖组，因此本副本没有可见、可直接执行的测试命令。
- 本副本无 `scripts/` 与源码入口实现，任何针对 `ingest_pipeline.py`、`raw_ingest.py` 等的运行/测试断言都必须先确认其在完整 checkout 中存在，并给出实际命令与退出码，不臆造。
- V2 阶段（实施计划 S3-01）在含完整源码的 checkout 中建立 `product-ingest` 包级测试后，再以当时的 `pyproject`/任务合同为准补充测试命令。

## 7. 交付与验收提示

- 代理交付需含：实际修改文件与补丁、执行命令与退出码、定向/全量测试结果、越界写入检查、已知风险与未完成项、敏感路径未读取/未修改声明。
- 本目录文档不构成最终验收；严格验收由根工作区 Codex 主代理执行。
