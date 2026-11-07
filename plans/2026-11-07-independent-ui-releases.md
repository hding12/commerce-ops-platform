# 两份独立 UI 发布包
用户已批准：React 正式路径；旧 UI 仅作为重新部署回退包，无运行时热切换。

## 合同
两包从同一干净后端基线构建，构建时固定 UI 类型并记录到产物。React 包不提供旧业务 HTML，API、身份、CSRF、媒体、机器入口和生产写门禁不变。旧包回退不得回滚业务数据。正式页面不使用预览前缀，旧媒体路径映射到具体页面，未知路径不得统一跳首页。

## 执行计划
1. 三方整合 f8f3ae18 既有完整 React 页面与342a7b4c后续修复；不把快照当验收通过。
2. 构建脚本支持独立 react/legacy 产物，服务端按产物固定路由。
3. 定向验证根路径、预览兼容、404、API/权限不变；前端typecheck/test/build。
4. 使用合成数据真实浏览器验证全部主导航、代表性详情、刷新，以及旧包重新部署恢复；记录实测时间。
5. 两包验收后沿用部署复验门禁上线，用户完成已登录线上验收。

## 部署前基线
线上b3434acc，主线342a7b4c；f8f3ae18包含尚未合入的完整页面。旧UI已恢复，前次Caddy统一302禁止复用。当前尚未构建或部署新包。


## 本地验收记录（2026-11-07，部署前）
- 平台全量：10,931 passed、2 skipped；两项跳过的导入隔离和真实 Caddy 代理测试已分别补跑通过。打包模式与清单验证另有 26 项定向测试通过。
- 前端：62 个文件、639 项测试通过；typecheck 与生产构建通过。合并保留 ML 类目路径、商品分类/排序、陈旧草稿保护、Paris 权威计划事实及 UNKNOWN 保护。
- 媒体页恢复路由离开确认、上传发送时 beforeunload 保护；确认失败清除上传中提示。渠道库存校验响应账号，未知结果仍锁定。销售无账号展示明确空状态。
- 真实浏览器使用合成数据验证主导航、商品详情及销售子路由刷新、媒体诊断只读、正式构建标记；部分模块仅只读空投影，未宣称生产业务操作验收。线上浏览器由用户验收。
- 安全工具测试 49 项通过；最终边界扫描仍为 98 项既有告警，与基线逐项一致，没有新增，不能表述为扫描零告警通过。
- 独立包部署须显式区分 `<commit>-react` / `<commit>-legacy` release ID，避免同提交无变化判断跳过 UI 替换；先校验包类型与完整性。仍需完成服务器构建、备份/隔离恢复、门禁和部署；此记录不表示已上线。


## 上线与重新部署记录（2026-11-08）
- 已部署完整 React 包：`79dd58e9f4c22a533cd2345071befc8e5ce8bdac`，release ID `79dd58e9-react`，页脚构建标记 `c4729d28faab552e`。本记录后续文档提交不是线上源码版本。
- 正式入口 `/products`、`/sales` 等；旧 preview 地址仅兼容到对应页面。React 产物不提供旧业务 HTML；原热切换脚本和 Caddy 片段已移出活动路径并撤销执行权限。
- 两份完整包保存在 `/opt/commerce-ops-ui-releases/79dd58e9/{react,legacy}`，均从同一干净提交构建、清单校验通过。后端源码一致；React 50 个静态资产与本地真实浏览器验收版本逐项一致。
- 当前备份创建、独立校验、隔离完整恢复均通过；有效备份保留于 `/var/backups/commerce-ops-ui-split/ui-split-79dd58e9-r2`。两包对恢复数据的 doctor 均为 7 项通过。临时恢复副本、失败备份 staging、构建工具和额外 8 GiB swap 已清理；正式数据未恢复或回滚。
- 13 维发布报告分别位于 `/var/lib/commerce-ops-release-evidence/79dd58e9/{react,legacy}`；React 报告 SHA256 `872ed35ec3007d6ce06536f0d8c05afe93abf0d338a68b4e7e997fab9502c6d3`，legacy `ee4d317354021906188eec915d6b8b35ff7cefd9e4ab96b97e402c9f5b4687ab`。
- 部署 update、显式 enable-writes、重启与健康检查通过，重启后 `write_enabled`，deploy doctor 全通过。首次发布的时间证据符合启动复验与授权重叠（时序推断）：旧 Worker 的 source_commit 漂移降级时间早于新授权；串行恢复后复验通过。重新部署脚本先停止 Web/Worker 的在途启动复验，再授权和启动，等待 `/healthz` 并断言可写；未放宽任何绑定检查。
- 旧版重新部署（服务器执行）：`sudo /opt/commerce-ops-ui-releases/79dd58e9/redeploy-legacy.sh --execute`。默认不带参数仅 dry-run；此 dry-run 已通过。重新上线 React 使用同目录 `redeploy-react.sh --execute`，该完整流程已实测退出 0。旧版未在线切换演练，不宣称测得回退时长。
- 脚本只重新部署完整代码包，复用当前正式数据；不调用备份恢复。证据与当前绑定若发生变化，enable-writes 会拒绝，需重新验收，不可跳过。两包模式由独立产物清单校验，不能将既有写授权绑定误称为已额外绑定 UI 类型。
- 最终磁盘 96 GiB 总量、45 GiB 已用、52 GiB 可用；保留原有 2.5 GiB swap。临时资源清理未涉及其他业务。
- 验收边界：真实浏览器为本地合成数据，线上已登录业务交互由用户核验；未执行真实渠道写入。开发依赖 audit 有 10 项既有 moderate（同一 minimatch 开发链），生产依赖 audit 为 0；未顺带升级依赖。
- 本地操作证据 `/private/tmp/ui-split-tests/server-redeploy-final.log`、`server-cleanup-final.log`、`deployment-final-manifest.json`；服务器保留最终操作证据于发布证据目录的 `deployment-final/`，不改写已签发报告 bundle。
