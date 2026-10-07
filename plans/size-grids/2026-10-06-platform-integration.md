# 尺码表管理与机器入口实施方案

用户已批准推荐方案与快速集成，新增要求是界面、机器访问同时开放。本文是实施合同与续接记录，不代表已完成验收或上线。

## 目标与范围

新增「渠道 → 尺码表管理」及渠道发布页面创建入口。第一版提供已有表查询/按ID纳入管理、动态规范查询、五步创建、详情/已知商品关联、复制新建、改名和本地停用。复杂行编辑暂缓。建表及选择行不创建SKU、不改变库存；缺组合进入已有单独配置入口确认。

## 用户流程

1. 选择渠道账号和商品/官方类目；发布页进入自动带入。
2. 查询适用的已有表，优先复用。无匹配才新建。
3. 根据官方模板选择性别、品牌等条件与测量方式；人体尺寸和衣服平铺尺寸明确区分，单位默认cm仅在官方允许时使用，不换算猜测。
4. 动态行编辑表支持增删本地草稿行、粘贴TSV。表头显示中文解释及官方字段，必填、范围、枚举、单位逐格验证。未知复杂字段明确unsupported并保留草稿，不按胸围兜底。
5. 完整预览后确认创建，回读真实grid与row ID。按原SKU尺码精确/既有别名匹配，仅有歧义者人工选择；返回发布向导保留原状态。

管理页用现有平台样式和中文界面。列表默认紧凑，详情展开；五步向导一次只呈现当前必需信息。loading、空态、查询失败、字段错误、结果未知独立显示。键盘可操作、焦点明确、错误定位到行列；禁止innerHTML插入渠道文本。

## 平台与安全边界

Browser/机器 → 共用Application → 尺码管理Port → Mercado V2 Adapter → 官方API。不得shell旧脚本，旧临时脚本保留兼容但正式功能不依赖其路径、默认账号和workspace。现有正式数据根、凭证解析和写门禁不变。

Application需要统一SQLite管理元数据及外部操作记录；迁移和schema升级需进入正式发布验收。草稿/本地停用使用CAS、幂等和原子审计。外部操作先持久化claim再出站，记录结果；进程中断/超时/响应畸形视为待核对，禁止自动再POST。同幂等键同请求回放；异请求冲突；换键不能绕过同一待核对创建。重新查询并比对账号、名称、domain及完整行内容才能确认已创建，不只凭同名认定。停用仅影响新选择，既有商品关联不自动改动。

创建前重新获取官方schema并核对预览指纹；schema或上下文变化要求重新预览。官方不允许删除表/行或任意改主尺码，错误测量定义需复制新建，不能做假删除。来源只查询有权限账号；跨账号/站点/类目域不兼容必须拒绝。

## 冻结适配接口（普通JSON对象）

`SizeGridManagement(adapter)`：
- `schema(account, category_id, template_attributes={})` → category_id/domain_id/site_id/enabled/required/supported/unsupported_reason/template_attributes/filter_fields/row_fields/supported_measure_types。
- 字段对象：id/name/value_type/required/read_only/values[{id,name}]；行字段另有units和supported_measure_types。
- `discover(account, category_id, grid_id=None, template_attributes={})` → 当前条件匹配的grids与retrieved_at；分页必须正确，不把首100条当全部。
- `preview(account, category_id, name, template_attributes, rows, measure_type=None)` → valid/payload/errors[{code,field,message}]/warnings；正式rows为字段映射数组，例如`[{"SIZE":"S","FILTRABLE_SIZE":["official-id"],"CHEST_CIRCUMFERENCE":{"value":68,"unit":"cm"}}]`（仅形状示例，字段由实时schema决定）。枚举存官方ID；多值只限官方允许字段；number_unit仅在单位唯一时允许省略单位。
- `create(account, preview)` → 回读后的grid；只接受Application持久化并重新校验的预览，不对外透传任意payload。
- `rename(account, grid_id, name)` → grid；PUT /catalog/charts/{id}，只写names。

schema来自active_domains、category/domain与technical_specs。枚举值使用官方ID；只读字段排除，测量上下界/数值有限性/重复尺码校验，不猜新品类定义。外部TransportFailure与不确定响应不能转换成可重试普通失败。

## 机器能力与权限（已冻结，待验收）

增加独立scope，旧凭证不扩权：`size_grid.read`（Viewer+）、`size_grid.draft`（Editor+，预览/草稿/本地元数据）、`size_grid.publish`（Publisher+，创建/改名/核对结果）。Admin签发时显式选取；原channel.publish不隐含新增操作。操作覆盖schema/search/get、draft创建/编辑/预览、publish、rename、import、set_enabled、reconcile。注册名随正式API统一冻结，不新增通用透传。查询不暗写管理记录，导入必须显式Editor操作。

所有参数、字段错误、测量约束、CAS/幂等/UNKNOWN保护与界面相同。preview不等于授权create；create需引用预览ID及版本，修改输入后重新preview。机器入口返回可执行的下一步和缺失字段，不能绕过确认。补齐界面与机器逐项对照、discovery、角色/作用域反例与CLI使用文档。

