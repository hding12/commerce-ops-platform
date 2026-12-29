# 商品详情以渠道库存为准

用户于2026-12-08批准：停用本地库存作为发布限制，商品详情直接按款式、颜色、尺码展示各店铺实时可售库存；不选择店铺，不要求用户逐次预览/二次确认。输入 Enter 或保存即明确提交该数量，执行后回读确认显示“已更新”。成本、历史、身份、权限与 UNKNOWN 保护不变。

## 页面

- 原商品详情“库存”路由直接进入渠道库存。保留商品导航，不增加本地/店铺二级导航。
- 款式 > 颜色（缩略图、折叠标题）> 尺码行。店铺并列，商品结构是分组权威，不依据渠道标题猜颜色或尺码。
- 各单元格展示数量输入框；变化后显示保存，Enter 同效，失焦不提交。每格独立显示保存中、核对中、已更新或具体错误。
- 未发布、读取失败、未知与零严格区分。已有输入不因后台刷新而丢失。窄屏横向滚动表格。
- 同 SKU 多刊登/不同包装分别显示，不把不可相加的可售数量相加；ML 已核实共享 UP 展示共享范围且只执行一次。
- 仅 Publisher/Admin 能执行。原有 Application 预览与确认校验由一次明确保存串联，不改变角色、scope、账号授权、幂等、CAS、审计、维护门禁或 UNKNOWN 对账。
- 远端读取只针对当前商品，账号目录先按有效 product_key 过滤；多账号并发有限制。账户级未决任务保留，不通过改 session key 绕过。

## 后端边界

- 新发布/追加款式不再以本地 on_hand 或 remaining_publishable 作为数量上限，也不新增本地占用。仍校验 SKU 存在、商品有效、包装组成、渠道数量合法、重复发布和原请求状态。
- 停止以订单触发本地数量扣减；保留订单同步、商品映射及财务所需成交组成/历史单位成本快照。不得通过删除扣库调用意外关闭成本采集。
- 历史流水/占用/UNKNOWN 保留，旧冻结计划按明确兼容策略处理，不清除旧不确定状态、不自动重发，不伪造无限本地库存。
- 网页、机器与 Worker 统一沿用渠道库存，独立保留成本写入。
- 本次实施不执行真实库存调整，不自动部署。

## 验证与发布

使用合成账号、商品、渠道假服务和临时数据根。验证三店分组、0、无链接、错误、共享 UP、多包装、输入保护、权限、并发、刷新恢复及 UNKNOWN 不重发；后端覆盖零本地库存发布、SKU不存在拒绝、旧计划兼容、成本/订单历史不变。真实浏览器验证保存和回读主链路。

前端可独立构建，但完整需求涉及后端业务规则；最终按实际是否改变持久合同确定 C/D 发布，不把本轮宣称纯前端，不默认全量备份。任何持久化格式变更必须先明确兼容与回滚边界。

## 操作与兼容

进入商品详情的“库存”，展开颜色，在相应尺码和店铺交叉处填写渠道可售数量，按 Enter 或保存。0 表示该渠道规格不可售；多件装数量按包/套填写。显示“已更新”才代表目标数量已被渠道回读确认。遇到“结果待核对”使用原请求核对，不再次保存。采购成本从右上角独立入口维护，不受渠道读取失败影响。

新建发布计划冻结 `inventory_policy=channel_direct`；本地余额不作为上限，也不记录新的本地占用。旧快照缺该字段时保持 `legacy_local`，克隆旧计划仍保留原策略；需要新策略时重新创建草稿，不改写旧冻结历史。新规则仍验证商品当前 Revision、活动款式/变体、SKU Registry 归属、包装、价格、渠道账号和发送门禁。

新订单保留成本快照和处理幂等标识，不产生本地出库流水；既有已扣库存/成本快照保持。普通本地入库、出库、盘点、重分类、新分配入口停用；采购成本、历史读取、旧未决任务核对仍保留。

新发布计划的 JSON 含新增策略字段，旧版本严格解析器不能读取。因此完整发布涉及持久格式兼容风险，按 D 的实际影响范围安排发布与回滚；不能直接回滚到不识别该字段的旧后端，也不能用旧数据库覆盖发布后的业务数据。上线前应准备能识别新旧策略的兼容回滚版本，并按部署合同核验当前 schema/pending/证据。

## 本地验收（2026-12-08）

- 前端 TypeScript、Vite 构建通过；商品库存、采购成本、商品导航及原渠道库存共43项定向测试通过（原39项加4项保存边界）。原渠道库存测试的复制按钮断言与现有“复制刊登编号”文案对齐，无生产逻辑修改。
- 真实 Chromium 使用合成 API 验证：三店同尺码对齐、失焦不写、Enter 保存、回读“已更新”、刷新保持数量、手机横向滚动；独立成本入口保存及刷新保持成本。未调用真实渠道。
- 库存服务/API/分配定向集165通过、1跳过；实际应用装配及分配集41通过；单独领域集37通过；订单及固定组合成本集60通过。计数有交叉，不合计为独立测试总数。
- 本地证据目录：`/private/tmp/stock-ui-browser-20261208/`；后端日志：`/private/tmp/stock-retirement-tests.log`、`/private/tmp/stock-composition-tests.log`、`/private/tmp/stock-final-sales.log`。
- 发布策略、SKU身份、SQLite、worker和生产装配定向集336通过（来源隔离树 `channel-stock-policy-20261208`，基线4718ee05，补丁审查后原样集成）；集成后实际 Web/渠道/worker/库存装配69通过，2项既有弃用警告。主代理另补 direct超时保持UNKNOWN、不重发及缺身份依赖阻断，worker集30通过。
- 发布定向命令：在 `commerce-ops` 下使用临时数据/secrets根，`python -m pytest -q tests/test_channel_plan_checks.py tests/test_channel_sqlite_repository.py tests/test_channel_inventory_availability_adapter.py tests/test_channel_worker.py tests/test_channel_worker_faults.py tests/test_channel_production_composition.py tests/test_worker_production_composition.py tests/test_channel_services.py`。解释器为 `/private/tmp/mercado-ops-worktrees/catalog-text-validation-fast-20261208/commerce-ops/.venv/bin/python`，PYTHONPATH 指向候选源码及现有依赖；原336项工具结果保留于任务会话。
- 集成日志：`/private/tmp/stock-integrated-composition.log`、`/private/tmp/stock-direct-worker-final.log`。所有定向命令退出码0；未运行无关全项目回归。
- 当前仅实现和本地验收，未部署、未调整真实库存、未读取凭证或真实业务数据。
