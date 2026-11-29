# UP 标题对账修复上线验收

日期：2026-11-29。运行提交 `b829199c7f7a17cebbbd5fc64cb961701647fffb`。

- 既有Service/Repository/Integration/API/Machine回归32项通过；最终Gateway/Integration28项通过（包含与前项重叠用例）。差异检查通过。用例均使用显式临时数据根和合成凭证。
- 实包仅一个网关Python文件变化，前端和依赖哈希不变，保留旧前端资源。schema55/55、无pending、doctor无错误，旧版本绑定与回滚证据有效。
- C类兼容代码发布，原deploy update、13维报告及enable-writes通过；服务重启后write_enabled，部署doctor通过。无备份恢复或数据迁移。
- 报告哈希 `23440e5e7f8bc1cda54e1909a24be098af14d0e439dbf658e7705e2227e34396`。
- 经已授权公网机器入口对三个原UNKNOWN标题计划只读reconcile，全部SUCCEEDED，沿用既有事务释放锁，没有重发原标题。原after与历史保留。
- 后续目标新标题经重新读取、预览与单次confirm成功，GET计划SUCCEEDED，渠道回读标题与请求加原颜色后缀一致。只改名称，不修改价格、库存或媒体。
- 本机任务日志与请求证据：`/private/tmp/up-case-20261129/`（含运营信息，不纳入仓库）。真实凭证正文未输出、未进入测试或交付物。
