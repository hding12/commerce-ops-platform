# React 交互与视觉整理

目标：使用 impeccable 审查当前 React 页面，再按 ui-ux-pro-max 与 frontend-design 修复；遵守 `avoid unnecessary secondary labels and descriptions. let the layout do the explaining`。

基线：3b63e22c（历史部署记录79dd58e9，本轮未核验线上版本）；不改变API、角色、scope、CAS、幂等、审计、UNKNOWN或渠道业务合同。仅合成数据开发与浏览器验收。

## 设计约束
沿用原工作台暖灰背景、白色表面、青绿主色、系统字体、8px圆角。主标题约24px、区块标题18px、正文14–16px；间距8/16/24px。颜色用于选择、操作和状态，不以眉题、彩色顶线或重复卡片装饰层级。必要标签、单位、错误、操作后果、来源限定和未知状态必须保留；正常状态不常驻实现说明。

主导航恢复商品库、商品入库、渠道、销售、活动、广告。渠道辅助工具仅放在渠道内，旧深链接继续有效，角色及模块过滤保持。首页以六个工作入口取代说明性大卡片。页面先呈现任务和数据，再在操作位置提供必要提示。

## 审查与实施顺序
1. 已完成：根AGENTS加入用户原句，独立工作树基于当前主线。
2. App/WorkspaceNavigation/WorkspaceHome：六主导航、渠道二级导航、首页去重复；测试子路由高亮及角色过滤。
3. products-list/product-profile/intake与各商品子页：去重复身份和技术眉题；尺码测量区渐进呈现，保护用户输入；逐项评估后限定写集。
4. channel-management、发布、销售、营销等React功能：审查控件状态、冗余说明、任务层级及键盘可达；不把旧Jinja模板当React证据。
5. 真实浏览器：主导航、渠道工具、商品搜索/详情/编辑入口、刷新保持、空/加载/错误状态；补看窄屏。没有业务fixture的分支注明未验证，不以空页面证明复杂操作通过。
6. 定向测试随改动执行，集成时一次前端全量测试/typecheck/build；没有后端改动不重跑无关平台全量。最终审查补丁和写集，再合入；本轮不自动启动生产部署。

## 初步证据
- 浏览器 / 与 /products：十个主导航；首页重复英文眉题、身份、分组与功能说明；商品库总数重复。
- 浏览器 /products/calzas-rojas：页头与身份卡重复名称/状态/类型/版本；“受控 Revision”“可用操作由服务端权限与商品状态决定”常驻；4条测量记录默认展开长表单。
- 浏览器 /channel：页头与横幅重复接口查询策略说明；账号统计使用大量嵌套小卡片。
- React代码：ChannelManagementPages、AdsAnalyticsPage、PromotionsPage 等main缺id=main，跳转链接无目标。
- 合成环境分类服务未装配，404不计为生产缺陷；销售/营销使用只读空投影，未验证真实业务写入。

最终覆盖、修改与验证结果在验收时补充，不宣称有限审查能证明全站不存在其他问题。

## 审查登记
| 区域 | 已确认问题/判断 | 处置 |
|---|---|---|
| 首页/主导航 | 顶级入口混杂；说明和身份重复；站内链接外跳箭头 | 六主入口与渠道内工具；去重复 |
| 商品库 | 重复总数/眉题/详情入口；每卡技术元数据 | 精简卡片，保留搜索/分类/状态/首次入库排序 |
| 商品资料 | 同一身份两次展示；技术性正常状态提示 | 单一身份区，版本详情可查 |
| 尺码测量 | 默认展开整套编辑表单 | 摘要→编辑；取消/保存/结果未知回归 |
| 商品结构 | 无返回商品入口；两个同名区块；三次商品结构眉题 | 返回入口、区块区分、去重复 |
| 媒体/库存/包装/商品渠道 | 主内容跳转目标缺失；部分子页无返回商品入口 | 补齐可达性，保留业务状态 |
| 入库 | 英文眉题与标题重复 | 去装饰；复杂审核区折叠尚无充分浏览器证据不强改 |
| 渠道总览/账号 | 查询策略重复说明；统计嵌套小卡片 | 简短来源边界、紧凑统计 |
| 尺码表/文案/渠道库存 | 主内容目标缺失/多层眉题 | 补目标，保留写入后果和账号失败提示 |
| 成本 | 大渐变页头、边距和字号与全站不一致 | 统一容器/标题，保留估算不完整说明 |
| 销售 | 无账号仍等待同步；日期第二控件缺名称 | 区分无账号/失败/未同步，补日期标签 |
| 活动 | 无账号仍提示部分目录/选择账号；装饰badge | 按状态显示提示，去装饰 |
| 广告 | 无账号提示两次；checkbox受输入框规则影响 | 一次中性空态，复选框尺寸对齐 |
| 发布草稿/目标/结果/恢复 | 必要选择、版本冲突与UNKNOWN提示不属于冗余 | 保留；本轮不改渠道执行行为 |

