# React 迁移交互验收批次（2026-10-28）

依据：[React 交互验收手册](../2026-10-20-react-interaction-acceptance.md)。本文件记录点级执行证据与计时；不改手册用例定义，也不替代尚待核对的全局计数。

## 计时与环境

- 普通点计时从进入该点的浏览器交互开始，到最后一次可见状态/刷新核对完成；合成数据准备、构建和跨点分析单列。涉及缺陷的 M09、M14、G05、G06、D03 将修复与复验计入该点，并单列测试证据。
- 浏览器使用真实 Codex 内置浏览器，目标均为本机临时服务和合成商品/素材。没有打开用户现有的 `127.0.0.1:8797` 标签，没有读取或修改生产数据、凭证，也没有调用真实渠道。
- 本批优化为共享构建产物、按用例准备独立可重置 fixture，并在一个点内连续做主路径与必要反例；只有一个点发现缺陷后才为该点加回归修复闭环。
- 一次性环境准备为 6分06秒（09:52:49–09:58:55 UTC），包括恢复本地锁定依赖、临时服务准备及构建重试；不计入以下单点计时。首次缺少 Vite 依赖时构建退出 127；`npm ci --ignore-scripts --prefer-offline --no-audit --no-fund` 成功，随后构建通过。D07 合成夹具准备另用 6分20秒（15:14:37–15:20:57 UTC），D09 合成夹具准备另用 2分27秒（15:32:51–15:35:18 UTC），D10 夹具与用例准备另用 1分52秒（15:43:34–15:45:26 UTC），D11 夹具准备另用 1分24秒（15:50:14–15:51:38 UTC），D12 媒体夹具准备另用 1分45秒（15:54:58–15:56:43 UTC），D13 渠道历史夹具准备另用 1分24秒（16:00:16–16:01:40 UTC），D14 发布归属夹具准备另用 1分08秒（16:05:08–16:06:16 UTC），D15 双标签冲突夹具准备另用 1分16秒（16:09:15–16:10:31 UTC），D16 临时预览与合成 API 夹具准备另用 35秒（16:17:32–16:18:07 UTC）；D17 合成运行态、主图及预览装配准备另用 9分34秒（16:36:40–16:46:14 UTC），包含夹具类型映射与管理服务路由重配；D18 核对说明与保存响应丢失夹具准备另用 4分21秒（16:54:42–16:59:03 UTC），D19 临时类目运行态、预览装配与回归用例准备另用 7分53秒（17:00:53–17:08:46 UTC），D20 合成夹具、React 静态资源与故障注入准备另用 7分24秒（17:21:48–17:29:12 UTC，含误开旧版商品页后清空并重建纯合成根）；D21 合成多款式类型、Application 装配和 React 静态资源准备另用 8分31秒（17:41:16–17:49:47 UTC）；D22 合成运行态、确定性建议服务与 React 静态资源准备另用 6分50秒（18:04:06–18:10:56 UTC）；D23 合成商品、READY 主图、库存引用、Application 运行态与 React 构建准备另用 6分04秒（02:54:02–03:00:06 UTC）；D24 合成运行态、READY 主图和 React 资源准备另用 6分08秒（03:16:43–03:22:51 UTC），含 React 构建、测试用户/数据播种及恢复服务启动；D25 双窗口测量并发夹具与临时 React/Application 预览准备另用 2分38秒（03:31:39–03:34:17 UTC）；D26 合成测量、历史 SKU 归档及 React 预览准备另用 10分32秒（03:47:03–03:57:35 UTC，含 React build/stage-build 与 fixture 启动修正）；D27–D28 合成运行态、故障注入、React build/stage-build 和服务启动准备另用 8分01秒（04:05:27–04:13:28 UTC）；D28 原始描述基线及第二窗口准备另用 1分32秒（04:17:41–04:19:13 UTC）；D29–D30 合成运行态、图库与两份上传文件、React 构建及服务启动准备另用 5分00秒（04:35:17–04:40:17 UTC），D30 上传合同与控件确认另用 1分41秒（04:43:55–04:45:36 UTC）；D31 多渠道详情临时合成 API、React 静态资源与页面组准备另用 10分38秒（05:29:45–05:40:23 UTC）；D32 临时商品库与图库读取失败注入、React build/stage-build 和页面准备另用 11分58秒（05:55:22–06:07:20 UTC；默认 fixture 商品均无缩略图，故仅在临时目录响应为 Calzas 叠加合成 hash 并将其图库 GET 固定为 503，Zapatilla 仍保留无图）；D33 合成已归档来源、临时 merged_target 响应与页面准备另用 7分37秒（06:09:17–06:16:54 UTC，复用现成 React 构建）；D34 临时 Application 包装历史记录、React 静态资源及独立 uv 缓存/环境准备另用 9分04秒（06:19:05–06:28:09 UTC）；M13 合成媒体、复用 React 静态资源及独立 uv 临时环境准备另用 8分43秒（06:34:21–06:43:04 UTC）；G19 本地静态资源镜像准备另用 6分36秒（07:11:59–07:18:35 UTC，首次资源目录不匹配后重布）；M13 第五次复验的临时 ASGI fixture、uv 环境与合成媒体重建另用 12分04秒（07:27:02–07:39:06 UTC）；G21 合成商品、临时 Application/库存页面与 React 预览准备另用 7分22秒（07:54:23–08:01:45 UTC）；G22 缺失资源首轮探测与静态资源恢复另计 1分06秒（08:18:38–08:19:44 UTC）；G22 一次性 503 探测未稳定触发错误页、转为持续故障注入与受控重载服务准备另用 3分31秒（08:32:38–08:36:09 UTC）；均单列不摊入点级计时。
- 本批现记录 125 次点级执行（含重复核验、M13 五次未完成尝试及 G06、D03 未闭合验证、G12 修复复验闭环、G21 修复闭环与 G22 重复复验、P63 初验与修复复验、P64 初验与修复闭环、P65 初验与修复闭环、P66 首轮接口夹具异常与闭环验收、P67 首轮属性控件缺陷与修复闭环、P68 SKU 组合重复缺陷与修复闭环、P69 属性辅助结果与锁定值验收闭环、P70 首轮未通过后修复复验通过、P71 发布内尺码入口及媒体条件未通过、P72 首轮未通过、修复复验通过、P73 混合任务列表入口缺失未通过及修复复验通过、P74 S14 恢复草稿入口首验未通过及修复复验部分验证、D16 旧锚点导航复验通过、D17 首验因无合成归档项未完成、复验被维护只读阻断），完整通过时间合计 37小时46分31秒；未完成/部分验证合计 1小时51分41秒，其中 M13 为 1小时03分40秒，另含 G05 初验1分59秒、G06 初验3分54秒、G14 前两次部分验证2分46秒及 P72 首轮24秒、P73 首轮18秒及 P74 本轮两次部分验证合计7分17秒（首轮1分12秒）、D17 本轮1分31秒；D22 累计12小时15分44秒（首轮8小时38分10秒、补验3小时37分34秒），D30累计14小时52分59秒（首轮44分09秒、续验13小时12分02秒、补验56分48秒），跨轮墙钟受自动化等待影响，不能代表应用耗时；D25 首轮部分验证用时9分13秒、修复闭环通过26分18秒（累计35分31秒）；D30 三段累计14小时52分59秒，文件选择自动化等待约13小时47分（包括本轮约50分钟），不代表应用处理耗时；首轮 Gallery HTTP 403 原因未确认；本轮刷新核对后确认有效合成图片成功进入图库并用于固定组合主图，另选详情图，返回组成步骤后包装仍未保存。G19 补验通过 42秒；G01 补验通过 29秒；G03 补验通过 16秒；G02 通过 5分47秒；G07 通过 1分14秒；G18 通过 18秒；G14 首次部分验证 27秒、补验部分验证 2分19秒、夹具补齐后通过 36秒；D03 首轮部分验证6分51秒、修复复验通过10分53秒（点级累计17分44秒，另有合成夹具准备6分46秒）；D06 首轮部分验证2分42秒、缺测提示修复复验8分11秒（点级累计10分53秒，修复闭环环境准备无法可靠拆分）；D33 首轮部分验证2分11秒、合并来源只读修复复验8分45秒（点级累计10分56秒，修复闭环准备时长无法可靠拆分）；G15 通过 1分11秒；G05 首轮未通过 1分59秒、修复复验通过 1分14秒；G06 初验部分验证 3分54秒、修复复验通过 5分37秒；G20 首轮部分验证1分30秒、修复闭环通过7分04秒（累计8分34秒；闭环含修复、测试、构建、合成夹具和真实浏览器复验，准备时长无法可靠拆分）；G21 闭环通过 38分39秒（首轮16分25秒，修复与复验22分14秒）；G22 通过 2分02秒（运行时脚本 503 错误边界、人工重载恢复与写入锁定）；G12 200%修复复验通过，续验23分44秒、点级累计35分25秒；总点级计时 39小时38分12秒。M01–M03、M06 已在此前正式台账 102/288 中；G21 先将正式基线更新为 103/288；本次 Codex 严格审核 42 个候选并全部采纳，基线更新为 145/288；随后 G19 补验通过，正式基线更新为 146/288；G01 补验后为 147/288，G03 补验后为 148/288；G02、G07、G18 后续更新至 149/288、150/288、151/288；G15、G05、G06 修复复验后续更新至 152/288、153/288、154/288；G14 补齐标准场景并复验通过后更新至 155/288；D03 保存状态修复复验通过后更新至 156/288；D06 缺测提示修复复验通过后更新至 157/288；D33 合并来源只读修复复验通过后更新至 158/288；G20 错误页与返回导航修复复验通过后更新至 159/288。相对原正式基线 102/288 的新增完整候选为 G04、G08、G09、G10、G11、G13、G16、G22、D04、D05、D07、D08、D09、D10、D11、D12、D13、D14、D15、D16、D17、D18、D19、D20、D21、D23、D24、D26、D27、D28、D29、D31、D32、D34、M09、M10、M11、M12、M14、M15、M16、M17 共 42 点；Codex 审核通过 42 点；42 点累计实测操作时间合计 3小时58分03秒。G19 为单独补验点，累计用时 42 秒；G01 为后续独立补验点，用时 29 秒；G05 首轮未通过 1分59秒、修复复验通过 1分14秒；G06 初验部分验证 3分54秒、修复复验通过 5分37秒；G03 补验用时 16 秒。G04 计时 4分57秒；G08 2分40秒；G09 14分28秒（含源码定位、失败复现、修复、定向测试、类型检查、构建和真实浏览器核验）；G10 27分40秒（含长 ID 布局缺陷复现、CSS 修复、真实浏览器复验、定向测试、类型检查和构建）；G11 3分50秒（真实浏览器键盘打开弹层、检查焦点循环/可见性/关闭恢复，并运行媒体定向测试）；G12 真实200%修复复验通过，点级累计35分25秒；G13 1分34秒（真实浏览器展开执行诊断、核对错误代码/时间/任务引用和敏感信息排除，并运行定向测试）；G16 通过 1分41秒（同角色 Viewer 刷新/筛选恢复；补验无权限直达被安全门禁拒绝）；D03 首轮部分验证6分51秒、修复复验10分53秒（点级累计17分44秒）；D04 1分32秒（原始描述保存、刷新、正式描述复核）；D05 3分44秒（新增尺码记录并刷新复核）；D06 首轮部分验证2分42秒、修复复验8分11秒（点级累计10分53秒）；D07 5分23秒（重复身份/重复尺码反馈、新增变体、批量尺码预览和刷新核验）；D08 1分49秒（取消预览后验证在线刊登保护拒绝）；D09 4分53秒（归档后从历史列表及新标签刷新核对商品与渠道关联保留）；D10 2分54秒（创建三件装并新标签重开核对单 SKU 共享）；D11 1分30秒（新建跨颜色/尺码固定组合并核对全部组件）；D12 1分13秒（区分单件素材与整套媒体、保存并重开核对）；D13 1分21秒（编辑并停用后确认历史发布版本组成不变）；D14 28秒（交叉核对账号、包装版本和未知归属）；D15 1分52秒（双标签版本冲突、错误反馈与输入保留）；D16 9分58秒（旧尺码锚点改路由、未迁移渠道锚点安全回落、浏览器返回；含回归修复与复验）；D17 5分26秒（归档→停售→明确恢复销售、刷新核对及无渠道写审计）；D18 1分50秒（取消核对说明、已提交响应丢失、同幂等键恢复及新标签复核）；D19 9分03秒（三级父级选项过滤、循环防护说明、取消后保存、树与归类选项刷新；含缺陷复现、回归测试、类型检查、构建和真实浏览器复验）；D20 9分35秒（未知分类响应后折叠提示、锁定新写入、原幂等请求重放及刷新范围核对；含界面修复、定向测试、类型检查、构建和浏览器复验）；D21 11分49秒（取消无写入、同名与必填错误定位、创建合法款式并刷新核验；含 IAB 确认弹窗故障排查与 Chrome 临时标签复验）；D23 13分04秒（逐 SKU 预览、同幂等键恢复、READY 主图覆盖拒绝、库存非零归档拒绝及刷新持久化；含缺陷修复、定向测试、类型检查、构建和真实浏览器复验）；D24 5分15秒（响应中断、离开并重开、同请求幂等恢复及刷新核对）；D25 首轮部分验证9分13秒、修复闭环通过26分18秒（累计35分31秒；逐字段冲突核对、独立变更合并、确认返回与刷新后双窗一致）；D26 2分02秒（历史测量只读、复制到活动 SKU、编辑并刷新确认归属）；D27 4分13秒（取消确认零写入；模拟 Application 已提交后浏览器收到 502，刷新恢复并以同一幂等键/正文哈希重试，单记录不重复且恢复后可编辑）；D28 3分49秒（双窗口旧 Revision 冲突、输入/理由保留、获取最新版本后复核保存并双窗刷新）；D29 3分38秒（固定组合完整保存、刷新核验）；D30 首轮44分09秒、续验13小时12分02秒（上传自动化等待不可计为应用耗时，未确认有效文件进入图库，保持部分验证）；D31 14分59秒（多渠道摘要切换、关闭重开、详情身份与延迟跨卡片响应隔离）；D32 1分57秒（图片失败手动重试、查看商品与无图商品入口）；D33 首轮部分验证2分11秒、修复复验8分45秒（点级累计10分56秒；合并来源保持历史只读并能打开目标商品）；D34 2分42秒（同规格包装编辑、件数固定说明、当前 v4 与历史发布 v1 区分、停用/恢复及刷新持久化）；M09 8分08秒（含缺陷修复、定向测试与构建）；M10 19分22秒；M14 两段实际操作合计 13分03秒（前段 7分22秒、续验 5分41秒，不含两段间隔）。M13 五次未完成尝试累计 1小时03分40秒：历史两次分别 27分53秒、2分03秒；本轮第三次 15分25秒、第四次 4分28秒、第五次 13分51秒。没有尝试绕过浏览器 URL 安全策略；扩展权限未更改，原生选择器均未选中文件，服务端无上传请求。M02 的浏览器等待异常为 57分47秒；上述等待均不归因于应用响应速度。全批日历跨度为 2026-10-28 09:52:49–2026-10-30 22:47:47 UTC；本轮 D06 修复闭环环境准备无法从修复与验证中可靠拆分，已完整计入本轮8分11秒；D33 修复闭环准备同样无法可靠拆分，已完整计入本轮8分45秒；D30续验异常文件选择工具等待约12小时57分，按点级墙钟计时保留在 D30 续验中，单独标记为工具等待，不当作应用处理时长；其他夹具准备时间不摊入单点计时. P60（P3）通过，点级3分55秒；fixture 校正单列不计。P61（S03 多主图版本随销售包装切换）通过，点级2分41秒，fixture准备单列不计；P62（Paris 家族候选与更换家族）复跑通过2分31秒，首轮中断1次无可靠结束时刻，单列不计时；点级执行累计94次。

## 点级记录

