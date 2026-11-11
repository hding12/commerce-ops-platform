# 商品详情可用性梳理与修复

用户允许React与旧版不同，要求实际可用，并明确禁止子代理。本轮全由Codex主代理在独立 `codex/product-profile-usability` 工作树完成；基线 `147b683b`。已于2026-11-11部署为 `71e36362-react`；见[发布验收](evidence/2026-11-11-product-detail-usability-release.md)。

采用项目Impeccable critique核对任务流程，再用ui-ux-pro-max、frontend-design约束布局与实现；brainstorming用于明确局部改进方向。保留现有浅色运营工作台、系统字体、配色、权限和业务流程，遵守“avoid unnecessary secondary labels and descriptions. let the layout do the explaining”。不安装上游引擎或额外依赖。

## 发现与修复

| 级别 | 实际障碍与依据 | 修改 |
| --- | --- | --- |
| P1 | 已有主图字段却未渲染，正式描述只能进入编辑查看；旧构建浏览器确认主图、渠道入口、描述可见数均为0 | 商品身份区显示完整缩略图及失败重试，直接展示正式描述 |
| P1 | 原版具备“渠道链接与状态”，React路由存在但详情入口缺失 | 补回受控React路由入口，商品、图片、渠道按空间分组，保留全部现有入口 |
| P1 | 保存核对说明会关闭其他表单并覆盖来源草稿，新增测试在修复前失败 | 只结束对应保存的表单，其他输入保留；刷新不卸载尺码模块 |
| P1 | 原始描述之外的草稿没有页面链接离开提醒，反复点击管理操作也会重置表单 | 商品编辑、核对说明及尺码草稿接入链接/刷新保护；编辑中禁切另一管理动作 |
| P1 | 已保存后辅助读取失败仍只显示成功；核心刷新失败会隐藏编辑区并使离开提醒不可操作 | 区分保存成功与读取失败，保留旧视图及输入，失败时禁写并提供重读；核对记录读取失败仍保留其草稿保护 |
| P2 | 反馈在长页底部，内部来源内容挤压尺码操作；空尺码提示重复 | 反馈前置并保持可见，尺码移到正式资料后，缩短来源滚动区域，移除重复提示和非必要眉题 |
| P2 | 窄屏缺少稳定的身份图文布局、功能链接难辨 | 桌面144px主图、手机88px图文布局，导航换行，保留焦点样式和可点击区域 |

本轮范围为商品资料详情、页内尺码组件、挂载路由及直接测试；不声称重做了款式、图片、库存、包装等所有子页面。子页面入口按现有路由核对，渠道入口经真实浏览器点击验证。没有变更API、schema、角色、scope、幂等、UNKNOWN、CAS或生产写门禁。

## 验证

- 首批3项新增反例修复前失败，原27项通过；最终3文件71项全部通过，退出0。命令：`npm --prefix commerce-ops/frontend run test -- src/features/product-profile/ProductProfilePage.test.tsx src/features/product-size-measurements/ProductSizeMeasurementsSection.test.tsx src/app/App.test.tsx --maxWorkers=1`。
- typecheck、5个受影响TS/TSX文件定向eslint、生产build、diff检查均退出0。不重复无关后端全量测试。
- 最终生产构建真实Chromium：图片失败重试、正式描述直读、跨表单保存保留草稿、版本冲突刷新后提交、保存后页面重读持久化、渠道链接点击、尺码草稿离开提醒/Escape/明确放弃、辅助及核心刷新失败恢复。1440/768/390宽度无横向溢出。
- 证据 `/private/tmp/profile-usability-check/`：`before-tests.log`、`integration-final.log`、`typecheck.log`、`lint.log`、`build.log`、`browser-before.json`、`browser-final.json`；截图 `before.png`、`after.png`、`mobile.png`。浏览器用合成API与合成媒体，非生产写入或线上登录验收。
- 离页保护复用既有链接捕获和beforeunload；本轮覆盖页面链接、刷新/关闭提醒，不新增SPA浏览器前进/后退拦截，不宣称草稿永久保存。明确“取消/放弃”仍会丢弃该草稿。
- 仅任务临时data/secrets目录，不读取真实凭证、订单或正式商品媒体；本地服务器和依赖链接在验收后清理，无远端Git推送。
