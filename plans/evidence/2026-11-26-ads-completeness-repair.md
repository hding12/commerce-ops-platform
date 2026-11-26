# 广告日快照完整性修复验收（2026-11-26）

代码提交：`8b6a3d84`，已部署。13维门禁、隔离恢复及原enable-writes通过；重启后保持可写。最终回读时间2026-11-26 23:34（Asia/Shanghai）：system status错误0、警告0，healthz=200，Web、Worker、Caddy、Ads采集服务均active。

- 现有日采集器核对 campaign→group→item 五项可加指标，unknown 不作零；不完整日期保留旧事实，其他日期继续。失败/部分失败遵守既有12小时冷却，报告显示partial。
- 新增受限 Admin CLI 历史恢复：明确日期、组白名单、来源as-of版本、当前CAS、预览指纹与幂等键；只补当前墓碑事实，核对身份/时区/币种/完整父子合计，同事务追加版本和审计。保留原observed_at与旧历史，不新增采集run或扩展机机权限。
- 本地定向：采集64项、恢复16项通过。候选Linux全广告模块211项通过（44.39秒）、安全扫描49项通过。安装包比对仅6个预期Python文件变更，依赖、schema55、前端资源不变。
- 只读Application实测：正常近期日期complete=true；已知缺失历史日期complete=false，含group_item_metrics_mismatch。两次耗时138.27与142.82秒；仅GET，不保存采集结果。
- 首次backup create后置校验OOM（137），正式数据与既有三份备份未改；保留失败证据，只清理本次staging。按空间核算在备份之前添加根盘2.25GiB、数据盘1.75GiB临时swap，并临时启用zswap。第二次create及独立verify通过。后续restore/doctor、13维门禁及enable-writes均通过。临时swap已删除，zswap恢复原配置；保留最近3份正式备份。

- 受控恢复20条历史商品事实，分三批追加数据版本467、468、469。10月27日、28日受影响广告系列各41条商品事实，campaign/group/item五项指标逐日相等；保留原observed_at，不声称重新采集过历史日期。
- 维持每12小时采集近7个完整站点自然日；Ads服务已恢复，后续定时执行使用新完整性保护。本次未等待整轮定时采集完成。
- 验证范围：已知缺失日期及受影响广告系列。原操作日志补充month_aggregate行误用了store scope，比较的是两份campaign汇总，已明确作废；不作为全月商品明细完整性的证据。修正后的核验脚本只保留有效逐日检查。

## 运维发现

备份校验的`_read_regular_bytes`将文件分块收集后拼接，校验大文件可能同时保留两份字节。内存准备必须覆盖`backup create`的自动校验、独立verify及restore三个阶段，不能只在restore前添加交换空间。本次未修改备份合同或校验内核。

证据目录：服务器本次release evidence目录；本地任务目录`/private/tmp/ads-release-20261126/`。证据仅保留状态、计数、哈希和合成测试；没有将正式数据库/媒体/凭证复制到开发机或测试。