未覆盖所有真实账号组合、长订单/大型SKU数据、设备和网络失败序列；不将“未发现”或既有单测视为全量浏览器证明。旧HTML模板审查曾误入范围，已退回重做；只采用React实际代码与本地浏览器证据。

## 全站复核（用户要求追加）

不得以商品页或空状态代表整站验收。以 App.tsx 的全部 31 个路由声明为清单，覆盖主要子视图、非空数据、键盘、弹窗、筛选/刷新与响应式；复杂写入用合成服务，不触碰生产。下表记录当前证据，后续逐项更新。

| 路由 | 代码审查 | 浏览器复核 |
|---|---|---|
| `/` | 已审查 | 六工作入口及主导航可用 |
| `/info` | 已审查 | 构建号与当前路由可读 |
| `/products` | 已审查 | 分类展开、筛选、详情与刷新保持（第一阶段证据复用） |
| `/products/:productKey/styles` | 已审查 | 返回入口、三结构区；合成结构维护服务缺失，错误态与尺码预览可见 |
| `/products/:productKey/sales-packaging` | 已审查 | 返回入口、空配置与禁用操作；未验证非空编辑 |
| `/products/:productKey/gallery` | 已审查 | 空素材、上传入口、诊断与返回；未验证素材写入 |
| `/products/:productKey/media/diagnostics` | 已审查 | 10项合成诊断及详情图跳转可用 |
| `/products/:productKey/hero` | 已审查 | 两个READY版本与绑定/缺图状态；未执行媒体写入 |
| `/products/:productKey/detail-media` | 已审查 | 四变体切换、诊断定位、返回商品可用 |
| `/products/:productKey/inventory` | 已审查 | 路由/错误反馈可见；合成库存服务未装配，非空盘点未验 |
| `/channel` | 已审查 | 4账号、紧凑统计、状态区分和详情跳转 |
| `/channel/accounts/:channelAccountKey` | 已审查 | 键盘标签实际移焦、计划列表和详情链接 |
| `/channel/listings/:channelAccountKey/:listingKey` | 已审查 | 本地身份/远端失败区分，UNKNOWN只读对账入口 |
| `/channel/size-grids` | 已审查 | 查询、详情、官方schema中文标签、返回上下文 |
| `/channel/size-grids/new` | 已审查 | 合成渠道复制→草稿→确认创建；新构建恢复结果显示测量名称、数值和单位 |
| `/channel/content` | 已审查 | 单条/批量编辑、折叠保留输入、预览失败保留输入；未执行渠道写入 |
| `/channel/costing` | 已审查 | 非空估算、展开来源、未知运费/过期标记；未验Admin规则写入 |
| `/channel/inventory` | 已审查 | Family/链接展开，0/未知/待处理区分，目标输入，UNKNOWN不可再次确认 |
| `/products/:productKey/channels` | 已审查 | 非空链接、本地/远端状态、SKU和包装事实 |
| `/channel/plans/:planId/recovery` | 已审查 | 不符合Paris恢复资格的阻断提示与只读重查；未验Paris完整恢复 |
| `/intake` | 已审查 | 描述/900×1000合成图校验；上传工具长等待导致CSRF过期，完整浏览器创建链路未通过 |
| `/intake/:sessionId` | 已审查 | 合成HTTP创建后，浏览器假模型分析、四步审核、缺图阻断与数量事实 |
| `/sales` | 已审查 | 非空配货、面单确认焦点/Tab循环/Escape回焦 |
| `/sales/orders` | 已审查 | 键盘切换、订单详情、中文状态；390px筛选布局 |
| `/sales/aftersales` | 已审查 | 刷新保持、部分退货1/2与资金/物流状态 |
| `/promotions` | 已审查 | 活动展开、选择/价格输入、失败保留输入、四视图；历史计划夹具格式缺失未验恢复成功 |
| `/ads` | 已审查 | 店铺→活动→商品、每日明细、16px复选框、异步标签实际回焦、同步弹窗、390px布局 |
| `/products/:productKey` | 已审查 | 身份简化、完整测量摘要、编辑取消与返回（第一阶段证据复用） |
| `/channel/plans/new` | 已审查 | 创建合成草稿、选主图、保存进入内容；类目路径服务夹具缺失，显示可重试错误 |
| `/channel/plans/:planId` | 已审查 | 非空结果与UNKNOWN只读保护、恢复入口 |
| `*` | 已审查 | 直接访问未知地址由HTTP层返回404 JSON，未进入React兜底页；记录为后续错误页改进 |


## 本轮验收记录（2026-11-08）