| ID | 结果 | UTC 计时 | 用时 | 源码依据 | 浏览器操作与证据 |
|---|---|---|---:|---|---|
| M15 | 通过 | 09:58:55–10:00:35 | 1分40秒 | 基线 `ProductMediaPage.tsx` SHA-256 `91eab6c7bb0c3b9c1919f60599dbc4983b4a8760e917a8d2a2a60ffb5773e553` | 创建并重命名命名草稿；两活动变体均未绑定时 READY 按钮禁用且分别说明阻断原因；逐个绑定后计数达到 2/2 并允许 READY；READY 后编辑动作不可见；刷新后状态和两条绑定保留。合成动作日志仅有创建、重命名、两次绑定及提升。 |
| M16 | 通过 | 10:01:44–10:03:29 | 1分45秒 | 同上 | 取消草稿删除确认后草稿仍在且没有删除动作；再次确认后目标草稿删除，既有 READY 保留。归档 READY 后显示只读且说明保留历史/素材；刷新后仍归档、两条绑定和两个素材均保留。 |
| M12 | 通过 | 10:04:25–10:06:02 | 1分37秒 | 同上 | 对目标草稿变体绑定素材、移除、重新绑定；缺图与 1/2、2/2 状态随之准确变化；刷新并重新选择草稿仍为 2/2，另一既有 READY 的两条绑定未变。 |
| M11 | 通过 | 10:06:55–10:08:42 | 1分47秒 | 同上 | 从指定 READY 创建独立克隆草稿；原 READY 及另一 READY 未变化；克隆草稿有两条绑定、可编辑并在刷新后保留。页面明确 READY 不代表业务默认主图。 |
| M14 | 通过（分段闭环） | 初次 10:10:34–10:11:25；路由复验 10:17:00–10:17:56；媒体修复续验 11:44:53–11:50:34 | 前段闭环 7分22秒；续验 5分41秒；两段操作合计 13分03秒（不含间隔） | 最终 `ProductMediaPage.tsx` SHA-256 `1ebce1a4a49bdfebd0fa1594a9dac1ff2be5cd77f1778e508d66359ffb1536fe` | 首次真实浏览器发现 Blue M 缺失详情图诊断跳转后错误选中 Red S。修复后从诊断进入详情图，`variant_id=variant-blue-m` 选中 Blue M。合成 READY 主图保留失效引用；上传合成有效 PNG 并替换 Blue M 缺图后，Revision 2 的详情绑定持久化，诊断由 2 项降为 1 项且只保留 READY 主图失效提示。点击“重新检查”及整页刷新后仍为 1 项，未把图片预览成功当成主图引用完整。服务端仅收到一次 `replace_at`，带幂等键。 |
| M01 | 通过 | 10:19:04–10:20:44 | 1分40秒 | 同 M14 最终源码 | 素材库显示 3 张、已使用 1、未使用 2；筛选“仅未使用”后仅见两张未使用素材；放大 `synthetic-blue.png` 时预览文件名、图片和哈希一致；关闭后筛选条件和原位置保留，焦点回到触发预览的按钮。 |
| M02 | 通过（夹具修正后刷新确认） | 10:27:37–11:25:24 | 57分47秒 | M14 最终源码 | 正式计时前先修正临时预览 shell 缺少 basename 的路由设置。选择合成 `upload-m02.png` 后页面显示上传进度。合成服务只收到 1 次 POST，带幂等键；素材已写入一次。首次上传后的 GET 因夹具把私有 bytes 放入 JSON 而失败；只修复临时夹具的序列化并恢复同一条合成素材，没有重发上传。随后页面刷新显示 1 张 `upload-m02.png`，服务端状态为 1 项、1 次 POST。该点时间包含一次 3,352 秒浏览器工具等待及夹具故障恢复，异常时间单列，不归因于应用响应速度。 |
| M03 | 通过 | 11:25:53–11:27:08 | 1分15秒 | M14 最终源码 | 通过多文件选择同时提交合成 `unsupported.gif` 与 `good-m03.png`。界面按文件名说明 GIF 不受支持，随后继续上传 PNG 并成功；刷新后素材仍在。夹具只收到 `good-m03.png` 的 1 次带幂等键 POST，GIF 未发送，失败文件没有阻断有效文件。 |
| M17 | 通过 | 11:34:24–11:40:14 | 5分50秒 | M14 最终源码；本地临时构建 | 在 A/B/A 重复素材详情图列表中用按钮将首项下移，顺序变为 B/A/A；替换第二项后为 B/D/A，原素材 A 的另一位置仍在。移除第三项时先取消，服务端动作数不变且列表不变；再次确认后仅该位置解绑。刷新后顺序仍为 B/D，图库仍保留素材 A，接口动作仅为一次移动、一次替换、一次指定位置解绑，均带幂等键。 |
| M09 | 通过（发现并修复反馈缺陷） | 12:02:10–12:10:18 | 8分08秒 | `ProductMediaPage.tsx`、`ProductMediaPage.test.tsx` | 先在合成服务注入一次 409 Revision 冲突，浏览器未显示错误且状态卡在“正在保存”。新增回归测试复现；修复后真实拖拽 A/B/C→B/C/A，再将 A 拖回首位，等待保存反馈并刷新仍为 A/B/C。服务端记录一次拒绝、两次成功，均带幂等键；未触发放大或移除。 |
| M10 | 通过 | 12:38:46–12:58:08 | 19分22秒 | M14/M09 当前构建；合成服务 | 应用确认框说明仅覆盖当前款式 2 个活动变体，其他款式不受影响。先取消，服务端没有写入；再确认后，同款式第二变体与来源顺序一致，另一款式仍保留原图。刷新后再次核验成立；仅一次 `apply_source_to_all` 写入，带幂等键。 |
| G09 | 通过（本批补证，待正式台账采纳） | 13:12:35–13:27:03 | 14分28秒 | `ProductMediaPage.tsx`、`productMedia.css`、`ProductMediaPage.test.tsx` | 合成商品保持新草稿名称为空并提交。输入具有 `required`、`aria-invalid=true`、`aria-describedby` 指向说明和字段错误；焦点转到输入框，页级 `role=alert` 与字段具体错误同时可见；服务端 Revision 仍为 rev-1、动作和上传均为0。真实浏览器截图已在本轮记录。 |
| G04 | 通过（本批修复补验，待正式台账采纳） | 13:30:45–13:35:42 | 4分57秒 | `ProductMediaPage.tsx`、`productMedia.css`、`ProductMediaPage.test.tsx` | 两次素材索引 GET 为 200、503；刷新失败后仍显示 Revision 1、2 张旧素材及原“最近成功读取时间”，并显示页级失败提示。fixture 回读 GET 计数2、动作0、上传0，未清空为零值。第一次浏览器尝试的失败注入误配在 fixture POST 路径，未触发写入；修正为 GET 后从干净状态复验。 |
| G08 | 通过（本批修复补验，待正式台账采纳） | 13:36:51–13:39:31 | 2分40秒 | `ProductMediaPage.tsx`、`ProductMediaPage.test.tsx`、后端 `gate.py` 原因合同 | 合成 `403 forbidden` / `csrf_missing` 后显示刷新并重新校验指引与“本次请求未自动重发”；详情图 A/B/C 顺序、Revision 1 保持，旧“正在保存”状态清除。fixture 只记录一次拒绝 move POST，原有数据无变更、无重试；普通权限拒绝仍保留其既有文案。 |
| G10 | 通过（布局缺陷修复补验，待正式台账采纳） | 13:45:37–14:13:17 | 27分40秒 | `commerce-ops/frontend/src/features/product-profile/productProfile.css` | 1280×720 真实浏览器合成商品页复现长商品 ID 撑宽页头：修复前 `document.scrollWidth=1744`；加入页头子项 `min-width:0`、标题与 eyebrow `overflow-wrap:anywhere` 后，`scrollWidth=1280`、页头边界 x=114–1166、revision 右边界 x=1166。215 字符标题、192 字符商品 ID 与合成 revision ID 均完整可见并换行；截图目视无横向溢出。合成 fixture 仅 GET，非 GET 返回 405。`npm test -- src/features/product-profile/ProductProfilePage.test.tsx`：7/7 通过；`npm run typecheck` 退出码 0；`npm run build`：230 modules、退出码 0。 |
| G11 | 通过（键盘路径） | 14:17:29–14:21:19 | 3分50秒 | `ProductMediaPage.tsx` 已有确认弹层焦点管理，无源码改动 | 合成双变体媒体页仅用 Tab/Shift+Tab/Enter/Escape 操作：Tab 到触发按钮，焦点描边可见；Enter 打开弹层并聚焦“取消”；Tab/Shift+Tab 可达两个选项，边界处循环；Enter 取消和 Escape 各关闭一次，焦点均回到原触发按钮。按钮焦点计算样式为 3px outline。没有提交确认写入；合成服务仅允许 GET，非 GET 返回 405。`npm test -- src/features/product-media/ProductMediaPage.test.tsx`：19/19 通过，退出码 0。 |
| G12 | 通过（真实 Chrome 缩放控件确认 200%；长标题修复后完整换行） | 首轮 2026-10-29 14:25:42–14:30:06；窄视口补验 18:14:23–18:14:59；Chrome续验 11:36:01–11:37:19；桌面续验 2026-10-29 16:24:07–16:29:30；修复复验 2026-10-30 06:22:17–06:46:01 UTC | 点级累计35分25秒（本次23分44秒） | `ProductsListPage.tsx`、`productsList.css`；本次修复长标题的换行规则 | 200% 时 React 合成商品库显示 5 件商品，Chrome AX 控件显示缩放比例 200%，页面 `innerWidth=735`。258 字符标题应用 `overflow-wrap:anywhere` 后，标题实际排为15行，`h2.scrollWidth=clientWidth=238`，目视截图确认无卡片横向溢出；此前 192 字符商品 key 可换行。`npm test -- src/features/products-list/ProductsListPage.test.tsx`：10/10；Vite build 230 modules，均退出码0。临时服务端口8952已停止，合成运行态、UV缓存和测试 data/secrets 根已清理。恢复缩放时测试标签快捷键将视口从200%复位为100%；随后 Chrome 切回用户窗口，原生菜单恢复110%被中断，其他用户标签未操作，缩放偏好是否跨本机端口共享未知。|
| G13 | 通过（合成诊断） | 14:32:14–14:33:48 | 1分34秒 | `ChannelPlanResultPage.tsx`，无源码改动 | 合成失败计划页面展开“执行诊断与最近尝试”，显示 `http_400`、HTTP 400、原因代码 `synthetic_remote_rejected`、合成安全校验说明、相关字段、时间及 `job-g13-synthetic` 任务引用；浏览器真实全页截图和无凭证/堆栈/令牌匹配的文本检查均通过。合成服务仅接受 GET，非 GET 返回 405。`npm test -- src/features/channel-plans/ChannelPlanResultPage.test.tsx`：9/9 通过，退出码 0。 |
| G16 | 通过 | 14:36:14–14:37:37；补验 18:03:18–18:03:36 | 1分41秒 | `ProductsListPage.tsx`，无源码改动 | 26 条合成商品中打开 `?q=Product&category=root&page=2`，显示第 2/2 页的 Product 24、25，搜索框和分类状态与 URL 一致。刷新后仍保持同样筛选/对象；在第二个 Viewer 合成标签打开同一链接也恢复同样结果。只读身份没有分类复选框或批量写按钮。补验用真实浏览器以合成未登记身份直达 `/preview/react/products/calzas-rojas/inventory`；门禁仅返回 `unauthorized`、`reason=unknown_user`，没有商品内容。补验用时 18 秒，无 POST。定向测试复用同一源码状态下 G12 已通过的 `npm test -- src/features/products-list/ProductsListPage.test.tsx`：8/8，退出码 0；本点未触发 POST。 |
| M06 | 重复核验通过（已含于现行台账） | 12:58:48–13:03:15 | 4分27秒 | M14/M09 当前构建；合成服务 | 仅编辑 Blue M：从素材库追加第二张图片；切换 Red S 后仍只有 Red S 原绑定；刷新回到 Blue M 可见两张图，再切回 Red S 仍为原图。服务端只对 Blue M 记录一次 `set_ordered`，带幂等键。该 ID 已计入 102/288，不增加计数。 |
| M13 | 未完成；无上传请求 | 首次 12:10:53–12:38:46；二次 13:28:42–13:30:45；第三次 06:43:04–06:58:29；第四次 06:58:29–07:02:57；第五次 07:39:06–07:52:57 | 合计 1小时03分40秒 | M14/M09 当前构建；合成服务 | 第三次在 IAB 通过标签及多选输入触发文件选择，再调用 `setFiles`；页面没有逐文件结果，服务端无上传请求，合成文件未进入 input。第四次在 Chrome 调用 `fileChooser.setFiles` 被明确拒绝，提示需开启扩展“Allow access to file URLs”；用户虽授权，但浏览器 URL 安全策略拒绝打开 `chrome://extensions`，权限未修改。随后打开系统原生选择器，但浏览器前台控制被用户接管；未选文件。第五次在 IAB 打开原生选择器后，ChatGPT app 的系统 UI 控制被安全策略拒绝；重试浏览器 `setFiles` 挂起 10分51秒，服务端仍未收到 POST。五次尝试均未产生上传或详情动作，Revision 和变体绑定不变。上传中切换变体竞态仍未验证，本点不计通过。 |
| D03 | 通过（保存状态修复复验） | 首轮14:40:18–14:47:09；修复复验15:26:46–15:35:36、15:42:22–15:44:25 UTC | 点级累计17分44秒（首轮6分51秒+修复复验10分53秒）；夹具准备另6分46秒 | `ProductProfilePage.tsx`、`ProductProfilePage.test.tsx` | 合成商品 `p-d03-synthetic`：正式描述仅提交1次合成 POST，Revision 从1升至2；保存状态收敛为“已保存。”；重新打开编辑窗并在刷新后再次打开，均回读更新后的正式描述。原始备注继续单独显示且未进入正式描述。定向回归测试复现旧状态残留后通过；组件全量定向测试16/16、`npm run typecheck`、Vite 构建与 `git diff --check` 均退出码0。真实浏览器仅写入临时合成数据，未接触生产。 |
| D04 | 通过（原始备注与正式描述隔离） | 14:49:49–14:51:21 | 1分32秒 | `ProductProfilePage.tsx`，无源码改动 | 本机合成商品 `p-d04-synthetic`：编辑含换行的原始备注并保存，刷新后新备注完整保留；重新打开正式商品编辑窗，正式描述仍为原值，主 Revision 仍为 1。夹具仅记录 1 次 `source-description` POST，其余是商品资料 GET；没有 AI 或渠道 API 路由请求。保存后短暂提示“已保存。正在读取最新资料…”的状态残留问题已在 D03 记为待闭合，不影响本点字段隔离结论。复用同一源码状态下 G10 已通过的 `npm test -- src/features/product-profile/ProductProfilePage.test.tsx`：7/7，退出码 0。 |
| D05 | 通过（SKU、测量和刷新一致） | 14:54:13–14:57:57 | 3分44秒 | `ProductSizeMeasurementsSection.tsx`、`sizeMeasurementSchema.ts`，无源码改动 | 本机合成商品新增 M 码人体腰围记录，关联活动 SKU `sku-d05-blue-m`，单位 cm、范围 70–76；保存后商品/测量 Revision 从 1 到 2。刷新后页面仍显示 M、对应 SKU、人体围度、腰围和 70–76 cm；夹具仅记录 1 次带幂等键的尺码保存 POST。定向命令 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d05/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d05/secrets npm test -- src/features/product-size-measurements/ProductSizeMeasurementsSection.test.tsx`：15/15 通过、退出码 0、Vitest 运行 26.97 秒；该测试在 UI 点计时结束后执行，未计入 3分44秒。 |
| D06 | 通过（活动 SKU 缺测明确提示；历史 SKU 只读） | 初验 15:02:16–15:04:58；修复复验 15:46:53–15:55:04 | 初验 2分42秒；修复复验 8分11秒；累计 10分53秒 | `ProductSizeMeasurementsSection.tsx`、`ProductSizeMeasurementsSection.test.tsx` | 本机合成商品 `d06-synthetic`，Revision #2。新增明确缺测提示，显示活动 SKU `POL-0002-L · Línea D06 · L`；已测量活动 M 可编辑，历史 S 行及来源证据保持只读。真实浏览器复制历史 S 为新活动记录并关联 L 后，缺测提示消失；确认预览列出 3 条草稿，返回编辑后刷新，未保存草稿消失、缺测提示恢复，Revision #2 和原有 M/S 两条记录不变。未提交最终保存，无 POST。首轮 2分42秒为缺提示时的部分验证；修复闭环 8分11秒包含修复、回归测试、构建、合成环境准备和浏览器复验，准备时间无法可靠拆分，故完整计入本轮并单独注明。`ProductSizeMeasurementsSection.test.tsx` 全文件 16/16 通过；`npm run typecheck`、Vite 构建、`git diff --check` 均退出码 0。 |
| D08 | 通过（取消保护及在线刊登占用拦截） | 15:08:42–15:10:31 | 1分49秒 | `ProductStructureManageSection.tsx`、`productStructureManageDomain.ts`，无源码改动 | 本机合成结构含 2 个活动 SKU。第一次打开归档确认后取消，fixture 无 POST。第二次输入理由并勾选明确确认，只有 1 次合成归档 POST，body 绑定 Revision `revision-d08-1` 和目标 `variant-d08-listed`；fixture 模拟服务端 `channel_listing_active` 拒绝。页面显示“该变体仍有活动渠道刊登，请先停止刊登后再移除”，Revision 和 2 个活动 SKU 均保持。定向命令 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d08/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d08/secrets npm test -- src/features/product-structure-manage/ProductStructureManageSection.test.tsx`：7/7 通过，退出码 0；测试在 UI 点计时结束后运行。 |
| D07 | 通过（本点标准完成；记录附带 UI 差异） | 15:20:57–15:26:20 | 5分23秒 | `ProductStructureCreateSection.tsx`、`ProductSizeConfigurationSection.tsx`，无源码改动 | 本机合成商品 `p-d07-synthetic`。同款式/颜色/尺码重复组合在预览前明确拦截；新增 Azul XL 预览说明会分配独立 SKU、库存为 0 且不替换既有 SKU。合成 API 仅有 1 次新增 POST（Revision rev-d07-1，带幂等键）；刷新到 rev-d07-2 后原 4 个 SKU ID/编码均保持。尺码输入 `S M M XL` 被提示“尺码不能重复”，未提交；修正为 `S M XL` 后预览为 2 组 × 3 尺码、复用 5、新增 1、归档 0。仅 1 次 configure-sizes POST（Revision rev-d07-2，带幂等键）；保存后 rev-d07-3、刷新后 6 个活动 SKU，原 SKU 编码不变。附带发现：刷新后来源复选框全空，与界面“默认全选”标题不符；本点仍按手动明确选择来源完成，建议另行修正文案/默认状态。定向命令 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d07/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d07/secrets npm test -- src/features/product-structure-create/ProductStructureCreateSection.test.tsx src/features/product-size-configuration/ProductSizeConfigurationSection.test.tsx`：22/22 通过，退出码 0，Vitest 2.28 秒；在浏览器点计时结束后运行。 |
| D09 | 通过（合成商品归档与历史追溯） | 15:35:18–15:40:11 | 4分53秒 | `ProductProfilePage.tsx`、`ProductsListPage.tsx`，无源码改动 | 合成商品 `p-d09-synthetic`：浏览器显式勾选归档确认并填写理由；唯一一笔管理 POST 带 Revision `rev-d09-1` 和幂等键，页面更新为已归档、Revision #2。商品从在售列表移出，在历史列表保留；新标签直达历史列表后仍显示已归档与 Revision #2。归档后仍可打开合成美客多发布信息，关联 `MLC-D09-SYNTHETIC`、合成账号及在线状态均保留；未点击外链，无渠道写入。夹具回读确认写入数为 1，渠道 listing 身份与生命周期未变。合成环境准备另计 2分27秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d09/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d09/secrets npm test -- src/features/product-profile/ProductProfilePage.test.tsx src/features/products-list/ProductsListPage.test.tsx`：15/15 通过，退出码 0，Vitest 2.43 秒；测试在 UI 点计时结束后执行，临时数据根已删除。
| D10 | 通过（三件装复用同一实物 SKU） | 15:45:26–15:48:20 | 2分54秒 | `SalesPackagingPage.tsx`、`salesPackagingDomain.ts`，无源码改动 | 合成商品 `p-d10-synthetic`：核对基础库存单位后创建 3 件装，预览再次确认；唯一一笔 PUT 带幂等键、Product Revision `rev-d10-1`，包装身份为 `pack-d10-3`，引用唯一活动实物 SKU `SKU-D10-GREY-M`。包装保存后打开新浏览器标签重读，仍为启用中的 3 件装并引用同一 SKU。夹具前后 SKU 集合均只有原 SKU；请求仅含包装与只读商品/媒体/发布状态读取，没有库存写入或渠道写入。准备另计 1分52秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d10/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d10/secrets npm test -- src/features/sales-packaging/SalesPackagingPage.test.tsx`：10/10 通过，退出码 0，Vitest 2.19 秒；测试在 UI 点计时结束后运行，临时数据根已删除。
| D11 | 通过（跨颜色/尺码固定组合完整保存） | 15:51:38–15:53:08 | 1分30秒 | `SalesPackagingPage.tsx`、`salesPackagingDomain.ts`，无源码改动 | 合成商品 `p-d11-synthetic`：固定组合预览逐项列出 Azul/S `SKU-D11-BLUE-S` ×1、Rojo/M `SKU-D11-RED-M` ×2，合计 3 件；明确提示是独立整套身份，不创建实物组合 SKU。经二次确认后只有一笔 PUT，绑定 Revision `rev-d11-1` 和幂等键，服务端完整保存两个组件及数量；新标签重开后两项与总数仍一致。合成 SKU 集合保持原 2 项；没有库存或渠道写入。图片留待 D12，本点商品发布资料显示待补图。夹具准备另计 1分24秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d11/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d11/secrets npm test -- src/features/sales-packaging/SalesPackagingPage.test.tsx`：10/10 通过，退出码 0，Vitest 1.84 秒；测试在 UI 点计时结束后执行，临时数据根已删除。
| D12 | 通过（整套图片独立绑定） | 15:56:43–15:57:56 | 1分13秒 | `SalesPackagingPage.tsx`、`salesPackagingDomain.ts`，无源码改动 | 合成固定组合含 Azul/S 与 Rojo/M 两个实物 SKU。素材库同时列出 SKU 单件图 `single-item-blue.jpg`、整套主图 `pack-main-d12.jpg` 与整套详情图 `pack-detail-d12.jpg`；仅选择整套主图及一张详情图，未选单件图。保存后显示发布资料检查通过；新标签重开仍绑定相同 SHA-256，详情图仅 1 张而组合有 2 个组件。唯一一笔 PUT 带幂等键，夹具 SKU 集合仍为原 2 个，无库存或渠道写入。准备另计 1分45秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d12/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d12/secrets npm test -- src/features/sales-packaging/SalesPackagingPage.test.tsx`：10/10 通过，退出码 0，Vitest 1.84 秒；测试在 UI 点计时结束后执行，临时数据根已删除。
| D13 | 通过（停用状态与历史发布版本保留） | 16:01:40–16:03:01 | 1分21秒 | `SalesPackagingPage.tsx`、`salesPackagingDomain.ts`，无源码改动 | 合成固定组合原为 v2，历史渠道链接冻结包装 v1（Blue/S ×1、Red/M ×1）。界面编辑当前包装为 v3（改名，Red/M 改为 ×2），该链接继续显示“配置 v1（历史版本）”；随后停用当前包装得到 v4。新标签重开后仍显示已停用、当前组件 Blue/S ×1 与 Red/M ×2，同时旧链接 v1 状态仍在线。Fixture 回读确认冻结链接的 v1 及原组件未改；仅一笔带幂等键 PUT 和一笔带幂等键本地 PATCH，无渠道写入。准备另计 1分24秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d13/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d13/secrets npm test -- src/features/sales-packaging/SalesPackagingPage.test.tsx`：10/10 通过，退出码 0，Vitest 1.80 秒；测试在 UI 点计时结束后执行，临时数据根已删除。
| D14 | 通过（包装账号归属与状态证据） | 16:06:16–16:06:44 | 28秒 | `SalesPackagingPage.tsx`、`salesPackagingDomain.ts`，无源码改动 | 合成同规格包装链接有 `frozen_packaging` v2，页面显示账号“Cuenta con evidencia”、`MLC-D14-UNIFORM` 配置 v2 在线；固定组合有冻结 v1 证据，显示 `MLC-D14-BUNDLE` 配置 v1（历史版本）暂停。标记为 `single` 的单件链接未误计为包装归属；另一账号的链接缺少包装证据，明确显示“已有链接但包装归属未知”，没有猜测归属。新标签重开结果一致。夹具请求全为 GET、写入 0。准备另计 1分08秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d14/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d14/secrets npm test -- src/features/sales-packaging/SalesPackagingPage.test.tsx`：10/10 通过，退出码 0，Vitest 1.62 秒；测试在 UI 点计时结束后执行，临时数据根已删除。
| D15 | 通过（并发冲突明确且保留本地输入） | 16:10:31–16:12:23 | 1分52秒 | `SalesPackagingPage.tsx`、`salesPackagingDomain.ts`，无源码改动 | 两个合成标签都从包装 v1 打开编辑。标签 A 保留新增 Red/M SKU 与主图 A；标签 B 保存同一 SKU 集合及主图 B，服务端按 CAS 接受为 v2。随后 A 提交旧 expected_version=1，收到 409；页面明确显示“包装已被其他操作更新，请重新读取后再核对”，编辑窗仍开，Red/M 仍勾选、主图 A 仍选中。夹具最终值保持 B 的 v2/主图 B；服务端恰有一笔 200 和一笔 409 PUT，均带不同幂等键，无静默覆盖及库存/渠道写入。夹具准备另计 1分16秒。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d15/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d15/secrets npm test -- src/features/sales-packaging/SalesPackagingPage.test.tsx`：10/10 通过，退出码 0，Vitest 7.10 秒；测试在 UI 点计时结束后执行，临时数据根已删除。

