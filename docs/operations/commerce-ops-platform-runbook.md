# Commerce Ops Platform 部署运行手册（最小可执行版）

> 文档角色：运营运行手册（中文）。权威依据是 V2 权威设计合同、分阶段实施计划及冻结的 S7-01（部署/CLI/用户/资产）、S7-02（备份/迁移）、S7-03（最终验收）合同；与本文冲突的表述以权威合同为准。
>
> **本手册只记录当前已冻结的流程**，明确区分「已实现内核」「待接线命令」「待执行验收」三类状态（见 §0.2）。不虚构尚未实现或验收通过的能力；不把 synthetic pre-gate 写成 Stage 7 Barrier。
>
> **运行对象是 < 5 人内部私有平台**，不向公网开放业务价值数据；公网 HTTP 身份边界及其接受风险见《安全决策记录》。
>
> 阅读建议：先读 §0（范围与状态）、§1（术语与根）、§2（拓扑与端口），再按需跳转首次部署 §3 / 生命周期 §4 / 备份恢复 §5 / 迁移回滚 §6 / 阻断处理 §7 / 运行边界 §8。

---

## 0. 范围、状态与边界

### 0.1 本文档描述什么 / 不描述什么

- 描述：Commerce Ops Platform 在全新服务器的**首次部署顺序**（`install → user add → apply`）、运行生命周期（`status/doctor/update/restart/logs/uninstall`）、一致**备份/校验/恢复**、正式数据**迁移**、**回滚**与**阻断处理**，以及**运行安全边界**。
- 不描述：领域业务操作（商品入库、库存、定价、发布）的使用手册；这些不在部署运行手册范围。
- **边界声明**：本文出现的所有路径、用户、端口、文件均为**示意占位**或**无效示例值**；不含真实路径、店铺、账号、token、密码/hash。运行前必须替换为服务器实际值并同步到对应 `secrets` 根（该根不入 Git）。

### 0.2 状态图例与清单（重要）

本手册沿用以下状态标记，用于区分「已实现内核」与「尚未接线 / 尚未验收」能力：

| 标记 | 含义 | 依据 |
| --- | --- | --- |
| ✅ 已实现内核 | 代码已合入 `main` 并至少通过定向验收，构成真实基础能力 | 冻结 S7 合同 + 合入提交 |
| ⚠️ 待接线命令 | 命令叶/编排尚未由后续实现模块注册到统一 CLI，`main` 当前不可直接调用 | CLI 骨架合同「不得注册未实现叶子」 |
| ⏳ 待执行验收 | 能力已冻结合同/已实现内核，但机器门禁与整体验收尚未执行 | 分层门禁 + final-gate |
| 🚫 不得执行 | 受生产写门禁约束，须等待 S7-04/05 用户显式授权；当前任何阶段都不得执行 | 生产写门禁 |

- 统一 CLI 骨架（命令注册机制、稳定退出码 0/1/2/3/130/143、安全错误面、`--version`/`-h`）**✅ 已实现内核**（S7-01 A1）。下方业务/生命周期叶子命令由各实现模块按冻结命令树注册，**未注册前为 ⚠️ 待接线**，本手册据此不承诺其当前可执行性。
- 可安装部署资产（systemd/Caddy/env 模板、`users.caddy` import、preflight 渲染内核）**✅ 已实现内核**（S7-01c）。
- 生产用户权威存储（schema v14、用户 add/update/disable、resolve、无密码/hash/token、无 delete）**✅ 已实现内核**（S7-01b）。
- final-gate 纯领域报告内核（synthetic pre-gate 与 `migration_replica` 最终报告区分）**✅ 已实现内核**（S7-03b）。
- production bootstrap 基线（真实 Web/Worker 共享领域存储装配、缺失生产端口 fail-closed）**✅ 已实现内核**（S7-01 A2，已合入 `main`）；**完整四组 production web composition 仍 ⚠️/⏳ 验收/实施中，不写成完成**。
- 用户管理可恢复事务 **✅ 已实现内核**（S7-01a6a，已合入 `main`）。
- `system status` / `doctor` 只读命令模块与机器 DTO **✅ 已实现内核**（S7-01 A5，已合入 `main`）。
- user CLI 子树 + 可注入 Caddy lifecycle runner **✅ 已实现内核**（S7-01a6b，已合入 `main`）。
- 一致备份 + 确定性 verify、原子 root restore、统一迁移纯应用编排内核及 **offline maintenance CLI leaves**（backup/restore/migration）**✅ 已实现内核并合入 `main`**（S7-02 backup/restore/M1 + offline maintenance CLI），已通过主线定向回归。
- S7-03A 应用层安全验收测试集 **✅ 已合入 `main`**；完整浏览器主链路 / 整版最终验收仍 **⏳ 待执行**，本手册不把其写成已通过 Stage 7 Barrier。
- **deploy lifecycle（`install/apply/status/restart/logs/update/doctor/uninstall` 全套命令叶）与完整四组 production web composition 仍在验收 / 实施（⚠️/⏳），不能写成完成**；命令形态以冻结命令树为准。
- **正式数据迁移（S7-04 只读切换）与 `enable-writes`（S7-05）🚫 未执行**：均需用户显式授权后才由 Admin 在正式树执行；服务重启不能绕过该授权（见 §6、§8、安全决策文档 §8）。

