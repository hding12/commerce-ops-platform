# Paris 派生图与已有刊登修复实施方案

用户已批准：生成竖版派生图、先单条验证后继续余项，并要求图片保存到 Commerce Ops；同时修复原计划数量未落实的渠道库存。2026-11-20 进一步明确禁止补白方式，必须使用图像模型扩展背景，严格保留原图区域像素，允许将模型外围背景与原图合成。原图及历史发布快照保留。

## 依据和边界

2026-11-20 查阅官方 OpenAPI 1.0.11：<https://back-dev-portal.ecomm.cencosud.cl/documentations>。`PATCH /v2/products/{id}` 必须完整上下文，`POST /v2/stock` 的 sku 为 marketplace 变体 SKU、quantity 为绝对值。文档示例中 stock 的 v1 路径与声明不同，本实现使用声明的 v2。没有幂等、异步完成时限或 5xx 无副作用保证。

2026 官方培训第 14 页 <https://ayuda.marketplace.paris.cl/wp-content/uploads/2026/04/ModuloProductoCapacitacion-2026.pdf> 要求竖版最小 1000×1400；旧网页允许方图，实际审核也不一致。因此先试点，不承诺改尺寸必然通过。

## 实现

1. 固定 `paris-outpaint-v1`：图像模型生成新增背景，原方图位于上部且不缩放、不改像素，仅向下扩展至约 5:7 的无损 PNG。源图边长至少 1000，输出同宽、高为 ceil(width×7/5)。新增区的接缝处理不得越过原图边界。导入与提交前逐像素验证完整 RGBA 源区；不接受 JPEG 重编码、动画、截断、错误尺寸或任一源像素变化。此前 `paris-portrait-v1` 补白版本不再用于发布。
2. Admin 显式传入受限暂存目录，文件仅以源 SHA 命名的 PNG，拒绝符号链接与超限输入。准备阶段不调用模型、不自动生成替代图，缺图即停止。经既有 GalleryUploadService 登记派生图，文件名记录 profile 和源 SHA；经 HeroMutationService 克隆原主图版本、替换每个活动变体绑定并定稿。所有步骤稳定幂等，失败可续接，不宣称跨步骤事务。详情派生图保存在 Gallery，具体发布选择冻结在新替换 Submission，不改变其他渠道详情图。
3. Admin CLI/Application 预览与确认。仅单 SKU、原成功 Paris 发布来源、完整远端上下文；新 Submission 保存源/派生 SHA、原/新 Hero、profile、尺寸和全部图片顺序；Hero 使用不可变 variant_id，通过 SKU 权威映射与计划 variant_key 复核。SQLite 事务复核身份、Gallery/Hero 归属、幂等、互斥、维护门禁并追加审计。Worker 仅发送一次完整上下文媒体 PATCH，不允许通用重发；UNKNOWN 保持锁定。
4. Paris 抓取入口只公开上述已确认 Submission 明确授权的派生 PNG：精确 submission/hash 路径、30 天授权、GET/HEAD、Host/可信代理检查、无任意目录或 Gallery 访问。经过 Application 验证后才读取 Gallery；Caddy 只为该窄路径绕过浏览器 Basic Auth。旧机器 scope 和其它认证入口不变。
5. 站内图片版本沿用既有 Gallery/Hero UI。渠道索引追加替换版本与提交状态，原 `frozen_hero_version_refs` 不改；界面区分历史发布版本和后续提交版本，不把 HTTP 接收当审核通过。
6. 库存另用 `paris.stock_repair.v1`。仅从远端零恢复到原冻结计划明确数量，精确身份/分页/单仓复核，单次 POST；不改变本地库存及占用。UNKNOWN 不重发。

## 验收和发布

- 合成定向测试：无损原像素校验、导入路径边界、Gallery/Hero 幂等与归属、公开授权边界、原图不变、远端漂移/重复写/5xx、库存精确 SKU/数量/响应完整性。
- 一次 Linux 集成屏障，按现有批准的发布重验方案复用同 schema54/依赖的备份恢复证据，绑定新代码及相关测试；未变项目不全量重跑。
- 真实浏览器验证新图片在素材库/主图版本可见、刷新持久化；所有生产写只用已授权 Application/Worker。
- 先一条刊登：检查实际 CDN 图片、非媒体字段、价格库存、审核状态；通过后才继续其他刊登。需要后台保存送审时如实交接，不能自动反复 PATCH。


## 2026-12-10 已对账不确定记录的限定人工恢复

用户明确接受延迟生效风险后，Admin 原人工恢复入口可接收原始图片提交的
`SEND/UNKNOWN → RECONCILE/UNKNOWN`，当前状态必须为 `needs_review`，且无先前恢复。
只允许这两次尝试与对应的 `channel.update/unknown`、`channel.reconcile/unknown` 两个任务；
额外发送、额外对账、活动任务或不同结果均拒绝。原历史和锁保留，恢复引用记录真实源状态。
仍绑定最新完整远端快照及原派生图片，沿用账号、Revision、CAS、幂等、审计和事务门禁；
最多新增一次人工恢复，结果不确定继续锁定，不自动重发。

官方依据：2026-12-10 核对已保存的 Cencosud Public OpenAPI 1.0.11 的
`PATCH /v2/products/{id}`（https://developers.ecomm.cencosud.com/）。接口未声明
幂等或延迟完成上限，因此只读仍见旧图不代表可安全重发，必须保留显式风险授权。
本次为 C 类兼容代码变更，无 schema 或运行态迁移。