| D16 | 通过（旧链接路由与返回历史） | 16:18:07–16:28:05 | 9分58秒 | `App.tsx`、`App.test.tsx` | 先在真实浏览器复现：`#detail-styles` 留在资料页且无目标锚点；先写的回归测试也失败。最小修复将它 replace 到现有 `/products/p-d16/styles`，保留 `?source=legacy`；款式页返回链接仍指向 `/products/p-d16`，浏览器后退越过旧 hash 回到先前 `/info`。未迁移的 `#detail-channels` replace 回同商品资料页并移除 hash；页面没有 404，商品 key 仍为 p-d16，后退同样回到 `/info`。合成预览 API 审计只有 GET，无写入。修复后 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d16/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d16/secrets npm test -- src/app/App.test.tsx`：8/8 通过、退出码 0，Vitest 2.81 秒；`npm run typecheck` 退出码 0。第一次回归复现的预期失败不计入最终测试结果；最终浏览器复验完成后临时服务、配置、标签和数据根均已清理。合成夹具准备另计 35秒。
| D17 | 通过（归档后分两步恢复） | 16:46:14–16:51:40 | 5分26秒 | `ProductProfilePage.tsx`、商品管理 API，未改源码 | 临时真实 Application 与媒体服务使用合成商品和合成 READY 主图。真实浏览器从“已归档”打开“恢复到停售”，输入理由并确认后显示“已停售”，生成新 Revision；启用校验通过后，页面提供独立“恢复销售”动作。第二次确认弹窗明确说明可创建新发布计划、不会重新提交旧计划或自动上架；确认后显示“启用中”，刷新后仍为 Revision #7/启用中。最终正确路由的浏览器审计为两笔商品管理 POST；无渠道或发布写入。预览初次构建资源装配与管理路由有临时重试，均在合成根重建/复位后完成；无正式数据影响。夹具准备另计 9分34秒；点级计时包含浏览器运行问题排除。D17 无源码修改，未另跑测试。|
| D18 | 通过（核对说明独立保存与未知结果恢复） | 16:59:03–17:00:53 | 1分50秒 | `ProductProfilePage.tsx`、intake notes Application/API，未改源码 | 在真实 React 商品页查看合成待补充字段“Algodón 95%, elastano 5%”（变体范围），先输入草稿后刷新，原文及空核对说明不变、保存按钮禁用、未发 POST。再填写说明并保存；受控 ASGI 故障在真实 Notes Application/SQLite 提交后丢弃响应，页面显示“上次请求结果未知”。刷新后同一请求仍可用“用原请求重试”；最终浏览器审计的两笔 note POST 使用相同幂等键，第二次重放完成。新标签重开后说明为 v1、状态“已核对”，原始字段仍显示原值；产品 Revision 仍为 #2，合成来源会话 save 调用 0，其他写入 0。原始来源是只读合成 APPLIED Session，Revision 元数据、Notes Application、写门禁、SQLite 持久化和审计使用本机真实组合；全程仅临时数据根。夹具准备另计 4分21秒；点级计时包含故障恢复。D18 无源码修改，未另跑测试。|
| D19 | 通过（类目树管理与父级约束） | 17:08:46–17:17:49 | 9分03秒 | `ProductsListPage.tsx`、`ProductsListPage.test.tsx` | 本机真实 React 预览与临时数据根。管理员创建三层导航树，先取消编辑，再保存根类目名称及排序（90→1），随后将一级类目改挂至“数码设备”并刷新；树顺序、重挂后的路径与批量归类选项均更新且刷新后保留。表单说明最多三级，父级只列前两级；编辑根类目时自身/后代不在父级选项内。修复前真实浏览器可选三级类目作父级，Application 安全返回 400，界面只显示笼统校验提示；修复后该非法选项被移除，明确说明层级和循环限制。浏览器审计共 5 笔 `/api/v1/catalog/categories` 成功 POST、1 笔预期拒绝的 400；其他写入 0、渠道写入 0。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d19/test-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d19/test-secrets npm run test -- src/features/products-list/ProductsListPage.test.tsx`：修复前 8/9（新回归按预期失败），修复后 9/9 通过，退出码 0；类型检查退出码 0；Vite 8.3.4 构建 230 modules 通过。真实浏览器刷新复验完成后临时数据根与静态构建资源清理。|
| D20 | 通过（分类结果未知、提示折叠与幂等恢复） | 17:29:12–17:38:47 | 9分35秒 | `ProductsListPage.tsx`、`ProductsListPage.test.tsx` | 本机真实 React 预览、真实分类 Application 与全新临时数据根。先用两件合成商品批量归入“家居家纺”；Application 提交成功后 ASGI 验收故障注入截断首次 200 响应，页面显示“请求结果未知”。首次发现“收起提示”只更新状态、不收起提示，修复为紧凑提示并保留“用原请求重试”；收起后第三件商品选择框、批量应用和类目管理均禁用，尝试另选商品被阻止且未发新 POST。展开/收起往返由定向测试覆盖。浏览器最终只有 2 笔分类 POST：同一 `Idempotency-Key` 与相同请求体 SHA-256，Application 状态依次为 200 / `replayed=false`、200 / `replayed=true`；第二次安全重放成功。刷新后 Buzo/Calzas 两件为“家居家纺”，Polera/Zapatilla 两件仍待分类。其他写入 0、渠道写入 0。缺陷回归修复前按预期失败；`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-acceptance-d20/test-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-acceptance-d20/test-secrets npm run test -- src/features/products-list/ProductsListPage.test.tsx`：10/10 通过，退出码 0；`npm run typecheck` 退出码 0；Vite 8.3.4 构建 230 modules 通过；`git diff --check` 退出码 0。首次误开旧版路由的写入只落在随后删除的合成数据根，不纳入本点证据。真实浏览器复验后临时服务、fixture、静态构建资源与浏览器标签均清理。|
| D21 | 通过（新增款式、取消与输入校验） | 17:49:47–18:01:36 | 11分49秒 | 未改源码 | 本机真实 React 预览与临时 Application，商品和图库均为合成数据。为覆盖合法的多款式路径，仅在本 fixture 注入允许多款式的测试 Product Type；未改正式 Product Type 或源码。填写款式/首变体名称后取消，Revision 仍为 `rev-calzas-2`、活动款式数不变且 structure POST 为 0；以既有名称 `Calza base` 预览时就地显示重名提示，清空首变体时明确提示必填字段，两次均未发 POST。合法预览后确认创建 `Prueba React` / `Verde L`（`verde/l`，选合成图库图）；`POST /api/v1/products/calzas-rojas/structure` 返回 200。刷新后新 `style_id`、变体、SKU 和 Revision 均可见。Application 审计仅 1 笔结构 POST，渠道写入 0；没有运行源码测试。IAB 确认弹窗控制超时后先核对无 POST，再用独立 Chrome 临时标签完成，不曾重发不确定请求。点级时间包含该浏览器恢复过程；准备另计 8分31秒。
| D22 | 通过（既有款式下新增变体、素材上传与建议命名） | 首轮 2026-10-28 18:10:56–2026-10-29 02:49:06；补验 2026-10-30 07:03:25–10:40:59 UTC | 首轮8小时38分10秒；补验3小时37分34秒；累计12小时15分44秒（跨轮墙钟，不能代表应用耗时） | 未改源码 | 两轮均使用隔离本机 React 预览、临时 Application 与合成商品/图库。首轮验证既有款式 `Calza base`、建议 `Sugerencia sintética Azul XL`、保留手填名并成功新增变体；首轮 Gallery 上传未闭环。补验在全新合成运行态中先用真实 React Gallery 上传 `react-d22-upload.png`，页面分别显示“正在刷新”与“已加入素材库”，图库素材数6→7；随后在既有 `Calza base` 中选择该素材，显示命名建议 `Sugerencia sintética Azul XL`，手工填写 `Calza deportiva azul talla XL D22`、颜色 azul、尺码 xl 后确认。自动化点击等待超时，但页面状态显示“结构已新增”；未重发请求，而是在新标签重新读取。新 Revision `08e3b966c5864e0a71b0270349d0d5308c2031c8fad34e07df3b52effa07a9d5` 显示原款式有4个活动变体/SKU，新变体已归入所选款式，分配 SKU `CAL-0001-835A6-7E709`，并有1张详情图；刷新回读证明持久化。上传与结构保存状态分别可见，建议未覆盖手工名称。无源码修改、无渠道写入。补验墙钟含浏览器自动化等待与跨轮间隔，不能作为应用延迟；夹具准备另计。|
| D23 | 通过（尺码批量配置、未知结果恢复与归档保护） | 2026-10-29 03:00:06–03:13:10 | 13分04秒 | `ProductSizeConfigurationSection.tsx`、`sizeConfigurationDomain.ts`、`ProductSizeConfigurationSection.test.tsx` | 真实 React 浏览器 + 临时 Application/SQLite，商品、SKU、主图及库存均为合成数据。预览逐目标 SKU 显示复用/新增；红 M、黑 M 扩为 M/L 后，结构请求 200，新建两个 L 并克隆 READY 主图。首次真实浏览器复现 UI 错把克隆后新 hero ID 判为不完整，显示“保存结果未知”；修复后对冻结请求使用原幂等键重放，服务返回 200/replayed，页面显示新增 2、复用 2、归档 0。归档红 S 时，先因 READY 主图覆盖不足收到 409 `hero_coverage_missing`；换用覆盖完整的新 READY 主图后，再因合成库存 on-hand=1 收到 409 `inventory_not_zero`，界面明确要求先核对库存。Application 结构写请求状态 `[200, 200, 409, 409]`，其中第二个 200 是同键重放；最终刷新仍为 5 个活动 SKU，两项新 L 可见，红 S 原 SKU 与 1 件库存保留，无未决 UNKNOWN。修复前逐 SKU 预览回归断言按预期失败；`npm run test -- src/features/product-size-configuration/ProductSizeConfigurationSection.test.tsx` 修复后 14/14 通过，`npm run typecheck` 退出码 0，Vite build 230 modules 退出码 0，`git diff --check` 退出码 0。临时根 `/private/tmp/react-acceptance-d23.XvRed8`、服务、构建和端口 8935 均已清理。夹具准备另计 6分04秒。|
| D24 | 通过（响应中断后的尺码请求恢复） | 2026-10-29 03:22:51–03:28:06 | 5分15秒 | 未改源码；使用 D23 已验收构建 | 真实 React 浏览器、SQLite Application、商品/用户/媒体/READY 主图均为临时合成数据。选择红 M 与黑 M，配置 M/L；确认预览为新增 2、复用 2。提交后合成 ASGI 响应在 Application 完成后中断，浏览器显示“保存结果未知”，字段冻结。随后离开款式工作区到商品资料页，再重开工作区，页面恢复原来的来源、M/L、主图及冻结状态；商品资料页读取到 Revision #3、5 个活动 SKU。对原请求点“重试原请求”，新进程打开同一 SQLite 根后返回 HTTP 200、`replayed=true`；重试请求的幂等键 SHA-256 和请求体 SHA-256 可追溯，`replayed=true` 证明命中已保存的首请求结果。刷新后仍为 5 个活动 SKU、2 个新 L SKU，无未决 UNKNOWN、无第二批 SKU。首个响应中断由临时 ASGI 测试包装器触发；包装器收集响应的异步回调写错导致 `TypeError`，异常发生在 Application 已返回成功结果之后，未把该夹具错误归因于业务服务。D24 无源码改动、无额外测试；浏览器交互、Application 状态和幂等重放共同闭环。夹具准备另计 6分08秒。|
| D25 | 部分验证（独立记录合并与输入保留通过；同记录字段级冲突选择未通过） | 2026-10-29 03:34:17–03:43:30 | 9分13秒 | 未改源码 | 本机真实 React 预览 + 临时 Application/SQLite，商品、SKU 与测量数据均为合成数据。两窗口从 Revision #3 开始：A 将 M/红色 M 的腰围改为 73–77 cm、增加臀围 90–94 cm，并新增黑色 M 记录；保存为 Revision #4。B 基于旧 Revision #3 将同一记录腰围改为 74–78 cm、删除胸围，并新增红色 S 记录。B 的旧版本 POST 返回 409，原草稿保留；“获取最新版本”显示 1 条记录冲突，说明将采用当前输入，且 A、B 各自新增的独立记录都合入草稿。确认预览列出 3 条记录；“返回编辑”后输入仍保留；再次确认保存为 Revision #5。两窗口刷新后均读取到同一 Revision #5 和 3 条记录。Application 写入状态为 `[200, 200, 409, 200]`，分别为基线、A 保存、B 旧版本拒绝、B 合并后保存。未通过点：旧版本错误先只显示通用“请求未完成”；同一 M 记录上 A 新增的臀围与 B 删除胸围/修改腰围发生记录级冲突，重读后整条采用 B 的本地版本，因此 A 的臀围被丢弃；界面仅显示冲突条数和“当前输入优先”，未列出冲突记录/远端字段差异，也未提供逐项选择，不能证明“哪些可合并、哪些需选择”。无源码修改、未另跑测试。夹具准备另计 2分38秒。D25 服务、临时运行态/secrets、React 构建、`commerce-ops/.venv` 与浏览器标签已清理，端口 8907 已关闭。未读取或修改真实敏感路径。|
| D25 | 通过（字段级并发冲突修复复验；首轮失败已闭环） | 2026-10-29 16:31:48–16:58:06 | 26分18秒 | ProductSizeMeasurementsSection.tsx、sizeMeasurementSchema.ts、ProductSizeMeasurementsSection.test.tsx | 双标签真实 React 预览 + 临时 Application/SQLite，数据均为合成数据。A 从 Revision #3 保存红 M 腰围 73–77 cm、臀围 90–94 cm及黑 M 胸围 85–90 cm 到 #4；B 仍基于 #3，修改红 M 腰围为 74–78 cm、删除胸围并新增红 S 胸围 80–85 cm，旧版本保存被拒，输入保留。B 读取最新 #4 后，界面逐项展示腰围最小值（当前74/最新73）与最大值（当前78/最新77）两项冲突；选择最新最小值与保留当前最大值，界面同时合入臀围、保留胸围删除及两条新增记录。确认预览为3条记录，“返回编辑”后内容保留，再确认保存为 #5；刷新 A、B 后均显示 Revision #5、同一 revision id、3条记录和相同测量值。旧版本失败反馈仍为通用“请求未完成，请核对当前状态后再继续”，但可读取最新版本并逐字段核对解决；该文案限制不影响本点明确要求的冲突识别、选择和草稿保留。测试：尺码测量定向测试22/22，退出码0；typecheck退出码0；Vite build 230 modules退出码0；git diff --check退出码0。修复闭环计时包含源码修复、定向测试、类型检查、构建、合成环境准备、真实浏览器复验、临时服务与标签清理，准备时长未单列。仅本地合成运行态；端口8945关闭，临时数据根和uv缓存已移除。未读取真实敏感路径；未提交、推送或部署。|
| D26 | 通过（历史 SKU 测量复制到活动 SKU） | 2026-10-29 03:57:35–03:59:37 | 2分02秒 | 未改源码 | 真实 React 浏览器 + 临时 Application/SQLite，商品、SKU 和尺寸数据均为合成数据。fixture 先经测量 Application 保存 `S histórico D26`，关联合成红色 S 的胸围 64–68 cm；再经 ProductStructure Application 归档对应变体。页面读取 Revision #4、2 个活动 SKU、1 个历史 SKU；历史测量显示为只读，可点击“复制为新活动 SKU 记录”。副本保留测量内容但不自动改归属；手动关联活动 SKU `CAL-0001-ROJ-M`，尺码名称改为 `M copia activa D26`，胸围改为 70–74 cm 后确认保存。唯一测量 POST 返回 200、Revision #5、记录数 2。刷新后原记录仍为历史 SKU 只读，原名称与 64–68 cm 范围保留；副本关联活动红 M、范围为 70–74 cm。无渠道写入。无源码修改、未另跑测试。夹具准备另计 10分32秒；含 React build/stage-build 与临时 fixture 启动修正。D26 服务、临时数据根/secrets、React 构建、`commerce-ops/.venv`、`frontend/dist` 与浏览器标签已清理，端口 8908 已关闭。未读取或修改真实敏感路径。|
| D27 | 通过（测量保存结果未知与同请求恢复） | 2026-10-29 04:13:28–04:17:41 | 4分13秒 | 未改源码 | 真实 React 浏览器 + 临时 Application/SQLite，数据均为合成数据。确认页点“返回编辑”后核对测量 POST 为 0。首次提交由 Application 成功写入（200），本地 ASGI 夹具在提交后将响应替换为合成 502；UI 显示结果未知并冻结表单。刷新后恢复原请求；重试的幂等键与正文 SHA-256 均与首次一致，Application 返回 200、Revision #3、记录数 1，没有创建重复记录。恢复后表单可编辑，将胸围范围改为 65–69 cm，以新请求保存为 Revision #4；刷新后仍只有 1 条记录且值为 65–69 cm。此处验证的是合成提交后 502 恢复路径，不是网络断连。无渠道写入、无源码修改、未另跑测试。共享夹具/构建准备另计 8分01秒。
| D28 | 通过（原始描述并发冲突恢复） | 2026-10-29 04:19:13–04:23:02 | 3分49秒 | 未改源码 | 两个临时 React 窗口均基于 Revision #5 的合成原始描述。A 保存后成为 Revision #6；B 用旧版本提交返回 409。B 的手工描述和修改理由仍保留，界面明确提示先获取最新版本；刷新到 Revision #6 后输入仍在，复核并保存为 Revision #7。两个窗口刷新后均显示最终内部原始描述。10 次正式描述读取的 SHA-256 始终与基线相同，证明该内部备注变更没有改正式西语描述。无渠道写入、无源码修改、未另跑测试。双窗口/原始描述基线准备另计 1分32秒。
| D29 | 通过（固定组合配置、分步保留与取消） | 2026-10-29 04:40:17–04:43:55 | 3分38秒 | 未改源码 | 真实 React 浏览器 + 临时 Application/SQLite，商品、SKU 与图库为合成数据。勾选单件库存基准，选择红 S ×2、黑 M ×1 和对应合成整套图片；数量为 0 时继续按钮受阻并给出就地错误。回退步骤后再前进，名称、组件数量和图片保持；取消后重新进入，草稿已清空。重新创建并确认后 Application PUT 返回 200，列表显示唯一固定组合、全部组件与媒体；刷新后仍只有该一条组合，主图/详情图与配置一致。未产生主图版本或渠道写入。无源码修改、未另跑测试。共享夹具准备另计 5分00秒。|
| D30 | 通过（有效图片上传、固定组合主图/详情图选择、返回组成步骤） | 首轮 2026-10-29 04:45:36–05:29:45；续验 2026-10-29 17:02:20–2026-10-30 06:14:22；补验 2026-10-30 10:45:17–11:42:05 UTC | 首轮44分09秒；续验13小时12分02秒；补验56分48秒；累计14小时52分59秒（跨轮墙钟；自动化等待不代表应用耗时） | `SalesPackagingPage.tsx`、`SalesPackagingPage.test.tsx`（本轮未改） | 本机真实 React + 合成 Application、商品与媒体，合成编辑者 bob。前两轮已验证合法/非法文件错误提示、取消后包装数仍为0；本轮先在固定组合媒体步骤选择合成 PNG，界面一度显示结果待确认。没有重发；只读重载素材库仍为6项，确认未登记后才在新鲜会话重试同一合成文件。图库显示 `react-d30-valid.png` 已加入，素材数6→7。随后在未保存组合草稿中将该图选作组合主图，另选 `calzas-rojo-m-01.png` 为详情图；页面提示主图与详情图已选。返回组成步骤后两项 SKU、数量和名称均保留，当前已配置包装仍为0。刷新图库后商品 Revision仍为2、媒体诊断仍显示原3个单品变体无 DRAFT/READY 主图绑定，证明固定组合草稿选择没有修改单件主图。未确认并保存组合、未写渠道。D30 三段点级墙钟累计14小时52分59秒；本轮文件选择器首轮工具等待约50分钟，不能视为应用处理时间。定向测试11/11、类型检查、构建及 `git diff --check` 复用此前同一源码证据，本轮无源码变更。|
| D31 | 通过（商品库多渠道发布摘要与详情导航） | 2026-10-29 05:40:23–05:55:22 | 14分59秒 | 未改源码 | 真实 React 浏览器 + 临时 Application/SQLite 与合成渠道 GET。Calzas 同时显示美客多两账号及 Paris；切换渠道、关闭重开后摘要仍属于 Calzas。初次详情路由 404 经核对为临时 fixture 未启用渠道详情页面组；仅在临时服务启用实际只读页面组与本地静态资源后，详情仍显示 Calzas、Revision #2、两个 ML 账号和 Paris D31-PARIS-A。延迟 Calzas 列表响应期间关闭弹窗并打开 Buzo Paris；10.5 秒后弹窗仍为 D31-BUZO-PARIS，延迟响应后没有发出 Calzas 详情读取。仅合成 GET，无写请求、无源码修改；准备另计 10分38秒。|
| D32 | 通过（卡片图片读取失败与无图状态区分） | 2026-10-29 06:07:20–06:09:17 | 1分57秒 | 未改源码 | 真实 React 浏览器 + 临时 Application fixture。临时商品目录响应仅为 Calzas 注入合成缩略图 hash，其图库 GET 固定返回 503；卡片显示“图片加载失败/手动重试”，点击后 URL 保持商品库，日志记录带 `?retry=` 的图库 503 读取。随后“查看商品”打开 Calzas 商品资料（Revision #2）。Zapatilla sin imágenes 卡片无 img 元素，标注“无图/无可用缩略图”，仍可打开其正确商品资料页。写请求日志不存在；无真实数据或渠道访问、无源码修改。合成环境准备另计 11分58秒。|
| D33 | 通过（合并来源只保留历史查看） | 首轮 06:16:54–06:19:05；修复复验 16:00:11–16:08:56 | 首轮 2分11秒；修复闭环 8分45秒；累计 10分56秒 | `ProductProfilePage.tsx`、`ProductProfilePage.test.tsx`、`App.tsx` | 真实 React 浏览器使用临时合成 API：旧来源状态“已归档”、Revision #1，历史资料和合并目标链接可见；来源页不显示恢复/编辑按钮、测量写入控件或指向来源子模块的操作导航，原始描述与核对说明保留只读。点击目标链接后加载启用中的 `Calzas deportivas rojas`、Revision #2。首轮已验证历史区卡片可见并可重开；与本轮修复复验合并后覆盖直接旧链接、历史卡片和目标链接。未提交任何 POST。`ProductProfilePage.test.tsx` 17/17、`npm run typecheck`、Vite 构建、`git diff --check` 均退出码 0。修复闭环含代码修复、测试、构建、合成环境准备及浏览器复验，准备时长无法可靠拆分，完整计入8分45秒；本点仅验证 React 交互，不代表真实 binding 后端验收。|
| D34 | 通过（编辑、固定件数与历史发布隔离） | 2026-10-29 06:28:09–06:30:51 | 2分42秒 | 未改源码 | 真实 React 浏览器 + 临时 Application/SQLite 合成商品。准备阶段由 Application 创建同规格 3 件装 v1（初始仅适用 CAL-0001-ROJ-S），临时 API 仅为渠道 GET 注入一条 `frozen_packaging` v1 的合成历史链接。编辑页件数控件禁用并说明已保存件数不可修改；增加 CAL-0001-ROJ-M 后经确认保存，PUT 返回 200，当前适用 SKU 更新，历史链接继续显示“配置 v1（历史版本）”。随后停用、恢复各一笔 PATCH 均返回 200；编辑页显示当前配置 v4。刷新后仍为启用状态、保留两个适用 SKU，历史发布仍为配置 v1。浏览器请求共 33 GET、1 PUT、2 PATCH；无库存写入、无真实渠道调用/写入、无源码修改、未跑测试。临时 Application 状态与渠道历史响应均为合成数据；准备另计 9分04秒。|
| G19 | 通过 | 2026-10-29 07:18:35–07:18:36；补验 18:21:48–18:22:29 | 42秒 | 未装配静态镜像 + 已装配合成 Application；无源码改动 | 未装配镜像打开 `/` 时显示“React 前端工程基础”和“独立 Vite 开发入口”，品牌不可点、没有商品库假入口，仅有预览信息页；已装配商品目录的本机合成 Application 页面可见品牌“商品运营平台”，真实浏览器点击后到 `/products`，标题“商品库”、2 个合成商品均可见。Viewer 身份；仅 GET，无业务写入。首轮 1 秒，补验 41 秒。 |
| G20 | 修复复验通过（安全错误提示、无资料泄露、返回列表） | 首轮 2026-10-29 08:22:09–08:23:39；修复闭环 2026-10-29 16:13:22–16:20:26 | 首轮1分30秒；修复闭环7分04秒；累计8分34秒 | `ProductProfilePage.tsx`、`ProductProfilePage.test.tsx` | 首轮不存在对象路径显示安全提示但没有页内返回入口，且未覆盖403。修复后本机真实 React 浏览器直接打开合成403 `g20-forbidden` 与404 `g20-nonexistent`：分别显示“当前账号没有执行此操作的权限。”和“请求的内容已不存在，请刷新后核对”，页面不渲染商品名称、描述或来源备注；两种页面点击“返回商品列表”均进入并加载4条合成商品。错误注入只针对本地合成服务中两条GET详情路由，403由UI夹具注入，不证明真实后端对象ACL。定向测试19/19、`npm run typecheck`、Vite构建、`git diff --check` 均退出码0；没有POST或业务写入。修复闭环包含测试、构建、夹具准备与浏览器复验，准备时长无法可靠拆分，完整计入。|
| G21 | 通过（筛选导航、未提交草稿保护、库存盘点抽屉三种关闭路径及焦点恢复） | 首轮 2026-10-29 08:01:45–08:18:10（16分25秒）；修复与复验 09:11:10–09:33:24（22分14秒） | 累计 38分39秒；最终真实浏览器操作 09:24:46–09:33:24（8分38秒） | `ProductInventoryPage.tsx`、`ProductInventoryPage.test.tsx` | 首轮通过商品列表筛选 `Calzas` 的后退/前进状态及未提交商品名草稿保护；发现库存盘点抽屉按 Esc 未关闭、三种关闭方式后焦点未返回。修复后以真实 Chrome + 本机临时合成运行态复验：Esc、关闭按钮、遮罩 click 均关闭抽屉并将焦点还给原“盘点”触发按钮；三条路径均保留未提交数量/理由，不发起写入。遮罩采用完整 click 事件；修复前的 mousedown 版本曾使焦点落至 body，已在 Codex 复核中发现并修正。遮罩点位同时覆盖下方商品 SKU 选择按钮，确认没有误触选择；SKU 选择状态及库存 18/6/8 不变，浏览器网络只见 GET、无 POST。定向测试 7/7、typecheck、build、stage-build 均通过。仅使用临时合成数据、未访问生产数据/凭证/渠道。|
| G22 | 通过（运行时脚本 503、错误提示、人工重载恢复、写入保护） | 2026-10-29 08:24:17–08:25:39；08:36:09–08:36:49 | 2分02秒 | `frontend_assets.py`、`App.tsx` 只读核对；未改源码 | 本点正式计时含两段真实 React 浏览器操作。第一段物理移出清单脚本时，服务端在 HTML 入口前显示“React 预览暂不可用”，无可点操作；间隔中的一次性 503 探测未稳定触发错误页，按夹具定位准备另计。正式复验由本机静态 fixture 对库存页面 chunk 持续返回 503，页面显示“页面资源暂时无法加载”和“请检查网络连接后重新加载页面”，仅有“重新加载页面”按钮，无提交控件。恢复合成脚本后点击该按钮，库存 React 页成功重载；页面提示只读/所有写入已停止，动作受锁定。fixture 日志仅记录目标 chunk 503→200；未点击确认/保存，无业务写入、真实数据、凭证或渠道访问。|
| G01 | 通过 | 2026-10-29 10:29:31–10:30:00 | 29秒 | 商品目录浏览器 fixture；无源码改动 | 合成 Viewer/Editor 演示环境中，bob（编辑者）从商品库点击“Calzas deportivas rojas”进入商品资料，打开“库存与分配”，再从“calzas-rojas”面包屑返回商品资料。标题、账号、商品名称/key、Revision #2 与 3 个活动 SKU 上下文可见；往返路径均成功，未触发保存或库存/渠道写操作。
| G05 | 未通过；未保存输入在导航后丢失 | 2026-10-29 10:31:45–10:33:44 | 1分59秒 | `ProductProfilePage.tsx` 原始描述编辑表单；无源码改动 | 合成商品 `calzas-rojas`：输入合成未保存文本后点击主导航“商品库”，页面直接离开且没有保护提示；重新打开商品后仍显示“尚未保存原始描述”，输入未恢复。未点击“保存”，没有执行库存或渠道操作；本点不计通过。
| G06 | 部分验证；Viewer 未见可编辑入口，但缺少权限限制说明 | 2026-10-29 10:37:46–10:41:40 | 3分54秒 | `ProductProfilePage.tsx`；合成角色 fixture；无源码改动 | 同一商品资料页分别以 Viewer、Editor、Publisher、Admin 进入。Viewer 页面隐藏编辑/归档/原始描述/分类写入口；Editor、Publisher、Admin 显示对应入口，符合角色能力继承。Viewer 显示“查看者”身份，但商品管理区没有说明“可查看、不可编辑”的权限提示；不满足 S08 的限制说明要求，因此不计通过。未执行写操作。
| G03 | 通过 | 2026-10-29 10:44:22–10:44:38 | 16秒 | 空商品目录的真实 Application fixture；无源码改动 | Viewer 打开合成空商品库，标题为“商品库”，商品数为 0，列表显示“暂无商品”并说明先通过入库 Apply；当前 fixture 未装配入库时明确提示联系管理员。页面未显示查询失败错误，空态与失败状态可区分；仅查看，未触发业务写入。
| G02 | 通过 | 2026-10-29 10:47:51–10:53:38 | 5分47秒 | 商品目录 React 浏览器 fixture；合成 `/api/*` GET 延迟 8 秒 | 真实浏览器首屏商品列表持续可见；延迟期间分类与发布信息分别显示读取中，完成后显示分类树与明确的发布信息暂不可用状态。无空白页或无限骨架；仅合成数据与 GET，无业务写入。|
| G07 | 通过 | 2026-10-29 10:56:37–10:57:51 | 1分14秒 | ProductProfilePage 原始描述表单；合成 Editor 与临时数据根 | 保存尝试被维护只读门禁拒绝，明确提示“系统暂为只读，请联系管理员开启写入。”；描述与理由仍留在表单，商品身份、Revision 与结构信息继续可读。未改正式运行态或真实商品。|
| G18 | 通过 | 2026-10-29 10:59:45–11:00:03 | 18秒 | 商品目录 React 浏览器 fixture；临时合成恶意样式文本 | 合成商品名包含 `<img src=x onerror="document.title=\'G18_SCRIPT_RAN\'">`；真实浏览器中按文字出现在卡片标题、复选框和链接名称，标签未生成图像，事件属性未执行，标题保持“商品库 · 商品运营平台”。无业务写入。|
| G14 | 通过（S01/S02 场景补齐后）；前两次部分验证 | 2026-10-29 11:01:35–11:02:02；15:22:22–15:24:41；15:26:10–15:26:46 | 通过 36秒；部分验证 2分46秒；点级合计 3分22秒 | 商品目录 React 浏览器 fixture；临时合成数据 | S01 为两色×两码，4 个活动 SKU、两条尺码测量记录、明确西语描述和 4 张可预览合成图片；S02 有缺失必填事实、`approved_fallback` 合成事实及人工清空状态。商品库中 0 计数、未分类/空图、未知商品类型与发布查询 HTTP 503 分别呈现；失败明确为“发布信息暂不可用”，未显示成“尚未发布”，未知类型未显示成 0 或成功。前两次场景/事实未齐，不采纳；最终复验通过。只读浏览，无业务 POST。|
| G15 | 通过 | 2026-10-29 11:07:39–11:08:50 | 1分11秒 | Listing Plan React 页面；两个启用的合成 Mercado Libre 账号 | `ml-account-01` 加载 2 条已发布/关联链接；切换到 `ml-account-02` 时旧资料清空、显示读取中且“下一步”禁用；完成后显示 0 条，无旧账号状态残留。未保存计划或发布。|
| G05 | 修复后复验通过 | 2026-10-29 11:17:26–11:18:40 | 1分14秒 | `ProductProfilePage.tsx`；本机 React 预览合成商品；定向测试 15/15、类型检查与构建均通过 | 修改描述和理由后点击“商品列表”出现未保存确认；继续编辑保留两项草稿，明确放弃后离开；重开商品仍显示“尚未保存原始描述”，没有提交业务写入。此前误开同 fixture 旧版 Jinja 路由的 1分06秒仅作为路由纠正耗时，不计入点级计时。|
| G06 | 修复后复验通过 | 2026-10-29 11:22:22–11:27:59 | 5分37秒 | `ProductProfilePage.tsx`；Viewer/Editor/Publisher/Admin 临时合成身份；定向测试 15/15、类型检查与构建均通过 | Viewer 显示可查看但不可编辑/归档的说明，编辑资料、归档、编辑原始描述入口禁用；Editor、Publisher、Admin 均不显示 Viewer 说明且三项入口可用。没有执行写操作。计时含约45秒浏览器控制等待，不代表应用响应耗时。|