### 0.3 安全基线前提

- 平台**新系统首次启动固定为 `MAINTENANCE_READ_ONLY`**（只读维护模式）。写入只能在所有 Stage 7 机器门禁通过后，由 Admin 显式 `commerce-ops system enable-writes` 打开；**该命令不由环境变量解析，服务重启不能绕过**。
- 本手册的一切安装/迁移/启用写入动作都不允许在任何阶段、由任何执行代理替用户做生产 API 写操作；迁移与 `enable-writes` 必须回到正式运行树由用户授权后由 Admin 执行。

---

## 1. 术语与数据根

| 术语 / 变量 | 含义 |
| --- | --- |
| `COMMERCE_OPS_DATA_ROOT` | 平台正式运行态数据根（Files + SQLite 统一根）。CLI / Web / Worker 启动时必须解析到**同一**数据根；不一致启动失败。 |
| `COMMERCE_OPS_SECRETS_ROOT` | 凭证 / API Key 根。与数据根**相互独立且不得嵌套**；平台初始化、备份默认**不写入/不包含**该根。 |
| 专用用户 | 冻结的系统用户 **`commerce-ops`**（非 root）；Web/Worker/Caddy 三个单元**均以 `commerce-ops` 运行**，service 文件在其下运行（详见 §8）。 |
| FastAPI 上游 | 平台 HTTP 服务，**仅监听回环 `127.0.0.1`**。 |
| Caddy 反向代理 | 唯一对外 HTTP 入口；默认高位端口 `8080`，Basic Auth + 覆盖可信身份 Header，转发到回环 FastAPI。 |
| `users.caddy` | Caddy Basic Auth 用户凭据片段，**不在 `COMMERCE_OPS_SECRETS_ROOT`**；固定部署默认 `/etc/commerce-ops-platform/caddy/users.caddy`，属主 `root:commerce-ops`、权限 `0640`，不入库不入 Git（见 §8 与安全决策文档 §7/S-5）。 |
| `apply` | 部署级 `deploy apply`：**只负责首次安装 / 加载 Caddy 配置**（启用 Basic Auth 与可信身份 Header 覆盖）；它**不改变**用户角色/禁用（用户解析由 FastAPI 每请求现读 SQLite，已即时生效）。与迁移场景的 `migration apply`（§6.2）区分。 |
| `migration_replica` | S7-03 final-gate 的**最终报告复制根**：只有 13 维齐全且 failed/unknown/missing/stale 全零才可形成最终通过候选；`synthetic_gate_root` 只能生成 S7-03 pre-gate，绝不声称 Stage 7 Barrier。 |

**首启/身份时序（已冻结，解决先有鸡还是先有蛋）**：新系统以只读模式启动即可先建立平台；`user add` 由 **Admin** 经统一 CLI 直接（不经 HTTP）写入 SQLite 建立首批权威用户。`user add/update` 写库后，FastAPI 身份 resolver **每请求现读** SQLite，因此角色变更与 `disable` **立即生效、无需 `apply`**（`disable` 后 Caddy Basic Auth 认证仍可通过，但 FastAPI 立即拒绝该身份）。`deploy apply` **只负责首次安装 / 加载 Caddy 配置**以启用 Basic Auth；因此首个用户在 Caddy 未 active 时处于 `pending_apply`，`apply` 加载配置后浏览器 Basic Auth 才可登录。

