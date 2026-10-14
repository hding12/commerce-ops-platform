# 固定组合预检与尺码行修复验收

- 修复提交：适配器 b9b61e8（主线 f04532c）；页面与 Application 4162aee（主线 9b5dfda）。
- 组合媒体由既有 Application 主图、详情图与准备状态校验，不再误要求单件 Hero Version 引用；真实缺主图/详情图仍阻断。
- 全组件在同一历史计划中有一致尺码映射、当前类目/尺码表一致且官方行仍有效时，新建和恢复草稿自动补空行；已有值保留。不匹配时提供整套行控件。
- 预检只将允许清单中的错误码转换为可操作提示，不泄漏原始上游错误。
- 定向测试：适配器 test_v2_adapter.py 146 passed；平台 test_channel_plan_checks.py 63 passed；test_channel_content_prefill.py 与 test_channel_frontend_contracts.py 85 passed。JS 语法与 diff 检查通过。
- Chrome + 合成服务验收：单件、同款多件套、固定组合均保留 15 项刊登字段；固定组合自动选中一致行，未调用正式发布。
- 2026-10-14 部署四个文件，严格补丁与备份成功；四文件 SHA256 与验收源码一致。页面资源 bundle-preflight-v4，Web/Worker/Caddy active，write_enabled，schema 46/46，无 pending journal。
- 已授权的草稿修复经受控机机入口完成；只补缺失尺码映射，其他文案、价格、数量和图片未变。回读仍为 draft，媒体就绪。未确认正式发布。
- 开发测试仅使用临时合成数据；生产核查仅经授权入口，不读取凭证正文或直接修改数据库。
