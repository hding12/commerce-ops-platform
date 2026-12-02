# Paris 销售面单下载

日期：2026-12-02。官方 OpenAPI 来源：[Cencosud Ecomm API 文档门户](https://back-dev-portal.ecomm.cencosud.com/documentations)，本地已下载完整 OpenAPI `/private/tmp/paris-openapi.json`。接口为 `POST /v2/label/download`，请求 `subOrderNumbers`，成功返回 Base64 ZIP 与 `labelIds`；`false`、幂等性、重试语义及打印状态影响均无官方保证。明确不使用有生成副作用的旧 `/v1` 或 print-label GET。

实现限制为固定官方 origin 和精确 POST 路径，不跟随重定向、不自动重试。下载前核验账号授权与本地子订单归属，只允许单一且待处理的精确映射；远端响应只在 ZIP、PDF、大小、文件路径、CRC 校验成功后返回。未知结果不自动重发，界面提醒核对平台状态。Mercado Libre 仍走 PDF 原链路。

部署影响：C 类兼容代码，无 schema、数据或启动改写。变更增加 Paris 官方下载 POST，请求不保证幂等；发布前应完成构建、维护门禁、路由与真实浏览器核验，部署后观察审计和失败状态。不得用生产写请求做验收。

回滚：恢复旧前端与服务代码并重启应用；不涉及数据迁移或业务数据回滚。已由平台成功生成的面单不会因代码回滚撤销。若调用超时或响应损坏，先在 Paris 平台人工核对，不盲目重复请求。
