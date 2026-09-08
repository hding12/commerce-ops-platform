# Commerce Ops Platform 安全决策记录（Security Decision Record）

> 文档角色：安全决策与边界记录（中文）。记录 Commerce Ops Platform V2 在身份、授权、传输、存储、AI 与维护写门禁上的**已冻结安全决策**及其当前状态。权威依据是 V2 权威设计合同与冻结 S7-01/02/03 合同；与权威文档冲突时以权威文档为准。
>
> 状态图例与 runbook §0.2 一致：✅ 已实现内核 / ⚠️ 待接线 / ⏳ 待执行验收 / 🚫 不得执行。**任何决策都不能把 synthetic pre-gate 写成 Stage 7 Barrier，也不能在 S7-04/05 用户授权前执行正式写入或迁移。**
>
> 本文不含真实路径、店铺、账号、token、密码或 hash；示例均为无效占位。

---

## 目录

1. 安全目标与信任模型
2. 威胁与缓解矩阵
3. 公网 HTTP 风险接受（决策 S-1）
4. Basic Auth 与可信身份 Header（决策 S-2）
5. SQLite 授权边界（决策 S-3）
6. CSRF 防护（决策 S-4）
7. secret 边界与脱敏留存（决策 S-5、S-7）
8. AI 无凭据 / 无价格库存发布决定权（决策 S-6）
9. 维护只读与 `migration_replica` 门禁（决策 S-8）
10. 决策状态汇总
11. 占位与敏感声明

---

## 1. 安全目标与信任模型

- 平台是 **< 5 人内部私有**运营工具；主要风险不是大规模公网攻击，而是**误操作、内部越权、错误/遗漏的认证链、机密的意外外泄、非授权写入与不可回滚的数据变更**。
- 信任模型分层：
  - **Caddy** 是传输/入口层，提供 Basic Auth 并设置可信身份；**不被当作授权边界**。
  - **FastAPI（Authorization）** 是**真正授权边界**：依据可信身份 Header + 角色能力（Capability）做访问控制。所有决策都保证授权只在 FastAPI 侧、基于受信任的身份信号判定，Caddy 只提供经 Basic Auth 校验的身份并覆盖 Header。
- 诚实原则：本记录**如实标注每个决策当前是内核已实现、待接线还是待验收**；不把冻结合同写成已完成验收。

---

## 2. 威胁与缓解矩阵

| 威胁 | 缓解决策 | 状态 |
| --- | --- | --- |
| 公网窃听（HTTP 明文） | 内部私有 + 决策 S-1 风险接受；敏感数据不在公网传输 | ✅/⏳ 决策冻结，端口边界 ✅ 资产内核 |
| 身份伪造 / Header 伪造 | 决策 S-2：剥离外部身份 Header 后覆盖可信值 | ✅ 覆盖结构内核 + 用户存储；安全验收测试集已合入，整版验收 ⏳ |
| 无授权访问数据/接口 | 决策 S-3：Authorization 是真正边界，能力最小化 | ✅ 授权语义内核 + bootstrap 基线；越权验收 ⏳ |
| CSRF（表单/状态变更被跨站触发） | 决策 S-4：短期 HMAC token（绑定 actor+host+到期时间）+ Origin/Host 校验 | ⏳ 待接线/验收（web production composition 进行中） |
| 机密/凭据外泄到库或 Git | 决策 S-5/S-7：secrets 根分离、脱敏、不入 Git | ✅ 边界已冻结并落实于 gitignore |
| AI 越权发布/定价/改库存 | 决策 S-6：AI 只产出 Proposal/Derived Data | ✅ 领域语义冻结 |
| 崩溃/中断产生半状态或脏数据 | 决策 S-8 + runbook §6/§7 | ✅ 内核 + ⏳ 验收 |
| 服务重启绕过写门禁 | 决策 S-8：`enable-writes` 持久、重启不绕过 | ✅ 语义冻结，🚫 执行待 S7-05 授权 |

---

## 3. 公网 HTTP 风险接受（决策 S-1）

