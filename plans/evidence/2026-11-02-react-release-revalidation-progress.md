# React 发布重验进度（2026-11-02，未切换生产）

本记录只说明已执行项，不是最终13维通过报告。用户已批准发布重验口径方案；仍须完成全部检查，不得仅据本进度记录生成全部 passed 或执行生产切换。

## 备份与恢复

经既有 Admin CLI 执行 `backup create`、独立 `backup verify`，并向服务器权限受限的两个新空根分别执行 `restore`，全部退出0。未启动隔离根 Worker，未连接渠道，未将正式业务数据带到开发机或测试夹具。

- 备份 ID：`pre-react-86ce2746-20261102`。
- 两次恢复均核验4212文件、4864887719字节、1603媒体引用及933 Revision引用。
- manifest SHA256：`cc55ffbf0d2b71ec856d81597e14f360f83a76d1e8a8bb237958b7bb3e862ffc`。
- verify report SHA256：`bd66c8937e4c16a109dec0e175346045f5250ba7cd7c7ca0290f9de54a3c32a0`。
- 两次restore report SHA256相同：`064e24fa2398558d5fdff0e043f2f2cb7d7da010ef9e23322349499440dd708c`。
- 保留实际旧release代码副本（含历史热修复），未复制环境凭证或运行态。尚未演练真实回切，不宣称回滚全链路已通过。
- 恢复后服务器剩余15GiB；原系统状态为write_enabled，schema53/53，四项检查正常，无pending journal。未执行deploy update、服务重启或enable-writes。

## 回归发现及修复

第一次平台全量回归：10565 passed、313 failed、39 errors、2 skipped，退出1，日志 `/private/tmp/react-release-regression-20261102/logs/pytest.log`。这些失败不得豁免；最终以修复后的集成回归为准。

两项实际源码问题：迁移目标校验器的精确表清单缺少已注册47–53版本表；售后查询未将当前时间传给物流摘要查询。前者补齐清单且保持未知表拒绝、业务表非空拒绝，348项迁移定向测试通过；后者22项售后测试通过。

其余已定位问题主要为旧测试依赖与合同漂移：历史迁移用例误认最新版本、媒体服务新增依赖、正式事实新增字段、Paris v2 payload、前端模块拆分和任务恢复，以及React合成夹具污染全局静态资源路径。更新测试时保留权限、UNKNOWN、重复提交、字段白名单和真实行为断言，不修改生产逻辑迁就测试。

根代理负责的四个遗留前端文件已106 passed，日志 `/private/tmp/release-js-harness-tests/logs/root-final2.log`；新payload及尺码用例29 passed；React夹具污染与prompt用例按同进程次序48 passed。剩余测试夹具修复及最终全量回归仍在进行，未宣称完成。

测试均使用任务临时DATA/SECRETS根；后续测试关闭pytest缓存并使用任务basetemp。首次全量运行未另设pytest缓存，工作树缓存预先已存在，未删除或将其作为交付物。没有读取凭证正文或绕过Application修改正式业务数据；生产操作仅限本节授权的管理员备份、恢复和只读检查。

## 第二轮回归与发布范围核验

- 平台回归主批排除仍在修复的三个前端夹具文件，其余全部运行：10881 passed、2 skipped、2 warnings，退出0，890.05秒；日志 `/private/tmp/react-release-regression-20261102/second/platform.log`。三个排除文件不是豁免，待独立补齐。两项跳过已补跑：库存模块导入隔离1 passed；Caddy真实机器代理1 passed（日志分别为 `/private/tmp/react-release-gate-20261102/import-purity.log`、`caddy-proxy.log`）。
- Caddy使用线上同版本2.6.2的官方mac arm64归档，按官方SHA512清单验证后仅解压至任务临时目录；未升级线上或本机系统安装。来源：[官方发布](https://github.com/caddyserver/caddy/releases/tag/v2.6.2)。首次误以SHA256核验导致拒绝解压，改按官方128位十六进制SHA512核验通过后才执行。测试仅用合成账号和回环端口，退出0。
- 本轮重新执行安全扫描49 tests，退出0，日志 `/private/tmp/react-release-gate-20261102/security.log`。
- 已安装平台源码/JS/模板/CSS只读哈希与候选比较：526文件相同，8文件变化，3新增，无删除。新增仅React预览入口/模板与静态manifest解析；全部旧版JS和模板逐字节一致。变化为Mercado组合唯一性、属性建议/拒绝建议投影、商品恢复校验问题投影、商品详情JSON、Web组合根，以及本轮迁移表清单/售后时间参数两处修复。明细 `/private/tmp/react-release-gate-20261102/source-differences.json`；不凭旧source_commit标签推断文件未变。
- 生产只读 `system doctor --json`：退出0，7项检查、0错误/警告；完整性/外键正常、schema53/53、无pending journal，锁文件未占用。隔离恢复A同命令退出0，7项检查正常；未启动Web/Worker或写业务数据。
- Chrome再次使用当前后端源码、同日已验证生产模式React构建及合成fixture：商品资料加载正常，打开编辑器后名称/正式描述值正确且与内部原始描述分离；取消后刷新，Revision和原始描述一致。本轮是只读/取消链路，不宣称执行保存；同日D04-D14写入/刷新证据按未变源码范围复用。临时浏览器标签及fixture服务已关闭。
- 用户已明确批准 `plans/2026-11-02-react-release-revalidation.md` 的本次重验口径；未因此豁免剩余测试、绑定或回滚验证。

## 回归收口

暂缓的三个文件在集成工作树补跑38 passed，退出0，日志 `/private/tmp/react-release-regression-20261102/second/late-frontend.log`。结合主批10881项及两项补跑，平台唯一用例共10921项全部通过；两条依赖弃用警告保留，无遗留失败或跳过。新增两项迁移目标反例使总数比首轮多2。

已安装跨包源码核对：product-core81、product-ingest5、Mercado42、Paris37个Python文件与候选完全相同；Paris两个热修复文件不在旧wheel RECORD中，额外直接核验其实际安装文件后确认相同。product-core-app不是该生产release依赖，未安装。没有依赖声明/锁文件变更；本轮跨包桥接与公共面用例包含在平台回归中，未重复未变包全量测试。

仓库边界扫描器本身49项测试通过，但实际 `git_boundary check` 返回98个内容候选，正在逐项审查来源；未将此扫描结果记为通过，也未放宽扫描器。无新增禁止路径文件。

98项边界候选经逐行来源审查并由主代理独立核对与HEAD内容一致：93项为合成测试凭证/安全断言、2项为文档中的合成XSS输入、3项为Paris平台状态变量`token`的pending类枚举。未发现真实凭据；本次补丁未引入或改变这些候选。扫描器原退出1如实保留，最终Git边界结论采用扫描+逐项人工复核，不改忽略规则；复核明细 `/private/tmp/release-evidence-map/git-boundary-review.json`。全部23个tracked修改及两份新文档均在本次验收范围；未提交运行态、日志、缓存或备份。
