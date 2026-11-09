# 配货下单时间发布验收

2026-11-09 用户批准部署并开启写入。发布源码 `215879f9c44f939657e1f30e327968076a71d201`，线上 release `215879f9-react`，前端标记 `1e464130d6559342`。

- 配货表格与卡片按关联订单显示下单时间，不以包裹创建时间替代；多订单与缺时间分别显示。668项前端测试、typecheck/build通过；真实Chromium验证表格/卡片切换、刷新、390px布局与缺时间。日志与截图在 `/private/tmp/sales-order-time-tests/`、`/private/tmp/sales-time-deploy-215879f9/`。
- 相对ede27493仅2个销售前端文件及部署记录变化；平台10935项、导入隔离/Caddy补验等证据保留ede27493原始绑定，按未变后端与依赖范围复用，不宣称本候选重新执行平台全量。复用审查归档于本次证据 `artifacts/reuse-review.md`。
- Linux新旧包构建、服务账号启动及55项前端文件哈希一致。安全扫描98项既有告警不变。正式备份 `ui-ux-215879f9` 经独立verify与隔离restore，4333文件/1682 blob/947 revision引用核验通过；新旧包恢复数据doctor各7项、部署dry-run通过。
- 13维报告分别绑定候选与实际运行环境：React报告SHA256 `8571c08fd965567bdddb5c84a3d2329e84b5acfe5207f8e5ebb2d9b37f76f0cf`，legacy `29d55192f1f94c50124d1ccd57e9fc86e6d80d058d5e321d8c756d81266382b7`；manifest `0bd5ea7f2e7f8946d34c3ed501b573a3823951652523cc064132ab1ad387d7ff`。证据保存在 `/var/lib/commerce-ops-release-evidence/215879f9/`，服务组只读。
- 经现有deploy update、enable-writes与restart执行；重启后模式 `write_enabled`、schema53/53、无pending journal，web/worker/caddy运行，deploy doctor10项通过。安装资源哈希一致，匿名主要入口401符合认证要求，不计作已登录业务验收。用户负责线上登录检查。
- 独立回退包与脚本 `/opt/commerce-ops-ui-releases/215879f9/legacy`、`redeploy-legacy.sh --execute` 保留；默认无参数仅dry-run，不回滚业务数据。正式备份保留，临时恢复副本、8GB临时swap和构建工具在成功后清理。
- 未读取凭证正文，未将正式数据复制到本地或测试；没有生产商品/库存/渠道写测试。生产恢复及授权只经既有管理员入口。