- 所有31个路由声明均已登记；浏览器访问业务路由，复杂状态按上述实际证据记录。完整审核范围不等于每种角色、异常、写入与设备组合全部通过。
- 全站统一六主入口、渠道工具二级入口、标题/间距；修复销售/广告/活动键盘标签与弹窗焦点，保留未知状态、影响范围、计量单位、来源及操作确认。
- 尺码表详情实际没有内嵌schema，已复用既有只读schema入口获取名称；未知字段保留ID。销售时间线同时保留主状态与子状态。
- Intake本地上传工具两次阻塞超过CSRF的30分钟有效期。合成时钟复现403 `csrf_expired`；新提示保留输入并说明刷新后手动重试，不改变安全合同、不自动重发、不推断此前不确定请求结果。HTTP合成创建200与假模型审核成功，不能替代完整浏览器上传创建验收。
- 验证结果：64个前端测试文件、666项测试通过（exit 0）；typecheck、build、stage-build与diff-check均exit 0。最终销售页截图：`/private/tmp/react-ux-sales-after.png`。
- 全量前端测试日志：`/private/tmp/react-ux-final-tests.log`；类型检查：`/private/tmp/react-ux-final-typecheck.log`；构建：`/private/tmp/react-ux-final-build.log`。合成测试显式使用临时data/secrets，服务使用`/private/tmp/ui-split-browser-*`临时根。
- 当前浏览器构建：`ee053396eebeb044`。未变更后端、依赖、认证、生产门禁、API或业务数据；本轮未部署、未推送远端。

### 尚未覆盖与后续项
上述夹具缺少的结构维护、库存盘点、包装编辑、Admin成本规则、Paris完整恢复与活动成功执行，不能标为浏览器通过。相关已有前端回归通过不代替这些实测。未知HTTP地址的404目前仍是JSON，应另做HTML错误页处理且不影响API错误合同。本轮不借UI整理扩展后端业务或生产写范围。

## 部署验收（2026-11-08）

用户明确要求部署后线上验收。本轮部署源码 `ede274938099e3154b39f5dea093d42595a95cad`，release `ede27493-react`，前端构建 `ee053396eebeb044`。生产业务数据未因 UI 发布修改，未做渠道写测试。

- 当前提交平台回归 `10935 passed, 2 skipped`，exit 0；两个跳过分别以独立导入隔离及真实 Caddy 代理检查补验，各 1 passed。实际测试 Python 3.12.11，完整日志与提交/命令/临时根/环境绑定在 `/private/tmp/react-ux-release-review/platform-attestation.json`。安全工具 49 项通过；源码扫描 98 项既有告警与基线逐项一致、无新增，不宣称扫描零告警。
- Linux 官方 builder 构建独立 React / legacy 包；两包后端逐文件核验一致，55 个前端文件与本地浏览器验收构建哈希一致。候选恢复数据 doctor 各 7 项通过，两个部署 dry-run 通过。
- 经既有 Admin backup/verify/restore 完成正式一致备份和新隔离根恢复：4,333 文件、1,682 blob / 947 revision 引用核验通过。备份 `ui-ux-ede27493` 保留在 `/var/backups/commerce-ops-ui-split/`，隔离恢复根不启动 Worker，验收后清理。
- 新旧包分别形成 13 维证据；React 报告 SHA256 `95b144108c36ad6d1c3635dfd94b7a5c1c87cd9ffee92ceea1f7ad3c6589c5e3`，legacy `bb4f1a4df27d0c6fab462f2653789756703f5d9ea95e82428fd9264f65f0a01a`，manifest `7f242a6fd4177677a2f5075c3b2a37b8d285628c6639c49bc156fa2c1bce1fcc`。目录 `/var/lib/commerce-ops-release-evidence/ede27493/{react,legacy}`。
- 构建时 umask 导致包目录仅构建账号可读，发布前已修正纯源码包权限并通过服务账号 CLI 冒烟。首轮重启因证据目录仅 root 可读而安全降级只读；已设为 root:commerce-ops、目录750/文件640（与上一版一致），停止服务后经原有 enable-writes 重新授权，重启复验 `write_enabled`。没有修改凭证权限或绕过写门禁。
- 最终 `deploy status` 为 `ede27493-react`；web/worker/caddy 三服务运行，`deploy doctor` 10 项通过，schema 53/53，无 pending journal；安装包及前端哈希校验通过。未登录的七个主要入口均返回预期401；线上登录交互按用户约定由用户验收，不把401冒称页面业务通过。
- 独立旧 UI 完整包：`/opt/commerce-ops-ui-releases/ede27493/legacy`。回退使用 `sudo /opt/commerce-ops-ui-releases/ede27493/redeploy-legacy.sh --execute`，默认不带参数只做 dry-run；重新部署并校验授权，不恢复业务数据。
- 本地发布过程证据 `/private/tmp/react-ux-deploy-ede27493/`（`deploy.log`保留首轮只读失败，`authorization-retry.log`和`postflight.log`为修复后证据）。开发测试仅使用临时合成数据；部署备份恢复限既有管理员入口，未读取凭证正文或复制正式数据到本地。
