# 停用链接受控替换验收（2026-10-08）

代码提交及实际部署基线：`1d9f45692e3e5419a13b99bc59e106f5add64471`。功能边界见[实施方案](../2026-10-08-forbidden-listing-replacement.md)。文档后续提交不代表运行版本变化。

- 主代理审查通过：23 个源码、测试及合同文件；隔离 worktree 开发，合入 main；未推送远端。
- Linux 系统 Python 3.12、frozen dependencies、显式临时数据和凭证根：相关 23 个测试文件共 **683 passed**，退出码 0。覆盖专用删除 Adapter/Bridge、Admin CLI、服务/SQLite/Worker、UNKNOWN 恢复、原子释放和审计、双 SKU 回滚/重放、原发布/描述/库存/机器入口及备份恢复。既有两个框架弃用警告，无测试失败。
- 安装包 11 个变更源码文件与该提交逐字一致；`git diff --check` 通过。
- 首次安装包引用构建用户目录中的 uv Python，服务账号无法执行；官方 deploy 自动回滚。改用 `UV_NO_MANAGED_PYTHON=1 UV_PYTHON_DOWNLOADS=never` 构建，确认解释器 `/usr/bin/python3.12` 后重新通过相同 Linux 回归及官方部署。未放松 systemd 隔离。
- 13 维最终门禁通过（failed/unknown/missing/stale 均 0），Admin 重新授权 write_enabled。无 Web UI 变更，复用未变化的既有浏览器证据；运行时检查 Web/Worker/Caddy 及既有运营账号可写。
- 一致性备份创建并验证成功后，才执行用户批准的十条替换。十个删除 Job 成功；旧历史保留且 external_deleted，已确认占用释放。十个新发布及描述步骤成功，supersedes 指向各自旧记录；实时回读均 active、每条三张图片、批准售价和发布数量一致，实物库存不变、未知占用为零。
- 独立审核详情资源返回 not_found，不能据此宣称审核永久通过；active 是本次实时 item 查询结果。
- 临时十目标删除批准配置在执行结束后移除，Worker 恢复默认禁止删除；普通界面和机器凭证未扩权。

完整测试、构建、部署、源码哈希和审查证据位于服务器受控目录 `/var/lib/commerce-ops-evidence/top-replacement-1d9f456`。实际目标/店铺/商品与任务结果只保存在任务私有运维证据中，不进入 Git；开发测试未读取真实凭证或生产业务数据，生产执行仅通过已授权 Application/Worker 与既有凭证解析器。
