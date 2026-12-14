# 商品库存单项后台保存

商品详情页通过原 Web confirm 请求的 Prefer: respond-async 选择后台执行。只限单行；机机和原同步调用不变。预览阶段退出不会提交；确认登记后，服务端先按原版本、权限、幂等键及库存身份取得持久锁，再交给当前 Web 进程的后台任务。校验最新指纹、数量和写门禁后最多发一次，原结果、回读与对账复用已有审计。重放确认只返回原计划。

渠道返回不确定时，在上次核对结束后依次等 2、5、10、20、40 秒走原 reconcile，仅查不写，完整共享组和数量一致才解锁。间隔是本站策略，不假设渠道传播时限。浏览器只查本地计划，成功使用该次 observed；刷新续接时重新读实时库存。两分钟仍未确认时显示行内重新核对。服务进程中断不会自动重放写入，若锁仍保留，需从原计划核对。批量依旧逐项执行。

2026-12-14 复核 [ML User Products](https://developers.mercadolibre.com.ar/es_ar/user-products) 正文不可访问，[Paris 门户](https://developers.ecomm.cencosud.com/) 仅返回 JS 启动页。沿用 [既有资料和合同](../2026-12-08-channel-stock-completion.md)，未新增渠道 API 或重试写入。C 类发布，不改 schema。
