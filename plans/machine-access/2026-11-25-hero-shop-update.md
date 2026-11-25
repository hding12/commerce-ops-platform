# 主图版本更新机机接口

用户于2026-11-25明确要求同时开放机机入口并部署。复用 [主图更新合同](../2026-11-25-hero-shop-update.md) 的所有渠道范围、SKU/包装匹配、预览、CAS、持久互斥、审计与 UNKNOWN 规则；不增加通用平台 API 透传，不改传统 ML 刊登或商品资料。

## 权限与界面对照

| 操作 | 页面能力 | scope | 最低角色 |
| --- | --- | --- | --- |
| channel.hero_shops | 当前主图可更新店铺 | channel.hero.read | Viewer |
| channel.hero_usage | 当前使用记录 | channel.hero.read | Viewer |
| channel.hero_plan | 查询预览/执行结果 | channel.hero.read | Viewer |
| channel.hero_preview | 生成更新预览 | channel.hero.draft | Publisher |
| channel.hero_confirm | 明确确认更新 | channel.hero.execute | Publisher |
| channel.hero_reconcile | 只读渠道核对并保存结果 | channel.hero.execute | Publisher |

路径 `/machine/v1/channel/hero-updates/products/{product_key}`，后缀分别 `/shops?hero_version_id=...`、`/usage`、`/plans/{plan_id}`、`/preview`、`/plans/{plan_id}/confirm`、`/plans/{plan_id}/reconcile`。三个 POST 必须携带幂等键。preview 输入 `{hero_version_id, account_key}`，confirm 输入 `{expected_version}`，reconcile 输入 `{}`；严格拒绝多余字段与任意 URL。

使用已注册别名，共用浏览器 APIRoute 与 Application，不复制业务流程。旧 channel.publish/content/paris_content scope 均不能调用；不能用浏览器 Cookie/身份头进入机器接口。沿用回环8081、受限 SSH 隧道与凭证认证，公网不开放 machine 路径。

## 启用与操作

本次显式授权后，独立签发 Publisher 身份的三个 hero scope，最长30天，配置 `hero-ops` 入口；现有共享凭证不修改。凭证只通过既有 Admin CLI 写入受限文件并经加密通道安装，正文不输出。签发能力不等于授权修改任意生产商品；每次渠道写入仍须用户明确业务范围。

先 `~/.local/share/commerce-ops/machine-access/hero-ops discover`，再按返回 schema 调用 `invoke channel.hero_shops --params <产品参数JSON> --query <主图参数JSON>`，preview/confirm 分开执行。价格、数量、图片源 URL 不能由调用方传入。未知结果仅查询 plan/reconcile，不换 key 重发。验收使用合成服务；线上只读验证 discover，不提交实际店铺更新。
## 2026-11-26 外部关联兼容补齐

`channel.hero_preview` 复用界面 Application，纳入已确认且逐 SKU 映射有效的外部单件 UP 关联。可选 `listing_keys` 数组仅收窄当前商品/店铺已有目标；1–500 条、不可重复，集合绑定幂等指纹，仍完整核对 UP 的所有远端关联。`hero_usage` / `hero_reconcile` 保留真实 `external:association_id`，不伪造发布来源。现有角色、独立 scope、CAS、审计、生产门禁和 UNKNOWN 保护不变；此入口不创建关联、不接管库存、不提供任意 item ID 透传。