- **决策**：平台对外仅经 Caddy 提供 **HTTP（非 TLS），默认高位端口 `8080`**（可配置）。`80`/`443`、TLS、s-ui/VPN 不在平台范围，**完全隔离**；平台不得监听、修改或依赖 `80`/`443`。
- **理由**：内部私有平台、数据量小、用户 ≤ 5；避免与既有 `80`/`443` / VPN 服务冲突是更高优先的运维约束。真正的访问控制后置到回环 FastAPI 的 Authorization 层。
- **接受的风险与缓解**：
  - 明文 HTTP 可被同网段窃听 → 业务数据不在公网明文传递敏感机密；内部网络信任；OAuth 走独立 HTTPS 回调。
  - CSRF 需额外防护（决策 S-4），因无 TLS 环境更需要短时 HMAC token 与 Origin/Host 校验，不依赖同源 cookie 策略。
  - 明文环境下的身份依赖 Basic Auth + 可信 Header 覆盖（决策 S-2）。
- **范围说明**：OAuth callback 为**独立 HTTPS 中转**（`mercado-oauth-callback`），token 不经过 Browser、不在本 HTTP 主链路。
- **状态**：端口/模板边界 ✅（部署资产内核）；对 CSRF 等受控风险的验收测试集已合入（S7-03A），完整 web composition 验收 ⏳。

---

## 4. Basic Auth 与可信身份 Header（决策 S-2）

- **决策**：Caddy 提供 **Basic Auth**（凭据从 `users.caddy` snippet import），通过后**删除外部传入的身份 Header，再覆盖设置可信 `X-Authenticated-User`**，并 reverse_proxy 到**固定回环** FastAPI。
- **授权判定位置**：FastAPI 侧 Authorization 依据**可信身份 Header** 解析出用户角色（`viewer`→`editor`→`publisher`→`admin`，单调）并做能力（Capability）检查。Caddy 不是授权边界。
- **覆盖规则**：外部/上游伪造的身份 Header 一律被剥离覆盖；不允许客户端自报身份。覆盖结构由部署资产内核保证（反例：夹带伪造 Header 必须被 Caddy 覆盖结构拒绝）。
- **用户权威存储**（schema v14）只保存 username、角色、enabled、非敏感时间；**不保存密码/hash/token**；username 使用冻结规则；**无 delete**（用 disable）。密码/Basic Auth 派生值存于 `users.caddy`（固定路径，见 §7），不在用户库。
- **首启身份时序**：新系统只读启动；Admin 经统一 CLI（不经 HTTP）`user add` 写 SQLite 建立首批权威用户。`user add/update` 后 FastAPI 身份 resolver **每请求现读** SQLite，故角色变更与 `disable` **立即生效、无需 `apply`**：禁用/未知用户 resolve 返回 None（Caddy Basic Auth 认证仍可通过，但 FastAPI 立即拒绝该身份）；损坏行 fail-closed 而非静默授权。`deploy apply` **只负责首次安装 / 加载 Caddy 配置**以启用 Basic Auth（首个用户处于 `pending_apply`，`apply` 后才可 Basic Auth 登录）。
- **状态**：覆盖结构、用户存储、用户管理事务、user CLI ✅ 内核；S7-03A 应用层安全验收测试集已合入 `main`，完整浏览器/整版验收 ⏳ 待执行。

---

## 5. SQLite 授权边界（决策 S-3）

- **决策**：所有业务写（mutation、Revision、审计、幂等）只经 **Application Layer**，CLI / Web / Worker 三个入口共用同一套校验/授权；任何入口都**不得直接操作 Repository、product.json 或平台 API**。
- **Authorization 是真正边界**：读/写以解析出的角色能力为准；默认未显式提供 capabilities 时取最小集合（fail-closed）。
- 面向用户的错误公开面只含安全 message + 结构化 details，不泄漏 SQL、路径、内部实现或机密。
- 全局跨进程写锁 + 维护只读门禁把并发写与误写降到最低（见 §9）。
- **状态**：领域/Application 授权语义与错误模型 ✅（S1 已合入并通过 Stage 屏障）；production bootstrap 基线 ✅（S7-01 A2）；完整四组 production web composition ⚠️/⏳（实施/验收中）；越权验收测试集已合入（S7-03A），整版验收 ⏳。

---

## 6. CSRF 防护（决策 S-4）

