# 入库修正实施合同

2026-09-29：已验收并部署，运行源码 `5065a52`，schema 19；写入已恢复。交付证据见 `2026-09-29-intake-repair-delivery.md`。

## 事实作用域

通用 0.2.0：全部现有事实与别名可在 PRODUCT；除 categoria 外，其余现有事实及别名可在 STYLE/VARIANT。它们仍是可选文本，颜色说明不成为身份维度。0.1.0 保留原义与精确解析；已注册正式类型不放宽。

首次和二次生成均从精确 Registry 派生三个容器的字段清单与值类型。Schema 子集无法按 field_key 分支时，类型合同进入同源上下文，最终领域校验继续执行。color/size 显式声明为可选 code/label_es 对象，无维度时省略；历史 null 经已有归一化去除。

## 审核修正

只允许 REVIEW/NEEDS_REGENERATION 审核动作，不能让 APPLYING 可编辑。通用旧稿升级是显式动作，新 AI 草稿自动调用相同的确定性字段整理。位置/键归位、合并、转维度与忽略，必须保留完整原 ProposalField 和来源 scope、稳定 owner ID、动作、目标位置；这份处置历史属于审核资料，不导出商品或渠道。未知字段仍可见，只有用户明确映射、保留为备注或忽略后才不再阻断。

规则：同类型且唯一合法目标才移动；同值合并保留证据，异值不覆盖；受控 color/size 对象只可迁入同一个 Variant 的空维度，已有人工作废/不同维度值则要求选择；普通描述、名称、测量范围不自动推断身份。归位记录为系统整理，不伪造人工编辑或新的模型证据。

## 审核界面

沿用现有运营页面样式与字体，不做整体改版。检查区域显示“需要整理的字段”与具体款式/变体名称；自动整理按钮只处理无歧义项；剩余项提供明确目标选择、保留备注、忽略，展示原值及处置历史。SKU 冲突定位相关变体，并引导填写真实颜色/尺码或人工合并；不能建议随机后缀。按钮具有处理中/失败可重试状态、键盘焦点与只读禁用；错误使用文字描述，不单靠红色。

## 后续问题

用户明确把“最终未保存有效维度”的原因调查排后，见 ../backlog/2026-09-28-intake-dimension-persistence.md。本轮不将变体名称解析为颜色作为替代修复。

## 失败提交返审

选择关联新 REVIEW 会话，原 APPLYING 会话与检查点不改写。每个失败 mutation 确定性对应唯一新会话 ID；新会话保留来源 session/mutation/plan hash，复制提案、原输入、AI 审计及媒体，使用新会话命名空间。因此新提交自然产生新 product/mutation/revision/hero identity，旧请求仍只关联原会话。

原 journal 必须先由现有恢复服务收敛为 NEEDS_REVIEW。返审服务先检查 PRODUCT_WRITE、维护写门禁及 source version；媒体按 manifest 校验普通文件、哈希和路径，锁外原子复制。随后在全局短锁和 SQLite 事务内重读冻结源、journal/intent 与正式副作用证据，无 allocation/assignment/Revision/Hero/完成审计/库存渠道引用才创建新 REVIEW/version0 与审计。重复请求返回同一 child，冲突拒绝。源记录及 promoted 目录保留，禁止删除失败证据。该专用创建动作不放宽普通 create(DRAFT) 或普通审核状态机。

## 执行与验收记录

pi-web 在沙箱外探测 `127.0.0.1:8505` 返回 curl 退出码 7，按仓库例外由隔离 Luna 执行，Codex 审查与集成；未启动或重启代理服务。未使用主工作树实施普通代码修改。

首批集成：预检、通用新旧定义、Schema/生成请求及旧多 Style 身份兼容。直接编译/生产 Port/SKU 预检/generic adapter/scope tests 124 项通过；Schema/旧版本身份/类型候选 12 项通过；生产 composition 17 项通过。均使用临时数据/凭证目录。尚不构成完整浏览器、返审恢复或部署验收。

可整理字段键的生成约束仍进入模型 Schema；Intake 专用输出校验器只将三种已知字段位置的键枚举偏差交由 REVIEW 整理，值形状和其它枚举继续拒绝。精确 Registry 与 compile 仍阻断未知或错位字段；渠道 AI 校验不改变。

### 2026-09-29 部署前新增阻塞（用户已批准补齐）

当时发现（已由下述受控终止流程解决）：`RuntimeHealthSource` 统计全部 `mutation_journal.needs_review`，`WriteAuthorizationService` 要求 pending/needs_review 均为零；而返审服务要求原事务为 needs_review 且写门禁已开放。原方案仅创建 child、保留原 journal，未提供失败事务终止机制，会导致升级后无法重新 enable-writes。该段记录部署前诊断；最终运行态见交付证据。

建议增量：增加保留完整失败证据的“失败已终止”事务终态；新增仅 Admin 可在维护模式执行的受控失败入库处置入口，在全局锁与单事务内复核指定 Apply 的无正式副作用证明、原版本与 intent/journal 一致性，然后原子写终止状态、关联 REVIEW 子会话和审计。原 Session、promoted 文件和原始证据不删除，不能伪造 COMPLETED；未处置 pending/needs_review 继续阻断开放写入。重复执行复用同一结果。该增量涉及冻结三值状态合同、数据库迁移和维护模式授权路径；用户已明确同意补充后部署。不得用原始 SQL 修改正式状态或放宽现有 gate 绕过。

冻结实施：`MutationStatus.ABORTED=aborted` 仅 product.apply，保留 needs_review_reason 且 completed_at 为空；schema 19 原子重建 journal、校验所有外键、保留旧迁移 checksum。新增 `system resolve-failed-intake --session-id --expected-version --reason [--json]`，OS 操作员最先授权，actor 不可指定，经 Admin+CLI 专用 Application 方法在维护模式执行严格的无副作用证明。只有此管理员路径可终止 journal；普通返审继续通过原 PRODUCT_WRITE 与维护 gate，只可创建或复用返审稿，不可终止事务。两条路径均不改原 Session，不自动 Apply，也不开启写入；已终止源只有在关联 child+双审计证据完整时才能幂等重读。

安全审查限制：扩大普通网页用户终止权限及排除旧 child 正式记录的方案被自动审批拒绝，未纳入发布。当前保留全部身份校验，并增加完整商品键级副作用检查；已有正式数据的旧返审稿拒绝自动终止，须另行调查。已完成管理员终止的新返审稿可以正常编辑、Apply，并从原会话重复打开。意外失败仍需管理员处置，未处置事务继续阻断重新开放写入；这不是绕过写门禁的自动修复。

已完成的浏览器合成验收：字段自动归位、显式映射/备注/忽略、刷新历史持久化、正常 Apply 保持两条 SKU，以及失败创建关联返审稿、修正显式维度后 Apply、重复返审复用既有 child。发现并修正前端 action 白名单遗漏、品牌补全覆盖已归位商品事实。最终未保存有效身份维度的历史根因仍按用户要求排后。
