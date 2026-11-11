# 商品详情可用性修复发布验收

2026-11-11（Asia/Shanghai）完成用户授权上线，候选 `71e36362832dcbceb11c3d317c43eef13f809232`，正式 release `71e36362-react`。本轮仍由主代理独立完成，没有子代理。

- 当前前端全量64文件687项通过；相关71项、typecheck、定向eslint、生产build和真实Chromium主链路均通过。证据 `/private/tmp/profile-usability-check/`、`/private/tmp/react-profile-deploy-71e36362/`。浏览器仅合成数据；线上登录后的视觉由用户验收。
- 后端、schema、权限、业务接口、依赖及部署工具未变；平台10962项及独立import purity补验、后端定向等按原绑定可追溯证据复用，不声称当前重新跑后端全量。源扫描/安全工具/npm快照范围如本次受限review工件记录，不声称旧开发依赖告警已消除。
- 本次Linux React/legacy双包构建、源码比较及资源hash通过；新备份 `ui-ux-71e36362` 独立verify和隔离restore通过，两包恢复doctor各7项通过，部署doctor及dry-run通过。
- 两包各生成当前绑定13维报告；React报告SHA256 `c44219f6bc6c34eed9c543d6f2be6f94ec60804eff75f7bbdafb5b67feeb6691`。按原有deploy update、enable-writes及restart执行，重启后 `write_enabled`，Web/Worker/Caddy健康，部署doctor10项全通过。安装前端hash一致，7个匿名路由保持401。
- 服务器证据 `/var/lib/commerce-ops-release-evidence/71e36362/`；独立旧UI完整包和重新部署脚本 `/opt/commerce-ops-ui-releases/71e36362/legacy`、`redeploy-legacy.sh` 保留。回滚不恢复业务数据。
- 本次8GiB临时交换文件、隔离恢复副本和构建工具已清理；原交换空间保留。按既有授权保留最近三份备份 `ui-ux-71e36362`、`ui-ux-afc3dc4e`、`ui-ux-b44f2613`。清理后根盘可用37G、使用率62%，服务健康。
- 未读取凭证正文、未导出正式业务内容、未执行业务或渠道写测试，无远端Git推送。
