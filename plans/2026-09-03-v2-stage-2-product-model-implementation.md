# Commerce Ops Platform V2 Stage 2 商品模型实施细化

> 日期：2026-09-03  
> 上位依据：`2026-09-02-commerce-ops-platform-v2-design.md`、`2026-09-02-commerce-ops-platform-v2-implementation.md`  
> 状态：实施中；本文件只细化 Stage 2，不改变已确认的 V2 架构决策。

## 1. 阶段目标与边界

Stage 2 建立渠道无关的 Product → Style → Variant → SKU 商品合同、声明式 Product Type 字段系统、Revision 快照适配边界与非破坏迁移器。

S2-01 只冻结纯领域模型与 Product Type 校验合同，不负责：

- 分配或持久化 `internal_sku`、品类序号与受控代码字典；这些属于 S2-02。
- 写入 `product.json`、Revision 元数据、SQLite 或媒体 Blob；这些属于 S2-03。
- 迁移正式或旧运行态；这些属于 S2-04。
- 实现 Web 入库、AI Proposal、媒体管理、库存或渠道发布；这些属于后续 Stage。

旧 `runtime/product_types/*.json` 是 V1 推理和文案配置，不具备完整 V2 Schema 语义。S2-01 不静默把它们升级成正式 V2 Adapter，也不修改其既有行为；新 Registry 与旧配置通过显式兼容 Adapter 协作。

## 2. S2-01 内部串行合同

### S2-01A 纯领域模型

写集：`product-core/tool-src/src/core/v2/` 与对应 `test_v2_*` 测试。

冻结内容：

- 稳定标识：`product_id/product_key`、`style_id/style_key`、`variant_id/variant_key`、可选只读 `internal_sku`；Style 另存可编辑的 `es-CL` 正式名称，改名不得改写稳定 `style_key`。
- 层级：每个 Product 至少一个活动 Style；每个活动 Style 至少一个活动 Variant；无显式层级时使用 `DEFAULT`，但不得伪造颜色或尺码事实。
- 生命周期：正式 Product 为 `ACTIVE/STOPPING/STOPPED/ARCHIVED`；Style/Variant/SKU 使用活动与归档语义，正式对象不能物理删除；恢复沿用原稳定标识。
- Variant 身份维度首版只允许 `color`、`size`；同一 Product 内活动身份组合唯一；身份事实更改不得原地改写。
- 字段值四态：`UNSET/INHERIT/VALUE/NOT_APPLICABLE`，原始声明与解析后有效值分离；禁止用空字符串、`null` 或特殊文本替代状态。
- 正式语言：商品名称与字段 `VALUE` 的文本内容为 `es-CL`；中文只作为说明元数据，不进入可导出的正式值。
- `supplementary_facts` 只承载 Schema 外补充事实，不参与必填、SKU、库存和渠道自动映射。
- 纯模型不读取环境、文件、SQLite、网络或旧 Runtime，不导入 Application/Infrastructure。

S2-01A 初次验收后发现 `Style` 只有稳定 key、缺少正式显示名称；在进入 B3 前以 A2 小任务补齐该字段及 canonical 往返，避免把可编辑业务名称塞进稳定身份或自由字段。

### S2-01B Product Type Registry 与确定性 Validator

依赖 S2-01A。写集：`core/product_types/` 与对应测试/脱敏 fixture。

为缩小单次变更与验收面，S2-01B 内部继续串行拆分：

- **B1 结构化字段值**：先在 `core/v2/` 冻结精确小数、枚举、测量值、范围、时长与标识码的不可变值对象及 canonical 序列化；禁止 binary float 进入正式 Revision。
- **B2 定义与 Registry**：基于 B1 值类型建立声明式 Product Type Definition、严格 JSON loader、版本索引和注册时一致性检查。
- **B3 Product Validator**：按 Definition 对 Product/Style/Variant 声明值、四态继承、必填、维度与媒体合同执行确定性校验；输出稳定排序问题，不修改 Product。

冻结内容：

- 版本化声明式定义：稳定类型 key、2–5 位大写 SKU 品类代码、中西文名称、Schema/Adapter 版本、字段定义、维度策略、唯一性规则、基础文案规则和媒体最低要求。
- 字段作用域：`PRODUCT/STYLE/VARIANT`；字段类型：`TEXT/INTEGER/DECIMAL/BOOLEAN/ENUM/MULTI_ENUM/MEASUREMENT/RANGE/DURATION/IDENTIFIER`。
- 字段约束：required、allowed states、enum values、数值边界、标准单位、是否允许 `NOT_APPLICABLE`、继承策略。
- Registry fail-closed：未知类型、重复 key/code、坏版本、坏字段引用、非法单位/枚举/作用域、降低基础媒体门槛均拒绝注册。
- Validator 输出稳定、可排序的问题代码和位置，不泄露路径或异常细节；确定性解析 Product → Style → Variant 有效值并保留声明态。
- Adapter 升级不重写旧 Revision；Registry 可按 `(product_type_key, adapter_version)` 精确查找。

测试至少使用两个合成定义：一个使用 color+size 与继承，一个不使用变体维度并允许合法 `NOT_APPLICABLE`；不得读取正式商品或媒体。

### S2-01C 旧内核兼容 Adapter 与集成屏障

依赖 S2-01B。写集仍限制在 `core/v2/`、`core/product_types/` 与对应测试。

冻结内容：

- 通过 Protocol/Adapter 显式接入旧 normalize/title/detail/catalog 能力；V2 Domain 不直接依赖旧模块。
- 兼容 Adapter 只转换和校验脱敏内存对象，不写 V1/V2 store，不静默生成 SKU，不把渠道字段写进 Product。
- 合成商品完成 V2 serialize → deserialize 往返，字段声明态、层级、身份、媒体引用与西语正式值无未解释差异。
- 生命周期、四态、必填/类型/枚举/单位、重复 Variant 身份、媒体最低门槛和渠道字段隔离形成 S2-01 屏障测试。

## 3. S2-02 至 S2-04 并行条件

只有 S2-01C 屏障通过并合入 `main` 后，才冻结下列公共合同并允许并行：

- S2-02 只实现 SQLite SKU Registry、计数器、`sku_basis`、并发唯一性及首次 Apply 原子分配。
- S2-03 只实现 Product Repository Adapter、完整 Revision JSON + Blob Manifest 和 Files/SQLite 组合读取。
- S2-04 必须等待 S2-02 与 S2-03 的持久化接口稳定后启动；迁移只针对合成/脱敏 fixture。

## 4. S2-01 验收门槛

1. 新模型不修改旧 `catalog_model`、`catalog_structure`、旧 Product Type JSON 或旧 CLI 行为。
2. 模型对象可确定性序列化，输入顺序变化不改变规范输出；未知字段 fail-closed。
3. 四态、继承、必填、类型、枚举、单位与 `NOT_APPLICABLE` 均有正反测试。
4. Product/Style/Variant 稳定身份及生命周期规则有正反测试；正式对象不提供物理删除语义。
5. `internal_sku` 在 S2-01 只能作为已分配只读引用；不得生成、解析推导事实或持久化。
6. 渠道类目、渠道标题/描述/属性、价格、发布库存、账号与平台 ID 不能进入 Product 正式字段。
7. 定向测试、product-core tool 全量测试、product-core app 全量测试及安全扫描通过。
8. Codex 检查 allowlist、敏感边界、依赖方向、公开错误与确定性；Pi Session 完成不等于验收通过。
