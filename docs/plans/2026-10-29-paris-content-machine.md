# Paris 已有商品内容维护与机机接口实施方案

日期：2026-10-29。状态：实现与隔离验收完成（提交 b02a1009）；尚未部署或签发权限。回归有一项已确认基线失败，见验收记录。

目标：无需界面，通过受控机器接口修改已有 Paris listing 的标题、描述、商品和变体属性，保留远端身份及非目标内容。
架构：机器入口 → Authorization → Application → Paris Gateway；复用版本化计划、持久 claim、幂等、审计与 UNKNOWN 对账机制。禁止通用平台 API 透传。
技术：现有 Python/FastAPI、SQLite 和 Paris Adapter；不新增依赖。

## 1. 文档依据与开工条件

官方来源：[Cencosud OpenAPI](https://back-dev-portal.ecomm.cencosud.cl/documentations)，2026-10-29 已完整取得 JSON，`info.version=1.0.11`。首次读取超时，第二次完整读取成功；不再沿用“无法访问”的旧结论。相关正文与 schema 已核对：

- `GET /v2/products/{id}`：按商品 SKU 读取商品、家族、类目和变体上下文。
- `PATCH /v2/products/{id}`：明确要求提交全部商品资料，不能只提交变更属性。请求由 `product` 与 `variants` 构成；商品字段为 name、sellerSku、familyId、attributes、category；变体字段为 skuSeller、可选 status、attributes、medias。media 支持 position、src、name。价格另有流程，本接口不包含价格或库存修改。
- `GET /v2/attributes/product/family/{familyId}` 与 `/v2/attributes/variant/family/{familyId}`：分别返回商品/变体属性及选项；正文明确 LIST 属性在创建和更新时均把选项 ID 放入 value。
- `GET /v2/attributes-options/attribute/{id}`：分页取得选项 ID 与名称，需检查完整性；不得将截断结果冒充完整允许域。
- `GET /v2/attributes/family/{familyId}`：提供 attributeValidation（length、isRequired、attributeType）。不明确的字段类型不可编辑。

官方未说明：PATCH 并发条件请求、幂等保证、HTTP 400 的原子性/无副作用保证、缺省 variant.status 的服务端语义、更新后是否重新审核、变体组合的完整唯一性规则。因此不自动重发、不修改上下架状态、不把内容回读成功视作审核通过，也不凭本地测试宣称上述平台保证。执行前本地指纹复核不能消除平台本身没有条件写接口的外部并发窗口。

历史核对记录见 `plans/2026-10-18-paris-description-update.md`；新实现复用已存在完整上下文写路径，但需独立验证多字段及多变体保留。此次没有用真实渠道写入探测合同。

## 2. 首版范围

支持 product.name；按当前家族 schema 识别的描述属性；商品自由文本/枚举属性；按远端变体 ID 指定的自由文本/枚举属性。
颜色与尺码只接受当前官方域中有效的 option ID，不做近似颜色替换。校验修改后的全体变体组合，具体唯一性规则须有官方依据。
暂不支持切换家族/类目、商品或变体 SKU 身份、添加/删除变体、属性删除、图片、价格、库存、上下架、重送审。空值和未知字段拒绝；支持删除须以后明确合同。
不修改本地商品 Revision、冻结发布计划或历史订单。本次材质修正不得附带写成百分比或未经确认的成分比例。

## 3. 身份与权限

新独立 scope：channel.paris_content.read / draft / execute；旧 credential 不扩权。首版由 Admin 显式签发机器凭证，沿用平台现有账号可见与角色检查，并验证账号启用、渠道为 Paris、listing 属于指定账号。
不得宣称凭证具备尚未实现的逐账号 grant。读取须排除未授权账号；draft/execute/reconcile 沿用维护写门禁。正式执行须用户明确授权对应账号、listing 和修改范围。

## 4. 机机操作合同

下列路径已实现，尚未部署。统一基路径 /machine/v1/channel/paris-content。

| 操作名 | HTTP / 后缀 | scope | 行为 |
|---|---|---|---|
| channel.paris_content_read | GET /accounts/{account_key}/listings/{listing_key} | read | 读取当前完整可编辑投影及字段 schema |
| channel.paris_content_preview | POST /accounts/{account_key}/listings/{listing_key}/previews | draft | 校验变更并持久化冻结预览，不发送 PATCH |
| channel.paris_content_plan | GET /accounts/{account_key}/plans/{plan_id} | read | 查询差异、状态、逐字段结果和错误 |
| channel.paris_content_confirm | POST /accounts/{account_key}/plans/{plan_id}/confirm | execute | 明确确认，一次发送并回读 |
| channel.paris_content_reconcile | POST /accounts/{account_key}/plans/{plan_id}/reconcile | execute | 仅远端 GET，持久化核对结果，不重发 |

read 返回 remote_fingerprint、schema_fingerprint、observed_at、title、attributes、variants，以及每字段 label/type/options/editable/不可编辑原因。字段不在允许清单时不可编辑；不输出凭证或原始调试数据。
preview 请求必须包含 expected_remote_fingerprint、expected_schema_fingerprint、reason 和 changes；所有写请求携带幂等键。
changes.title 为可选非空字符串；changes.product_attributes 为 attribute_id 到 {text: ...} 或 {option_id: ...} 的映射；changes.variants 为 {variant_id, attributes} 列表。两种值类型互斥，重复属性/变体拒绝，变体身份以本地关联与远端核验结果为准。禁止传入整个 PATCH DTO。
首版每计划一个 listing；调用方可逐条组织批量，两店分别创建计划，不新增批量调度框架。限制属性/变体数量与请求字节，具体上限依据现有 schema 最大规模及官方限制冻结，超限清晰报错。
confirm 请求包含 expected_version；只执行 READY 计划；幂等键复用且 body 不同必须冲突。

## 5. 安全执行与持久化

读取远端最新商品并构造允许写入的完整 DTO，按显式变更覆盖，保留所有非目标属性、全部变体、媒体及身份。禁止用旧发布记录重建。
预览冻结远端快照、schema 指纹、变化前后值、完整内部 DTO、payload hash、本地 listing 关联指纹、操作者及时间。快照保存在受控计划存储，机器响应只返回必要业务投影。
确认前重新校验权限、账号、listing 关联、远端及 schema 指纹。任何漂移标记 STALE，不发送。以远端账号+商品身份持久化互斥 claim；跨机器请求与旧描述更新入口必须共享锁，不能两条更新链并发覆盖。
复用既有存储状态：计划 PREVIEW → RUNNING → SUCCEEDED / FAILED / UNKNOWN / PARTIAL；单操作行 READY → SENDING → SUCCEEDED / FAILED / UNKNOWN，校验漂移行为 STALE，未发送阻挡行为 BLOCKED。机器调用方同时读取计划与行状态，不能把 PARTIAL 误判为部分字段已经发送。进程崩溃遗留 SENDING 按未知结果核对，不自动重发。FAILED 仅用于明确的本地未发送或有可靠证据的确定失败，HTTP 400 不自动证明无副作用。
回读逐字段验证目标变化和非目标内容保持；仅采用文档/现有测试证明的规范化（如描述换行），不得宽泛忽略差异。审核元数据单独报告，不伪装内容更新为审核通过。UNKNOWN 保留锁且只对账；无法证明时保持未知。
结果包含稳定错误码、阶段、字段 ID/标签、可安全显示的官方错误、HTTP 状态、渠道请求追踪 ID（如有）、观测时间和可用恢复动作；不暴露密钥、完整头或不相关数据。

## 6. 复用与实施步骤

1. 文档与 Adapter 映射：核对官方正文；审查 infrastructure/published_content_gateway.py 及现有 Paris 描述读写方法。复用完整上下文转换与指纹实现，不能简单解除旧尺码追加限制。
2. Application：新增 application/channel/paris_content_update.py；复用 infrastructure/sqlite/published_content_repository.py 的计划与锁。先写测试复现“标题改了但成分没改”“旧快照覆盖新属性”。若存储合同不能兼容才增加显式迁移，不改旧计划解释。
3. 机器 API：新增严格 DTO/路由；接入 application/system/machine_operations.py、web/api/machine_operations.py 的白名单 discover 和 scope 映射，接入现有 composition root。discover 必须真实返回请求 schema、effect、scope 和方法。
4. 定向集成验收：新增 Application、Gateway、machine route 测试。仅使用显式临时数据根、假凭证和合成服务。运行 uv run --project commerce-ops pytest -q commerce-ops/tests/<新增定向测试文件>；文件名在执行任务合同中冻结，不使用模糊全仓测试。
5. 部署前审查：权限无扩大、旧 ML/Paris 尺码追加不回归、未知结果保护、持久锁跨入口共用。部署与新凭证签发须按管理员流程完成，记录实际能力，不把代码完成当成接口已可用。
6. 用户已授权的材质修正：从正式 read 开始逐条预览，确认目标仅含标题、描述和材质相关属性；完整保留尺码。先完成一条及回读，再处理下一条。任何 UNKNOWN 停止该目标写入。

每步记录实际开始、结束、耗时、提交及验证结果，复用已有证据，不为一次业务修正新增界面、通用框架或无关重构。

## 7. 验收清单

- 无 scope/错账号/非 Paris/错 listing 拒绝；旧凭证不获得新能力。
- 只读操作不修改渠道；预览不 PATCH；维护模式禁止预览持久化/执行。
- 枚举 ID 不属于字段、自由文本类型错误、重复变体、未知字段、清空均拒绝。
- 单变体和 16 变体完整保留；修改一属性不丢图片/其他属性。
- 同幂等键重复确认只发送一次；并发新旧入口锁互斥；确认前 drift 不发送。
- 发送后断线/进程中断/回读不符进入 UNKNOWN；reconcile 永不 PATCH。
- 标题、描述、商品成分多字段修改可同时核验；成功不能仅依据 HTTP 200。
- 新机器客户端 discover→read→preview→confirm→plan→reconcile 全链路合成验收，无界面需求。

## 当前交付边界

上述官方明确部分已核实；未说明事项保持列明。本文不代表接口已实现或上线，也不代表已签发权限。此轮未访问凭证正文、未修改正式业务数据。

## 实施结果

补丁 `b02a1009`，19 个源码/测试文件；复用既有计划表，无数据库迁移和新增依赖。集中测试 220 passed、1 已确认基线失败；最后账号校验调整的直接测试 2 passed。主代理审查后合入本隔离工作树，源码与代理已测试提交一致，无冲突。详见 [验收记录](../../plans/evidence/2026-10-29-paris-content-machine.md) 与 [机器调用合同](../../plans/machine-access/2026-10-29-paris-content.md)。

尚未执行：生产部署、新 scope 凭证签发、正式商品内容修改。阶段起始时间未独立记录，本次不提供推算耗时。
