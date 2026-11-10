# 商品库桌面八列发布验收

2026-11-10（Asia/Shanghai）用户授权上线，候选 `b44f2613ef23c4e042b23f6235c78a39ccb4cc80`，正式 release `b44f2613-react`。

- 相比上一发布 `1432cd3b`，代码仅修改商品列表 CSS，另有部署说明文档差异。桌面每行8件，窄屏6/4/2列；缩小间距和内边距，统计允许换行，保留图片完整显示。后端、schema、权限、依赖和部署工具无变化。
- 当前生产构建真实 Chromium 验收：1920/1440/1280宽度8列，1100宽度6列，900/768宽度4列，390宽度2列；均无页面或卡片横向溢出，商品点击、返回、刷新通过。命令退出0，证据 `/private/tmp/react-eight-deploy-b44f2613/browser.json`、`build.log`。仅合成数据，非生产登录浏览器验收。
- 按分层门禁复用上次10962项平台测试、独立import purity补验、679项前端测试、63项定向及typecheck和安全证据；相关代码/锁文件/环境无差异，原绑定保留，不声称本候选重跑全量。当前CSS以新构建浏览器证据补验。安全扫描既有100项的审查结论保持，npm审计仍为旧快照。
- 本次Linux React/legacy完整包构建、源码比较和55个前端文件hash核验通过。新备份 `ui-ux-b44f2613` 经独立verify及隔离restore核验4333文件；两包恢复doctor各7项通过，部署dry-run通过。
- 两包分别组装当前运行绑定13维证据。React报告SHA256 `326dbe26be188b6c052393fd5eaeab772a6fc14488d4eec0ca18ea289b1178ac`。经原有deploy update、enable-writes、restart切换；后验确认 `write_enabled`，Web/Worker/Caddy正常，部署doctor10项全通过，安装资源hash一致，7个匿名路由保持401。
- 证据服务器归档 `/var/lib/commerce-ops-release-evidence/b44f2613/`；独立旧UI包和重新部署脚本 `/opt/commerce-ops-ui-releases/b44f2613/legacy`、`redeploy-legacy.sh` 保留。未恢复或修改正式业务数据。
- 临时8GiB交换文件、隔离恢复副本、构建工具已清理，原交换空间保留；按既有授权仅保留最近三份备份 `ui-ux-b44f2613`、`ui-ux-1432cd3b`、`ui-ux-4a00e8c2`。清理后根盘可用38G，使用率61%，服务健康。
- 未读取凭证正文，未将正式业务内容复制到开发机、测试或报告。无远端Git推送。线上登录后视觉与体感由用户验收。