### G04 刷新失败保留时间与旧数据

- `ProductMediaPage.tsx`：所有三类工作区读取均成功且身份校验通过后记录最近成功读取的本地时间；页面一直显示该观测时间，刷新失败不会覆盖它。原列表及 Revision 保留。
- `ProductMediaPage.test.tsx`：新增二次素材索引 503 用例，验证旧素材、Revision 和成功读取时间不变，且不产生 POST。媒体页定向测试 18/18 通过；`npm run typecheck` 退出码 0；Vite 8.3.4 构建 230 modules 退出码 0。
- 真实浏览器合成服务按素材 GET `[200, 503]` 注入。失败后 UI 显示“请求未完成”，仍显示 2 张素材、Revision 1 与此前时间 `2026/10/28 21:35:18`；fixture 的最终回读为 GET 2、动作 0、上传 0。

### G08 CSRF 失效提示与单次拒绝

- 后端 `commerce-ops/src/commerce_ops/web/security/gate.py` 确认可公开稳定原因包括 `csrf_missing`、`csrf_malformed`、`csrf_expired`、`csrf_invalid`、`csrf_unavailable`。`ProductMediaPage.tsx` 为五种原因逐一给出不同安全指引；普通权限 403 不映射成 CSRF 失效。
- `ProductMediaPage.test.tsx`：用 `403 forbidden` / `reason=csrf_missing` 回归确认刷新/重新校验文案、原 A/B 顺序、失败提示清理及 POST 恰好一次；媒体页定向测试 19/19 通过，类型检查退出码0，Vite 构建230 modules退出码0。
- 真实浏览器合成 fixture 再现 `csrf_missing`；Revision保持1、绑定顺序保持、动作日志一条拒绝且带幂等键，无第二次请求。已核验页面不再显示过期“正在保存”。

