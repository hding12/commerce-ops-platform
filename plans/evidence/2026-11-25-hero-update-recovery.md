# 主图更新多店铺与 UP 关联修复验收

## 范围与结论

修复多店铺预览共用错误导致阶段混淆、确认响应丢失后不能恢复原任务进度，以及同 UP 同 SKU 的远端关联 item 被本地发布记录集合误拦截。预览 GET 最多并发4条，写入仍串行。额外远端 item 全量冻结与回读，不创建本地关联；不自动重发，不改价格、库存、权限、schema55 或 UNKNOWN 门禁。

官方依据沿用同日 [主图合同](../2026-11-25-hero-shop-update.md) 阅读的用户提供官方 PDF。已关闭 item 的具体传播时限仍未说明；回读不完整继续 UNKNOWN。

## 验证

- 后端：`pytest -q -p no:cacheprovider commerce-ops/tests/test_hero_shop_update.py commerce-ops/tests/test_machine_hero_updates.py`，32 passed，退出0。覆盖额外同 SKU item、异 SKU 阻断、旧主图不同但详情一致、预览后 SKU/状态/详情/UP 变化、关闭 item 未传播时 UNKNOWN、只读核对不重发。
- 前端：实际媒体页、使用记录、更新控件三个测试文件共55 passed，退出0；typecheck、build、修改文件 ESLint 均退出0。
- 真实 Chromium：实际 HeroShopUpdateControl，三店选择、中间店预览断线后保留其余结果、明确确认、响应丢失后 GET 原 RUNNING 计划、终态自动刷新使用记录、其余店需再次明确确认；确认仅各1次，桌面和390px无溢出或页面异常。
- 开发和测试只用显式临时根及合成 SKU、媒体和账号。检查未修改正式数据、凭证、权限或迁移；日志不含凭证。正式诊断仅经既有受控 Application 读取必要资料，未执行渠道图片写入。

本地证据目录：`/private/tmp/hero-update-failure-20261125`。生产发布结果见下文。

## 生产发布（2026-11-25）

- 上线源码：`1ab3a6aa1fa249751a4c5a3318aeed7acd9e8e7c`，React；旧 `acc65a97` 同schema55包保留作为代码回滚目标。
- Linux安装包定向测试131 passed、49项安全扫描通过；实际安装包后端差异仅两个预期模块，依赖及schema不变。
- 全新完整备份 `api-1ab3a6aa`、独立verify、隔离restore、候选doctor均通过，保留最近三份备份。13维报告完整验证，435份可追溯工件；`enable-writes` 后Web/Worker/Caddy启动复验全部正常，system status为write_enabled、errors=0，healthz为ok。
- 服务器证据：`/var/lib/commerce-ops-release-evidence/1ab3a6aa/react`；发布驱动及步骤日志：`/var/tmp/commerce-hero-1ab3a6aa`。
- 临时2GiB swap、压缩交换设置及恢复副本已撤销；根盘约8.3GiB、数据盘约4.0GiB可用。

实际UTC计时来自临时单元journald及步骤日志：构建/服务器测试12:00:44→12:03:30（2分46秒）；备份/复核/隔离恢复12:05:23→12:26:28（21分05秒）；资源清理/最终门禁/切换与启动12:26:28→12:29:45（3分17秒）。从构建到恢复正式服务约29分钟，无备份失败重跑。

实际公网入口返回Basic Auth 401，未伪装已登录浏览器验收；Web交互以本地真实Chromium完成，线上通过同一Application的机机入口做预览，不确认渠道写入。

## 线上目标预览复核

通过既有独立hero机机入口对用户指定商品生成预览：ML单店48条READY（11.1秒，包含49个远端item，其中1条额外同SKU已关闭item完整核对）；Paris两店最终均12条READY（167.2秒/164.8秒），合计72条本地刊登可更新。

一店首次预览11 READY/1 BLOCKED；对该刊登使用既有Admin内容只读Application检查，四个尺码均有位置1/2的两张图片、完整内容验证通过（53.8秒），再按标准入口重新生成整店预览，12 READY/0 BLOCKED。未改变原阻断计划，未将旧失败伪造为成功。首次失败的具体HTTP原因未被旧通用错误保留，不声称已查明底层网络故障。

全程没有confirm调用、上传或渠道图片写入；使用记录读验为0。用户须刷新页面重新预览、明确确认。Paris完整属性核对仍约3分钟/店，这是当前已测得的性能限制，不宣称秒级完成。
