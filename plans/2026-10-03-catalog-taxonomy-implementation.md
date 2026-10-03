# 商品库多级类目实施计划

**目标：** 已确认的 7 大类、最多三级导航，保留原商品卡片；完成单件/批量归类、新品兜底、受控部署与授权核对。
**架构：** Codex 审核增加独立商品导航分类元数据，不修改 Product Revision、Product Type、SKU、库存、Listing Plan 与任何渠道 API。复用现有 SQLite 原子事务、写锁、维护门禁、ExecutionContext、append-only 审计机制。归类不使渠道计划 STALE。Web/CLI 只能走 Application 分类服务。
**技术：** Python/FastAPI/Jinja/原生 JS/SQLite；不新增依赖。用户已确认设计与实施范围，无需重复设计审批。

## 冻结接口
- `GET /api/v1/catalog/classifications` → data: taxonomy_version(int), categories([{category_id,parent_id,label,sort_order}]), items([{product_key,category_id:null|string,category_path:[id],classification_source:manual|suggested|unclassified,classification_version:int,needs_refinement:bool}]), can_write(bool),can_manage(bool)。只读，无模型调用、无写入。分类树含全部节点；计数由 UI 按当前商品快照去重计算，点击父节点含后代。
- `POST /api/v1/catalog/classifications` → body updates([{product_key,category_id:null|string,expected_version:int}]), change_reason；最多100件、禁止重复product_key、单事务全部成功或全部失败。成功 data:{items:[上述分类投影],replayed:bool}。CSRF/Idempotency-Key 用站点现有机制。人工选 null 表示明确待分类，禁止再次自动覆盖。初次 assignment version=0，成功变1；更新CAS递增。
- `POST /api/v1/catalog/categories` → body category_id,parent_id,label,sort_order,expected_taxonomy_version；Admin 新增或调整名称/父节点；校验 stable ID、重名兄弟、环、全树深度<=3和存在父节点。不做删除；更新后taxonomy_version递增，返回 data:{taxonomy_version,categories,replayed}。
- `GET /api/v1/catalog/classification-suggestion?name=...&product_type_key=...` → data:{category_id,category_path,needs_refinement}，只读建议，无生产写入/AI请求；仅正式名称与安全类型信号，不读取原始描述、不根据图片人物性别猜测。
- 错误沿用现有 envelope，CAS冲突明确提示刷新，分类服务失败时仍展示原商品卡片并提示分类暂不可用，禁止失败时冒充空商品库或全写入成功。

## 数据与边界
- 新增 SQLite migration20，导航类目树/assignment/幂等操作台账与审计同事务，既有migration校验和不变；不改 Product JSON。新表是运营导航元数据的权威，历史变更可追溯；Domain taxonomy规则归product-core。
- 写入口要求PRODUCT_WRITE；类目管理要求ADMIN；Viewer仅查询；门禁在任何写和幂等重放前检查，并在共享写锁内复验，单批归类原子回滚。严格请求指纹相同key不同body冲突；事务失败不留下半assignment/半审计/半台账。
- 未人工归类商品用保守确定性标题规则建议已有节点，仅无法确定子类时返回祖先并 needs_refinement。完全未知返回待分类；无AI、无列表GET写操作、不会阻塞入库或渠道发布。明确人工归类（含null）永久优先。相关规则单一来源、界面使用相同结果。
- 初始43节点由 plans/2026-10-03-catalog-taxonomy-nodes.json 冻结。真实87件mapping不入Git，不交子代理；Codex部署后经Application批量写入，先重新核对当前商品名称/主图/分类版本，漂移项不强制覆盖。

## 实施与验收
1. 后端：领域类目树/建议函数；写隔离fixture失败测试；新迁移、Port与SQLite事务、Application/API/生产装配。定向覆盖未知类目、父节点、人工null、周期与超深、权限/gate、CAS、指纹冲突、批量失败回滚、审计失败回滚、A-B-A审计、历史schema升级。
2. 前端：沿用products.html卡片/CSS/链接，只增加侧栏、搜索、面包屑与批量勾选；筛选写URL，回退/刷新保持。使用类目完整路径标签替换旧内部类型标签。详情页独立分类卡；Admin类目维护入口。入库审核区域只读显示类目建议及入库后可改提示，建议失败不阻塞入库；不改Intake字段合同。
3. 浏览器：合成数据+正式组合启动临时fixture；父子筛选、搜索、图片、空状态、单改/批量、CAS/只读、刷新持久化、窄屏；写真实后端临时数据，不能只用HTML断言。
4. 集成：定向回归与迁移/授权/应用组合测试串行一次，逻辑复核Product/SKU/库存/Revision/发布无变化；按需要扩大失败相关测试。
5. 部署：核对Linux磁盘与服务状态；发布前备份；Linux构建，维护窗口显式迁移schema20后启动；既有发布清单/开启写入授权流程不绕过。经Application导入已批准映射，验收mingyue/dzk PRODUCT_WRITE、Viewer拒写、发布相关Revision不变。线上只做授权范围内的分类写入，无渠道平台API写入。

## 本次执行记录
受控 pi-web dispatch 在沙箱外无法连接 localhost:8505，两个Session均未启动并自动回滚。依据根AGENTS既有故障例外，改用两个受限Luna high实施工作区（同任务ID/基线3b620b3，根代理验收），不放宽写集/安全边界。原有research目录与两个未跟踪锁文件未修改；临时Git排除已恢复。后端追加 test_sqlite_database.py 尾版本回归写集，历史迁移保持不变。

## 集成验收修正
Codex 在隔离集成分支完成浏览器发现的局部缺陷修复：隐藏卡片样式、全部按钮定位、待分类入口、父子路径选项、保存反馈、请求冻结与完整回执校验、管理员异步表单引用、审核稿延迟渲染通知。未修改 Intake 请求/状态合同。补充 test_write_authorization_schema_migration.py 的迁移尾版本期望为20，既有17/18/19名称与校验和继续验证。

本机集成首轮224例中222通过：1例因本地旧 product-core 安装包未重建，1例因测试仍固定尾版本19；重建及更新测试后相应14例通过。后续前端/入库装配/领域32例通过。合成数据库19→20演练43张旧业务表内容与旧迁移校验和不变，备份恢复到19成功。真实浏览器覆盖三级筛选、图片、搜索、单改/批改、并发冲突、丢失回执重试、管理员新增改名/非法树、只读权限、不可用降级及390px窄屏；正式 Linux 部署与归类已完成，见 [交付证据](evidence/2026-10-03-catalog-taxonomy-delivery.md)。