### M14 修复范围

- [ProductMediaPage.tsx](../../commerce-ops/frontend/src/features/product-media/ProductMediaPage.tsx)：读取并验证诊断链接中的变体上下文；请求的变体仍为活动变体时，加载后恢复对应变体与款式。
- [productMediaDomain.ts](../../commerce-ops/frontend/src/features/product-media/productMediaDomain.ts)：诊断项包含受影响变体 ID，并把它放入详情图/主图/素材诊断跳转链接。
- [ProductMediaPage.test.tsx](../../commerce-ops/frontend/src/features/product-media/ProductMediaPage.test.tsx)：增加真实 Router 诊断深链回归用例。
- 定向命令：`npm run test -- src/features/product-media/ProductMediaPage.test.tsx`（15 passed，退出码 0）；`npm run typecheck`（退出码 0）；`npm run build -- --configLoader runner --outDir /private/tmp/react-acceptance-m14-fixed-20261028/static/frontend --manifest manifest.json`（Vite 8.3.4，230 modules，退出码 0）；`git diff --check`（退出码 0）。
- M02/M03 真实浏览器使用的最终源码构建：`npm run build -- --configLoader runner --outDir /private/tmp/react-acceptance-upload-20261028/static/frontend --manifest manifest.json`（Vite 8.3.4，230 modules，退出码 0）。上传验收临时服务在端口 8902，只接收本地产生的合成文件。
- M11/M12/M15/M16 使用修复前代码，其路径未经过诊断变体深链；M01 和 M14 复验使用修复后的构建。该补丁仅改变诊断链接所传变体及目标媒体页初始选择，本批没有把早先点位伪称为修复后重跑。

### M09 冲突反馈修复

- `ProductMediaPage.tsx`：确定性 4xx 写入失败时先清除过期“正在保存”提示；Revision 冲突完成状态刷新后再显示错误，避免刷新清除错误提示。
- `ProductMediaPage.test.tsx`：新增冲突反馈回归。修复前定向测试 1 failed（预期错误提示缺失）；修复后定向测试 1 passed。随后完整媒体页定向测试 16 passed，`npm run typecheck` 退出码 0，Vite 构建 230 modules 退出码 0，`git diff --check` 退出码 0。

### G09 必填字段可访问反馈修复

- `ProductMediaPage.tsx`：空名称提交时，将焦点移至名称输入，保留页级错误提示，并把具体错误通过 `aria-describedby` 关联到输入；字段标记 `required` 与 `aria-invalid`。表单使用 `noValidate`，由同一套 Unicode/长度校验负责提供明确提示，避免浏览器原生弹窗遮蔽页内错误。输入开始修正后清除旧错误。
- `productMedia.css`：错误态以边框和字段级文字呈现。
- `ProductMediaPage.test.tsx`：新增空名称回归。修复前断言在缺少 `required` 时失败；修复后媒体页定向测试 17/17 通过。`npm run typecheck` 与 Vite 8.3.4 构建（230 modules）退出码均为 0。
- 真实浏览器合成页再次空提交，焦点、必填标记、无效状态、描述关联、字段错误和页级提示均可见；本地 fixture 回读 Revision `rev-1`、动作 `[]`、上传 `[]`，没有写入。

### G21 库存盘点抽屉关闭与焦点恢复修复（2026-10-29）

- 首轮部分验收 16分25秒；修复和 Codex 复验 22分14秒；G21 累计 38分39秒。最终三条真实浏览器操作计时 8分38秒。
- `ProductInventoryPage.tsx` 让 Esc、关闭按钮和遮罩完整 click 都关闭盘点抽屉并恢复焦点至原触发按钮；关闭保留未提交草稿且不写入。遮罩 click 不触发覆盖其下的 SKU 选择按钮。Codex 浏览器复核发现初版 mousedown 会令原生焦点落到 body，已改为 click 并重新复验。
- `ProductInventoryPage.test.tsx` 定向测试 7/7；`npm run typecheck`、`npm run build`、`npm run stage-build -- /private/tmp/react-g21-codex-acceptance/static/frontend` 均退出码 0。真实 Chrome 1440×900 使用本机合成 fixture：三种关闭路径后焦点均回到“盘点”，库存保持 18/6/8，SKU 选择状态不变，网络无 POST。
- Codex 最终接受 G21，并将正式基线由 102/288 更新为 103/288。本批其余 42 个候选点仍待逐项审核；原验收手册的标准勾选未改。本次没有访问生产数据、凭证或渠道，没有提交、推送或部署。

## 批次结论与限制

