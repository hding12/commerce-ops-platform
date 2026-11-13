# 广告体验发布验收（2026-11-13）

- 已上线源码 `bcd453d83aa7c260ab88ebc8fdb90b8617a1c95c`，React 正式 `/ads`。后续文档提交不代表线上代码变化。
- 在正式基线 `14f55a99` 上整合，保留后续持久刷新幂等、错误提示和键盘页签修复。广告前端 89 项、后端 56 项通过；类型、Lint、构建及合成数据 Chrome 主链路通过。前端所有构建文件与服务器安装包哈希一致，manifest SHA256 `61230c52d807b181f889fa2839d978b3c9c5965276db115073b64669a1a08db2`。
- 完整 React 与 legacy 两包后端一致，各自 13 维报告绑定当前环境；其他未改领域沿既有分层门禁引用有原绑定的历史证据，不宣称本次重跑全量。schema、权限/scope、依赖及渠道写保护未改。
- 新备份 `ui-ux-bcd453d8`、独立 verify、数据盘隔离恢复均通过，4,333 文件全部核验；双包 doctor 均 7 项通过、0 错误/警告。该阶段 UTC 09:50:31–10:18:47，耗时 28 分 16 秒。
- 首轮重启自动降只读，Application 返回 `write_lock_not_free`。进一步核对无活动持锁进程，锁文件为 root:root/0600，服务账号无法访问。保留 inode/权限，只恢复该锁文件 commerce-ops 属主；通过正常 enable-writes 并串行完成 Web、Worker 启动复验，随后恢复入口、广告同步和销售定时器。未修改模式记录、报告或跳过门禁。
- UTC 10:43:50 恢复流程退出 0，Web、Worker、Caddy、广告同步、销售定时器全部 active；10:44:34 发布后核验通过，保持 write_enabled。HTTPS 匿名请求 401、后端 healthz 200，正式主要路由认证边界及实际安装哈希通过。线上登录后视觉由用户验收；没有用真实广告写入试上线。
- React / legacy 最终重新部署 dry-run 均通过；两脚本加入服务身份锁权限检查和串行启动。回退使用 `sudo /srv/appdata/host-bootstrap/redeploy-legacy.sh --execute`，仅重新部署代码、不恢复业务数据；未在线切换旧 UI 演练。React 对应 `redeploy-react.sh`。
- 临时 8 GiB swap、恢复副本及构建目录已清理。正式备份保留最近三份：本次、appdata-migration-20261112、ui-ux-e0827739。系统盘剩余约 14 GiB，数据盘约 21 GiB；原有 2.5 GiB swap 保留。
- 服务器证据：`/var/lib/commerce-ops-release-evidence/bcd453d8/{react,legacy,deployment}`；本地操作记录：`/private/tmp/ads-release-20261113`。保留失败及恢复日志。未读取凭证正文，未将正式业务数据/原图复制到开发机、测试或文档。
- 另记录两项操作修正：验收报告编号按既有 s7 格式校验后组装；管理连接通过本机已启用代理恢复，未改主机密钥检查或防火墙。清理时临时 swap 名称核对后续跑，未重做成功的备份/恢复。
