# 商品详情体验优化：第一步，销售包装未保存保护

用户要求使用 Frontend Design Premium、Website Design，按优先级逐步修复，每一步完成后停止并引导体验验证。本步只处理审查 P0：销售包装输入无声丢失；由主代理独立实施，未启动子代理。

## 范围与交互决定

- 基线 d1fcf59b，隔离工作树 `/private/tmp/mercado-ops-worktrees/product-workspace`。
- 新建/编辑同规格包装、固定组合，比较当前输入与编辑起点；默认值、查看步骤、修改后还原均不误判为未保存。
- 导航/浏览器返回、重新读取、切换编辑对象、取消编辑在将丢失输入时确认。继续编辑与 Escape 保留字段；明确放弃才继续原操作。真正刷新/关闭使用浏览器 beforeunload 提示。
- 停用/恢复按钮在存在未保存编辑时禁用，并指明先保存或取消，避免无关写入成功后的列表刷新清空草稿。
- 创建共享 `useUnsavedChanges`，复用 `useModalFocus` 的焦点管理，沿用项目原生 dialog 和主题变量。默认焦点与视觉主操作均为继续编辑；Tab 不越出弹窗，关闭恢复焦点。
- 不增加常驻说明、存储草稿、自动保存或新 API。已发送/未知请求继续保留原有幂等与恢复逻辑；相关状态离开时使用单独文案，不宣称请求已取消。

## 修改文件

- `commerce-ops/frontend/src/features/sales-packaging/SalesPackagingPage.tsx`
- `commerce-ops/frontend/src/features/sales-packaging/SalesPackagingPage.test.tsx`
- `commerce-ops/frontend/src/shared/hooks/useUnsavedChanges.tsx`
- `commerce-ops/frontend/src/shared/hooks/unsavedChanges.css`
- 本证据文件。

## 验证

- 先运行新增反例，2 失败、17 通过；反例为路由离页和刷新保护缺失。
- 最终定向测试：SalesPackagingPage + useModalFocus，22 通过，退出码 0。原有包装保存、权限、CAS、未知结果幂等测试保持通过。
- TypeScript 类型检查、三个修改 TS/TSX 文件 ESLint、Vite 构建、git diff --check，退出码均为 0。
- 本地合成 API/商品 + Chromium：菜单离页、浏览器返回、继续编辑、Escape、重新读取、切换编辑器、取消、明确放弃、还原为默认值、原生刷新提示、Tab 焦点循环；1440px 与 375px 弹窗完整可见。无业务写请求，无 pageerror。
- 浏览器初验发现原生 dialog 的 Tab 循环不完整，补用已有 useModalFocus 后重验通过。
- Premium strict 静态审查退出码 2：沿用此前全前端的 48 项（25 未决、23 插件规则项），新增共享保护文件无报告项。不宣称全站通过插件规范；不为本步局部修复扩展成全站规范迁移。
- 日志与截图：`/private/tmp/packaging-ux-step1/`。未读取凭证正文、生产数据或原始媒体；开发测试根为该临时目录的 data/secrets，素材与商品均合成。

## 用户体验检查点

本地地址：`http://127.0.0.1:8892/preview/react/products/calzas-rojas/sales-packaging`。

该专用预览基于合成 fixture 开放编辑表单用于本步体验，服务端仍拒绝保存；不连接真实渠道，不是生产部署。新建固定组合、输入名称、点击商品资料：应出现确认；继续编辑后名称保留。再试重新读取/切换包装和明确放弃；未改动时应能直接离开。

本步到此停止，等待用户体验反馈。尚未合入正式源码、未部署、未启动第二步。
