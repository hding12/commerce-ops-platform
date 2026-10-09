# 已有渠道商品关联实施方案

## 已批准边界

用户批准两个原子能力：查询与预览、确认关联。仅 Admin，独立 `channel.link.read` / `channel.link.write` scope；旧机器凭证不扩权。库存影响另行提交用户确认，本轮不改实物库存、渠道占用、售价或渠道商品，不触发历史订单补扣。用户补充明确本次为一次性机机操作，不开发页面、表单或额外界面提示；仅保持现有渠道查询能读取结果。

## 数据与服务

Application 接收账号、外部 item ID、本地商品和逐个外部变体到内部 SKU 的映射。通过既有凭证解析与渠道 GET 读取验证 seller 归属。名称只能辅助展示；不按相似名称自动确认。

使用独立关联表保存真实来源、商品 Revision、映射、远端关键证据和操作者。不得创建虚假的发布计划、成功 Submission 或冻结发布快照。按用户后续要求，界面统一展示渠道链接，不区分来源；后台保留来源审计。尚未核对库存的关联标为库存待核对，不进入现有自动扣库或库存同步流程。

预览暴露未匹配、重复、占用与版本问题。确认重新检查账号、远端关键指纹及当前 Revision，在事务内检查跨原有发布记录和关联表的外部身份唯一性，写入关联、幂等结果和审计。重复请求返回原结果，冲突拒绝。关联须参与商品归档保护，避免产生悬空渠道关系。

## 实施与验收步骤

1. 编写合成数据失败测试：跨账号、映射不完整或重复、关联冲突、版本变化、远端漂移、幂等冲突、维护模式和旧权限拒绝。
2. 实现 GET Adapter、Application 预览确认、SQLite 迁移/原子持久化；确保零渠道写请求，零库存流水与占用变化。
3. 注册 Web handler 与相同 handler 的机器别名，接入现有组合根与商品渠道状态读取，不开放任意 URL/HTTP 透传。
4. 定向回归、迁移恢复和安全测试；浏览器验证关联在现有渠道状态中可读取、刷新后仍存在。库存未接管状态由机机结果明确返回，本次不新增界面提示。
5. Linux 构建部署经过既有维护门禁、备份、验收与 Admin 恢复写入流程。使用用户指定案例先预览，只有映射证据充分才确认；不确定项交用户决定。
6. 回读核验唯一关联、全部变体、审计和数据未变，形成使用合成示例的可复用操作指导。真实执行证据保留在受限运行目录，不把真实店铺数据写入仓库文档。

## 入口对照

界面与机器入口均通过同一 Application；读取与确认 scope 分离，首版均仅 Admin。确认关联不等于库存接管。当前接口完成前，不用 SQL、Repository 或临时脚本补写正式关联。

## 操作指导（合成示例）

用户需提供本地商品 key、店铺账号及渠道 item ID；数字片段只能作为候选，须实际查询验证。若远端变体没有可唯一匹配的 SKU，需核对颜色、尺码与图片，仍不明确时让用户确认逐项对应，不能用列表位置匹配。

通过既有受限 SSH 转发和 `commerce-ops ops` 客户端访问；签发、过期与撤销沿用 [运维指导](operations.md)。本能力 scope 不能替代商品、库存读取 scope，按实际组合操作另授最小权限。不要把 token 放命令参数、聊天或日志。

1. `discover` 检查凭证实际能力；读取商品事实、库存工作区和现有关联，冻结当前 Revision/SKU。
2. 调用 `channel.external_listing_association_preview`，path params 为 `{"product_key":"synthetic-poncho"}`，初次 body 可用 `{"channel_account_key":"synthetic-account","external_listing_id":"MLC123456","mappings":[]}`。
3. 逐项建立 `mappings`，每项包含 `external_variation_id`（无变体 item 用 null）和 `internal_sku`。再次预览核对 owner、完整覆盖、重复关联与未决工作；保留返回的商品 Revision 和远端指纹。
4. 调用 `channel.external_listing_association_confirm`，相同 body 加 `expected_revision_id`、`remote_fingerprint`，并使用该次操作固定的 `--idempotency-key`。账号错误、版本冲突、结构变化或不完整必须先解决；不换 key 盲目重试。
5. 结果未知时，先读取商品渠道关联；已提交请求保持原 body/key 核对。确认后回读链接与所有 SKU、审计和库存不变，检查商品页显示。
6. 库存接管、历史补扣与渠道数量修改另行列明每 SKU 影响并向用户确认；本操作不执行这些动作。临时凭证完成后撤销。

平台查询依据：[商品读取](https://developers.mercadolibre.com.do/es_ar/publica-productos)、[变体属性读取](https://developers.mercadolibre.com.mx/es_mx/variaciones)。本轮只调用 GET，不发布或修改平台商品。