- **决策**：对**跨站请求伪造**（改变状态的表单/API 被第三方站点触发）实施防护：发放**短期 HMAC token**，其载荷绑定 **actor + host + 到期时间（expiry）**；状态变更请求必须携带有效 token，服务端对缺失、token 与绑定不匹配或已到期的请求一律拒绝。**不是**基于会话 cookie 绑定（本平台 Basic Auth 无会话 cookie，不虚构会话机制）。
- **配合校验**：结合 **Origin / Host 校验**——服务端核对请求来源 Origin/Host 与预期一致，阻止跨站携带 token 的伪造请求；跨站页无法获知绑定当前 actor/host/到期时间的有效 token。
- **理由**：平台经 Basic Auth（本身有 CSRF 缓解效果），但无 TLS 的 HTTP 环境仍需要显式 CSRF 防护；用短时 HMAC + Origin/Host 绑定而非同源 cookie。
- **边界**：CSRF 校验只作用于认证后的状态变更；token 短时有效、绑定不变时不落日志，不出现在只读 GET 之外。
- **状态**：CSRF 属已冻结决策；S7-03A 应用层安全验收测试集已合入 `main`，CSRF 具体接线与浏览器验收 ⏳ **待执行**（依赖 web production composition，仍在实施/验收中）。当前记录为已冻结决策，不写成已通过验收。

---

## 7. secret 边界与脱敏留存（决策 S-5 / S-7）

### S-5 secret 边界

- **数据根与凭证根分离且不嵌套**：Files + SQLite 只在 `COMMERCE_OPS_DATA_ROOT`；`COMMERCE_OPS_SECRETS_ROOT` 独立存**仅渠道/API 凭据**，**不含 `users.caddy`**。初始化、备份**不写、不含** secrets 根。
- 平台启动/初始化**绝不静默 enable-writes、绝不创建/写 secrets_root**。
- **不入库、不入 Git**：secrets、`.env`、*.db、备份、日志等的真实值不得进入 Git/交付物（根 `.gitignore` 已排除 secrets/env/数据库/备份等）。`users.caddy` 属**部署时生成的运行文件**，默认位于仓库外（`/etc/commerce-ops-platform/caddy/`），无需依赖 `.gitignore`；仅按规则禁止其入 Git。
- **权限与固定路径**：系统专用用户冻结为 **`commerce-ops`**（非 root），Web/Worker/Caddy 三单元均以 `commerce-ops` 运行。`users.caddy` 固定部署默认 `/etc/commerce-ops-platform/caddy/users.caddy`，属主 `root:commerce-ops`、权限 `0640`；`COMMERCE_OPS_SECRETS_ROOT`（渠道/API 凭据）目录 `0700`、文件 `0600`。两者均仅专用用户与 root 可读；备份不含 secrets。
- **日志/错误脱敏**：日志与异常公开输出不携带 secrets、真实路径、token、密码/hash；`to_public` 深拷贝安全标量。
- **状态**：数据根/凭证根分离、gitignore、权限边界 ✅；生产正式凭证根使用与校验 ⏳/🚫（待 bootstrap 接线 + S7-04/05）。

### S-7 原始渠道响应脱敏留存

- **决策**：渠道 API 的**原始响应默认不直接留存**；如需留存用于诊断/审计，必须**先脱敏**（移除 token、买家个人信息、订单细节等）后才可进入受控存储，且不并入普通备份（或仅在脱敏后按策略备份）。
- 渠道**写入测试**只用 **fake server / 记录且脱敏的 fixture**，不用真实渠道凭据/真实生产写入。
- **状态**：测试 fixture 边界 ✅（已实践）；生产脱敏留存管道 ⏳（S7 后续接线/验收，未写成完成）。

---

## 8. AI 无凭据 / 无价格库存发布决定权（决策 S-6）

- **决策**：AI **永不直接拥有或使用平台/渠道凭据**，**永不直接决定** 成本/售价、库存、删除商品，或执行平台 Publish/Resubmit/Update。AI 只产出 **Proposal 与 Derived Data**，进入**人工审核**流程。
- **理由**：价格、库存、发布是确定性业务决定；自动/被诱导的 AI 决定会造成不可逆渠道影响与合规风险。
- **边界**：任何 AI 输出要落地为价格/库存/发布都须经**确定性 Application 校验 + 人工确认**；测试里 AI 不持有真实凭证。
- **状态**：领域语义（确定性优先、AI 只产 Proposal）✅ 已在 S1–S6 冻结并合入；本轮仅记录为安全决策。

