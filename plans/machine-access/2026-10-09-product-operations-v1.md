# 商品维护原子机器能力与组合验收

目标：开放已存在界面原子操作，调用方组合完成商品整理；不新增合并接口、合并事务或通用透传。用户2026-10-09明确批准本范围。现有门禁、Application、Mutation/Revision、CAS、幂等和审计保持不变。

## 能力边界

新增 scope 首版仅允许 Admin 角色凭证显式签发，旧凭证不扩权；沿用原 handler 的能力检查，限制比界面更窄。scope 是操作级权限，不是商品级 grant；签发与执行应由受信任管理员控制。

- intake.read：会话、审核结构、会话素材及原始内部输入读取。
- intake.write：multipart创建手工入库、审核字段/图绑定、校验、Apply。不开放AI调用。允许的review action仅手工创建、编辑字段、编辑颜色/尺码维度、分配主图/详情图。
- product.facts.read：读取当前 Revision 的 Product/Style/Variant 正式字段和身份维度，用于独立核对；不含原始输入或内部备注。
- product.structure.write：追加Style/Variant，复用既有结构handler；不开放独立SKU删除。
- product.media.write：Gallery单图上传；Hero仅create_draft/set_binding/promote。读取复用已有media能力。
- product.source.read：原始描述读取，不自动进入AI/渠道。
- product.archive：management读取与archive动作；不开放restore/resume/edit。
- inventory.cost.write：已有record_cost动作，需同时原inventory.write与PRICING_WRITE；旧inventory.write无新scope不可写成本。创建的是新目标SKU的成本记录，不改写来源历史，不宣称复制原记录身份/时间。

机器路径是同一Web APIRoute的受限别名。明确命名路由，discover展示JSON或multipart输入合同；未知action、严格JSON DTO中的未知字段、错误媒体与越界路径沿界面拒绝；multipart沿用界面解析规则，不宣称额外表单字段均会报错。上传执行真实文件大小/格式检测，不能以SHA引用绕过目标素材归属。

## UI与机器一致性

| 能力 | 共用限制 |
|---|---|
| 手工入库 | 原始输入单独保留；类型必填字段、维度、主图详情图、warnings确认、session version及Apply恢复不绕过 |
| 结构 | 当前revision、严格字段、唯一SKU、合法维度、目标Gallery图片归属 |
| Gallery/Hero | 单图大小格式/路径边界、mutation幂等、逐变体绑定、完整覆盖才能promote |
| 归档 | 当前revision、渠道计划/链接/占用阻断、历史保留，不物理删除 |
| 成本 | 原有record_cost DTO、PRICING_WRITE、维护门禁、SKU归属、追加审计；来源与目标数值由调用方逐项对照 |

## 调用方组合流程

冻结来源清单及revision、库存版本、成本记录、图片映射和渠道现状；逐条原子调用并保存幂等键及响应。结果未知先读取恢复，不换key重试。目标建立→素材/结构→Hero完整覆盖→原值成本→运营账号端到端读验收→逐来源归档。任何来源漂移、未知结果或不完整先停止后续归档。全流程不承诺跨商品原子性，不改渠道、不盘点库存；非零库存迁移本轮不支持，必须停下决策。来源与目标SKU保留一一映射，不复用跨Product注册身份。

共享属性仅在所有来源事实一致时置于Product；图案差异留各Style；源原始输入按来源保存在目标内部备注，不发送AI。相似名称/同图不去重。

## 实施和验收

1. 为registry新scope、action及schema先写拒绝/允许测试，再注册同Web handler别名。
2. 验证旧scope拒绝、新scope角色限制、未知动作、维护模式、CAS、重复提交、multipart大小格式与目标媒体归属、真实Application合成闭环。
3. Linux部署验收后才签发短期最小权限凭证。以30款已盘点零库存商品验证原子组合，阶段化核对，归档最后执行。
4. 真实浏览器或运营服务账号读取全部商品/结构/图片，确认成本和库存原值及渠道信息未动。无真实数据写入测试fixture。
