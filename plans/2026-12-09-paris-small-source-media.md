# Paris 小图拒审修复

## 范围

既有 `paris-outpaint-v1` 保持原合同：来源必须是至少 1000×1000 方图，输出使用同宽、7:5 纵版 PNG，来源像素无损保留。

新增 `paris-outpaint-v2`，仅用于 800px 及以上的方形来源。输出宽度为 `max(1000, source_width)`，高度为 `ceil(width × 7 / 5)`；来源原像素贴在顶部并水平居中，禁止缩放、裁切或改色，输出必须为无损 PNG。来源与派生文件在准备、预览、Worker 公开读取及 SQLite 证据验证中绑定同一 profile。

用户另批准独立 `paris-background-v2` 用于裁取商品或拼图中真实商品视图：接受 800px 及以上方形来源，输出宽度为 `max(1000, source_width)`、高度为该宽度的 7/5；每张所选来源都必须提供 reviewed polygon、offset 与派生 SHA 证据。polygon 顶点为 3–128 个原图坐标点，平移后的多边形须完整位于按实际输出尺寸计算的画布内，保护面积至少 90,000 像素；保护区域每个 RGBA 像素必须逐点一致。区域外可由已审核的模型扩图填充，禁止缩放商品；原始 Gallery 资产保留。v1 背景合同不变，profile 显式选择，不由证据参数静默切换。

新 v2/background-v2 和多 SKU 计划的准备命令必须指定成功的 Paris `publish_submission_id`，系统从该发布绑定的单 SKU listing 选择其对应商品 SKU 的媒体。为兼容既有 v1 单 SKU 操作，v1 仍接受 `--plan-id`；多 SKU 计划不能走旧 plan-id 路径。多 SKU 计划可按 listing 分次处理；每次只更新该 listing 已有媒体，不改价格、库存或 SKU。新 profile 的 Hero 标识包含 profile 与该 listing 精确选中来源资产集合，避免不同范围复用错误绑定。

成功的人工发布恢复来源仅在 `completed_manual_retry_parent` 校验父子发布、冻结 payload、账号、listing、计划、Revision 和成功任务后允许使用；确认事务再次核验历史。普通 resubmission、UNKNOWN 或不完整历史仍拒绝。

## 操作

先用 `paris_derived_media.py prepare --publish-submission-id <成功发布ID> --profile paris-outpaint-v2 --prepared-images-dir <审核后扩图目录> --public-base-url <受信HTTPS源> --apply --idempotency-key <唯一键>` 登记派生图和 Hero，再对同一发布执行 preview/confirm。模型生成仅负责外围背景；来源商品像素由本地合成流程原样保留并逐像素验证。

## 官方依据

2026-12-09 已阅读 Paris 官方拒审说明 `https://ayuda.marketplace.paris.cl/rechazo-de-productos/` 与发布最佳实践 `https://ayuda.marketplace.paris.cl/buenas-practicas-de-publicacion/`：IMV 要求纵版尺寸，IM0 表示无图，IM2 要求至少两张图。已阅读官方 OpenAPI 1.0.11：PATCH 需要完整上下文，未声明幂等保证。因而本修复限定为单 listing 媒体更新，并保留现有 UNKNOWN、claim、审计与人工对账保护；不以超时或 5xx 自动重发。

## 共享颜色主图的确认事务

group-only Hero 通过 `hero_color_media_bindings` 读取。预览仅对存在组绑定的源 Hero 查询正式商品上下文，绑定唯一 SKU/variant 的明确组 ID；确认事务要求该组在源/派生 Hero 的哈希对应、源图哈希只对应唯一组，且该 SKU 的冻结发布载荷 position=1 公开图片 URL 精确包含同一源图哈希。旧无哈希来源不据任意颜色组推断，保留拒绝；原直接 Variant 绑定路径不增加该条件。预览与确认失败均不排队、不向 Paris 发送。
