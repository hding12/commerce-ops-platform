# 商品库缩略图发布验收

2026-11-10 用户批准部署。源码 `fbe4d5498afe773b286aee248db8cf1b38ed5d1a`，线上 `fbe4d549-react`，经既有 deploy update / enable-writes / restart，重启后确认 `write_enabled`，web/worker/caddy健康，deploy doctor十项通过，schema53/53，无pending journal。

- 列表480px WebP、完整contain显示及辅助接口不阻塞首屏已上线。原图不变；缓存仅进程内256项/16MiB，重启清空，不增加磁盘缩略图。
- 99c8ac86全平台运行10821通过、133失败、2跳过。实际发现browser查询参数与机器路由注册合同冲突；修复后原133失败全部定向通过，机机与gallery相关172项通过，原skip各自补验。保留原失败日志与各次提交绑定，按分层门禁复用未受影响原通过证据，不声称最终提交重跑全平台。机器空query允许清单及scope不变，实际rendition请求400拒绝。
- 前端674项、typecheck/build通过；两个旧测试只修正时钟及精确文本断言。真实Chromium验证完整纵图、辅助延迟首屏、390px与刷新；修复后真实Application/HTTP媒体再次通过，合成JPEG42350字节转WebP752字节、最长边480，原图bytes/hash不变（非生产平均提速承诺）。
- Linux最终React/legacy独立包构建、源码比较、服务账号启动通过；55前端静态资源与本地浏览器验收版本逐项hash一致，安装后再次一致。匿名主要路由401符合认证要求；线上登录视觉检查由用户完成。
- 正式备份 `ui-ux-4a00e8c2`（候选修复前启动的同次备份）完成独立verify和隔离restore：4333文件、1682blob、947revision引用一致；最终fbe4d549双包对恢复数据doctor各7项及部署dry-run通过。
- 13维报告绑定最终候选与当前环境：React SHA256 `20ae086c874902e6a90a1607ba31ad1e040cc3973e59d0df10688dacf9b8752e`；legacy `edd0d902c4c93b6293a42127ee8ac70b1b7eb099edb7245f21ffb78b51c0b5d7`；manifest `2117bd2f5b0101e11a79c714bdcec6c0d0fbd5832ef249d6b243ffc34d9ac421`。归档 `/var/lib/commerce-ops-release-evidence/fbe4d549/`，本地证据 `/private/tmp/catalog-deploy-fbe4d549/` 与 `/private/tmp/catalog-thumbnail-release-tests/`。
- 安全扫描98项既有匹配无新增path/rule；安全工具49项与锁文件未变的npm审计按原绑定复用，生产0/开发10项moderate为旧快照，不冒称本次重查或修复。
- 独立回滚包 `/opt/commerce-ops-ui-releases/fbe4d549/legacy` 与 `redeploy-legacy.sh --execute` 保留，默认dry-run，只重新部署代码，不回滚业务数据。正式备份保留。
- 未读取凭证正文、未复制正式业务数据至本地/fixture、未进行渠道或商品写测试；生产操作仅受控管理员备份、隔离恢复、部署和写入授权。
- 成功后已清理8GB临时swap、隔离恢复目录、未采用4a00e8c2候选包及构建工具；原2.5GBswap保持，清理时根盘约33GB可用。
