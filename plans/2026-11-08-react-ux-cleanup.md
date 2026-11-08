# React 交互与视觉整理

目标：使用 impeccable 审查当前 React 页面，再按 ui-ux-pro-max 与 frontend-design 修复；遵守 `avoid unnecessary secondary labels and descriptions. let the layout do the explaining`。

基线：3b63e22c（线上代码79dd58e9）；不改变API、角色、scope、CAS、幂等、审计、UNKNOWN或渠道业务合同。仅合成数据开发与浏览器验收。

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

## 审查登记（本轮有限覆盖）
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
| `/` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/info` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/styles` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/sales-packaging` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/gallery` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/media/diagnostics` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/hero` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/detail-media` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/inventory` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/accounts/:channelAccountKey` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/listings/:channelAccountKey/:listingKey` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/size-grids` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/size-grids/new` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/content` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/costing` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/inventory` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey/channels` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/plans/:planId/recovery` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/intake` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/intake/:sessionId` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/sales` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/sales/orders` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/sales/aftersales` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/promotions` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/ads` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/products/:productKey` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/plans/new` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `/channel/plans/:planId` | 已读相关 React；问题登记中 | 待本阶段复核 |
| `*` | 已读相关 React；问题登记中 | 待本阶段复核 |
