# Paris 恢复只读对账兼容修复发布

- 候选与线上：`9c11a445c489eff6f97b155797fb2a9cace618dd`，回滚包 `5dbbefc9`。
- C 兼容代码发布，无 schema、触发器或原来源绑定修改。仅系统 Admin CLI 对恰好一次末尾 `RECONCILE/UNKNOWN` 的失败来源证明历史前缀，确认仍绑定当前完整指纹并保留人工声明、CAS、事务审计和旧 UNKNOWN。
- 定向测试：显式临时数据/凭证根，`uv run --project commerce-ops pytest -q commerce-ops/tests/test_paris_publish_recovery_refresh.py commerce-ops/tests/test_paris_publish_recovery_cli.py commerce-ops/tests/test_channel_sqlite_repository.py commerce-ops/tests/test_machine_publish_recovery_boundary.py commerce-ops/tests/test_paris_publish_diagnostics.py`；退出0，90 passed，75.56秒。覆盖真实SQLite确认、竞态、维护拒绝、审计回滚、幂等、来源变化及机器边界。
- 原builder构建、安装包校验、真实create_app装配/认证、dry-run、当前schema57/pending/完整性、原回滚包验证通过。无UI修改，未重跑浏览器。
- 13维候选证据：服务器 `/var/lib/commerce-ops-release-evidence/9c11a445/react`；报告哈希 `67bee4f4435140221d45094f99ca1dff7bc4f8ee1bffb8b20db7cf51d9ac3419`。
- 原deploy与enable-writes切换成功；healthz正常、Web/Worker active，启动后`write_enabled`且状态无错误。切换总计150秒，其中HTTP停机101秒。首次启动命令因日志重定向权限在执行脚本前失败，修正维护上下文后执行一次实际切换。
- 本次未备份或恢复业务数据库，未读取凭证正文，未直接修改业务库；测试仅使用合成数据。运营恢复结果另行经Application回读，不把构建或测试通过当作商品已上架。
