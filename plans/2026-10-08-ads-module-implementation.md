# 广告模块实施计划

> 执行方式：Codex 主代理按 executing-plans 分批推进；依据根 AGENTS.md 委派原生 gpt-6-luna 子代理，主代理审查后合并。无需另开用户线程或重复确认已批准范围。

**目标：** 在 commerce-ops 内完成美客多 Product Ads 管理闭环，实际广告写入严格限 Admin。

**架构：** 广告独立 Application / Port / SQLite / Worker，复用现有统一运行态、认证、维护门禁和单 Worker。Mercado Adapter 不推断未核实的本地站写接口；界面只调用 Application，不伪装商品 Listing 操作。

**技术栈：** Python 3.12、FastAPI/Jinja、现有原生 JavaScript/CSS、SQLite、pytest；不新增依赖。

## 本次交付范围调整（用户 2026-10-08 确认）

优先交付广告查询与 CSV 导出；创建、启停、预算目标与商品调整仍等待本地站写入文档，不作为这次只读版本的完成条件。

- `/ads` 自动查询可访问店铺的 Campaign；选中活动读取广告组、实际商品与缩略图、区间和每日指标。
- 账号权限独立保存，Admin CLI 显式授予/撤销；非 Admin 没有 grant 时不显示账号。旧机器凭证无广告访问权限。
- CSV 按账号、日期、活动与报表类型导出，附观测时间、完整性与币种。只保存成功查询快照；同查询失败时回显标明过期的旧快照。
- 默认近 7 天，保守限制平台近 90 天窗口；查询时间不是指标实时刷新时间。缺失数据不补零，不混合币种或平均比率。
- 使用 migration 25 保存授权、幂等审计与只读快照；不修改商品、库存、Listing 或广告配置。Web 读取只发生 GET。
- 必须通过 fake transport/临时 SQLite 的授权、完整分页、异常与 CSV 安全测试，以及真实浏览器筛选、详情、导出、错误提示验收。

## 1. API 合同与接线核验（先行）

- 读取已批准 `plans/2026-10-08-ads-module-design.md`；核实 Campaign 创建/暂停/更新、商品组加入/迁移/移出、候选枚举、目标/预算范围、响应与幂等限制。
- 输出 `plans/2026-10-08-ads-api-contract.md`，逐项区分官方已验证与尚无访问证据。不得移除跨境 `/marketplace` 前缀推断本地接口。
- 核实本地 auth、迁移、Job 执行、页面接线的具体符号。冻结广告 Port 后再派发依赖它的 Adapter/Service/UI 任务。
- 如本地写文档需要开发者访问，告知用户具体所需材料；继续不依赖该合同的安全基础工作，不发测试收费请求。

## 2. 领域合同、权限和执行状态

- 新增 `commerce-ops/src/commerce_ops/application/ads/`：合同、权限、校验、确认预览、状态转换与导出。
- 新增 `commerce-ops/tests/test_ads_contracts.py`、`test_ads_service.py`。
- 先写反例：Publisher 拒绝真实写、跨账号拒绝、NaN/无穷预算拒绝、重复广告组去重、关联未完成禁止启用、外部快照变化要求重确认。
- 实现最小正例：可空内部商品映射、平台实际组成员、管理员冻结确认、按步骤保存结果，UNKNOWN 不自动重发。
- 跑定向测试、git diff --check；提交并由 Codex 审查允许写集和不变量。

## 3. SQLite 与可靠执行

- 新增 `commerce-ops/src/commerce_ops/infrastructure/sqlite/ads_repository.py` 和迁移定义文件，修改迁移注册表追加版本，旧 checksum 不变。
- 新增 `commerce-ops/src/commerce_ops/worker/ads.py` 及 `test_ads_sqlite.py`、`test_ads_worker.py`。
- 账号授权、草稿 CAS、冻结操作/步骤、观测与关联历史、幂等审计在统一 SQLite；不改变 SKU、库存或 Product Revision。
- 失败测试覆盖持久化中途故障、重复确认、并发领取、执行时用户已降权、创建成功但响应丢失、只读恢复和部分成功。
- 与既有 worker 在同一进程串行轮询；启动恢复不重放未知写。维护模式停止所有广告写领取。

## 4. Mercado 适配器

- 复用 `mercado-ops/tool-src/src/mercado_ops/meli/ads_api.py` 的当前只读资源和 `core/ads_facts.py`，保持旧 CLI 合同。
- 独立新增写适配器及 commerce-ops bridge，写路径必须来自第 1 步已验证合同。注入 transport 和凭证解析器，拒绝任意 URL/body 透传。
- fake 服务验证完整分页、未投放候选、跨账号、actual group membership、暂停创建、逐步关联、启用、回读漂移/超时。只读不可用与写权限不足分别返回可理解错误。

## 5. Web 与组合根

- 新增 ads API、页面路由、模板、专用 JS/CSS、composition；修改 Web app 注册、顶栏导航和 worker factory。
- 顶层列表、四步向导、Campaign 详情/商品/数据/记录；已有 Campaign 无需“接管”。全部缩略图来自平台，未关联本地的商品仍可选择。
- 只读页面自动查询并显示 stale/partial 状态；确认页面对比变更与组内影响。服务器和前端均校验权限，前端隐藏按钮不构成安全边界。
- 合成临时数据环境真实浏览器完成创建至回读、非 Admin 禁写、过期草稿、失败恢复、刷新和 CSV 导出。

## 6. 集成与交付

- 合并前复查路径写集、账号隔离、维护门禁、原子审计、Job 恢复和版本迁移。
- 定向命令统一：`COMMERCE_OPS_DATA_ROOT=<temporary>/data COMMERCE_OPS_SECRETS_ROOT=<temporary>/secrets uv run --project commerce-ops pytest -q <explicit affected tests>`。平台/渠道高风险集成回归在串行屏障集中一次；新失败才扩范围。
- 更新 V2 权威合同、根/项目 AGENTS 对应延期 Ads 说明及最小操作手册。文档不包含真实店铺、凭证或生产业务值。
- Linux 系统 Python frozen 构建；备份/迁移、正式部署与新的验收写入授权遵循既有门禁。没有 Admin 对具体预算、目标和商品的确认不执行真实投放。
- 未核实本地站写合同前不宣称创建/启用可用、不把只读半成品当作整个需求完成。
