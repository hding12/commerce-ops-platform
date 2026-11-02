# React 预览部署结果（2026-11-02）

已按用户批准的[发布重验方案](../2026-11-02-react-release-revalidation.md)部署源码 `31f43e0ee2b599ad2fc00dd609b1934e4eefc780`。发布ID `react-preview-31f43e0e`。本地main已快进到该提交；本文件是部署后的文档记录，不要求据此重新部署文档提交。无远程推送。

## 实际结果

- 官方Linux builder构建新release，CLI --version/--help冒烟、最终deploy update dry-run通过。
- 官方 `deploy update` 原子替换release、保留正式data/secrets，三服务重启且postflight通过，退出0。
- 经原有Admin `system enable-writes`，候选报告、manifest、实际源码/依赖/配置/数据根及完整性逐项复核一致后恢复write_enabled，退出0；事件ID `enable-react-preview-31f43e0e-20261102`。
- 随后再次执行官方 `deploy restart`。Web/Worker/Caddy均运行，deploy doctor全部通过；system status在UTC 15:15:08显示write_enabled，schema53/53、无pending journal、4项检查正常。持久写授权已通过重启复验。
- 上线后537个源码/旧JS/模板/CSS与冻结候选哈希全部一致，无缺失或差异；32个构建JS/CSS与本机真实浏览器验收所用生产构建也逐字节一致。
- React入口为 `/preview/react`，旧业务入口保留。本次不是全站替换或React与旧版所有功能等价声明。

## 验收和回滚

平台回归分主批、三个暂缓文件及两项独立补跑完成，共10921个唯一用例全部通过，无未解决失败/跳过；仅两条依赖弃用警告。另有49项安全扫描器测试和真实Caddy2.6.2身份代理验证通过。实际仓库扫描98个候选经逐项复核均为既有合成内容、安全断言或平台状态变量，原扫描退出1与复核结论均保留，未改扫描规则。见[重验进度](2026-11-02-react-release-revalidation-progress.md)。

真实备份独立verify及两次新空根restore均成功；新包/实际旧包分别对恢复根完成完整性、外键、schema和journal检查。更新失败回切与重授权由真实临时文件系统/SQLite故障注入测试覆盖，未故意破坏生产服务。实际旧release副本及正式备份保留，未覆盖正式数据根。

候选证据目录：`/var/lib/commerce-ops-evidence/react-release-31f43e0e-20261102`。

- report SHA256：`757be912558c430ffa60a27d27fb04de78ba960c3d5471a68f18e048e49d2f9d`
- manifest SHA256：`2bf947d44f4d81385387d40b073d604b1e1821f9b0636a914779c76ac1de89e3`

独立回滚证据目录：`/var/lib/commerce-ops-evidence/react-rollback-pre20261102`，绑定切换前源码标签及实际保留旧包；只承诺原有运行基线，不把候选新增能力算给旧包。

- report SHA256：`55631d7cbf86b7ec949290d54c5296735916ee4b5cfab4904b6733f3402fa85c`
- manifest SHA256：`3657b7708080d81b4c2117ba1a122360f1f8b6aaef97853b9d3b9c135eed6c94`

证据使用当前独立RuntimeBindingProbe生成，未改写旧报告、未机械重绑旧passed。正式授权仍由现有Application完成，无直接数据库mode写入、scope扩展或UNKNOWN保护变更。本轮未发起真实商品、库存或渠道测试写入，未读取凭证正文。

## 尚未完成的线上浏览器读验

Chrome打开公开React预览入口被Basic Auth登录阻断，工具返回认证失败；未绕过认证。已请用户用现有账号在Chrome登录，等待登录后继续检查旧入口和React预览。此限制不冒充页面渲染成功；本地Chrome实际交互、32个构建资源一致性以及生产服务/门禁检查已通过。
