# Paris 复用已有公开图片引用（已批准的受控扩展）

日期：2026-11-20；用户已批准实现并继续上架。范围：解决本次已授权商品在 Paris 两店、每色独立刊登的图片准备阻断。不得据本方案视为已经成功上架。

## 已核验依据

- 官方 OpenAPI：<https://back-dev-portal.ecomm.cencosud.cl/documentations>，版本 1.0.11，2026-11-20 核对保存的官方定义；`POST /v2/products` 的 `variants[].medias[]` 接收 `position/src/name`，`src` 为图片 URL。浏览器检索工具无法打开该 JSON，不作为文档不存在的依据。
- 当前官方 PIM 前端仍使用 BFF `/api/medias/upload-temp`。本次公开 API 认证/商品/属性读取正常，BFF 查询与上传拒绝；请求头大小写、浏览器来源头和业务渠道上下文对照未恢复只读查询。尚不能证明平台内部鉴权根因。
- 经既有 Application 查询核验，本次六张选定图片的内容哈希均与同商品既有 ML 上传记录一致。三个既有 ML 链接的实时读取返回相应公开 CDN 地址。此事实不等于 Paris 已接收图片。
- 官方定义未承诺外链抓取一定成功、处理时限或创建幂等。须在真实创建后只读回查，保留 UNKNOWN，不据一次查询无结果重发。

## 最小实现合同

1. 首版只增 Admin CLI/Application 的预览与确认入口，不新增旧机器凭证 scope，不开放任意 URL 导入。目标仅 Paris，来源仅同商品已有 ML 发布计划和已发布链接。
2. 预览逐图核验：活动目标草稿、当前 Product Revision/主图选择、同商品源计划、已成功上传的精确 SHA-256、源链接中的 picture ID 与 HTTPS CDN URL、颜色/SKU 对应关系。只接受实时源查询返回的 `http2.mlstatic.com` 地址；不猜 URL，不允许重定向到其他域。
3. 图片引用来源须明确持久化为 `existing_public_reference`，携带源账号/计划/链接/图片身份、哈希、目标计划指纹及观测时间。不得伪造 Paris 上传回执或覆盖原 FAILED 历史；图片已准备不等于 Paris 已接收。
4. 确认需 Admin、现有 CHANNEL_PUBLISH、生产可写门禁、目标计划和图片状态 CAS、稳定幂等与原子审计。任何目标 PENDING/UNKNOWN 均禁止代替；历史 FAILED 仅以新的明确来源记录接续。原有默认上传路径保持。
5. 编译冻结实际引用及来源证据；Worker 仍经既有发布流程发送官方 `POST /v2/products`，不新增直接平台写入口，不改售价、数量、类目、SKU、原图或 ML 刊登。
6. 本次先提交一条灰色 listing，核对唯一远端身份、标题、类目、颜色/尺码和至少两张实际图片；成功后继续剩余五条。请求结果不确定只对账，缺图不继续扩大提交，绝不为了恢复而重复创建。

## 验收

- 正例：同商品、同 SHA、合法源链接/URL，保留主图优先及颜色映射。
- 反例：跨商品、源图片身份变化、哈希不符、缺图、任意 URL/重定向、权限不足、只读模式、Revision/图片状态并发变化均在写入前拒绝。
- 保留既有失败历史；UNKNOWN/PENDING 不可替换；同幂等键重放不重复发渠道请求；本地事务失败不留下半成来源记录。
- 回归直接相关媒体准备、仓库/CAS、Paris payload、Worker 发布及生产门禁测试。不重复执行无关 UI 或广告测试。
- 明确区分已创建、图片已验证、平台审核中和前台已上架。

## 需要用户批准的原因

现有媒体合同要求按目标账号上传并以该账号上传记录编译引用；本方案新增来源为另一已发布渠道的公开图片引用。它不是放宽失败/UNKNOWN，也不是已有上传动作的重试。批准后实现并部署该受限能力，再继续本次原价格和数量的发布。

## 实现与部署约束

- 实现增加 schema 54 的独立追加式来源表；原上传表/尝试表不改。来源表与审计在同一事务保存，复核两端计划、账号、上传记录、源链接及前次引用版本。草稿引用有效期一小时；已确认计划保留历史引用。
- CLI：`python -m commerce_ops.cli.paris_public_media preview --target-plan-id <目标> --source-plan-id <来源>`；确认追加 `confirm --expected-fingerprint <预览指纹> --idempotency-key <唯一键> --apply`。只读源查询和图片 GET 均走受控服务/固定 CDN 校验；没有任意 URL 入参。
- 图片实际 GET 只读取 128 字节，验证 JPEG/PNG 特征、MIME 与不跳转；WebP 不符合 Paris 图片格式要求，历史记录保持可读但不得作为新来源。CDN 不支持 HEAD 不能据此认定图片不存在。
- 本次是有新增表的发布，不能套用“schema 不变”的证据复用。先验证正式备份与隔离恢复，再在停服务和全局写锁内用现有 SQLite 迁移器只应用 `(54,)`；完成当前版本完整性、外键、相关测试与 13 维绑定后再 enable-writes。
- 另保留旧业务代码加 schema 54 登记/目标表清单的兼容回滚包；旧代码不消费新引用表。恢复业务写入后不得靠覆盖旧数据库回退。
- 本地直接相关屏障最初 505 通过、6 个迁移表清单断言失败；登记新表后相关 70 项通过，迁移目标/机器恢复边界 191 项通过，最后补丁媒体/来源检查 115 项通过；安全扫描 49 项通过。各轮有重叠，不相加冒充独立测试数量。最终 Linux 构建/验证及正式发布状态另记。

## 同日格式兼容修复

- 官方图片专题 <https://ayuda.marketplace.paris.cl/por-que-no-se-ven-mis-imagenes/> 于 2026-11-20 全文核对：JPG/不透明 PNG，方图至少 500×500。首条实际创建后仅 JPG 到达，WebP 未到达；此前只核对 API URL 参数而遗漏格式专题，不能宣称所有 URL 都可用。
- ML 官方专题 <https://developers.mercadolibre.cl/es_cl/trabajar-con-imagenes> 当前访问受阻，不能冒充已阅读全文。受控只读验证发现 `/pictures/{id}` 返回同一图片 ID 的官方 JPEG derivatives。实现只接受实时返回的同 ID URL，选择符合尺寸的最大 JPG/PNG，保存原 listing URL 与选择尺寸；不猜 URL，不改原图。
- 已创建的单 SKU 来源刊登允许一次补图：必须已有成功 publish、原始公开来源记录、精确相同媒体 ID/SHA 集合和实时远端指纹。Admin 预览/确认，经既有追加式 Submission/Job、事务 CAS/审计、Worker 发送官方 `PATCH /v2/products/{id}`；只含该 SKU medias，不改价格、库存或其它字段，不重建 listing，不改原失败/来源历史。
- 同一 listing 永久只允许一个该补图 claim；超时/断线保持 UNKNOWN，普通状态/图片数量不足以自动确认特定 PATCH 成功，不允许普通 resubmit 绕过。明确接收与图片实际到达分开显示。
- 修复不再增加表、依赖或 UI；复用同日已完成正式备份、隔离恢复和 schema54 证据，补做代码、渠道写保护及当前安装绑定验收。