---

## 2. 部署拓扑与端口边界

```text
浏览器（内部人员，HTTP 高位端口）
   │
Caddy  Reverse Proxy            [对外 HTTP :8080 默认，可配置；Basic Auth from users.caddy]
   │  Basic Auth 通过后，剥离外部身份 Header，再覆盖可信 X-Authenticated-User
   │
FastAPI（平台 HTTP 服务）        [仅监听 127.0.0.1，回环]
   │
Authorization（真正安全边界：Capability 检查，基于可信身份 Header + 角色）
   │
Application Layer ── Product/Channel/AI Service ── Domain / Adapter / Port
   │
Storage：COMMERCE_OPS_DATA_ROOT（Files + SQLite）

CLI（commerce-ops） / Worker  ──直接经 Application Layer──（不经 HTTP）
```

**端口与隔离规则（已冻结，部署必须遵守）**：

- Caddy **只监听可配置的公网 HTTP 端口，默认 `8080`**（高位端口）。**不得**包含、修改或依赖 `80`/`443`、TLS、s-ui / VPN 配置；与 s-ui/VPN 的 `80`/`443` 服务**完全隔离**。
- FastAPI 上游**固定为回环**（仅 `127.0.0.1`），reverse_proxy 目标若不是回环则 preflight/渲染拒绝（fail-closed）。
- OAuth callback 属**独立 HTTPS 中转服务**，token 不经过 Browser；不在本手册 HTTP `8080` 主链路范围内。
- 平台不在 `80`/`443` 上暴露；公网 **HTTP（非 TLS）** 是已接受风险（内部私有 + Basic Auth + 回环认证），详见证安全决策文档 §3。
- 禁止在部署资产/文档中出现对 `80`/`443` 的监听、TLS 证书或 s-ui/VPN 的改动。

---

## 3. 首次部署顺序：`install → user add → apply`

> 所有命令假设统一 CLI 已安装（`commerce-ops` console script）。`system status`/`doctor`、user CLI、offline maintenance（backup/restore/migration）命令叶已实现并合入 `main`；**deploy lifecycle 命令叶（`install/apply/update/restart/logs/uninstall`）仍在验收 / 实施（⚠️/⏳）**。实际接入/验收通过前**不要**在正式服务器执行安装动作。以下命令形态与步骤来自冻结的 S7-01 部署生命周期合同。

### 3.1 准备（一次性，人工/受信上下文）

1. 使用冻结的**专用非特权系统用户 `commerce-ops`**（非 root）；Web/Worker/Caddy 三个单元均以 `commerce-ops` 运行，用户由 `install.sh`/systemd 模板建立，**不要求另选用户名**。
2. 规划并创建两个**相互独立、不嵌套**的绝对目录根：
   - 数据根（`COMMERCE_OPS_DATA_ROOT`）：存放 Files + SQLite。
   - 凭证根（`COMMERCE_OPS_SECRETS_ROOT`）：**仅**存放渠道 / API 凭据（目录 `0700`、文件 `0600`，默认不被备份、不入 Git）。Caddy 的 `users.caddy` **不在**凭证根，见 §8 与安全决策文档 §7/S-5。
   - 该两个环境变量必须为绝对路径、互不相同、互不嵌套；解析不一致则 CLI/Web/Worker 启动失败。
3. 把两份权威文档（数据根配置、用户名冻结规则）与部署资产的 **env 占位模板**复制为正式 env，填入**服务器实际路径**（本文仅示意占位，不写真实值）。

### 3.2 `install`

- 目标：在全新服务器上安装运行资产、创建受限数据根布局并把新空 DB 初始化（迁移到注册表尾部）。
- 首次安装以 **`MAINTENANCE_READ_ONLY`** 启动系统；**初始化只创建数据根布局**，绝不创建/写 `secrets_root`，绝不静默 `enable-writes`。
- **幂等**：重复执行不产生重复副作用；schema 已存在且为最新时跳过迁移。
- 失败回滚：install 若在初始化中段失败，恢复到可安全重试的状态，不留下半初始化数据根。

### 3.3 `user add`（建立首批权威用户）