- 本批共有 42 个新增完整通过候选：G04、G08、G09、G10、G11、G13、G16、G22、D04、D05、D07、D08、D09、D10、D11、D12、D13、D14、D15、D16、D17、D18、D19、D20、D21、D23、D24、D26、D27、D28、D29、D31、D32、D34、M09、M10、M11、M12、M14、M15、M16、M17。Codex 严格审核采纳全部 42 点。G16 的同角色筛选/链接恢复与未登记身份直达拒绝均有真实浏览器证据。M01、M02、M03、M06 是正式台账已有点的重复核验。M13 未完成；G20 修复复验通过（仅React UI；后端ACL未验证）；G19、G01 已另行补验通过；G12 修复复验通过并计入161/288；D30 后续补验通过并计入163/288；D22 后续补验通过并计入162/288；D25 首轮部分验证后修复复验通过并计入160/288；D03、D06、D33、G20 后续修复复验通过，分别计入156/288、157/288、158/288、159/288。D07 附带的来源默认选择文案差异已记录，不影响其按手动明确选择完成的验收范围。 P60–P62 为42点候选批次之外的 P3 验收点；P60切换和刷新、P61包装/主图、P62 Paris 家族筛选与更换结果另记于执行索引。
- Codex 严格复核后，正式基线由原 102/288 经 G21 更新到 103/288，再采纳本批 42 个候选至 145/288；随后 G19、G01、G03、G02、G07、G18、G15、G05、G06 修复复验依次更新至 146/288、147/288、148/288、149/288、150/288、151/288、152/288、153/288、154/288。原 42 个候选全部通过审核，G19、G01、G03、G02、G07、G18、G15、G05、G06 修复复验通过；G14 前两次因 S01/S02 场景不完整仅部分验证；补齐场景后的最终复验通过，已计入 155/288。G05 首轮未保存离开保护未通过、修复复验通过；G06 初验 Viewer 入口受限但缺少权限说明，修复复验通过。G20 修复后以合成403/404验证React错误页和返回导航；该前端模拟不证明后端ACL；G12 真实200%缩放修复复验通过；当时 D22、D30 与 M13 尚未完成，后续 D22 和 D30 分别补验通过并更新至162/288、163/288；M13仍未完成、不计入。D03 保存状态修复复验后更新至156/288，D06 缺测提示修复复验后更新至157/288，D33 合并来源只读修复复验后更新至158/288，G20错误页与返回导航修复复验通过后更新至159/288，D25字段级测量并发冲突修复复验通过后更新至160/288；G12长标题换行修复与真实200%缩放复验通过后更新至161/288；其后 D22 上传与结构交互补验通过，更新至162/288。D30 后续补验通过并将基线更新至163/288；M13仍未完成、不计入。 P60（P3）随后通过，正式基线更新至164/288；P61（S03）通过后，正式基线更新至165/288；P62通过后更新至166/288；P63修复复验通过后更新至167/288。
- `plans/2026-10-20-react-interaction-acceptance.md` 保持为验收标准，未改其勾选状态。M02 的异常工具等待和夹具故障已明确拆出，未把等待误报为应用耗时。
- 当前修改处于隔离工作树，未提交、未推送、未部署。源码变更包括 G21 的 `ProductInventoryPage.tsx`、`ProductInventoryPage.test.tsx`，以及批次既有变更 `App.tsx`、`App.test.tsx`、四项媒体文件、`productProfile.css`、`ProductsListPage.tsx`、`ProductsListPage.test.tsx`、`productsList.css`、`ProductSizeConfigurationSection.tsx`、`sizeConfigurationDomain.ts`、`ProductSizeConfigurationSection.test.tsx`、`SalesPackagingPage.tsx`、`SalesPackagingPage.test.tsx` 和本批证据文件。G10/G11/G12/G13/G16、D03、D04、D05、D06、D07、D08、D09、D10、D11、D12、D13、D14、D15、D16、D17、D18、D19 与 D20、D23、D24、D25、D26 的合成预览服务均已停止；相关临时配置及浏览器页已清理。D05/D07/D08/D09/D10/D11/D12/D13/D14/D15/D16/D17/D18/D19/D20 使用的临时数据根、secrets 根、React 静态构建资源及浏览器标签也已清理。D22 临时服务、运行态、secrets 根、生成图片、构建资源与临时浏览器标签在本点结束后清理。D23 临时服务、运行态、secrets 根、合成图片、构建资源与临时浏览器标签已清理，端口 8935 已关闭。D24 临时服务、运行态、secrets 根、React 构建、uv 环境/缓存与临时浏览器标签已在本点后清理，端口 8906 已关闭。D25 临时服务、运行态、secrets 根、React 构建、uv 环境与临时浏览器标签已在本点后清理，端口 8907 已关闭。D26 临时服务、运行态、secrets 根、React 构建、uv 环境、`frontend/dist` 与临时浏览器标签已在本点后清理，端口 8908 已关闭。D27–D28 合成服务、运行态、secrets 根、React 构建、临时 uv 环境/缓存及两个临时浏览器标签均已清理，端口 8909 已关闭；D29–D30 首轮合成服务、运行态/secrets、图库上传夹具、React 构建、临时 uv 环境/缓存及临时浏览器标签均已清理，端口 8910 已关闭；D30续验的合成服务、fixture、图片和浏览器标签已清理，端口 8950 已关闭，续验生成的 React 静态构建资源保留供后续复用；D30本次补验临时服务与合成数据根、secrets/uv缓存、合成图片和三个 IAB 标签已清理，端口8955已关闭；D31 合成服务、运行态/secrets、React 静态资源及临时浏览器标签均已清理，端口 8911 已关闭；D32 临时运行态、故障注入脚本、静态资源及浏览器标签均已清理，端口 8912 已关闭；D33 临时运行态、合并来源 fixture、API 注入脚本、静态资源及浏览器标签均已清理，端口 8913 已关闭；D34 临时 Application/SQLite 运行态、uv 环境/缓存、合成 API 日志、React 静态资源及浏览器标签已清理，端口 8914 已关闭；M13 合成服务、运行态、secrets、合成图片、React 静态资源、uv 临时环境及 IAB/Chrome 临时标签已清理，端口 8915 已关闭；G19 临时静态资源镜像及浏览器标签已清理，端口 8916 已关闭；G21/G22 共用的临时服务、运行态/secrets、静态资源、uv 环境/缓存及临时浏览器标签均已清理，端口 8917、8918 已关闭；G16 补验服务、临时静态构建、uv 环境/缓存、SQLite fixture 与浏览器标签均已清理，端口 8921 已关闭；`frontend/dist` 构建产物继续供后续验收点复用，批次结束时清理；未在源码中创建 `.venv`。未读取或修改真实敏感路径。

- G20 清理：临时 ASGI fixture 已停止，端口 8943 无监听；只移除本轮创建且核验仅含合成 `data/` 的临时根。用户现有浏览器标签未操作。

- G12 本轮清理：临时预览服务已停止，端口8944无监听；已移除本轮合成数据根与专用 uv 缓存。Chrome 内本轮合成标签已关闭。


- D25 修复复验通过，正式基线由159/288更新至160/288。源码改动仅限ProductSizeMeasurementsSection.tsx、sizeMeasurementSchema.ts、ProductSizeMeasurementsSection.test.tsx；定向测试22/22、类型检查、构建和diff检查均通过。D25 首轮9分13秒为部分验证，本次修复闭环26分18秒，累计35分31秒。本轮临时服务端口8945已关闭，合成数据根、uv缓存和两个人工创建的验收标签已清理；生成的React构建资源保留供后续验收复用。旧版本失败文案仍较通用，已作为限制记录。
- G12 修复复验：真实 Chrome 缩放控件曾确认 200%；长标题 CSS 修复后 React 商品库 258 字标题实排15行，标题框无水平溢出，定向测试10/10、Vite build 230 modules通过。点级续验 23分44秒，累计35分25秒；正式 React 迁移基线由160/288更新至161/288。恢复缩放偏好时，Chrome 切回用户窗口，未继续操作；测试标签已被快捷键复位到100%，跨端口影响未知。端口8952无监听，本轮合成运行态、UV缓存及测试 data/secrets 根已移除。


### 2026-10-30 D22 上传与新增变体补验通过

- 点级计时：首轮8小时38分10秒；本轮续验 2026-10-30 07:03:25–10:40:59 UTC，用时3小时37分34秒；D22累计12小时15分44秒。墙钟包含工具等待与跨轮间隔，不代表应用处理时长。
- 真实 React 浏览器在本机合成环境完成 Gallery 上传，界面显示上传成功且素材数量由6增至7；在已选款式下引用该素材，查看确定性命名建议，手动修改名称并确认后，页面显示结构新增状态。新标签重新读取确认 Revision 更新、变体归入 `Calza base`、活动 SKU 与一张详情图存在，证明刷新后持久化。建议没有覆盖手填名称。点击自动化调用超时后未重发；独立刷新证据确认原请求已提交。
- D22 正式验收通过，React 迁移基线由161/288更新至162/288。批次累计89次点级执行：完整通过20小时07分39秒，部分/未完成15小时08分30秒，总计35小时16分09秒。验收手册的标准与勾选状态保持不变。
- 本轮仅使用合成商品、素材、Application 与本地预览；无源码修改、无真实敏感数据/凭证/渠道访问、无渠道写入。


### 2026-10-30 D30 固定组合媒体上传补验通过

- 点级计时：此前首轮44分09秒、续验13小时12分02秒；本轮 2026-10-30 10:45:17–11:42:05 UTC，用时56分48秒；D30累计14小时52分59秒。续验与补验墙钟包含文件选择器工具等待（本轮首轮等待约50分钟），不代表应用处理时长。fixture准备在点级计时开始前完成，准备时间未单独计时。
- 本地 React 固定组合图片步骤中，文件状态先变为待确认；通过Gallery只读重载确认素材数仍为6后，未重发旧请求。刷新建立新鲜页面后用相同合成文件重试，React 状态提示已加入素材库；Gallery 只读回读确认素材数6→7。固定组合草稿选择该新素材作主图、另一既有合成素材作详情图；返回组成步骤后名称和两项 SKU/数量保留。当前包装数仍为0，未点击保存；Gallery刷新后 Revision仍为2，媒体诊断仍显示3个既有单品变体没有 DRAFT/READY 主图绑定。已有的无效图片文件名错误提示证据与本次上传回读共同覆盖 D30。
- D30 验收通过，正式 React 迁移基线由162/288更新至163/288。批次累计90次点级执行；完整通过35小时00分38秒，未完成/部分执行1小时12分19秒，总计36小时12分57秒。剩余未完成点 M13 维持此前用户选择跳过的状态；标准清单不改勾选。
- 2026-10-30 P60（P3 多 SKU 刊登方式切换）通过，正式基线由163/288更新至164/288；本次点级执行91次累计。
- 本轮仅本机合成 Application、商品与媒体；未保存组合、未改变商品单件主图、无渠道写入、无源码修改。
- 清理：合成 Application 已停止，端口8955无监听；本轮数据根 `/var/folders/lw/4ldqfbt91t3fg01q8p0lf_fm0000gn/T/commerce-ops-catalog-fixture-p2so31zn`、专用 uv 缓存、有效/无效合成图片及三个临时 IAB 标签已移除。共享 React 静态构建资源保留供后续验收。


### 2026-10-30 P61 多主图版本与销售对象切换验收

- P61（S03）通过。临时合成发布草稿从单件销售切换到3件装、再切换到5件装：两种包装均只选择各自覆盖的2个 SKU；主图分别显示其绑定的 `hero-ml-0001`、`hero-paris-0001`，目标核对通过。切回单件销售后恢复4个 SKU，主图清空并提示重新选择覆盖所有 SKU 的 READY 版本，没有沿用失效状态。
- 点级计时：2026-10-30 12:07:46–12:10:27 UTC，2分41秒；fixture准备不计入点级时长。
- 正式基线由164/288更新至165/288。批次累计92次点级执行；完整通过35小时07分14秒，未完成/部分执行1小时12分19秒，总点级时间36小时19分33秒。
- 全程仅本机合成商品/账号/包装/媒体及 fake 服务；未保存刊登计划或调用渠道写入，未改验收手册勾选状态。端口8957及临时运行态、凭证目录、缓存、fixture脚本与浏览器标签均已清理。


### 2026-10-31 P62 Paris 大量家族候选与更换家族验收

- P62 通过。真实 React 浏览器载入40个合成家族；候选列表为380px高的纵向滚动容器，滚动至第40项可达且完整路径可读。筛选家族00并选择具体类目后，再切换到家族01：具体类目先重置为空，选择其新叶类目并确认后，当前家族/路径更新为01。输入的旧家族商品属性按新 Schema 显示不兼容，确认后从可编辑字段移除；旧 SKU 属性仅保留在“原值待核对”只读区，不再作为有效选择。
- 点级计时：复跑 2026-10-30 17:36:56–17:39:27 UTC（北京时间 2026-10-31 01:36:56–01:39:27），2分31秒。首轮用户中断于草稿保存过程，可靠停止时刻缺失，记为未计时中断尝试。
- 正式基线由165/288更新至166/288。累计94次点级执行；完整通过35小时09分45秒，部分/未完成已计时1小时12分19秒，总点级计时36小时22分04秒；另有1次未计时中断尝试。
- 仅使用临时合成商品、账号、家族、类目、属性和本机 fake 服务；未保存发布计划、未调用渠道写入，未改验收手册勾选状态。合成尺码测量区显示格式提示，属本点范围外，不作为通过证据。

### 2026-10-31 P63 类目推荐部分失败、全失败与重试验收

- P63 首轮复现缺陷：全失败重试后旧的部分成功候选仍显示，状态停在“正在分析”；已确认类目保留。最小修复让每轮推荐清掉旧候选，并在全失败时清空结果、显示明确状态，不改已确认路径。
- 真实 React 浏览器复验：2批关键词部分失败明确显示1/2，来源仅列成功批；全失败无旧候选且状态更新，当前 Calzas y Leggings · MLC1051 保留；下一轮成功仅显示新候选，无旧结果混入。只在本机合成账号、商品、fake 服务中操作，未保存计划或调用渠道写入。
- 定向回归新增前首次运行12/13通过、1项按预期失败；修复后 npm test -- src/features/publish-category/PublishCategorySection.test.tsx 13/13通过，npm run build 230模块通过。
- 计时：首轮失败1分00秒（2026-10-30 17:45:11–17:46:11 UTC）；修复、测试和构建准备3分32秒单列；浏览器修复复验3分37秒（17:49:43–17:53:20 UTC）。P63首测至证据闭环共8分09秒，验收点级计时累计4分37秒。
- 正式基线由166/288更新至167/288。累计96次点级执行；完整通过35小时13分22秒，部分/失败点级时间1小时13分19秒，总点级计时36小时26分41秒；保留1次P62未计时中断记录。
- 本点改动仅为类目推荐组件、对应回归测试和台账。端口8959已关闭；合成运行态/凭证根、UV缓存、临时静态staging、fixture脚本和浏览器标签已清理；frontend/dist保留给下一验收点复用；既有未跟踪 static/frontend 未触碰。验收清单勾选状态保持不变。

### 2026-10-31 P64 Paris 官方描述字段映射与无字段阻断验收

- 首轮真实浏览器复现：有效字段类目选择 `Descripción` 后，描述可保存并在刷新后恢复；无描述字段的合成类目仍显示可保存入口，且原描述未静默清空，确认存在错误计划可被关联的缺陷。
- 修复：发布计划保存区对 Paris 非空描述要求有效官方文本字段；无字段或无效映射时显示明确说明并禁用保存。序列化层增加同一保护，避免非 UI 调用绕过。新增组件和模型回归测试。
- 真实 React 浏览器闭环：有效类目 `Ropa deportiva > Calzas` 映射到 `DESCRIPTION_TEXT`，合成描述保存后刷新，描述及 `Descripción` 选择均保留。随后切换至无字段类目 `Synthetic > Accesorios > General`；原描述在保存草稿及刷新后仍保留，页面说明官方 schema 无可写自由文本字段；发布计划保存按钮保持禁用。未保存发布计划，未调用渠道写入。
- 定向测试：先加入回归断言并确认旧行为失败；修复后 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p64-unit-data-20261031 COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p64-unit-secrets-20261031 npm test -- src/features/publish-submit/submitModel.test.ts src/features/publish-submit/PublishSubmitSection.test.tsx`（在 `commerce-ops/frontend`）退出码0，2个文件、25/25通过。构建 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p64-build-data-20261031 COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p64-build-secrets-20261031 npm run build` 退出码0，230模块；`npm run stage-build -- /private/tmp/react-p64-static-root-20261031/frontend` 退出码0。
- 计时（UTC）：首轮部分/失败浏览器操作1分46秒（2026-10-30 18:02:17–18:04:03）及7分25秒（18:06:06–18:13:31），合计9分11秒；合成 fixture 校正2分03秒（18:04:03–18:06:06）单列；修复、定向测试、构建与静态资源准备6分44秒（18:13:31–18:20:15）单列；修复闭环浏览器验收3分41秒（18:20:15–18:23:56）。P64点级计时累计12分52秒，首轮至证据闭环墙钟21分39秒。
- 正式 React 迁移基线由167/288更新至168/288。累计99次点级执行；完整通过时间35小时17分03秒，部分/失败点级时间1小时22分30秒，总点级计时36小时39分33秒；P62未计时中断记录保留。验收手册勾选状态未改。
- 修改限于 `PublishSubmitSection.tsx`、`submitModel.ts` 及对应两项测试和正式证据台账；fixture、运行态、secrets 根、UV 缓存、静态 staging 均位于 `/private/tmp/react-p64-*` 合成路径。当前临时服务保留用于紧接的 P65 验收，完成后统一清理。未访问真实敏感路径、生产数据、凭证或真实渠道，未提交、推送或部署。

