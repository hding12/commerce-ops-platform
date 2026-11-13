# 广告商品成本参考

范围：延续广告只读体验优化，复用已有`POST /api/costing/accounts/{account_key}/listing-estimates`查询。Application已校验交互身份和账号授权，只读已保存预估、不调用报价网关。无后端合同、渠道采集、权限或投放写入变更。

采用Premium的按任务展开和Data Visualization的同口径比较：商品广告详情的对象标题旁提供“成本参考”，原生共享Modal中逐变体、逐日常/活动场景展示，不新增首页卡片或全站导航。只在打开时查询一个商品，加载/失败/空数据各有明确状态，可手动重试；关闭或对象变化取消旧请求。

每份预估显示保存时售价、完整总成本（否则已知小计）、扣广告前毛利、保存时间与过期原因。按该售价和完整成本计算`售价/(售价-总成本)`作为“保本ROAS（预估）”；成本缺失、毛利不为正或预估过期不显示有效阈值。明确这是最近保存预估，非所选广告区间的历史利润；不使用商品总销量乘某个变体成本，不把实际ROAS与阈值自动标为盈利/亏损，也不建议自动调预算。

多变体不合并、不选首个代表整款；金额固定CLP是成本服务合同，不借用广告报表未知币种。费用明细和计算依据按需展开，列表保留估算时间及失效状态。桌面两列数字定义列表，窄屏单列或足够宽的双列；不用图表编码未知利润。

验收：保存成本完整/缺失/过期/非正毛利/多变体/未保存；账号与商品身份匹配；错误可重试、关闭取消、对象切换不显示旧结果；真实浏览器打开、展开、关闭、窄屏操作。仅合成数据和显式临时根。

## 本地验收（2026-11-13）

- 新增6项成本前端测试，连同既有广告用例共6文件66项通过，5.27秒，退出0；`cost-reference-frontend.log`。覆盖条件性阈值、缺失/过期/非正毛利、多变体、账号/商品错配拒绝、失败重试、关闭取消及跨账号旧响应隔离。
- TypeScript、广告目录及共享Modal定向ESLint、Vite构建通过，退出0；`cost-reference-build.log`。无依赖变更。
- 既有成本API/服务定向回归4项通过，1.41秒，退出0；`uv run --project commerce-ops --no-sync pytest -q -p no:cacheprovider commerce-ops/tests/test_costing_web.py commerce-ops/tests/test_costing_core.py -k 'listing_estimates or read_and_calculation_routes or strict_payload_csrf_admin_rules'`，日志`cost-reference-backend.log`。覆盖查询路由、权限/CSRF、已保存预估读取与计划成本投影；无后端代码变更。
- Chrome实际打开商品广告详情→成本参考→展开计算依据，核对采购、平台、物流费用；完整变体显示2,50×，不完整变体显示“成本未齐”，过期变体显示“预估需重算”。空记录和503错误均有可理解状态，重试及Escape/返回按钮焦点恢复通过。
- 390×844视口中dialog的clientWidth与scrollWidth均350px且位于视口内；保存`chrome-390-cost-reference.png`及`chrome-cost-reference-desktop.png`。预览只在本地API边界返回合成成本，不连接真实店铺。
- 证据目录`/private/tmp/ads-ux-audit-20261113/`，测试显式使用其中`data`、`secrets`和`uv-cache`。未读取真实凭证/正式数据、未改后端权限/维护门禁、未部署、未启动子代理。

审查#18现以“CPC + 逐变体已保存成本参考”完成当前事实支持的分析；历史利润、实际广告费用按成交变体归属仍无证据，页面不作该结论。#17后续经既有获批只读报表恢复，见[预算与目标验收](2026-11-13-ads-campaign-reference.md)；官方正文403并未被视为新增采集或历史配置语义的依据。