---

## 9. 维护只读与 `migration_replica` 门禁（决策 S-8）

- **平台首启固定 `MAINTENANCE_READ_ONLY`**（只读维护模式）。写入只能由 **Admin 显式 `commerce-ops system enable-writes`** 打开；**不由环境变量解析**；**服务重启不能绕过**。**S7-04 正式只读迁移切换与 S7-05 `enable-writes` 均未执行，须分别等待用户显式授权**，当前任何阶段都不执行。
- **维护写门禁**：普通 Product Apply 在维护只读下必须拒绝；迁移写**不加入** `MAINTENANCE_READ_ONLY_ALLOWLIST`。迁移写仅由**不对 Web/Worker/普通入口导出**的离线迁移服务，确认目标为新空根并持受控迁移身份后，经专用原子 UoW 执行；不改变运行模式。启动恢复只完成已有 pending 迁移，不创建新写入。
- **`migration_replica` / final-gate 门禁**：
  - final-gate 报告含 13 维、五种 evidence 状态、统一 binding、artifact hash、canonical self-hash；未知字段/重复 evidence/坏 hash/绑定漂移 fail-closed。
  - **`synthetic_gate_root`** 只能生成 S7-03 **pre-gate**，**绝不声称 Stage 7 Barrier**。
  - **`migration_replica`** 只有 13 维齐全且 failed/unknown/missing/stale **全零**才形成最终通过候选；任一阻断都拒绝通过。
  - evidence 复用须同 binding、校验原 artifact/hash；commit/package/python/lock/config/input/data-root/schema/migration 任一漂移即 stale 或拒绝。
- **状态**：维护只读与写门禁语义 ✅（S1-05 合入）；backup/restore/migration 与 offline maintenance CLI 内核 ✅（S7-02，已合入 `main` 并通过主线定向回归）；**S7-04 正式只读迁移切换与 S7-05 `enable-writes` 均未执行，须用户授权**（🚫）；final-gate 纯领域内核 ✅（S7-03b），机器门禁整体执行 ⏳。

---

## 10. 决策状态汇总

| 决策 | 决策冻结 | 内核实现 | 接线 | 验收 |
| --- | --- | --- | --- | --- |
| S-1 公网 HTTP 风险接受 | ✅ | ✅（端口/模板资产） | ⚠️（deploy/web composition） | ⏳ |
| S-2 Basic Auth + 可信身份 Header | ✅ | ✅（覆盖结构/用户存储/用户事务/user CLI） | ✅（user CLI/Caddy lifecycle） | ✅ 安全验收测试集已合入；整版 ⏳ |
| S-3 SQLite/Application 授权 | ✅ | ✅（S1 + bootstrap 基线） | ⚠️（完整 web composition） | ✅ 测试集已合入；整版 ⏳ |
| S-4 CSRF | ✅ | — | ⚠️（web composition 进行中） | ⏳ |
| S-5 secret 边界 | ✅ | ✅（分离/gitignore/权限） | ⚠️ | ⏳/🚫（正式根待授权） |
| S-6 AI 决定权 | ✅ | ✅（S1–S6） | — | ✅（语义）/ ⏳ |
| S-7 原始渠道响应脱敏 | ✅ | ✅（测试 fixture） | ⚠️ | ⏳ |
| S-8 维护只读 / migration_replica / enable-writes | ✅ | ✅（门禁/final-gate/backup/restore/migration 内核） | ✅（offline maintenance CLI） | ⏳；🚫 S7-04/05 执行待授权 |

> 说明：凡标记 ⏳/🚫 的能力，其**决定**已经冻结，但**机器验收**尚未执行或**正式执行**须等待授权；本记录不将其写成 Stage 7 Barrier 或已通过最终验收。最终验收仅由 Codex 在正式运行树执行。

---

## 11. 占位与敏感声明

- 本文所有路径、用户、端口、凭据片段示例均为**示意占位 / 无效示例值**；不含真实路径、店铺、账号、token、密码或 hash。
- 本文未读取、未引用、未复制 `workspace`、`secrets`、`state`、`.env`、token、日志或任何生产/运行态数据；未执行任何正式迁移、备份/恢复或 `enable-writes`。
