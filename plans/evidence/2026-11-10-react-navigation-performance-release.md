# React 商品浏览性能发布验收

2026-11-10 完成用户授权部署，候选 `1432cd3bf19b55258471973b6bd48157366216c7`，运行 release `1432cd3b-react`。

- 当前平台全量：10962 passed / 1 skipped，退出码 0；跳过的 import purity 独立补验 1 passed。前端全量 679 passed；定向 63 passed、typecheck、构建及后端定向 54 passed。真实 Chromium 核心详情先显示、返回、移动视口、刷新、gzip 与重复访问缓存已验收；合成计时不代表生产平均耗时。证据路径 `/private/tmp/react-latency-release-tests/`、`/private/tmp/catalog-latency-browser/`、`/private/tmp/react-latency-deploy-1432cd3b/`。
- 源扫描退出码 1：100 项审查结果，原 98 项不变，新增两项为合成测试的公开 hash JS URL 误报。既有安全工具与 npm 审计按未变脚本/锁文件复用，不宣称新漏洞重查或已修复。
- Linux React/legacy 两套完整包构建和源码比较通过；55 个前端文件 hash 与本地验收构建一致。备份创建、独立 verify 和隔离 restore 均通过，两包恢复数据 doctor 各 7 项通过，部署 dry-run 通过。
- 两包各自生成当前运行绑定的 13 维报告；React 报告 SHA256 `936355263c1525c89b13bec05a1068024dcab1665ad4eaea286cff360c3c69bd`。经原有 deploy update、enable-writes、deploy restart 发布，14:37 UTC 复核 `write_enabled`，三服务正常，部署 doctor 10 项全通过，实际安装前端 hash 一致。7 个匿名路由均返回 401，认证保持；线上登录后的视觉与体感由用户检查，未冒充已完成生产浏览器操作。
- 服务器受限证据目录 `/var/lib/commerce-ops-release-evidence/1432cd3b/`，发布/后验/清理日志归档到 `deployment/`。独立旧 UI 包与脚本保留在 `/opt/commerce-ops-ui-releases/1432cd3b/legacy` 和 `redeploy-legacy.sh`，可经既有门禁重新部署，不恢复业务数据。
- 已清理本次 8 GiB 临时交换文件、隔离恢复副本和构建工具；原交换空间保留。按既有授权仅保留最近三份备份：`ui-ux-1432cd3b`、`ui-ux-4a00e8c2`、`ui-ux-215879f9`；精确删除两个较旧备份。最终根盘 96G / 已用 58G / 可用 39G，使用率 61%；清理后服务仍健康。
- 无 schema、角色、scope、渠道写入或业务数据变更。部署/备份通过既有管理员入口执行，未读取凭证正文，未将正式数据复制到文档或测试。无远端 Git 推送。
