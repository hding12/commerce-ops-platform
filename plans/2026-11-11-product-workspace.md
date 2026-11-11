# 商品工作区与主图店铺关联

用户要求本人完整实施，不使用子代理。设计采用 impeccable critique、ui-ux-pro-max 和 frontend-design，遵守 avoid unnecessary secondary labels and descriptions. let the layout do the explaining。

## 审查与设计
- 高优先：资料页之外失去商品导航，反复返回才能跨功能工作。将所有现有商品路由放入同一个布局，左侧固定导航，右侧加载内容；保留深链接、浏览器前进后退及原有写门禁。
- 高优先：主图没有店铺引用依据。扩展既有本地商品渠道查询的冻结主图引用投影，不新增渠道请求；按版本显示店铺、链接身份及生命周期，未知来源明确标注。不把本地发布关联当成远端图片实时核验。
- 中优先：重复商品标题、返回按钮与媒体子导航占据空间。工作区统一身份栏与导航，子页面只保留任务标题和操作。
- 中优先：款式编辑离开时缺少保护。补充未保存输入/执行中的离开确认，继续编辑保留输入；不自动提交或重发。

## 验收
定向前端、渠道投影测试；typecheck、lint、build；合成数据真实浏览器覆盖多页切换、刷新/返回、编辑保护、主图店铺关联与失败重试、窄屏。生产数据和渠道写入不在本轮实现验收范围。

## 完成交付与证据（2026-11-11）

- 路由采用共享 ProductWorkspace + Outlet，保留原路径、深链接和浏览器历史；局部加载/资源失败不移除商品导航。资料、款式、包装、库存、素材、主图、详情图、诊断和渠道九个入口均已纳入。
- 主图列表提供缩略图、已关联店铺数；选中版本显示店铺名称、渠道和链接编号。仅计入有远端编号且本地 lifecycle 为 active 的冻结发布关联，stopping/未发布等待核对情况及历史状态分别展示。外部关联、缺失计划或无版本引用明确显示未知，不推断远端图片一致性。
- 既有商品渠道 GET 投影增加可选 `frozen_hero_version_refs`，来源为已校验商品/账号/Revision/成员身份的冻结计划；跨商品重新关联不冒认当前商品的主图。复用 Application READ，未新增 scope、数据库字段、渠道请求或写能力。
- 款式/变体/尺码输入的离开确认覆盖工作区点击、浏览器返回、Escape 和关闭/刷新；默认选中数据不误报草稿。原有资料编辑保护保留，未改写其历史导航合同。
- 不增加页面副标题解释层级；折叠新建主图表单，移动端横向选择版本，图片完整显示，失败可重试。

验证环境为独立 worktree、合成业务/媒体、显式 `/private/tmp/product-workspace-check/{data,secrets}`。没有读取真实凭证、生产业务文件、订单、数据库或媒体，没有渠道写入。

命令及结果（均退出 0）：
- `npm --prefix commerce-ops/frontend run test -- src/app src/features/product-profile src/features/product-size-measurements src/features/product-media src/features/product-channels src/features/product-inventory src/features/product-structure-page src/features/product-structure-manage src/features/product-structure-create src/features/product-size-configuration src/features/sales-packaging --maxWorkers=1`：18 文件 203 项通过；最后增加缩略图失败重试反例后，`src/app/ProductWorkspace.test.tsx` 3 项通过（新增 1 项）。证据：`/private/tmp/product-workspace-check/integration-final.log`、`image-test.log`。
- `uv run --project commerce-ops pytest -q commerce-ops/tests/test_product_channels.py`：15 项通过。覆盖 READ 拒绝、身份错配、缺少计划不生成版本引用。证据：`/private/tmp/product-workspace-check/backend.log`。
- `npm --prefix commerce-ops/frontend run typecheck`、变更文件 ESLint、`npm --prefix commerce-ops/frontend run build`、`git diff --check`：通过，无 lint 警告；见同目录 `typecheck.log`、`lint-final.log`、`image-lint.log`、`build.log`。
- `python3 /private/tmp/product-workspace-check/browser.py`：Chromium 真实点击/填写/刷新，通过九入口、主图切换/历史/未知、只读错误重试、默认表单不阻拦、草稿离开/返回/取消、合成保存后身份栏更新、图片失败重试。1440/1024/768/390 像素无整页横向溢出，浏览器页面异常 0。见 `browser-final.log`；截图 `profile.png`、`hero.png`、`mobile.png`。

本轮未部署；服务运行态及生产写入模式未修改。店铺使用情况是本地冻结发布关联证据，明确不冒充店铺后台图片的实时校验。