- 在本地/受信上下文由 **Admin** 直接经统一 CLI（不经 HTTP）创建首批权威用户；`user add/update` 把用户写入 SQLite 权威存储。
- 用户权威存储（schema v14）只保存 `username`、四角色（`viewer`/`editor`/`publisher`/`admin`，等级单调）、`enabled` 与非敏感时间元数据；**不保存密码/hash/token**；username 使用冻结规则；**无 delete 路径**（用 disable）。
- **生效语义**：`user add/update` 写 SQLite 后，FastAPI 身份 resolver **每请求现读**，故角色变更与 `disable` **立即生效、无需 `apply`**；`disable` 后 Caddy Basic Auth 认证仍可通过，但 FastAPI 立即拒绝该身份。
- 建议首批至少创建一名 `admin` 用于后续管理，以及按职责分派 `viewer/editor/publisher`。
- Basic Auth 登录所需凭据派生值写入 `users.caddy`；首个用户在 Caddy 尚未 active 时处于 `pending_apply`，需经 §3.4 `apply` 加载 Caddy 配置后浏览器 Basic Auth 才可登录（见 §1 首启/身份时序）。
- 示例（**用户名与密码为无效占位，运行前替换**）：
  ```
  commerce-ops user add admin --role admin
  commerce-ops user add <ops-占位名> --role editor
  ```
  实际 CLI 参数以 S7-01 冻结命令树接线为准；此处仅说明时序与约束。

### 3.4 `apply`

- 目标：`deploy apply` **只负责首次安装 / 加载 Caddy 配置**（启用 Basic Auth 与可信身份 Header 覆盖），使浏览器经 Basic Auth 可登录；**不负责**让新增/禁用用户在 Web 上“生效”——用户角色/禁用经 SQLite resolver 每请求现读，`user add/update` 后已立即生效，与 `apply` 无关。
- `apply` 必须可**重复执行且幂等**；对既有配置做确定性渲染，不产生逐次漂移。
- `apply` 完成后进入浏览器 Basic Auth 主链路登录验证（首启只读下可登录浏览；正式写仍被门禁）。首个用户此前为 `pending_apply`，本步加载 Caddy 配置后才可 Basic Auth 登录。

### 3.5 首次部署后的最小自检（dry-run / doctor）

- 用 `commerce-ops system doctor`（或等价）做 preflight 预检：数据根/secrets 根解析一致性、DB schema 是否为最新、schema 落后时返回明确只读/`needs_migration` 事实而**不自动迁移既有 DB**、依赖是否完整（不完整则 fail-closed）。
- 确认服务仅监听回环、Caddy 仅监听高位 HTTP 端口、与 `80/443` 无冲突（用真实端口检查，不放示例）。
- **未通过全部门禁前不得进入写入。**

---

## 4. 运行生命周期：`status / doctor / update / restart / logs / uninstall`

> `system status`/`doctor` 只读命令模块与机器 DTO **✅ 已实现内核**（S7-01 A5，已合入 `main`）；`user CLI + Caddy lifecycle runner` **✅ 已实现内核**（S7-01a6b，已合入 `main`）。`deploy lifecycle` 命令叶（`install/apply/update/restart/logs/uninstall`）仍在验收 / 实施（⚠️/⏳），本手册记录冻结的部署包生命周期合同作为接线后的运行基准；命令形态以冻结命令树为准。

| 命令 | 用途 | 说明 |
| --- | --- | --- |
| `commerce-ops system status` | 查看服务/数据根/运行模式状态 | ✅ 已实现（S7-01 A5）；区分 Web / Worker 进程与只读/写模式；Worker 独立进程。 |
| `commerce-ops system doctor` | 健康预检 | ✅ 已实现（S7-01 A5）；schema 最新性、数据根一致性、依赖完整性、端口边界；失败给可读诊断与阻断原因。 |
| `commerce-ops deploy update` | 升级到新版本 | ⚠️ 命令叶待接线；需停机窗口内原子替换、失败回滚与幂等；升级后重跑 doctor。 |
| `commerce-ops deploy restart` | 重启服务 | ⚠️ 命令叶待接线；服务重启**不能绕过** `enable-writes` 门禁（重启后仍须由 Admin 显式打开写入才可写）。 |
| `commerce-ops deploy logs` | 查看运行日志 | ⚠️ 命令叶待接线；日志**不得**含 secrets / 真实凭据 / hash / 原始敏感返回（见 §8）。 |
| `commerce-ops deploy uninstall` | 移除安装 | ⚠️ 命令叶待接线；停止并禁用三个单元、备份 Caddy/systemd/env 配置资产、移除安装文件；**固定保留**数据根（`COMMERCE_OPS_DATA_ROOT`）、`secrets_root` 与既有备份，不清除其中内容。 |