### 2026-10-31 P65 Paris 站点资格变化与旧价格清理验收

- 首轮真实浏览器核对类目资格：`Calzas` 返回 Paris 与 Easy 两站点；切换到 `Poleras` 后仅 Paris 可发布，Easy 显示不可发布且未选中。发现进一步缺陷：从双站点同价模式改为独立价格并输入合成 Easy 价格后，再切到单站资格，旧的 `samePrice=false` 与不适用的 Easy/SKU override 仍留在草稿；界面禁用同价开关却显示关闭，隐藏旧值可能阻止计划保存。
- 修复：每次资格读取后将站点价格 override 限定为当前已选附加站点和当前销售项；单站/无附加站点时恢复同价模式，并移除不再适用的隐藏价格。保留仍适用的站点价和根层未知扩展字段。
- 回归闭环：新增测试用双站资格及 Easy 合成价格切换为单站资格；旧逻辑先按预期失败。修复后 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p65-unit-data-20261031 COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p65-unit-secrets-20261031 npm test -- src/features/publish-pricing/PublishPricingSection.test.tsx`（在 `commerce-ops/frontend`）退出码0，8/8通过。`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p65-build-data-20261031 COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p65-build-secrets-20261031 npm run build` 退出码0，230模块；`npm run stage-build -- /private/tmp/react-p64-static-root-20261031/frontend` 退出码0。
- 真实浏览器修复复验：先在双站资格下取消“各站点使用相同售价”并写入仅本地的 Easy 售价12900；切换至单站资格后，Easy 未选中且禁用、同价恢复为勾选禁用状态、附加站点价格控件消失、用户可见的价格类型仍为“Precio oferta demo”。保存合成草稿并刷新后状态保持，底部显示“草稿已保存”。未保存发布计划或调用渠道写入。
- 计时（UTC）：初验 1分36秒（2026-10-30 18:25:27–18:27:03）；发现问题后的修复闭环7分47秒（18:27:03–18:34:50，含真实浏览器缺陷复现、回归测试、构建及浏览器复验）。P65全流程9分23秒。
- 正式 React 迁移基线由168/288更新至169/288。累计101次点级执行；完整通过时间35小时24分50秒，部分/失败点级时间1小时24分06秒，总点级计时36小时48分56秒；P62未计时中断记录保留。验收手册勾选状态未改。
- 修改限于 `PublishPricingSection.tsx`、对应定向测试与正式证据台账；构建和数据/secrets 使用 `/private/tmp/react-p65-*` 合成路径以及 P64 临时 Paris fixture。当前临时服务保留用于紧接的 P66 验收，完成后统一清理。未访问真实敏感路径、生产数据、凭证或真实渠道，未提交、推送或部署。

### 2026-10-31 P66 已有人工标题描述与 AI 建议验收

- 合成环境首轮点击“生成文案建议”返回500；确认原因是临时 fixture 未提供 listing-copy 合成响应，不是 React 应用缺陷，也没有调用真实 AI 服务。补齐仅位于 `/private/tmp` 的本地合成成功/失败响应后重开全新临时数据根继续验收。
- 真实浏览器闭环：写入合成标题与描述，成功响应只显示在建议区；选择“保留当前文案”后两个正式输入值不变。再次生成并选择“采纳 AI 草稿”后，标题与描述可见地替换为建议；保存、刷新并返回内容步骤后值仍持久化。再切换 fixture 到合成503失败，页面显示失败状态，标题/描述仍在且可编辑，编辑后草稿保存成功。全程未保存发布计划、未触发渠道写入。
- 计时（UTC）：P66从首个浏览器操作至闭环完成共8分34秒（2026-10-30 18:36:50–18:45:24）；含首轮合成接口配置故障与 fixture 校正，首轮与复验时长无法从现有记录可靠拆分，按完整闭环累计一次。
- 正式 React 迁移基线由169/288更新至170/288。累计103次点级执行；完整通过点级时间35小时33分24秒，部分/失败点级时间1小时24分06秒，总点级计时36小时57分30秒；P62未计时中断记录保留。验收手册勾选状态未改。
- 本点未修改应用源码；使用 `/private/tmp/react-p66-*` 合成数据、凭证根、UV 缓存、独立 fixture 数据库及 P64 合成静态资源。未运行应用测试；fixture 控制请求退出码0，真实浏览器验收通过。未读取真实敏感路径、生产数据、凭证或真实渠道，未提交、推送或部署。

### 2026-10-31 P67 商品属性多类型控件与清空验收

- 首轮真实浏览器发现缺陷：官方 `number_unit` 属性被渲染为纯文本输入，单位不能按官方候选操作；`multi_select` 被误呈现为可编辑单选，可能把用户误导成已完整填写。
- 修复：有官方允许单位的数值单位字段分开显示数值与单位下拉，继续按既有字符串格式持久化；已知不支持编辑的 `multi_select` 改为只读并明确说明原值保留、待核对。对单位不合法的历史值保留只读提示。新增定向回归覆盖单位改变、必填数值清空、multi_select 保留。
- 真实浏览器闭环：在仅本机合成账号/商品/类目运行态中，录入 Material、Color 自定义值，使用官方单选 `Formato de venta`，为 Largo 输入55并选择 `cm`；将必填 Talla 清空后显示必填提示；`multi_select` 显示只读待核对说明。保存草稿、离开后回到内容步骤并刷新，数值55、单位cm、自定义文本、官方枚举与必填空值均恢复一致。截图与无障碍树核对完成。未保存发布计划，未调用渠道写入。
- 回归验证：`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p67-unit-data-20261031 COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p67-unit-secrets-20261031 npm test -- src/features/publish-attributes/PublishAttributesSection.test.tsx`（`commerce-ops/frontend`）退出码0，17/17通过；`npm run typecheck`退出码0；`npm run build`退出码0，230模块；`npm run stage-build -- /private/tmp/react-p64-static-root-20261031/frontend`退出码0。新增测试在修复前曾按预期失败，确认旧行为可复现。
- 计时（UTC）：P67 2026-10-30 18:49:27–18:58:45，用时9分18秒，覆盖首轮发现、最小修复、定向检查及真实浏览器复验；初验与修复闭环没有可追溯的独立边界，故合并记为一次。
- 正式 React 迁移基线由170/288更新至171/288。累计105次点级执行；完整通过时间35小时42分42秒，部分/失败点级时间1小时24分06秒，总点级计时37小时06分48秒；P62未计时中断记录保留。验收手册勾选状态未改。
- 修改限于 `PublishAttributesSection.tsx`、`publishAttributes.css`、`PublishAttributesSection.test.tsx` 与正式证据台账；运行态、secrets、UV 缓存、fixture 数据库、服务和静态资源均在 `/private/tmp/react-p67-*` 合成环境。未访问真实敏感路径、生产数据、凭证或真实渠道，未提交、推送或部署。

### 2026-10-31 P68 商品共用属性与 SKU 维度重叠验收

- 初验发现完整变体组合重复时，内容保存、价格步骤及“保存计划并关联草稿”均未阻断；仅检查维度集合和单 SKU 内重复字段不足以保护 SKU 组合唯一性。
- 修复：前端按完整启用维度建立规范化组合签名（NFKC、去首尾空白、折叠空白、es-CL 小写）；重复完整组合给出涉及 SKU 的可见错误，并在创建计划请求前拒绝。共享的单列值仍允许，只要完整组合不同。Mercado Libre payload composer 加同等规范化唯一性检查，使用既有 `variation_invalid` 原因 fail closed。
- 定向验证：前端 `npm test -- src/features/publish-submit/submitModel.test.ts` 11/11通过、退出码0；后端 `uv run --project commerce-ops pytest -q commerce-ops/tests/test_mercado_payload_composer.py` 49/49通过、退出码0。`npm run typecheck`、`npm run build`（Vite 230 modules）及 `npm run stage-build -- /private/tmp/react-p64-static-root-20261031/frontend` 均退出码0；新增用例先验证旧行为失败。
- 真实 React 浏览器复验：在两个合成 SKU 上设相同 Color=Rojo、相同 Talla=S，保存并进入计划确认后，页面指出两 SKU 完整组合相同；该次没有发出 `POST /api/v1/channel/plans`。将第二个 SKU 改为 Talla=M 后，相同 Color 与不同 Talla 可成功关联合成计划草稿。未准备图片或提交发布；所有请求仅到本机 fake 服务。
- 计时（UTC）：2026-10-30 19:00:06–19:20:49，共20分43秒；包括首轮失败复现、合成夹具调整、缺陷修复、定向测试/构建和浏览器闭环，阶段无法可靠拆分，计为一个闭环。全批日历跨度更新至 2026-10-30 19:20:49 UTC。
- 正式 React 迁移基线由171/288更新至172/288。累计107次点级执行；完整通过时间36小时03分25秒，部分/失败点级时间1小时24分06秒，总点级时间37小时27分31秒；P62未计时中断记录保留。验收手册勾选状态未改。
- 改动限于 `submitModel.ts`、`mercado_payload.py`、对应前后端测试及验收证据。运行态、凭证根和 UV 缓存使用 `/private/tmp/react-p68-*` 合成路径；浏览器通过真实交互验收。未读取真实敏感路径、生产数据、凭证或真实渠道；未提交、推送或部署。

### 2026-10-31 P69 S06 成功结果、部分建议与人工锁定字段验收

- 首轮合成任务返回202后，前端发现创建响应缺少 `hero_version_id` 并按上下文不匹配进入 UNKNOWN。通过“核对原请求”对账后没有盲目重发；定位到临时 fake 响应字段缺失，仅在 `/private/tmp` 修正夹具并重启服务，再用新草稿与新主图上下文继续。
- 真实 React 浏览器验证：先查看证据，页面明确无独立授权的来源证据；合成建议任务成功，显示6项已应用、所有建议可编辑，2条不在当前官方 Schema 中的 `PATTERN_NAME` 建议保留为待复核。必填 `Talla` 仍显示未填写，未依据返回键数宣称完成。
- 锁定与重试：先手工输入第一个 SKU 的 `Color=Rojo manual`，页面标记“人工修改”；AI 建议填入第二个 SKU 的 `Rojo lunares`，并保留第一个 SKU 原值。点击“重新分析”产生新合成任务后再次核对，人工值仍未被覆盖，待复核建议仍可见。
- 缺项及持久化：定位未填写的必填 `Talla`，从官方下拉选项选 `S`；保存草稿并刷新后，`Talla=S`、人工 Color 以及 AI 建议 Color 均保持一致，未映射建议仍在只读待核区。仅保存本地合成草稿，没有创建计划、准备图片或提交渠道。
- 计时（UTC）：2026-10-30 19:22:12–19:27:58，共5分46秒；包括首轮夹具上下文错误、原请求核对、临时夹具修正/重启及最终真实浏览器闭环，无法可靠拆分，按闭环一次计时。
- 正式 React 迁移基线由172/288更新至173/288。累计109次点级执行；完整通过时间36小时09分11秒，部分/失败点级时间1小时24分06秒，总点级时间37小时33分17秒；P62未计时中断记录保留。验收手册勾选状态未改。
- 本点未修改正式源码；只修正 `/private/tmp/react-p68-fixture-20261031.py` 合成响应。数据、secrets、服务与浏览器均为本机测试范围；没有访问真实敏感路径、生产数据、凭证或真实 AI/渠道；未提交、推送或部署。


### 2026-10-31 P70 草稿与最新商品/包装版本不一致

- 结果：未通过。首轮夹具辅助路由没有身份状态，返回500；修正仅位于 `/private/tmp/react-p68-fixture-20261031.py` 后重启，并重建合成草稿继续验收。
- 合成版本变化：草稿保存于 Revision `rev-rojas`、包装 `fixture-pack-12` v1（12件、STD/ROJ）；随后夹具推进到 `rev-rojas-v2`，包装版本2（6件、STD），商品名称变化并移除 SKU `CAL-0001-ROJ`。
- 真实 React 浏览器结果：页面只给通用 Revision 提示；旧包装显示“原包装待核对”，包装选择与主图控件全部禁用。已移除的 ROJ 只显示为不在当前活动工作区并保留草稿值，没有字段变化/失效清单或进入复核的明确入口。人工标题 `Texto manual P70 - prueba`、描述及 Color/Talla 值保留；但进入价格步骤后，旧包装价格 CLP 8990、数量 Q=2 仍保留且可继续，无需重新确认。该合成包装没有绑定 Hero，因此旧主图快照的重新验证子场景未能建立；不能据此判通过。
- 未创建 Listing Plan、未触发渠道写入。当前缺少可审查的差异复核流程；该行为违反 P70 对变化清单、手工内容保留及旧价格/图片/Schema 复核的要求。
- 计时（UTC）：2026-10-30 19:31:22–19:46:21，共14分59秒，包含首轮夹具修正、重启与合成草稿重建；计为2次点级执行。
- 正式通过基线维持173/288，不变。累计111次点级执行；完整通过时间36小时09分11秒，未完成/部分验证时间1小时39分05秒，总点级计时37小时48分16秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:46:21 UTC。
- 本点未修改仓库应用源码；合成数据、服务和静态资源均在 `/private/tmp/react-p68-*`、`/private/tmp/react-p64-static-root-20261031/frontend` 范围，secrets 根为 `/private/tmp/react-p68-secrets-20261031`。未访问真实敏感路径、生产数据、凭证或真实渠道；未提交、推送或部署。


### 2026-10-31 P71 发布内尺码扩展入口

- 结果：未通过/部分验证。发布草稿内容步骤没有通往尺码配置的入口；该功能只在独立 `/products/{productKey}/styles` 页面呈现。该页面的款式管理子区在本机合成渠道夹具中返回404；尺码配置区本身加载成功。
- 真实浏览器操作：对合成 Revision `rev-rojas-v2` 将尺码从 `M, S, XL` 改为 `M, L, XL`，预览显示目标3个 SKU、复用2、新增1，且明确标注 `L` 为“新增 SKU（保存时分配）”，没有把尺码表行误作 SKU。当前所有候选来源均缺少详情图；选择 READY `hero-paris-0001` 后仍显示缺图/主图覆盖阻断， “预览并确认配置”保持禁用。未发送写请求，因此取消及合法保存后的刷新验证无法完成。
- P71 的发布内入口断言未通过；预览计数及 SKU/尺码区分断言通过。不能将此点记为正式通过。
- 计时（UTC）：2026-10-30 19:47:35–19:49:15，共1分40秒，1次点级执行。
- 正式通过基线维持173/288，不变。累计112次点级执行；完整通过时间36小时09分11秒，未完成/部分验证时间1小时40分45秒，总点级计时37小时49分56秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:49:15 UTC。
- 本点未修改仓库应用源码；只使用 `/private/tmp/react-p68-*` 合成数据与服务、`/private/tmp/react-p64-static-root-20261031/frontend` 静态资源和 `/private/tmp/react-p68-secrets-20261031` 假凭证根。未读取真实敏感路径、生产数据或凭证，未调用真实渠道；未提交、推送或部署。


### 2026-10-31 P72 S14 价格阻断计划克隆

- 结果：部分验证，未通过。当前 React 合成夹具没有 `blocked_price_changed` 状态的计划；打开的 `pln-ml-blocked` 实际状态为“已确认”，其单项提交因库存而阻断，不能冒充价格变化阻断场景。
- 真实浏览器显示该只读结果页没有“克隆为新草稿并编辑”入口；页面明确仅展示结果状态。未创建新草稿，也没有改变/执行原计划。由于没有准确的合成源计划，本点的克隆后摘要、补价、刷新和来源回溯不能验证；不能用库存阻断替代。
- 计时（UTC）：2026-10-30 19:50:25–19:50:49，共24秒，1次点级执行。
- 正式通过基线维持173/288，不变。累计113次点级执行；完整通过时间36小时09分11秒，未完成/部分验证时间1小时41分09秒，总点级计时37小时50分20秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:50:49 UTC。
- 本点未修改仓库源码；仅使用本机临时合成运行态及真实 React 浏览器。未访问真实敏感路径、生产数据、凭证或真实渠道；未提交、推送或部署。

#### 修复复验通过

- 真实浏览器 Publisher 在合成 `blocked_price_changed` 结果页克隆出新草稿，核对来源计划 ID、新草稿状态和内容；已把沿用但过期的合成 SKU 售价改为当前合成价，保存并刷新后价格与数量保持。返回来源计划手动刷新后仍为价格阻断；没有确认/发布。草稿刷新后仍保留 16,490 CLP 与数量2，另一 SKU 仍为16,990 CLP与数量1。
- 定向测试21项通过，TypeScript 检查、构建、临时静态暂存和 `git diff --check` 均退出0。除克隆沿用价格/数量提示修正外，还验证 503 后组件卸载/重挂载会复用 `sessionStorage` 中同一幂等键，避免未知结果后重复创建。
- 计时（UTC）：2026-10-30 21:39:56–21:59:49，共19分53秒，1次修复复验闭环；首轮24秒仍计入部分验证，P72累计20分17秒。
- 正式通过基线176/288→177/288；累计121次点级执行；完整通过时间37小时41分42秒，未完成/部分验证时间1小时42分53秒，总点级计时39小时24分35秒；全批跨度截至2026-10-30 21:59:49 UTC。
- 前端命令显式设置 `COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p72-validation-data`、`COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p72-validation-secrets`；浏览器使用 `/private/tmp/react-p72-product-runtime-20261031-run7`、`/private/tmp/react-p72-channel-runtime-20261031-run7` 合成运行态与本地假账号；静态资源为 `/private/tmp/react-p72-static-root-20261031/frontend`。未访问用户打开的 8797 标签、真实敏感路径、生产数据或凭证，也未调用真实渠道；未提交、推送或部署。


### 2026-10-31 P73 S07 混合任务状态筛选与历史

- 结果：未通过/部分验证。React 预览首页只提供预览信息页以及只读计划结果入口；`App.tsx` 没有任务/Job 列表路由，页面没有“全部/待处理”筛选、手动刷新任务、展开历史尝试或回到账号的操作。
- 浏览器打开合成 React 首页，确认导航仅展示预览信息，没有 S07 任务列表入口；计划结果页也明确只读，不包含任务筛选。因缺少该界面，无法执行完整的筛选与历史核对路径。未触发任何写入。
- 计时（UTC）：2026-10-30 19:51:36–19:51:54，共18秒，1次点级执行。
- 正式通过基线维持173/288，不变。累计114次点级执行；完整通过时间36小时09分11秒，未完成/部分验证时间1小时41分27秒，总点级计时37小时50分38秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:51:54 UTC。
- 本点未修改仓库源码；使用本机 `/private/tmp/react-p68-*` 合成服务和浏览器。未读取真实敏感路径、生产数据或凭证，未调用真实渠道；未提交、推送或部署。

#### 修复复验通过

- 结果：通过。账号任务页从真实账号详情响应读取扁平计划、提交和 Job 列表；“全部”包含成功、排队和失败项，“待处理”隐藏成功项，返回“全部”后成功任务仍在；手动刷新后各项仍显示。展开失败项能核对最近尝试、错误码、计数与对应 Job；计划链接打开正确计划，结果页显示相同账号键和计划 ID，返回后回到正确账号任务页，刷新仍保留任务。
- 尝试历史边界：账号详情接口只公开 `attempt_count` 与 `latest_attempt`，没有完整 `attempts` 数组；界面明确展示“最近尝试”并说明限制。本点核验了最新尝试详情，未将它表述为完整尝试历史。
- 严格复核发现待处理筛选曾把 `confirmed` 提交状态列入；已按后端开放状态规则排除，并增加确认态边界断言。
- 验证：前端定向测试3个文件、33项通过；`npm run typecheck`、`npm run build`、`npm run stage-build -- /private/tmp/react-p73-static-root-20261031/frontend`、`git diff --check` 均退出0。首次 stage-build 因临时目标目录不存在退出1，创建空目录后重跑退出0。
- 计时（UTC）：2026-10-30 22:10:35–22:15:24，共4分49秒，1次修复复验闭环；此前本点18秒未通过尝试仍计部分时间。
- 正式通过基线由177/288更新至178/288；累计122次点级执行；完整通过时间37小时46分31秒，未完成/部分验证时间1小时42分53秒，总点级计时39小时29分24秒；全批跨度截至2026-10-30 22:15:24 UTC。
- 代码涉及 `App.tsx` 账号任务路由、计划结果页回账号链接及测试、新增账号任务页/样式/测试。命令显式设置 `/private/tmp/react-p73-validation-data` 与 `/private/tmp/react-p73-validation-secrets`；浏览器和接口使用本机合成账号、合成计划与 Job。未读取真实敏感路径、生产数据或凭证，未调用真实渠道；未访问 8797 用户标签，未提交、推送或部署。


### 2026-10-31 P74 S14 恢复草稿与差异确认

- 结果：未通过。真实 React 浏览器打开合成 UNKNOWN 发布任务 `pln-ml-unknown`；页面显示待核对任务与诊断/最近尝试详情，但明确提示本页没有发布、重试、恢复或对账写入操作，并要求转旧版处理。没有 React 恢复草稿入口、可勾选修复项、新旧差异摘要或理由/风险确认表单。
- 未执行任何写入或重发；因为入口不存在，无法继续本点的恢复提交与源项不重发验证。
- 计时（UTC）：2026-10-30 19:52:12–19:52:25，共13秒，1次点级执行。
- 正式通过基线维持173/288，不变。累计115次点级执行；完整通过时间36小时09分11秒，未完成/部分验证时间1小时41分40秒，总点级计时37小时50分51秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:52:25 UTC。
- 本点未修改仓库源码；仅使用本机临时合成服务与真实 React 浏览器。未读取真实敏感路径、生产数据或凭证，没有真实渠道写入；未提交、推送或部署。


#### P74 修复复验部分验证

- 结果：部分验证。Paris 合成来源计划 `pln-paris-recovery-v2` 的 React 结果页显示恢复入口、4 个来源销售项、可恢复项选择及在途恢复草稿；创建恢复草稿后刷新，页面显示来源快照匹配及结构化新旧差异（变体属性、SKU/价格/数量/媒体），对象值正确显示 JSON，不再出现 `[object Object]`。新草稿仅包含选中的失败 SKU `CAL-0001-ROJ`；旧版最终确认页中成功项 `CAL-0001-STD` 保持禁用且未进入恢复范围，确认原因字段可见。草稿不会确认发布或调用渠道。
- 最终发布未提交：合成渠道图片尚未 READY，确认按钮禁用；分类拒绝也须在最终确认前处理。本次仅通过恢复草稿及差异确认。
- 计时（UTC）：首次部分验证 2026-10-30 22:34:27–22:35:39，共1分12秒；修复复验 22:36:33–22:42:38，共6分05秒。2次执行，本轮部分验证累计7分17秒（首次1分12秒、修复复验6分05秒）。更早的13秒入口缺失尝试已计入既有总数。
- 验证：定向测试2个文件、32项通过；`npm run typecheck`、`npm run build`、`npm run stage-build -- /private/tmp/react-p74-static-root/frontend`、`git diff --check` 均退出0。首次 stage-build 因目标目录不存在退出1，创建后重跑通过。
- 正式基线维持178/288；累计124次点级执行；完整通过时间37小时46分31秒，未完成/部分验证时间1小时50分10秒，总点级计时39小时36分41秒；全批跨度截至2026-10-30 22:42:38 UTC。原验收手册勾选状态未改。
- 使用本机 `/private/tmp/react-p74-*` 合成服务、Application/SQLite 数据、假适配器和静态资源；未访问真实敏感路径、生产数据或凭证，未调用真实渠道，未提交、推送或部署。


### 2026-10-31 D16 商品资料旧锚点导航

- 真实 React 浏览器通过 `#detail-styles` 旧锚点进入 `/preview/react/products/calzas-rojas/styles`，保留同一商品键；`#detail-channels` 被安全移除并回到 `/preview/react/products/calzas-rojas`，商品身份及 Revision 保持；再从资料页进入“款式与变体”并使用浏览器返回，返回同一商品资料页。
- D16 导航与不制造死链接断言通过；合成结构页里的款式管理子区仍返回404（本机渠道 fixture 未装配这两个管理 API），属于本点以外的环境限制。没有新增或伪造渠道记录。
- 计时（UTC）：2026-10-30 19:54:56–19:55:37，共41秒，1次点级执行。
- 正式 React 迁移基线由173/288更新至174/288。累计116次点级执行；完整通过时间36小时09分52秒，未完成/部分验证时间1小时41分40秒，总点级计时37小时51分32秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:55:37 UTC。
- 本点未修改仓库应用源码；浏览器仅访问本机合成商品与临时服务。未读取真实敏感路径、生产数据或凭证，未触发写入；未提交、推送或部署。


