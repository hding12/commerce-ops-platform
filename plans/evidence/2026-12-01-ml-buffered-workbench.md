# ML 预约发货待处理修复验收

- 发布代码7f13c5e1（前端8b551c50），C类兼容发布，无schema/同步/库存/渠道写行为变化，恢复write_enabled。
- 根因：已同步的pending/buffered被商家待处理排除且归unknown。严格限定status=pending且substatus=buffered、ME2及drop_off/xd_drop_off/cross_docking；其他pending、未知状态及fulfillment不放宽。
- 共用SQL谓词，预约物流阶段scheduled，前端显示等待平台开放发货；标签原状态门禁保持。子代理草案将pending/buffered错误当作两个status，主代理审查拒绝并纠正后再验收，草案未部署。
- 官方依据：2026-12-01阅读 https://developers.mercadolibre.com.uy/en_us/mercadoenvios-mode-2 的Check product delivery date和Print shipping labels。Chile页面403，同主题官方页明确覆盖Chile；buffering日期表示开放发货/打印日。没有根据搜索摘要替代全文。受控Application回读两目标状态与本地一致。
- 测试：23项工作台/服务/集成＋19项sales_core通过，43项前端测试与类型检查通过；真实Chromium验证全部/ML/Paris切换、卡片/表格、刷新及标签禁用。
- 上线通过Application验证：两目标在全部与仅ML的pending均可见，分别awaiting_shipment与scheduled；unknown均不包含目标，ML unknown总数0。当前统计快照会随同步变化，未复制买家数据或原始响应。
- 13维报告哈希74c5df68e5daad2cf3291a3099338b0138a3e783952f8d13f99d32e95812ee67。实际旧代码回滚包含5a31ef44后端＋f739074e前端，保留此前面单下载修复。
- 记录在/private/tmp/ml-buffered-release与服务器/var/tmp/ml-buffered-fix-20261201；不读取凭证正文，生产诊断仅受控Application读取。
