# 渠道状态紧凑布局与美客多变体图片实施方案

目标：用户查看美客多当前返回的每个变体图片；各变体可能不同，不以本地媒体替代。保留进入与切换渠道自动实时查询、失败历史快照提示。

架构：现有 Adapter GET item → 标量 ObservedSnapshot → 现有 Listing GET → 只读前端。只扩展标量观测键，不改冻结 DTO、schema、发布/库存/图片写入或安全门禁。不增加逐图 API 请求，不推测图片审核通过。

## 冻结观测键

- `pictures_count` 保留平台 pictures 数组长度；新增 `picture_ids` 为平台商品级图片 ID 按原顺序去重的逗号字符串（空数组不写ID串、以 pictures_count=0 表达；字段缺失不写）。
- `picture.<ID>.url`：仅接受美客多 `pictures` 中该 ID 的 secure_url/url；规范为 HTTPS，主机仅 mlstatic.com 或其子域，禁止 credentials/非默认端口。不能由 ID 拼 URL。不保存 source 或无关响应。ID 仅 ASCII 字母、数字、下划线、连字符，1..128字符。
- `variation.<external_id>.picture_ids`：每个变体返回的 picture_ids 原顺序去重，允许未解析 ID 以便提示；字段缺失不写，明确空数组不写ID串、以 pictures_count=0 表达。`variation.<external_id>.pictures_count` 为合法去重 ID 数。严格按外部变体 ID，不按数组索引。本映射仅可丢弃快照，原图地址不代表审核成功。
- 已知 mapping 数量有界：最多100个商品图片、每个变体最多100个ID（保证ID串不超过既有20000字符标量上限）；拒绝格式错误 token；截断须额外 `.pictures_truncated=1`/`pictures_truncated=1` 标量并在UI明示，不假称完整。渠道正常上限远小于此界限。

## UI 已明确方向

保持现有字体与色彩，8px间距、紧凑行。渠道标签/账号分组不变；Listing顶部显示链接、渠道/本地状态、价格币种、可售/已售和查询时间。技术ID/原始标签折叠到更多详情。错误/过期提示始终可见。

变体表列：SKU/变体、渠道图片（自己的前3张缩略图+总数）、价格、可售、已售。每行图片按钮打开仅该变体的图集，顺序按picture_ids，显示图片序号；关闭/ESC回到触发按钮。窄屏行式布局避免整页横向溢出。商品级图片独立折叠区，不冒充变体图。单成员且无外部变体ID可明确标注“此链接图片”使用商品图片；多成员无ID绝不猜测。

空数组=平台未配置图片；旧快照/字段缺失=未返回图片信息；有ID无可信URL=图片地址未返回，保留ID占位；网络图片失败=加载失败。不用本地媒体/thumbnail兜底。图片安全规则前后端均验证；只浏览器读官方CDN，referrerPolicy=no-referrer，无凭证、无代理下载。

## 实施与验收

1. Adapter任务：rules.py与test_v2_observed_fields.py。先补两变体不同图片、反序、空/缺失/未知ID、恶意URL与有界截断反例，再实现纯映射；运行定向观测与Adapter测试。
2. UI任务：product_channels.js/css、test_product_channels.py、support/product_channels_fixture.py。补紧凑表格/图集/缺失及恶意URL测试；合成fixture提供两个不同变体图片映射。保留异步隔离、陈旧提示、零库存显示、未知值。不可改API/认证/模板外模块。
3. Codex审查边界、集成测试，真实浏览器看两变体图集隔离/关闭与键盘/失败历史/窄屏/切渠道。Linux构建验证打包字节，复用无变更门禁证据，正常部署与enable-writes，重启检查mingyue/dzk。正式渠道只GET，不执行任何平台写操作。

参考官方文档：https://developers.mercadolibre.cl/es_ar/publica-productos/variaciones 与 https://developers.mercadolibre.cl/es_cl/trabajar-con-imagenes 。
