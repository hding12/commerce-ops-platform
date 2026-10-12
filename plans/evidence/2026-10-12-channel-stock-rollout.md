# 渠道库存部署

2026-10-12 16:23（上海时间）完成复核。用户明确授权部署。

- 运行源码从 `9b937648c6d8d1eae1085f6016ae40afc2c5b9b8` 升级为 `e01950428d53aa244724e5fd86399437fa04cff0`。
- Linux冻结依赖构建，226项相关测试通过；安全扫描通过，18个变更运行文件与候选包哈希一致。测试仅使用合成临时数据。
- 完整备份及自动验证完成，旧程序包保留。进入既有维护门禁后停止Web/Worker与两项定时任务，经既有迁移器升级schema42→43。99张原有表的旧字段数据签名保持一致；数据库完整性和外键通过。
- 服务器回环检查：两个既有运营身份的渠道库存页面、账号API、JS和CSS均HTTP200。真实浏览器交互复用当前补丁的本机合成验收，不声称已完成生产写入测试或外网浏览器验收。
- 13项门禁无失败、未知、缺失或过期；新边界引用当前测试，未变边界引用上版可追溯证据。通过Admin enable-writes恢复写入。
- 最终system status：write_enabled、schema43/43、4项检查无错误或警告、无pending journal。Web、Worker、Caddy、销售同步及token刷新timer全部active。

服务器证据：`/var/lib/commerce-ops-evidence/channel-stock-e019504/`。
完整备份ID：`channel-stock-e019504`；升级前数据库备份：`/mnt/commerce-ops-backup/channel-stock-e019504/schema42.sqlite3`；回退程序：`/var/lib/commerce-ops-evidence/channel-stock-e019504-rollback/release`。未执行生产恢复演练，schema升级后不能直接覆盖旧数据库回退。

本轮不修改正式渠道库存、本地库存、售价或分配；不读取凭证正文。未推送GitHub。

## 缩略图与树层级修复

2026-10-12 20:42（上海时间）运行版本更新为 `d86db66813e3380345be1effa4369c3d6b47c726`。

- 修复前端图片地址过滤误拒官方 HTTPS mlstatic.com 图片；Family、Listing 使用自身子项代表图并可放大，增加三级标识/缩进与图片失败提示。
- Node 11/11、Linux页面及Web组合12/12、安全扫描通过；3个运行文件构建哈希一致。真实浏览器使用合成数据验证展开、父图放大关闭、缺图/加载失败、窄屏；不声明逐一验证生产CDN图片。
- 既有管理员部署入口完整备份后切换，无数据库迁移。两个运营身份页面、账号查询、JS、CSS均200。13维门禁通过并恢复 write_enabled；schema43/43，无pending journal。Web、Worker、Caddy、销售同步及令牌刷新timer正常。
- 证据 `/var/lib/commerce-ops-evidence/channel-stock-images-d86db66/`；备份ID `channel-stock-images-d86db66`；回退程序 `/var/lib/commerce-ops-evidence/channel-stock-images-d86db66-rollback/release`。未修改任何生产商品或库存，未读取凭证正文，未推送GitHub。
