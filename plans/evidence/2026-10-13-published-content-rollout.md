# 已发布标题与描述编辑部署验收

- 2026-10-13 部署代码 `7fd1a70708b36e08e27590353420ee50d8884342`，从 `5909e3f` 升级。正式备份和旧release副本保留；schema45→46、完整性及外键检查通过。只新增独立文案计划/审计/锁表。
- Linux隔离测试149项、安全扫描49项通过；20个安装源码/静态文件与提交内容逐项一致。此前Safari合成验收覆盖批量预览/确认/回读、刷新历史、树形目录/图片弹窗及角色限制。
- 证据包 `/var/lib/commerce-ops-evidence/published-content-7fd1a70`：最终13/13门禁通过，显式enable-writes后复核为 `write_enabled`。Web、Worker、Caddy、销售同步timer及令牌刷新timer均active。该状态仅代表本次检查时点。
- mingyue/dzk的 `/channel/content`、渠道总览、账号查询API及新JS均HTTP200；未使用真实渠道文案作为写测试，未修改库存/价格/图片。旧机器凭证未扩权，新增scope需Admin显式签发。
- 入口：渠道→标题与描述；商品→渠道链接与状态→编辑标题与描述。两入口共用预览/确认，Family名称显示全部受影响链接，描述逐item处理。UNKNOWN只核对，不重复提交。
- 机机能力与约束见 [操作说明](../machine-access/2026-10-13-published-content.md)。没有推送GitHub。