### 2026-10-31 D17 历史商品恢复停售与恢复销售复验（未完成）

- 真实 React 浏览器进入“历史商品”页，页面显示 0 项、无匹配商品。临时合成 fixture 仅有两件活动商品，商品管理恢复 API 在此环境不可用；缺少可安全演示的归档/停售商品。
- 未尝试伪造或改变商品状态，因此“恢复到停售”与“恢复销售”两阶段、旧计划不自动重发及阻断原因定位均未验证。本次为未完成复验，不影响此前已有正式采纳记录。
- 计时（UTC）：2026-10-30 19:56:04–19:56:54，共50秒，1次点级执行。
- 正式 React 迁移基线维持174/288。累计117次点级执行；完整通过时间36小时09分52秒，未完成/部分验证时间1小时42分30秒，总点级计时37小时52分22秒。P62未计时中断记录保留；验收手册勾选状态未改。全批日历跨度更新至2026-10-30 19:56:54 UTC。
- 本点未改应用源码；仅查看本机临时合成数据与 React 浏览器。未读取真实敏感路径、生产数据或凭证，没有触发写入；未提交、推送或部署。


#### D17 追加实操（维护只读阻断）

- 真实 React 浏览器使用 Admin 合成身份进入 `zapatilla-sin-imagen` 商品资料；初始商品管理查询返回 active 且允许 archive。填写合成理由并确认移入历史区后，Application 返回 HTTP 403，页面明确显示“系统当前处于维护只读模式”，输入与确认保留。未发生状态变化，因此未继续“恢复到停售/恢复销售”；没有自动重发或渠道调用。
- 计时（UTC）：2026-10-30 22:46:16–22:47:47，共1分31秒，1次部分验证；D17 已知两次操作累计2分21秒。正式通过基线维持178/288；累计125次点级执行；完整通过时间37小时46分31秒，未完成/部分验证时间1小时51分41秒，总点级计时39小时38分12秒；全批跨度截至2026-10-30 22:47:47 UTC。
- 仅使用本机商品目录 fixture 创建的临时 Application/SQLite 数据、Admin 合成身份和真实浏览器；无代码修改。未绕过维护门禁，未访问真实敏感路径、生产数据或凭证，未调用渠道，未提交、推送或部署。


### 2026-10-31 P70 草稿与最新商品/包装版本不一致（修复复验通过）

- 复验闭环：合成草稿从 Revision `rev-rojas`、包装 `fixture-pack-12` v1（12件，STD/ROJ）开始；夹具推进到 `rev-rojas-v2`、包装 v2（6件，仅 STD）并移除 ROJ。真实 React 浏览器检测版本漂移并暂停继续，给出 Revision、包装、保留/移除 SKU 与需清空数据的具体差异。取消确认后原快照仍完整；确认后绑定新版本，价格、数量、Hero 清空，人工标题、描述及有效 Color/Talla 属性保留。
- 保存并刷新后，目标页仍是 `rev-rojas-v2`、6件包装、活动 SKU `CAL-0001-STD`；Hero 未绑定并明确阻止后续提交。内容页重新读取当前属性，人工值仍在。售价/库存页的价格和数量均为空、占用为“—”，N=6；没有创建 Listing Plan 或执行渠道写操作。
- 修正仅限 `/private/tmp/react-p68-fixture-20261031.py`：让合成服务的 Revision 查询跟随夹具当前版本，并为本点提供合成 READY Hero 绑定。初次失败的夹具时间仍计部分时间，没有盲目重发未知请求。
- 计时（UTC）：2026-10-30 20:00:33–21:00:43，共1小时00分10秒；1次点级执行。此前 P70 未通过14分59秒留在部分时间。正式通过基线由174/288更新至175/288；累计118次点级执行；完整通过时间37小时10分02秒，未完成/部分验证时间1小时42分30秒，总点级计时38小时52分32秒。全批日历跨度更新至2026-10-30 21:00:43 UTC。验收手册勾选状态未改。
- 定向前端测试66项通过，`npm run typecheck`、`npm run build`、`npm run stage-build` 通过，`git diff --check` 通过；本地浏览器/API/数据/secrets 均为合成环境。未读取真实敏感路径、生产数据或凭证；未创建计划、调用真实渠道、提交、推送或部署。


### 2026-10-31 P71 发布内尺码扩展入口（快速复核未通过）

- 在合成发布草稿第2步的真实 React 无障碍树中，只看到渠道属性、类目、AI 属性建议及标题/描述，没有进入商品“款式与变体/批量配置尺码”的入口；渠道 `Talla` 下拉不等于内部尺码配置。P71 仍未通过。
- 本次仅切换草稿步骤并检查可见控件，没有改变 Product Revision、SKU 或媒体，也未触发渠道写入；P71 首次1分40秒未通过记录保留。
- 计时（UTC）：2026-10-30 21:03:25–21:03:48，共23秒，1次追加复核；P71累计未通过/部分验证2分03秒。正式通过基线维持175/288；累计119次点级执行；完整通过时间37小时10分02秒，未完成/部分验证时间1小时42分53秒，总点级计时38小时52分55秒。全批日历跨度更新至2026-10-30 21:03:48 UTC。
- 未修改源码；浏览器仅访问本机合成草稿。未读取真实敏感路径、生产数据或凭证；未创建计划、调用真实渠道、提交、推送或部署。


### 2026-10-31 P71 发布内尺码扩展入口（修复复验通过）

- 代码修复：发布草稿第2步增加“配置商品尺码”新标签入口，跳转当前商品的款式与变体锚点；明确说明内部 SKU 尺码与渠道 `Talla` 属性不同，并提示返回核对 Revision 与 SKU。无 `productKey` 时不显示入口。相关文件：`commerce-ops/frontend/src/features/publish-draft/PublishDraftPage.tsx`、对应定向测试。
- 真实 React 浏览器从合成发布草稿进入新标签，确认 URL 为 `/preview/react/products/calzas-rojas/styles#size-configuration-title`，草稿标签仍保留原 ID。尺码配置页对两种活动颜色 `rojo`、`negro` 预览 `s,m`：4 个目标 SKU、复用3、新增1、归档0。页面将新增组合明确显示为新 SKU，而非尺码表行。
- 取消路径：离开确认步骤返回商品资料并刷新，商品仍为 `rev-calzas-2`、3 个活动 SKU。重新预览并确认保存后，新增 `CAL-0001-NEG-S`；刷新尺码页，Revision 为 `6e36391123a3f24267dada22814607271a56ea2d7b2c6d1e788c0ff6962360e1`，显示4个活动 SKU，且预览复用4个已有组合、无新增/归档。再次刷新后草稿 ID、商品身份和标题仍保留，仍位于内容步骤。
- P71 修复复验通过；此前两次未通过记录保留在部分时间。本次用时11分47秒；P71 累计点级计时13分50秒，其中未通过尝试2分03秒、通过复验11分47秒。正式通过基线由175/288更新至176/288；累计120次点级执行；完整通过时间37小时21分49秒，未完成/部分验证时间1小时42分53秒，总点级计时39小时04分42秒。全批日历跨度更新至2026-10-30 21:30:06 UTC。
- 验证证据：`COMMERCE_OPS_DATA_ROOT=/private/tmp/react-p71-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/react-p71-secrets npm run test -- --run src/features/publish-draft/PublishDraftPage.test.tsx`（18项通过，退出码0）；同一临时环境下 `npm run typecheck`、`npm run build`、`npm run stage-build -- /private/tmp/react-p71-static-root-20261030/frontend` 与 `git diff --check` 均退出码0。真实 React 浏览器完成入口、取消不写入、保存、刷新回读和草稿保留检查。
- 本轮仅使用 `/private/tmp` 下的合成运行态、无效凭证根、静态资源与本机临时服务；无真实敏感路径、生产数据、凭证或渠道写入。未提交、推送或部署。
