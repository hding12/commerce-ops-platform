# 主图更新多店铺与 UP 关联修复验收

## 范围与结论

修复多店铺预览共用错误导致阶段混淆、确认响应丢失后不能恢复原任务进度，以及同 UP 同 SKU 的远端关联 item 被本地发布记录集合误拦截。预览 GET 最多并发4条，写入仍串行。额外远端 item 全量冻结与回读，不创建本地关联；不自动重发，不改价格、库存、权限、schema55 或 UNKNOWN 门禁。

官方依据沿用同日 [主图合同](../2026-11-25-hero-shop-update.md) 阅读的用户提供官方 PDF。已关闭 item 的具体传播时限仍未说明；回读不完整继续 UNKNOWN。

## 验证

- 后端：`pytest -q -p no:cacheprovider commerce-ops/tests/test_hero_shop_update.py commerce-ops/tests/test_machine_hero_updates.py`，32 passed，退出0。覆盖额外同 SKU item、异 SKU 阻断、旧主图不同但详情一致、预览后 SKU/状态/详情/UP 变化、关闭 item 未传播时 UNKNOWN、只读核对不重发。
- 前端：实际媒体页、使用记录、更新控件三个测试文件共55 passed，退出0；typecheck、build、修改文件 ESLint 均退出0。
- 真实 Chromium：实际 HeroShopUpdateControl，三店选择、中间店预览断线后保留其余结果、明确确认、响应丢失后 GET 原 RUNNING 计划、终态自动刷新使用记录、其余店需再次明确确认；确认仅各1次，桌面和390px无溢出或页面异常。
- 开发和测试只用显式临时根及合成 SKU、媒体和账号。检查未修改正式数据、凭证、权限或迁移；日志不含凭证。正式诊断仅经既有受控 Application 读取必要资料，未执行渠道图片写入。

本地证据目录：`/private/tmp/hero-update-failure-20261125`。生产部署、备份恢复及最终版本状态另补发布记录，不把本地通过写成已上线。
