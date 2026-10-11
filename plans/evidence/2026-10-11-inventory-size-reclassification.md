# 尺码库存重分类上线验收

- 部署提交：`c6b2baa3cb4d7b7752d4945f08fb9c7cd7e98029`，无数据库迁移。
- Linux 定向库存、占用、Web 服务组合及管理员工具集成：325 passed、1 skipped；跳过项为同进程已加载依赖时的导入隔离检查。安全扫描通过；三个运行文件与源提交逐字节一致。本地管理员入口真实 SQLite 集成 7 passed。
- 首次部署因严格 umask 导致安装包目录不可由服务用户遍历，自动回滚成功。修正只含代码的 release 权限，使用 022 部署 umask，并通过服务账号执行检查后重新部署成功。未更改业务数据权限边界。
- 正式一致备份创建并自动校验成功；旧 release 留作回滚。未执行生产恢复演练。
- 新版本 system/deploy doctor 与三服务状态通过；13 维证据绑定通过，Admin 经既有 enable-writes 恢复写入。未变化边界经差异审查复用上版证据，不声称全平台回归。
- 正式部署证据位于 `/var/lib/commerce-ops-evidence/inventory-reclassify-c6b2baa/`，回滚包位于同级 `inventory-reclassify-c6b2baa-rollback/release`。已授权业务修正另外经 Application 与机器入口执行，生产业务明细不写入此文档。
