# 销售下单时间与面单修复

源码：`2157dd74edc0101f0dbbcfed5119ab881b0b95a3`（包含 `f9919b7`、`7656cf9`）。

## 根因与行为

- 默认包裹视图仅显示预计交寄时间。现在从同账号关联订单投影下单时间；合单显示范围，展开逐笔展示，全部订单的时间靠近订单编号。页面标注智利圣地亚哥时区。
- HTTP 环境缺少 `crypto.randomUUID` 会在下载请求前报错；现以 `crypto.getRandomValues` 生成 UUID，仍保持明确确认。单张与批量分开保存请求 ID，取消不丢批选；Blob URL 延迟释放。
- `ready_to_ship/dropped_off` 已投递网点，旧分类却算待商家发货；已改归运输中。禁用面单显示具体中文原因，未放宽可打印状态或归属校验。[官方状态](https://developers.mercadolibre.com.ar/en_us/public-and-private-resources/shipment-handling)、[官方面单](https://developers.mercadolibre.com.ar/es_ar/es_ar/mercadoenvios-modo-2)。
- 部署备份发现正常的 `sales-sync.lock` 未列入检查白名单，新增固定名称并保留 regular file/missing 限制；符号链接、目录和未知文件仍拒绝。首次备份被拒后恢复原版写入与 timer，待补丁验收后再部署。

## 验收

- 最终 Linux 合成回归 139 passed（销售、Web composition、备份与恢复），安全扫描 49 passed，均 exit 0；5 个变更安装文件哈希与源码一致。两项既有依赖弃用警告。
- 本地 JS helper 验证无 randomUUID fallback、原生分支和延迟 URL 释放；语法检查通过。备份反例先复现 1 failed/5 passed，再修复通过。
- 真实 IAB 合成服务8937：单项下载仅5000，已有批选取消后保留；批量5002/5003确认后浏览器 download 事件返回 PDF 文件；全部订单详情下载也成功。真实请求记录与选择一致；未调用生产面单接口。
- 合单下单时间范围、展开每笔时间、全部订单时间、刷新、已投递禁用状态及可见原因均验证通过。测试夹具与日志在 `/private/tmp/sales-fix-acceptance/`，均为合成数据。
- 不改权限、机器面单边界、schema、正式订单、库存或渠道数量；新增时间字段同步记录在机器能力合同。

## 部署结果

2026-10-09 已部署 release `sales-2157dd7`。备份 `pre-2157dd7` 创建并验证成功；schema保持27，数据库完整性/外键通过，无需迁移。13项运行门禁通过后经既有Admin命令恢复 `write_enabled`；Web/Worker/Caddy/销售timer均active，两名既有运营用户可写和销售读取正常，匿名访问401。

上线回环API核对：待发货0、运输中5，已投递包裹排除待商家发货，时间投影完整（瞬时计数，不作为长期状态承诺）。生产仅执行只读冒烟，未下载真实面单；符合条件面单的完整下载链路由合成浏览器与fake API验证。

服务器证据：`/var/lib/commerce-ops-evidence/sales-2157dd7` 与 `sales-final-2157dd7.json`。已保留备份/回滚材料；本轮没有改变正式订单、库存或渠道可售量。