## 实施顺序与验收

1. Adapter提取：新 `mercado-ops/tool-src/src/mercado_ops/adapters/v2/size_grid_management.py`，client必要endpoint包装；fake测试覆盖新品类动态字段、BODY/CLOTHING隔离、enum/unit、4xx与UNKNOWN、无重试。
2. Application、SQLite与composition：独立size_grid管理服务/Port/store，新增迁移；先失败测试验证重复/并发/跨账号/门禁/CAS/中断/核对。
3. API与机器：复用Application，严格DTO，独立scope；角色矩阵、CSRF与机器认证两入口校验一致，旧凭证无扩权。
4. Web：管理页与五步向导，发布页带上下文并返回原状态；本地合成数据真实浏览器执行查表、新建预览、创建、回读、关联、返回、刷新和错误恢复。
5. 主代理审查后集成，Linux构建，迁移/回滚验收，生产写门禁与相关全量屏障集中执行一次，部署后复核账户及写入模式。
6. 运营：先只读盘点暂缓尺码类商品和已有grid。SIZE必填与必须尺码表分别判断；缺实际测量数据列清单向用户获取。套装仍按现有暂停指令，不因本模块上线自动发布。

测试显式临时DATA_ROOT和SECRETS_ROOT，平台测试限定路径。新增发布写入安全边界测试不得省略；正式API不用于自动测试。

## 当前续接点

基线2730cff。主集成worktree `/private/tmp/mercado-ops-worktrees/size-grid-integration`。隔离adapter/platform/ui工作树已建立。

2026-10-06 集成分支已接入适配器、Application/SQLite v23、14 个共用 HTTP/机器操作和五步界面。主代理正在验收；真实浏览器发现输入重渲染丢值与预览步骤缺陷，HTTP 集成测试发现旧 channel.sync 残留限制，均在修复。创建超时核对另补真实官方 owner 与字段规范化测试。尚未部署，没有新建线上尺码表，没有改变 SKU 或库存。

## 冻结 HTTP 合同

界面前缀`/api/v1/channel/size-grids`；机器前缀`/machine/v1/channel/size-grids`，共用处理器和DTO。页面为`/channel/size-grids`及`/channel/size-grids/new`。返回地址仅允许已知内部发布路径及白名单参数。

| 操作 | 路径（省略公共前缀） | 约束 |
| --- | --- | --- |
| 动态规范/查询 | GET /schema、/search | 账号、类目、模板条件；搜索不写本地元数据 |
| 表详情 | GET /grids/{grid_id} | 账号、类目；可读标准表不等于可改名 |
| 草稿 | POST /drafts、GET/PATCH /drafts/{draft_id} | Editor写；编辑expected_version，改变输入清理旧预览 |
| 预览 | POST /drafts/{draft_id}/preview | expected_version；保存指纹及preview_id |
| 纳入管理 | POST /managed | Editor；账号、类目、grid_id经过验证 |
| 本地启停 | PATCH /managed/{grid_id} | Editor、CAS；限制新选择，保留已有计划 |
| 创建 | POST /drafts/{draft_id}/publish | Publisher、expected_version、preview_id、幂等键 |
| 改名 | POST /grids/{grid_id}/rename | Publisher、远端指纹、仅账号所有SPECIFIC表 |
| 结果与核对 | GET /operations/{operation_id}、POST /operations/{operation_id}/reconcile | 读为Viewer；核对会落本地结果，须Publisher及expected_version |

创建/改名返回operation_id和pending/succeeded/failed/unknown，不将unknown包装成成功或普通可重试失败。正式部署和验收结果另行记录。


## 部署与回滚要点（schema 22 → 23）

连接稳定且本地验收通过后，在 Linux 以干净提交和 frozen 锁构建候选 release；先完成 Linux 合成测试。当前 `deploy update` 不备份数据库，不可直接套用无 schema 变更的旧部署脚本。

1. 用旧版运行时显式进入维护模式并记录审计，再停止 Web/Worker；保留旧 release 与受保护的配置备份。
2. 用新 release Python 解析既有环境：`RuntimeConfig.from_env()` → `DataPaths(config).db_path` → `SQLiteDatabase(path)`。`open_runtime` 会拒绝待迁移库，不作为迁移入口。
3. 在 `GlobalWriteLock(Path(db.path + '.lock'))` 内，以 SQLite backup API 创建独占、0600 的完整快照，检查快照版本 22、完整性与外键；不要复制运行中的主库文件而遗漏 WAL。
4. 调用 `db.migrate()`，要求本次结果为 `(23,)`，复查 schema、完整性与外键，再执行受控 `deploy update`。
5. 部署失败时保持服务停止，先恢复数据库 22 和旧 release/配置再启动。新代码已成功但需回滚时也遵循同样顺序；不得让旧代码启动到 schema 23。
6. 新版只读验收、当前提交证据及绑定通过后，Admin 才经 `system enable-writes` 恢复写入；核对既有操作账号。新机器 scope 必须显式签发，不扩张旧凭证。

数据库和配置快照只保留在服务器受保护目录，不进入 Git、测试 fixture 或本地交付物。尚未执行上述生产迁移。