- Web 服务与 Worker 是**独立进程**，分别由 systemd service 管理（专用用户、环境文件）。
- 所有生命周期操作须可**回滚**、可**幂等重复**；更新/回滚遵循 §6/§7 的原子与一致性约定。
- `restart` 仅重载服务；`uninstall` 停止/禁用单元并保留数据根、`secrets_root` 与既有备份（移除仅针对安装资产），**不要求预先做业务数据备份**。

---

## 5. 备份 / 校验 / 恢复

> 一致备份 + 确定性 verify、原子 root restore、统一迁移纯应用编排内核及 **offline maintenance CLI leaves**（backup/restore/migration）**✅ 已实现内核并合入 `main`**（S7-02 backup/restore/M1 + offline maintenance CLI），已通过主线定向回归。**正式数据**的备份/恢复/迁移执行须在 S7-04 用户授权与机器证据具备后由 Admin 在正式树进行（见 §6）；当前任何阶段不得对正式数据执行。

### 5.1 一致备份（冻结语义）

- **备份前进入写屏障 / 持全局写锁**，先排空/处理进行中的 Worker 与 in-flight mutation，保证 Files + SQLite 在**同一逻辑时刻**一致。
- SQLite 采用 **online backup**；Files 生成 **manifest + 内容 hash**；备份产出一份**机器可读 manifest**，并做**自动 verify**。
- **备份默认不包含**：secrets、凭证、日志、生产原始渠道响应；这些内容走各自边界（§8、安全决策文档 §6/§7）。
- manifest 记录数据根绑定、内容 hash，供校验与证据复用。

### 5.2 校验（verify）

- 校验备份的 SQLite integrity / foreign_keys / schema checksum，Files 内容 hash 与引用自洽。
- 重复 verify 幂等；任何 hash 漂移、绑定不一致、损坏都 **fail-closed**。
- 校验通过可作为后续迁移/恢复的证据（final-gate evidence，见 §6.3 与安全决策文档 §8）。

### 5.3 恢复（restore）

> `restore` 原子恢复内核（只读校验、空根激活）**✅ 已实现内核并合入 `main`**（S7-02 restore）；offline maintenance CLI 已含 restore 叶。以下为其冻结语义；**正式数据恢复须在 S7-04 授权后由 Admin 执行**，当前不得对正式数据执行。

- **只允许恢复到新建的空数据根**；对已有/非空根拒绝（避免覆盖业务数据）。
- 路径/符号链接/覆盖保护：受管根与后代不得是符号链接，解析保持在真实数据根内；发现逃逸即拒绝。
- 使用临时 staging 区，**失败即清理**，不留下半恢复状态；成功后做完整 verify 与重复校验幂等。
- **源备份不变性**：恢复过程不修改源备份；同一备份可重复恢复。

---

## 6. 正式数据迁移与 `enable-writes`（受生产写门禁约束）

### 6.1 核心约束

- **🚫 未执行且需授权**：**S7-04 正式只读迁移切换**与 **S7-05 `enable-writes`** 均**未执行**，必须先由用户显式授权；当前任何阶段、任何执行代理都不得替用户执行正式数据迁移或启用写入。本手册只是记录**待授权后**的迁移编排流程，不构成提前授权。
- 迁移/恢复/启用写入的**内核与 offline maintenance CLI 已实现**（见 §5），但**对正式数据的执行**仍受上述门禁约束，须在授权后由 Admin 在正式树进行。
- 目标全程保持在 **`MAINTENANCE_READ_ONLY`**；全部机器门禁与 Stage 7 人工验收前不得开放写入。
- 迁移写**不得**加入 `MAINTENANCE_READ_ONLY_ALLOWLIST`；普通 Product Apply 在维护只读下仍必须拒绝。迁移写仅允许由**不对 Web/Worker/普通 Application 入口导出**的离线迁移服务，在确认目标为新空根并持有受控迁移身份后调用专用原子 UoW；它不改变运行模式。
- 启动恢复只能完成**已有 pending 迁移**，不能借恢复链路创建新的迁移或普通业务写入。

