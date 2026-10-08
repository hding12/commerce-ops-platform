# 库存分配与广告表格部署验收

部署时间：2026-10-08。实际运行提交 `16edffaa99db8008557bff95da76f717a134fdef`，release `inventory-ads-16edffa`。由用户明确要求部署。

- Linux 系统 Python3.12、冻结依赖：主要回归789 passed、1 skipped；该导入隔离项所在文件独立运行34 passed；Paris69 passed，安全扫描49 passed。33个变更安装源码文件与提交逐字一致。
- 正式 dry-run通过；先进入维护并创建、验证一致性备份，再停止Web/Worker。保留旧release、配置及数据库回滚副本。schema25→26成功，旧表指纹全部不变，完整性与外键检查通过。未使用生产库存或渠道数量作为测试。
- 正式deploy update完成，Web/Worker/Caddy正常；13维验收门禁passed，failed/unknown/missing/stale均0，Admin经正式enable-writes恢复写入。
- 最终只读核对：运行版本一致，write_enabled，系统状态errors=0、warnings=0；既有两名运营用户can_write=true；新版广告模板与JS、库存分配JS由线上服务返回；未认证请求仍401。未扩展旧机器凭证权限。
- 浏览器验收复用该提交已验证的合成数据长表、窄屏、展开/收起、失败及刷新恢复证据；本次生产冒烟使用服务HTTP与正式CLI，未伪称重新完成生产浏览器登录。

远端证据：`/var/lib/commerce-ops-evidence/inventory-ads-16edffa`；详细操作与备份保存在受控运维目录，不进入Git。
