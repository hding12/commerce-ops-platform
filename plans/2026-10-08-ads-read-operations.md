# 广告查询与导出操作说明

## 用户入口

顶栏「广告」打开 `/ads`，自动读取当前用户可访问的美客多智利站账号，默认最近 14 个完整自然日（智利站时区，昨天截止）。选择账号和日期后查询；点击活动查看广告组、实际推广商品（平台缩略图）及每日数据。支持近 90 天的保守查询范围，不承诺可取回更早未采集历史。

导出包括活动、广告组、商品和每日数据四类 CSV；后三类需要先选择活动。文件的 `query_*` 列标注账号、日期、查询时间、fresh/stale/partial 与警告。缺值为空，零值保留；比率沿用 API 原值，不平均比率。日均预算不是单日消费硬上限；指标可能延迟更新，查询时间不代表统计实时性。

查询失败只可使用同一账号绑定、日期和活动条件下的最近完整快照，并显示过期；部分查询不覆盖完整快照。导出失败不会生成伪装成功的空文件。无活动时允许导出含报表元信息的空结果。

本版没有创建、启停、预算/目标、商品调整，也没有机器广告访问入口。所有真实广告请求仅 GET。

## 完整数据与健康指标

Campaign按创建时间从新到旧，未知创建时间排在最后。列表/详情的健康指标为美客多API返回的曝光份额、顶部曝光份额、预算/排名导致的曝光损失和ACOS基准；单位不擅自换算。商品可展开全部官方区间指标，缺值为“—”，不补零。

“完整 JSON”导出当前账号、日期范围内全部Campaign，包含广告主及三层状态观察、Campaign/广告组/商品三层逐日指标，字段和粒度与schema2样本一致。保存指标日期和查询时间；安全请求审计保留，原始响应正文不导出，metadata标明。JSON状态为SUCCESS才视为完整采集，失败不生成成功文件；保留CSV作为当前查询表格导出。

逐日商品导出耗时比页面查询长；页面显示已完成请求数，可取消，切换筛选亦取消。导出最多2个并行、10000次请求、30分钟、累计64MiB原始响应，触限明确失败而非静默截断。没有后台持久任务；关闭页面后停止，重新导出重新采集。账号撤权、禁用或绑定改变立即终止；机器凭证仍无入口。部分/失败的快速页面结果不等于完整JSON采集成功。

## 账号授权

Admin 可查询启用的美客多账号；其他用户必须 READ + 对应账号 grant。账号不存在、被禁用或未获授权时拒绝。默认不向已有用户或机器凭证增加权限。

部署主机的获授权系统维护身份经 CLI 管理本地 grant（不修改美客多应用权限）。以下全部为无效占位示例，替换后执行：

```sh
commerce-ops ads access list --account-key EXAMPLE_ACCOUNT
commerce-ops ads access grant --username EXAMPLE_USER --account-key EXAMPLE_ACCOUNT --expected-revision 0 --idempotency-key EXAMPLE_UNIQUE_REQUEST
commerce-ops ads access revoke --username EXAMPLE_USER --account-key EXAMPLE_ACCOUNT --expected-revision 1 --idempotency-key EXAMPLE_NEW_REQUEST
```

初次 revision 为 0，后续以 list 查询值为准。过期 revision 拒绝，重放同一幂等请求不重复写。权限变更受维护门禁控制，grant/CAS/幂等记录和审计同事务提交；仅本地权限变化。

无法找到广告账号时，分别检查卖家是否已开通 Product Ads、应用是否具有 Publicidad 读取权限，以及渠道凭证是否有效。不要将应用授权不足误认为没有广告。文档访问申请见 `2026-10-08-ads-api-contract.md`。

## 部署条件

新版本 schema 为 25，在既有统一 SQLite 追加账号授权、幂等与查询快照表；不修改商品、SKU、库存或渠道计划。构建服务时不读取凭证、不发网络请求。

现有 `deploy update` 不负责升级 schema。部署必须有管理 shell，按既有受控流程先维护/一致备份，再升级 schema 24→25，验证旧表和迁移台账、integrity/FK，构建与部署医生检查通过后重新核对原写入授权。不能用受限 commerce-machine 隧道执行部署，也不能只换代码导致旧 schema 服务不可用。

Linux 构建使用 `UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1 bash deploy/commerce-ops/build-release.sh <release-dir>`：避免 venv 指向服务账号不可遍历的管理用户目录，以及路径包旧 wheel 缓存。部署前用服务账号执行 `--version`，并逐文件核对安装包与 Git 源码；不能只看构建退出码。

恢复时应先恢复与备份 schema 匹配的软件和数据；旧代码遇到 schema25 会拒绝运行，不能只回滚源码。当前本地验收不等于服务器已部署，实际部署版本以单独部署证据为准。