### 6.2 统一迁移编排流程（内核 ✅ 已实现，正式执行待 S7-04 授权）

> 统一迁移纯应用编排（M1）、backup/restore 及 offline maintenance CLI 已合入 `main` 并通过主线定向回归；以下为冻结流程。**对正式数据的执行必须等 S7-04 用户授权，由 Admin 在正式树进行。**

1. `migration dry-run`：只读源清单 + 确定性转换计划，输出机器可读报告（含源指纹/转换计划）。
2. **两次确定性比对**：源快照 hash 在 dry-run 前后、以及 apply 前后保持不变；零未解释差异。
3. `migration apply`：对确认的**新空目标根**执行两阶段确定性写入；媒体先行（content-addressed Blob）但不可见，Product/首个 Revision/全量 Variant SKU/Audit/completed journal 同事务原子。重复执行幂等：相同请求返回 `already_migrated`，不增加 Revision/SKU/Audit/计数器；漂移/冲突/损坏/未知 pending 一律 fail-closed。
4. `migration verify`：校验目标完整性、schema、hash、零半状态、重复 verify 幂等。
5. `migration report`：产出机器可读报告（维度/状态/binding/hash），作为 final-gate 证据。
6. 仅在 S7-04/05 用户授权且全部机器门禁通过后，由 Admin 执行 `commerce-ops system enable-writes` 打开正式写入；此前保持只读。

### 6.3 final-gate 机器报告（已冻结 schema，✅ 纯领域内核）

- 报告含 13 个维度、五种 evidence 状态、统一 binding、artifact hash、canonical self-hash；未知字段/重复 evidence/坏 hash/绑定漂移全部 fail-closed。
- **`synthetic_gate_root`** 只能生成 S7-03 **pre-gate** 结论，**绝不声称 Stage 7 Barrier**。
- **`migration_replica`** 只有 13 维齐全且 failed/unknown/missing/stale 全零才可形成最终通过候选；任何维度缺失或任一阻断状态都阻断。
- 支持同 binding 的 passed evidence 显式复用并校验原 artifact/hash；不同 commit/package/python/lock/config/input/data-root/schema/migration 任何一项漂移都标记 stale 或拒绝。

---

## 7. 回滚与阻断处理

### 7.1 回滚

- **安装/升级回滚**：原子替换；失败恢复到上一完整版本；幂等重复不产生漂移；回滚后重跑 doctor 确认数据根/schema 一致。
- **迁移回滚**：因迁移只允许新空根 + 源备份不变，回滚到**备份恢复**到新空根；迁移中途中断依赖启动恢复补齐已有 pending 迁移（不新建写入），不会留下可读半状态或半 Product。
- **产品级回滚**（领域）：属业务能力（Revision/恢复），不在部署运行手册范围。

### 7.2 阻断处理（blocking）

机器门禁中**任一**维度为 `failed` / `unknown` / `missing` / `stale` 都**阻断**后续写/发布/迁移动作：

- 运行模式非 `MAINTENANCE_READ_ONLY` 之外缺少明确写授权 → 阻断一切生产写。
- schema 落后 / `needs_migration` → 阻断自动迁移既有 DB 与普通业务写；需人工核对迁移方案。
- 数据根/凭证根解析不一致、符号链接逃逸、依赖不完整 → fail-closed 阻断启动。
- 证据缺失/stale（commit/package/python/lock/config/input/data-root/schema 漂移）→ 阻断 final-gate 通过。
- **服务重启不得绕过任何阻断**：重启后仍处只读，须 Admin 显式 `enable-writes`。

---

## 8. 运行安全边界（数据根 / 凭证根 / 用户 / 权限 / 不入库边界）

> 以下为部署与运维必须遵守的边界；决策依据见《Commerce Ops Platform 安全决策记录》。

