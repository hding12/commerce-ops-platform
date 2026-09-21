# Style 与变体新增 Implementation Plan

**Goal:** 两处入口可新增款式/变体、同级名称唯一、VLM 图片推荐名称可确认保存。
**Architecture:** 确定性领域名称规则和向后兼容的可选 Variant.name；正式结构变更走现有 Mutation/Revision/SKU 原子链路；AI 只返回建议。UI 统一面板，不改变权限和正式写门禁。
**Tech Stack:** Python 3.12 / FastAPI / SQLite + Files / 原生 JS、CSS。

## 1. 名称领域与入库（Luna medium，独立 domain worktree）
写集 product-core/tool-src/src/core/v2/{models,serialization,media}.py 及必要领域复制器、commerce-ops/src/commerce_ops/application/intake/{review,workflow_ai,normalization}.py 实际相关归一文件、相应定向测试。
先覆盖 Unicode/case/空白同级重名、rename/move/split、旧JSON roundtrip和命名保存失败测试，再实现 Variant 可选 name（FormalText），无name时序列化省略以保持旧快照hash，复制器保留name。共享命名比较函数供正式创建复用。以测试覆盖范围决定实际文件，扩展写集先报主代理。

## 2. 正式新增事务与HTTP（Luna high，独立 service worktree）
写集 application/product/structure.py，必要sku分配、mutation_uow与恢复扩展，web/api/product_structure.py，web/app.py或现有装配文件及定向测试。保持已有SKU、库存与渠道关系，分配新增SKU并与Revision/journal原子完成。revision冲突、同identity重复、并发和失败恢复先测试。输入名称与颜色尺码、受控媒体引用及字段，禁止直接业务文件写入。API接口先向主代理冻结；不改UI。

## 3. 交互与命名建议（Codex负责设计/复杂接入，Luna完成受限实现）
写集 web/static/js/intake.js、product_detail.js、新共享结构面板模块及CSS，templates/intake_session.html、product_detail.html；AI建议独立 Application + 受控适配/API模块，复用AiService。选择当前图库/上传→推荐→编辑→确认，按批准设计完整处理加载、重名、错误、冲突与焦点。禁止自动Apply模型建议。与正式结构API装配共享文件串行。

## 4. 集成验收与部署（Codex）
独立提交审查、diff越界、定向测试与相关集成一次屏障；真实Chrome在合成数据验证手动和推荐流程、失败不丢输入、重复拒绝、刷新后保留及旧商品兼容。所有测试使用显式临时数据/secrets根，生产渠道不发布。使用Linux远端构建，部署后当前commit证据写授权并确认服务重启仍可写。

测试命令从仓库根显式限定：COMMERCE_OPS_DATA_ROOT=<tmp>/data COMMERCE_OPS_SECRETS_ROOT=<tmp>/secrets uv run --project commerce-ops pytest -q <本任务测试文件>；领域用uv run --project product-core/tool-src pytest -q <本任务领域测试>。每任务记录commit、命令、退出码与风险。既有独立页面测试证据可复用，无新变更不重复无关全量。
