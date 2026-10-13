# 促销 UNKNOWN 受控恢复部署验收

- 部署源码：`1ee2b56fe4560c403c933be7c7946a23a284ddcc`；上一版本 `cfa4facd5d4475578e7caa71e83309ade2c98f1e`。
- Linux 构建、104 项促销定向/集成测试和49项安全扫描通过；4个运行文件与源码逐字节一致。
- 已完成备份、部署、schema 46 无迁移检查、服务检查和13/13写入门禁验收，恢复原写入模式。远端验收目录：`/var/lib/commerce-ops-evidence/promotion-retry-1ee2b56`。
- 未修改 Web；复用前次真实浏览器验收。两名既有运营用户的页面/账号读取冒烟检查通过。
- 新增仅 Admin CLI 明确授权的单次恢复入口：重新核对候选资格、价格和原参数，保留原 UNKNOWN 快照及审计，CAS、幂等、锁归属和写门禁不变。机器 scope 未扩展，成功行不重发。
- 写入单次等待从15秒调整为30秒；固定分类保留超时/断线/响应丢失原因，不输出原始异常或凭证；不引入自动重发。
- 本轮授权恢复已通过 Application 执行及只读回读闭环；具体业务记录保留在正式计划与审计，不复制进源码文档。
- 官方文档依据：[单品折扣](https://developers.mercadolibre.com.ar/es_ar/trabajar-con-imagenes/descuento-individual)、[活动中心](https://developers.mercadolibre.com.ar/es_ar/trabajar-con-imagenes/central-de-promociones)。10分钟等待为本地保守策略，非官方幂等保证。
- 历史失败缺乏完整官方响应，无法证明仅由日期格式引起。渠道查询可能短暂出现价格已变、活动状态未更新；保持 UNKNOWN 直到只读核对一致。
- 测试仅使用临时合成数据；真实运营操作经用户授权的 Application，不直接修改数据库或平台API。