- **数据根与凭证根分离且不嵌套**：平台 Files+SQLite 只在 `COMMERCE_OPS_DATA_ROOT`；初始化绝不创建/写 `secrets_root`；启动解析不一致则失败。
- **专用非特权用户**：冻结为系统用户 `commerce-ops`（非 root）；Web/Worker/Caddy 三个单元**均以 `commerce-ops` 运行**，降低越权面。
- **Caddy 只在高位 HTTP 端口 `8080`**（默认，可配置），Basic Auth 凭据从 **`users.caddy` snippet import**；FastAPI 上游固定回环；不触碰 s-ui/VPN 的 `80/443`。
- **`users.caddy` / 凭证根 / 备份边界**：
  - `users.caddy`（Caddy Basic Auth 凭据派生片段）**不在 `COMMERCE_OPS_SECRETS_ROOT`**；固定部署默认 `/etc/commerce-ops-platform/caddy/users.caddy`，属主 `root:commerce-ops`、权限 `0640`，仅 `commerce-ops`/root 可读，不入库不入 Git。
  - `COMMERCE_OPS_SECRETS_ROOT` **仅**存放渠道 / API 凭据（目录 `0700`、文件 `0600`），与数据根分离且不嵌套；默认不被备份、不入 Git。
  - 备份默认**不包含** secrets/凭据/日志/原始敏感返回；这些由各自边界单独管理。
- **日志/错误脱敏**：日志与异常公开输出不携带 secrets、真实路径、token、密码/hash；`to_public` 只含安全 message。
- **原始渠道响应脱敏留存**：渠道写入测试只用 fake server / 记录脱敏 fixture；生产原始响应如需留存必须**脱敏**后才可入存储，见安全决策文档 §7。
- **AI 边界**：AI 永不直接拥有凭证、永不直接决定价格/库存/发布；只产出 Proposal 与 Derived Data，发布/定价/库存决定权在人工与确定性流程（安全决策文档 §5）。
- **写门禁**：平台首启只读；`enable-writes` 只由 Admin 显式执行且依赖 S7-04/05 授权；服务重启不能绕过（安全决策文档 §8）。

---

## 附录 A. 命令/能力状态速查

| 能力 / 命令 | 状态 |
| --- | --- |
| 统一 CLI 骨架（`--version`/`-h`、退出码、注册机制） | ✅ 已实现内核 |
| 可安装部署资产 / preflight 渲染内核 | ✅ 已实现内核 |
| 用户权威存储 schema v14（add/update/disable/resolve，无 delete） | ✅ 已实现内核 |
| 用户管理可恢复事务 | ✅ 已实现内核（S7-01a6a） |
| `system status`/`doctor` 只读命令模块 | ✅ 已实现内核（S7-01 A5） |
| user CLI 子树 + Caddy lifecycle runner | ✅ 已实现内核（S7-01a6b） |
| production bootstrap 基线（真实共享领域存储装配） | ✅ 已实现内核（S7-01 A2） |
| 完整四组 production web composition | ⚠️/⏳ 验收/实施中，不写成完成 |
| final-gate 纯领域报告内核（pre-gate / migration_replica） | ✅ 已实现内核 |
| 一致备份 + 确定性 verify 内核 | ✅ 已实现内核（S7-02 backup core） |
| 原子 `restore` 恢复内核 | ✅ 已实现内核（S7-02 restore） |
| 统一迁移纯应用编排（M1） | ✅ 已实现内核 |
| offline maintenance CLI leaves（backup/restore/migration） | ✅ 已实现内核（S7-02 offline maintenance CLI） |
| deploy lifecycle 命令叶（install/apply/update/restart/logs/uninstall） | ⚠️/⏳ 待接线（仍在验收/实施） |
| S7-03A 应用层安全验收测试集 | ✅ 已合入 `main` |
| 完整浏览器主链路 / 整版最终验收 | ⏳ 待执行 |
| S7-04 正式数据只读迁移切换 | 🚫 未执行（待 S7-04 用户授权） |
| S7-05 `system enable-writes` / 生产渠道写 | 🚫 未执行（待 S7-05 用户授权） |

---

## 附录 B. 占位与敏感声明

- 本文所有路径、用户名、端口示例、命令参数均为**示意占位 / 无效示例值**；不含任何真实路径、店铺、账号、token、密码或 hash。
- 本文未读取、未引用、未复制 `workspace`、`secrets`、`state`、`.env`、token、日志或任何生产/运行态数据；正式备份/迁移/`enable-writes` 均未执行。
