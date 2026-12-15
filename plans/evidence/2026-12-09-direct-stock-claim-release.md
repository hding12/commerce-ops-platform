# Direct 发布任务领取修复

- 2026-12-09（Asia/Shanghai）上线候选 `5dbbefc9cbec49f826cd7982177ebbf01647943d`，原版及回滚 `42648c54`。
- 根因：SQLite `claim_send` 未按冻结库存策略分流。direct 零余额时领取事务冲突并被 Worker 当并发竞争忽略；余额足够时留下本地预占。修复只跳过 direct 的本地预占，计划/刊登/成员绑定、CAS、同 SKU 互斥及旧策略保留。
- 新真实 SQLite 反例覆盖零/正余额、成功/UNKNOWN、再次运行不重发；修复前4项均失败，修复后通过。历史用例在首次持久化前明确选择 legacy，未放宽策略不可变性。
- 验证：`test_channel_store_sqlite.py` 39通过；`test_channel_worker.py` 与 `test_channel_sqlite_repository.py` 90通过。均使用合成数据与显式临时数据/secrets根。安装包实际 create_app 装配、React深链及未认证拒绝通过；无UI差异，未重跑浏览器。
- C兼容发布，无schema/迁移/启动数据改写，无全量业务备份。当前schema57、SQLite完整性/外键、pending及13维证据通过，原deploy与enable-writes完成；Web/Worker/广告/销售任务恢复active，write_enabled且零警告/错误。
- 切换脚本288秒，HTTP中断191秒。当前及回滚产物 `/opt/commerce-ops-ui-releases/{5dbbefc9,42648c54}/react`；证据 `/var/lib/commerce-ops-release-evidence/5dbbefc9/react`；执行材料 `/var/tmp/direct-stock-release-20261209/`。
- 原授权运营任务在上线后沿原队列一次发送成功，未重建或重发。候选构建缓存与临时目录清理，保留产物和证据。
