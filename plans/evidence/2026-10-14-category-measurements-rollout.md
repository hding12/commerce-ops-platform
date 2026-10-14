# 类目推荐与测量资料部署验收

2026-10-14 从 ffd683d 部署至 655d3b9f314afec0d6dfd65da3923ee9af64caaa。部署前正式备份和旧release回滚副本保留；schema维持46，完整性/外键检查通过。

Linux类别/测量/目录/core定向592项、美客多适配器150项、安全扫描49项通过；31个commerce/core/mercado源码和静态产物字节核对一致。真实浏览器合成数据验证页内确认、SKU选择、中文测量项映射、保存刷新、错误数值提示；类别及并发保护沿用本轮前述已验收证据。未在生产执行商品或渠道测试写入。

线上mingyue/dzk发布页、测量脚本与实际可见商品测量查询200。初始检查误用了合成product key（404），已改为从授权商品列表取得可见商品并只核对响应形状；没有改生产商品。13/13门禁通过，system doctor复核write_enabled，Web/Worker/Caddy/销售及token刷新timer均active。

证据包：`/var/lib/commerce-ops-evidence/category-measurements-655d3b9`。已恢复原有写入，旧机器scope不扩权。未推送GitHub。

上线范围：多关键词官方候选、完整路径、模型建议与人工确认；商品资料页独立尺码与测量卡片。公开热销样本尚未获取，尺码表AI草稿/缺项引导尚未完成，不宣称已上线。

磁盘排查：根分区96GB，检查时92GB已用，正式数据3.4GB、备份目录37GB、验收/回滚目录17GB、tmp13GB。清理了确认停用的临时构建源码/release/测试venv/cache，保留正式数据、备份、永久验收与回滚。长期备份保留策略仍需确定，不能靠持续扩容代替清理。
