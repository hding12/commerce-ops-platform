# 活动预算与目标：恢复既有只读能力

## 依据与边界

审查#17此前因官方正文403而保留。再次核对发现，已批准的 `plans/2026-10-08-ads-api-contract.md`、`plans/2026-10-08-ads-campaign-table.md` 和现有 `GET /api/ads/report` 已包含预算、目标ROAS、五项健康指标及读取时间。本轮恢复既有系统能力，不新增渠道接口、采集字段、配置历史或写权限；当前官方正文读取受阻的事实不变，不声称完成新API合同核验。

现有Application负责账号授权、日期校验、GET网关和失败快照回退。仅用户打开活动标题旁“预算与目标”时调用该入口，避免对每次分析加载附加平台查询。关窗、换账号/活动/日期取消请求并忽略迟到响应。返回账号、活动过滤条件、日期必须精确匹配；活动从列表按ID查找，禁止取首条或接受重复身份。

沿用Frontend Design Premium的任务就地展开和Data Visualization的时间口径分离：共享Modal显示日均预算、目标ROAS和配置读取时间；以分隔线将选定数据版本的实际ROAS独立呈现。日均预算不写成硬性日上限，当前目标不冒充历史目标，不自动判断达标或建议调整投放。健康指标折叠展示API原值，保留零和缺失，不自行换算百分比或评级。已有金额/ROAS格式和站点主题复用；无新增依赖。

## 本地验证

- 先写用例，新增模块未实现时失败；`campaign-reference-before.log`。实现后广告前端7文件77项通过，5.35秒，退出0，`campaign-reference-frontend.log`。
- 新测试覆盖原GET路径、按需加载、精确身份和日期、重复身份拒绝、数字字符串/空值/零值/未知币种、HTTP200中的error、重试空结果、取消与日期切换后旧响应隔离，以及固定分析版本不被配置读取改变。
- TypeScript、定向ESLint、Vite构建、`git diff --check`通过，退出0；对应 `campaign-reference-{typecheck,lint,build}.log`。本轮没有后端变更，不重复无关后台全量测试。
- Chrome连接重启后恢复。真实点击活动→预算与目标→展开健康指标：日均预算12.000 CLP、目标4,50×、实际3,60×；健康原值0与缺失横线不同。503错误、重试、无配置、stale完整快照提示均验证。关闭/返回/Escape后焦点恢复至“预算与目标”。
- 浏览器viewport覆盖本轮未生效，未据此声称手机验收；改用既有390 CSS px iframe容器，实际dialog的clientWidth=scrollWidth=350px，frame viewport=390px，操作与关闭回焦通过。容器旧标题中的Safari是历史测试文案，本轮实际为Chrome。
- 截图 `chrome-campaign-reference-desktop.png`、`chrome-campaign-reference-390.png`；全部证据在 `/private/tmp/ads-ux-audit-20261113/`。预览仅合成API响应和当前工作树源码，显式临时data/secrets根，未读真实凭证、正式业务数据，未部署、未修改广告投放、未启动子代理。

本轮源码：`AdsCampaignReference.tsx`、`adsCampaignReferenceApi.ts`、其测试及页面按需入口、两条折叠区域样式。此前广告优化和不相关运维改动保留。本地审查#17的读取体验已补齐；历史目标、预算编辑及自动诊断不在现有授权合同内。
