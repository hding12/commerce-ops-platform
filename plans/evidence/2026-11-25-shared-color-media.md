# 同款同色共享图片验收（2026-11-25）

基线 `553513b5`，隔离分支 `codex/media-size-groups`。仅实现本地补丁，未部署、未改正式业务数据、未读取凭证或原始商品媒体。

## 结果

- Product Style 保存一份共享详情图；Hero Version 保存一份款色绑定。新增同组尺码直接解析，清空保留共享归属。旧 Revision、READY 和发布计划沿原快照读取。
- React 按款色编辑；旧同色不同尺码图片存在差异时明确选择共享来源；无逐尺码批量请求。
- SQLite 55 在事务内保留媒体台账和外键，增加 DRAFT-only 共享绑定表。测试覆盖已有数据升级、CAS、重放、故障整体回滚、定稿不可修改。
- 机器 action allowlist 保持原范围。未新增渠道 API 调用或真实渠道写入。

## 验证

所有 Python 测试显式设置 `COMMERCE_OPS_DATA_ROOT=/private/tmp/shared-media-test/data`、`COMMERCE_OPS_SECRETS_ROOT=/private/tmp/shared-media-test/secrets`，`PYTHONPATH=commerce-ops/src:product-core/tool-src/src`；使用现有隔离依赖解释器，合成媒体、临时 SQLite 与假客户端。

- 22 个直接受影响 Python 测试模块：957 passed，退出码 0。覆盖领域、序列化、Manifest、Web API、服务、SQLite、发布取图、尺码维护及派生图。日志 `/private/tmp/shared-media-acceptance.log`。
- 最后新增 SET_GROUP_BINDING 必填 SHA 防御后，Hero 服务与迁移定向重验：95 passed，退出码 0。日志 `/private/tmp/shared-media-last-tests.log`。
- React `ProductMediaPage.test.tsx`：43 passed；`npm run typecheck`、`npm run build`、修改的三份前端文件 ESLint 均退出码 0。
- 全站 ESLint：14 errors / 4 warnings，均在此次未修改的文件；本补丁未扩展到无关页面。日志 `/private/tmp/shared-media-lint.log`。
- 真实 Chromium 在普通 HTTP、无 `crypto.randomUUID` / `crypto.subtle` 情况下创建主图草稿、上传合成 PNG、一次共享绑定覆盖两个尺码、刷新回读；详情图只有一个颜色入口，一次排序请求更新共享列表，刷新保留。测试服务为内存持久化合成 API，后端合同另由上述 API / SQLite 测试覆盖。日志 `/private/tmp/shared-media-browser.log`，截图 `/private/tmp/shared-media-browser.png`。
- 浏览器预览入口已移除、Vite 已停止。`git diff --check` 通过。

## 部署边界

含 schema 55 和新 Product canonical 可选字段，部署需按现有迁移门禁执行；旧代码不能直接接管已写入新格式的数据。出错优先只读并部署兼容修复；不得用旧备份覆盖发布后的业务数据。正式环境仍是原版本。
