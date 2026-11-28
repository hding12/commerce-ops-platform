# 已关闭 ML 刊登占用核销：部署验收

日期：2026-11-28。运行提交：`e1a005666fa3ecab8fdd85444cad4a136934368e`。

## 结果

- 已通过原 deploy update 切换，原 enable-writes 恢复写入；system status 为 write_enabled，部署 doctor 全部通过。切换脚本耗时 168 秒、退出码 0（不等同于站点不可用时间）。
- 新增 Admin 独立 inventory.closed_release scope 及预览/确认操作。公网 HTTPS capabilities 与两条实际目标的只读预览验收通过，每条可核销 15 件。
- 实物 on_hand 与原 confirmed_allocated 均保持不变；本次没有执行业务核销、重新刊登、关闭或改标题。
- 新凭证最小 scope 为 inventory.closed_release、inventory.read、channel.read，有效期 30 天，安全交付受限文件；原凭证不扩权，服务器临时凭证副本已删除。

## 验证

- 11 个相关测试文件共 146 passed；最后网关修正后网关/API 定向测试 20 passed（与前者有覆盖重叠）。安全扫描 49 tests OK，diff check 通过。
- 显式临时数据根、凭证根及缓存；没有使用正式数据制作 fixture。
- 候选 13 个运行源码文件与提交一致；依赖、数据库 schema、前端资产不变。API-only，无页面交互变更。
- 按风险分级兼容代码发布，复用原 13 维证据和正式授权入口，无数据库恢复或全量备份。
- 报告哈希：`3b70017faa523d56f824d11d1a311b15aafe2d0fcb937ea46d48e17172cad774`。
- 日志：本机 `/private/tmp/closed-listing-release-20261128/release/`，公网验收结果位于同任务目录。

## 边界

只核销来源明确、单件单 SKU、远端明确关闭且无销量的原生发布链接；完整 UP 关联、库存版本、来源占用、订单和在途任务保护保持。失败不释放，不写渠道。UP 标题补丁只增加销量资格校验，不代表原始标题失败原因已全部复现；已有在线刊登应先使用现有内容预览入口，不先关闭。

使用指导：`docs/operations/closed-listing-release.md`。
