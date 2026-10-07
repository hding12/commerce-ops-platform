# 渠道审核原因查询补齐

## 目标与边界

沿用已批准的商品渠道模块：进入后按所选渠道、账号自动查询。补充平台审核原因、处理办法、命中位置及查询时间，界面与现有机器 `channel.listing` 同源。这里只读渠道，不自动改品牌、类目、图片，不重新发布。

官方依据：[Manage moderations](https://developers.mercadolibre.com.hn/en_us/javascript/manage-moderations)。读取 `GET /moderations/last_moderation/{item_id}-ITM`；返回的审核记录可包含 `wordings`（REASON、REMEDY）及 `evidences`。字段中的类目或图片是命中证据，不当成平台推荐的新类目或替换图片。

## 实施

1. Mercado Client 与 Adapter 在单链接状态查询中附加一次带既有认证的 GET；按允许字段、有界展平为 `moderation.*` 标量。无账号全量扫描、无自动重试。
2. 审核查询结果独立于商品状态。审核失败仍展示本次商品状态；同一渠道、账号、本地链接和外部 ID 下，可保留旧审核字段，使用独立 `observed_at` 与 `is_stale` 标记。成功空列表清除历史原因，不能解释为审核通过。
3. 既有卡片增加紧凑审核区域：中文摘要、官方原文、官方处理办法（有才显示）；命中位置可展开。失败及历史信息明确标识，所有外部文本按纯文本渲染。
4. 不增加 scope、写操作或数据库迁移；机器读取沿用既有链接读取权限与响应中的 `snapshot.values`。

## 最小字段合同

- `moderation.query_status`: `succeeded` / `failed`。
- `moderation.observed_at`: 最近成功审核查询时间；`queried_at` 可记录本次失败尝试时间。
- `moderation.is_stale`: 0 / 1；`count`: 记录数，最多 5。
- `moderation.{i}.code/id/date_created/reason/remedy`；原因、办法各最多 2000 字符。
- `moderation.{i}.evidence_count` 与 `evidence.{j}.section/text`；每记录最多 5 条，证据文本最多 500 字符。
- 失败 `error_code` 仅固定安全分类，不保存原始错误响应或认证信息。

## 验收

适配器认证路径、正常/空/畸形/HTTP 失败/超时、文本限额及不执行 HTML；读服务身份隔离、历史时间保持、连续失败、新成功清除旧原因；Web 与机器投影同源。真实浏览器验证进入自动查询、品牌/错类原因、失败历史、账号切换和刷新。远端 Linux 定向测试通过后部署，实时核对用户指定链接并区分官方证据与分析推断。

## 运营说明

品牌字段为 Genérica 不等于获得品牌销售授权；平台若识别品牌限制，应核对商品实际品牌及授权，不能用改通用品牌绕过。类目错误须基于真实用途、结构及平台证据重新判断，不能仅以是否看见罩杯决定。创建时接受和后续审核通过是不同阶段，每次状态必须带观测时间。

## 2026-10-08 验收记录

- 运行源码 `d39cf6632173378e9265f025ce688dbbee8586f4`。`ed9d2f2` 的 Linux 集成 380 passed；后续仅补西语明确措辞与图片位置标签，Linux 前端定向 62 passed，退出码均 0。原有两条依赖弃用警告未涉及本次功能。
- Linux 命令：`commerce-ops/.venv/bin/python -m pytest -q -p no:cacheprovider`，380 项路径为平台 `test_channel_read_services.py`、`test_product_channels.py`、`test_channel_api.py`、`test_channel_frontend_contracts.py`、`test_machine_channel_api.py`、`test_channel_composition.py` 与 Mercado `test_v2_adapter.py`、`test_v2_observed_fields.py`、`test_v2_moderations.py`；62 项为两个前端文件。全部使用显式临时数据/凭证根、自建合成数据；无生产渠道写测试。
- 真实浏览器已验：进入自动查询、切换渠道隔离、原因/办法与命中位置展开、forbidden 文案、独立失败历史时间、刷新、空结果不表示通过、单链接详情、西语品牌摘要。最终构建 7 个变更源码/静态文件与源码哈希逐一相符。
- 正式机器入口只读核对指定两商品的 15 条链接，审核请求均成功。真实商品与店铺细节只在任务受控业务证据中保存，不写入仓库。
- 13 项绑定门禁通过，部署后 `write_enabled`；两个既有运营账号可写，系统检查 0 errors / 0 warnings，未认证 HTTP 仍返回 401。本次无商品、库存或渠道发布修改。
- 服务器证据目录：`/tmp/channel-moderation-ed9d2f2`、`/tmp/channel-moderation-d39cf66`，持久门禁 bundle `/var/lib/commerce-ops-evidence/intake-material-d39cf66`（沿用既有部署脚本的目录前缀）。证据仅代表本提交和验收时点。
