# 活动模块部署验收

2026-10-12 12:26（上海时间）完成运行态复核。用户授权部署，源码由 `c6b2baa3cb4d7b7752d4945f08fb9c7cd7e98029` 升级为 `c664976b33ccd8b5b4938aaaa67b0fe4743e8f8d`。

- Linux 冻结依赖构建；活动模块及直接集成回归 169 passed，安全扫描 49 passed；26 个变更运行文件与候选包哈希一致。
- 升级前完成完整备份及回退程序包保存。维护模式停止 Web/Worker 和定时任务后，调用既有迁移器执行 schema 41→42。
- SQLite 备份完整性、外键通过；95 张原有表旧字段和值签名一致。新活动表之外的业务记录未因迁移改变。
- 运营账号页面、账号 API、JS/CSS 均 HTTP 200。正式只读抽查两条渠道商品，一条成功返回两项活动，另一条平台 HTTP 400，保留为查询失败，不推断无资格或全店完整；本次没有执行全店扫描。
- 真实浏览器交互复用当前补丁合成渠道验收；本次外网内置浏览器导航受连接错误阻断，线上页面改由服务器回环 HTTP 验证，不声称已完成外网浏览器验收。
- 13 维门禁通过；新增活动边界使用当前证据，未变更边界经差异审查复用上一版证据。Admin 经 enable-writes 恢复；system status 为 write_enabled、schema 42/42，无 pending journal。
- Web、Worker、Caddy、销售同步 timer、token 刷新 timer 均 active。

服务器证据：`/var/lib/commerce-ops-evidence/promotions-c664976/`。
完整备份 ID：`promotions-c664976`；迁移备份：`/mnt/commerce-ops-backup/promotions-c664976/schema41.sqlite3`。
回退程序包：`/var/lib/commerce-ops-evidence/promotions-c664976-rollback/release`。schema 已升级，回退必须核对数据合同，不直接覆盖旧数据库；本次没有生产恢复演练。

未读取凭证明文；测试使用临时合成数据根。部署、备份、迁移使用既有管理员流程。未执行真实活动报名、改价、退出或库存测试；未推送 GitHub。
