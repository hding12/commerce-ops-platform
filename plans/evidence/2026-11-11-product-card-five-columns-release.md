# 商品库桌面五列发布验收

2026-11-11（Asia/Shanghai）用户授权上线，候选 `afc3dc4e1a341e7b570fd2d6a227a8620178e5ff`，正式 release `afc3dc4e-react`。

- 相比上一发布 `b44f2613`，代码仅商品列表CSS变更，另有一份部署记录。桌面8列改5列，窄屏4/3/2列；图片contain及业务逻辑保持。后端、schema、权限、依赖和部署工具无差异。
- 当前生产构建真实 Chromium 验收：1920/1440/1280为5列，1100为4列，900/768为3列，390为2列；无页面或卡片横向溢出，商品点击、返回、刷新通过。构建及浏览器命令退出0，证据 `/private/tmp/react-five-deploy-afc3dc4e/build.log`、`browser.json`。仅合成数据，线上登录后视觉由用户确认。
- 按分层门禁复用1432cd3b及其原记录的相关平台10962项、独立import purity补验、前端679项、定向63项、typecheck及安全证据；源文件/锁文件/环境无相关差异，原绑定保留，不声称本候选重跑全量。CSS新行为由当前生产构建浏览器证据补验。源扫描100项既有审查结果保持，npm审计为旧快照。
- 本次Linux React/legacy双包构建、源码比较及前端资源hash核验通过。新备份 `ui-ux-afc3dc4e` 经独立verify及隔离restore；两包恢复doctor各7项通过，当前部署doctor和dry-run通过。仅经既有管理员工具操作，无业务数据修改。
- 两包分别生成当前绑定13维证据；React报告SHA256 `8431429f777e49805cfa830c9cfd6a4f7092c1e8180d949b95cb2332a20ee7ee`。执行既有deploy update、enable-writes、restart后，模式 `write_enabled`，Web/Worker/Caddy运行正常，部署doctor10项全通过，安装资源hash一致，7个匿名路由保持401。
- 服务器证据 `/var/lib/commerce-ops-release-evidence/afc3dc4e/`；独立旧UI包和回滚脚本 `/opt/commerce-ops-ui-releases/afc3dc4e/legacy`、`redeploy-legacy.sh` 保留。回滚重新部署代码，不恢复业务数据。
- 已清理本次8GiB临时交换文件、隔离恢复副本和构建工具，原交换空间保留。备份保留最近三份 `ui-ux-afc3dc4e`、`ui-ux-b44f2613`、`ui-ux-1432cd3b`，精确删除更旧的 `ui-ux-4a00e8c2`。清理后磁盘可用38G、使用率62%，三服务仍健康。
- 未读取凭证正文，未导出正式业务数据到开发机、测试或文档，无远端Git推送。