## 2026-10-06 本地验收进展

功能提交至 `81cbd44`：五步创建、已有表查询/纳管、复制、TSV、改名、本地启停、真实行 ID 回读、UNKNOWN 刷新与只读核对、发布页往返均已用合成资料在真实浏览器操作通过。往返时未保存标题/描述已保留，测量数组显示为带单位数值，未改字段不误标人工来源。关联摘要按批准的原有读取权限隔离；机器同时要求三个读取 scope。停用表的新建/切换/克隆选择由同一数据库事务拒绝，原有引用不自动删除。

集成屏障初跑 325 项中 321 通过，4 项为新增 v23 后旧版本期望值；已修正且相关三个测试文件 127 项全部通过，保留旧商品分类/渠道计划/价格及备份还原断言。前端定向 14 项通过，适配器定向 26 项通过，安全扫描 49 项通过。主代理复核补丁和现有证据；无需重复无关项目全量测试。本地验收文件位于 `/private/tmp/size-grid-acceptance/`，完整交付仍待 Linux 构建/测试和线上验证。

远端曾短暂连通，随后多次 SSH 再次超时，包括沙箱外复查；未停止服务、未部署、未迁移正式数据库、未签发新凭证、未执行正式渠道写操作。已知连接期间根盘可用约 2 GiB（94% 已用），部署前必须再核对容量。测试仅用显式临时根与合成 fixture，未读取真实凭证内容或正式业务数据。


## 2026-10-06 正式上线验收

已在 Linux 构建并部署源码 `963bac843bb21afe463d0be5bf227250b83cfa5a`（release `size-grid-963bac8`）。Linux 定向屏障 **351 passed**，退出码 0；25 个变更运行文件与 non-editable release 逐字一致。此前本地真实浏览器完整流程证据复用，最后文档提交未改变行为。

正式迁移在维护只读且 Web/Worker 停止后执行：SQLite backup API 创建 v22 快照，随后只应用 `(23,)`，迁移前后及快照 integrity/FK 检查通过。新页面、静态文件、既有操作账号权限、Caddy 未登录 401 均核验；13 维证据无失败/缺失，Admin 经 `system enable-writes` 恢复 `write_enabled`，两既有操作账号 `can_write=true`。配置与模型维持不变。

服务器证据：`/var/lib/commerce-ops-evidence/size-grid-963bac8/`；最终只读检查：`/var/lib/commerce-ops-evidence/size-grid-final-963bac8.json`；受保护回滚备份：`/var/lib/commerce-ops-evidence/size-grid-963bac8-rollback/`。临时构建源与候选 release 在成功验收后清理；正式证据和回滚备份保留。未执行正式美客多建表/改名或商品发布，不更改商品 SKU、库存和旧机器凭证。新 scope 仍需 Admin 显式签发。


## 2026-10-07 真实渠道兼容修复

部署源码 `ac1c40aafe07cc9d7bae1c7e12aa2450a184f18f`，schema 23 不变。补齐 domain technical_specs 的当前店铺鉴权；将已知渠道异常安全转换为固定中文提示，保留明确 4xx 失败与不确定传输 UNKNOWN 的区别；模板属性与 grid_filter 去重；按照[官方 TOPS/BOTTOMS 文档](https://developers.mercadolibre.com.ar/en_us/api-docs/first-steps-mkt)，仅对官方 list 且有枚举值的 FILTRABLE_SIZE 开放官方 ID 选择，其它只读限制不变，缺失必填值在预览阻止。

Linux 最终定向屏障 178 passed，退出码 0；三个运行源码文件与 release 一致。测试覆盖当前账号 Authorization、真实 Adapter 错误、4xx failed、超时 UNKNOWN 与幂等不重发、重复 GENDER 和 FILTRABLE_SIZE 特殊 schema。第二轮测试曾加载旧依赖 wheel，按冻结锁重装当前 Mercado 包后通过；最终包重新构建并核对。13 维发布门禁通过并恢复 write_enabled。证据 `/var/lib/commerce-ops-evidence/size-grid-auth-ac1c40a/`。CUA 连接超时，未声称新增浏览器验收；前端资产未变，复用既有浏览器证据并验证共享 HTTP 入口。

真实机器入口完成新表草稿、预览、创建与回读，记录到指定店铺的管理模块。原始失败操作保留，未重发 UNKNOWN。多尺码属性辅助发现模型将 2XL 改为 XXL 时被证据校验拒绝；发布运营使用既有 locked_variant_attributes 锁定已确认 SIZE，保留 SKU/尺码表精确映射，未放宽证据校验或修改 SKU。真实商品、店铺和发布结果清单仅保留在授权的私有运营目录，不进入 Git。

已知表 ID 纳管改为按 ID 查询，仍核验站点、domain 和当前店铺归属；缺失 owner 时执行卖家范围查询证明，STANDARD 不可纳管。覆盖无模板导入、跨店拒绝和 STANDARD 拒绝且不写入的测试。授权的 9 款四尺码商品共 36 个 SKU 已发布并回读：渠道 active、价格/数量正确，既有实物库存及占用一致，未再次创建 SKU 或重复录入库存。
