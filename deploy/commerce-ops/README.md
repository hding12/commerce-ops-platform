# Commerce Ops Platform 一键部署资产（deploy/commerce-ops）

> 文档角色：S7-01 可安装部署资产与纯静态渲染/preflight 内核的最小运维说明。冻结接口以
> `plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md` 为准；本目录只承载资产与
> 模板，运行语义（生命周期命令、systemd/caddy 管理）由 `commerce-ops deploy` 命令族实现。

## 1. 目录与安装形态

部署资产随包安装到 `/opt/commerce-ops/share/deploy/`，源码树对应本目录：

```text
deploy/commerce-ops/
  README.md                      # 本文件（安装/升级/回滚/风险最小运维说明）
  build-release.sh               # S7-01ag：唯一可迁移 release 构建器（见 §9）
  install.sh                     # 唯一 shell bootstrap（前置校验后交棒 deploy install；
                                 #   S7-01ag：--release-dir 伪 release/旧式绝对 shebang 受控拒绝）
  env/commerce-ops.env.template  # 环境文件模板：冻结键集 + 占位符，不含真实值
  units/commerce-ops-web.service     # systemd 模板（web，回环）
  units/commerce-ops-worker.service  # systemd 模板（worker，单实例）
  units/commerce-ops-caddy.service   # systemd 模板（caddy，HTTP 反代 + basic auth）
  caddy/Caddyfile.template       # Caddy 主配置模板（渲染 3 个标记；不含 secret/用户行）
  tests/README.md                # 部署合同定向测试位置说明
```

release 目录（build-release.sh 产物，安装目标 /opt/commerce-ops）布局：

```text
<release>/
  venv/                          # uv frozen/no-dev/no-editable 安装（本地路径依赖实体装入）
  venv/bin/commerce-ops          # 位置无关 POSIX shell wrapper（自解析 venv/bin/python）
  venv/bin/python                # venv 解释器（uv venv 形态；可指向系统 python 的符号链接）
  share/deploy/                  # 随包部署资产副本（install.sh/README/env/units/caddy）
  .git/HEAD                      # 最小只读基线：detached 当前 commit（RuntimeBindingProbe 复算 source_commit）
  commerce-ops/uv.lock           # 源码锁副本（只读；复算 deps_lock_sha）
```

统一数据根：`COMMERCE_OPS_DATA_ROOT=/var/lib/commerce-ops-platform`、
`COMMERCE_OPS_SECRETS_ROOT=/etc/commerce-ops-platform/secrets`（二者相同/嵌套一律 fail-closed）。
`env`/`units`/`caddy` 内的模板**只含安全默认值与占位符，不含凭证、密码或哈希**；真实值只在
安装/用户命令运行时由管理员输入或由 CLI 原子写入。

## 2. 目录、用户与权限（冻结矩阵摘要）

| 路径 | 用途 | owner:group | 权限 |
| --- | --- | --- | --- |
| `/var/lib/commerce-ops-platform` | 数据根 | commerce-ops:commerce-ops | 0750 |
| `/etc/commerce-ops-platform` | 配置根 | root:commerce-ops | 0750 |
| `/etc/commerce-ops-platform/commerce-ops.env` | 环境文件（非敏感） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/secrets` | 凭证根 | root:commerce-ops | 0750（root 管理写；组只读遍历） |
| `/etc/commerce-ops-platform/secrets/web/` | CSRF secret 目录（S7-01v） | root:commerce-ops | 0750（root 管理写；组只读遍历） |
| `/etc/commerce-ops-platform/secrets/web/csrf.secret` | CSRF secret（S7-01v；install/apply 幂等原子 ensure，绝不读取/输出内容） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/secrets/credentials/` | 凭证文件目录（`credential` CLI 以 root 创建；部署规则兜底校正） | root:commerce-ops | 0750（凭证文件 0640：仅 owner 写、组只读、other 零权限） |
| `/etc/commerce-ops-platform/caddy/users.caddy` | Basic Auth 用户行（受管 snippet） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/caddy/Caddyfile` | 渲染后的 Caddy 配置 | root:commerce-ops | 0440 |
| `/etc/commerce-ops-platform/units/` | 渲染后的 systemd 单元 | root:root | 0644 |
| `/etc/commerce-ops-platform/deployed-version.json` | 版本/资产哈希/回滚指针 | root:root | 0644 |
| `/etc/commerce-ops-platform/backups/` | 生命周期自动备份 | root:root | 0750 |
| `/opt/commerce-ops/venv/` | release 虚拟环境 | root:root | 0755 |
| `/opt/commerce-ops/share/deploy/` | 随包安装的部署资产副本 | root:root | 0755 |

专用用户 `commerce-ops`：system account、nologin、无密码；web/worker/caddy 三个 systemd
单元均以该用户运行（Caddy 绑定高位端口无需特权）。测试注入：`COMMERCE_OPS_DEPLOY_PREFIX`、
`COMMERCE_OPS_SYSTEMCTL`、`COMMERCE_OPS_CADDY_BIN`（生产路径下缺失即按冻结默认）。

**凭证写/读分离（S7-01l 修订）**：`credential put/rotate` 以 root 执行（先过 OS 授权），
写入后目录与文件 group=commerce-ops 且模式符合矩阵；web/worker（commerce-ops 专用用户）
只经无写入口的只读解析面（`ServiceCredentialReader`）读取凭证——OS 组位只有只读、类型面
无写方法，不能借组权限改写。单用户本地开发（非 root 或非冻结部署凭证根）保持严格私有
0700/0600（owner==当前用户）。早于本修订的 root:root 布局：`credentials/` 目录由
`deploy apply` 自动校正；既有凭证文件由 root 一次性执行
`chgrp commerce-ops /etc/commerce-ops-platform/secrets/credentials/*.json &&
chmod 0640 /etc/commerce-ops-platform/secrets/credentials/*.json` 校正（此后 CLI 写入自动
维持矩阵）。

## 3. 首次部署 runbook（防鸡生蛋）

0. 构建 release（见 §9）：在干净 Git 基线执行
   `deploy/commerce-ops/build-release.sh [--ui react|legacy] <绝对输出目录>`，产出可整体复制到
   `/opt/commerce-ops` 后仍可运行的 release（位置无关 wrapper + venv python +
   share/deploy + 最小 .git/HEAD + commerce-ops/uv.lock）。

1. `install.sh --release-dir <DIR>`（root；创建专用用户/目录与权限、原子安装 release、
   落盘 env（仅当不存在）、初始化数据根与 schema（只读模式）、渲染候选配置、
   幂等生成 CSRF secret（`<secrets_root>/web/csrf.secret`，root:commerce-ops 0640；
   已存在且安全绝不轮换）；不 enable/start）；
   已安装 CLI 时 install.sh 交棒 `commerce-ops deploy install`，语义唯一在 Python 侧。
   S7-01ag：`<DIR>` 必须是 build-release.sh 产物（或同构基线）；旧式绝对 shebang /
   缺基线的伪 release 在 install.sh 与 `deploy install/update` 的任何复制/系统动作前
   受控拒绝（exit 3 / configuration_error）。
2. 在 env 中填写 `WEB_ALLOWED_HOSTS`：公网经 Caddy 访问的实际 Host——HTTP 8080
   形态须同时包含裸域名与带端口两种（示例 `WEB_ALLOWED_HOSTS=example.com,
   example.com:8080`）；`WEB_BIND` 定制值即 systemd web serve 实际监听的回环地址。
   留空/缺失时 web serve 启动即 fail-closed（`deploy apply` 后 web 单元会以
   configuration_error 退出，属预期安全行为——补齐 env 后 `deploy apply` 生效）。
   同时填写商品入库三项非敏感配置 `INTAKE_AI_BASE_URL` / `INTAKE_AI_MODEL` /
   `INTAKE_AI_CREDENTIAL_REF`（见 §8；模板默认值为 example.invalid 占位，正式部署
   必须替换；API key 另经 `credential put` 写入 secrets 根，不落 env）。
3. `commerce-ops user add <username> --role <role>`：创建首个启用用户，生成 users.caddy，
   对候选组合 `caddy validate`；Caddy 未 active ⇒ 不 reload，记录 pending_apply。
4. `commerce-ops deploy apply`：preflight 要求 ≥1 启用用户且 users.caddy 有对应条目，
   通过后幂等 ensure CSRF secret 并落盘生效配置 enable+start，postflight 冒烟。

任何阶段都不生成绕过 Basic Auth 的临时站点配置；`users.caddy` 不是模板产物，只由
`commerce-ops user` 命令维护。

## 4. Caddy 与网络边界

- Caddy 公网只监听 `CADDY_PUBLIC_ADDR`（默认 `:8080`，可配置；禁止 80/443）；另设机器专用 `127.0.0.1:8081`，只允许 SSH 隧道访问，不提供公网机器认证入口。操作见 [机器访问运行说明](../../plans/machine-access/operations.md)。
- Web(FastAPI) 只监听回环（`WEB_BIND`，默认 `127.0.0.1:8000`；只允许回环地址+合法
  端口），公网唯一入口为 Caddy。S7-01v 起 `web serve` 在**实际分派时**从同一 environ
  解析 `WEB_BIND` 生效（显式 CLI `--host`/`--port` 可逐字段覆盖），因此 systemd 声明的
  `WEB_BIND` 定制值即 web 进程实际监听地址；同时从同一 environ 读取
  `WEB_ALLOWED_HOSTS` Host allowlist（缺失/非法 → 启动 fail-closed）——必须在 env 中
  填写公网域名/IP 及带端口 Host（HTTP 8080 示例：`example.com,example.com:8080`）。
- Basic Auth 在 `reverse_proxy` 之外（未认证返回 401 不进上游）；`reverse_proxy` 内以
  `header_up X-Authenticated-User {http.auth.user.id}` 覆盖入站伪造身份头；FastAPI 只信回环来源。
- CSRF secret 由 `deploy install/apply` 幂等原子 ensure 于
  `<secrets_root>/web/csrf.secret`（root:commerce-ops 0640；Python `secrets` 高熵生成、
  同目录临时文件+fsync+rename；已存在且安全绝不轮换；符号链接/目录/弱权限/过短
  fail-closed）；`web serve` 生产缺省只读该受控文件（显式注入 seam 时优先且不读文件）。
- 本部署包不修改、不接管系统内其它既有服务；OAuth 回调保持独立 HTTPS 服务（互不经过）。
- 渲染产物在 apply/doctor/验收中一律先 `caddy validate` 再 enable，任何不存在语法都在
  enable 前被拦截。

## 5. 已接受风险记录（安全决策锚点，S7-01 合同 §5.4）

公网明文 HTTP 面下，Basic Auth 口令、身份头与业务数据可被监听/篡改/重放（无加密传输，
明文信道承载 Cookie/CSRF 与表单）。缓解边界不消除该风险：凭证永不进入浏览器/8080 链路；
Web 只信回环；公开错误不泄漏秘密或路径；审计与角色门禁是真正的安全边界。产品面在取得
HTTPS 前不得声称"安全部署"。本记录供 S7-03 安全决策归档引用。

## 6. 渲染/preflight 内核与测试

模板渲染、确定性路径/env 校验、内容哈希、静态 preflight 与安全文件写辅助的唯一实现位于
`commerce-ops/src/commerce_ops/cli/deploy_assets.py`（stdlib + 平台错误模型，不读取环境隐式
默认、不调用 systemctl/caddy、不创建系统用户）。生命周期与 release 可迁移性预检（S7-01ag）
位于 `commerce-ops/src/commerce_ops/cli/deploy.py`。部署合同定向测试（仓库根执行
`uv run --project commerce-ops pytest -q commerce-ops/tests/test_deploy_assets.py commerce-ops/tests/test_cli_deploy.py`）；
release 构建器定向测试：`commerce-ops/tests/test_release_builder.py`（fake uv + 临时 Git 仓库，
不联网）。shell 语法门禁：`bash -n deploy/commerce-ops/build-release.sh deploy/commerce-ops/install.sh`。

## 7. 当前边界与已知状态（诚实声明）

本仓库交付的是可安装资产、纯静态渲染/preflight 内核、`commerce-ops deploy` 生命周期命令族
（install/apply/status/restart/logs/update/doctor/uninstall；系统动作经注入 runner，生产
CommandRunner 不在此执行）与 S7-01ag 可迁移 release 构建/部署前置校验。模板/单元渲染后的
最终语法（如 `header_up` 覆盖写法与可选加固行）须在真实部署机对应 Caddy 版本上经
`caddy validate` + 伪造头实测收口（S7-01 合同 §7 核对项 8）；本仓库提交不包含真实部署机的
二进制实测证据。真实安装、生产端口、生产 API 写与正式运行态不在本仓库交付范围触碰。

## 9. 可迁移 release 构建与部署前置（S7-01ag）

### 9.1 build-release.sh（唯一 release 构建器）

```
build-release.sh [--ui react|legacy] <绝对输出目录>
```

Linux 生产构建使用系统 Python，并禁用构建缓存，避免服务用户无法访问构建用户家目录中的解释器，或本地路径依赖复用旧 wheel：

```sh
UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1 deploy/commerce-ops/build-release.sh /tmp/<唯一产物目录>
```

UI 类型在构建时固定，默认 `legacy`。React 与 legacy release 是独立完整包；回退时重新部署旧包，不回滚业务数据库。React 包清单 `ui-release.json` 记录 `source_commit`、固定 Python marker 与 React manifest 的 SHA-256。部署前从 release 根校验：

```sh
python3 /opt/commerce-ops/share/deploy/verify-ui-release.py /opt/commerce-ops --expected-ui react
```

该清单用于部署时识别和校验 UI 包，不改变 `enable-writes` 的 RuntimeBindingProbe 绑定合同。

两份包必须使用不同的部署 `--release-id`，例如 `<提交短号>-react` 与 `<提交短号>-legacy`。`deploy update` 的无变化判断包含源码/依赖基线，但不包含 UI 类型；切换同一提交的两份包时不能省略此参数。回退前先对保留的完整包运行上述校验（`--expected-ui legacy`），再经原有 Admin 部署入口执行 `deploy update --release-dir <legacy包绝对路径> --release-id <提交短号>-legacy`；先使用同参数加 `--dry-run` 检查。完成后核验已安装包类型、服务健康和写入门禁，按既有验收报告及 `system enable-writes` 流程恢复可写。此操作只替换应用发布，不执行业务数据 restore。

部署前检查 `venv/bin/python` 最终指向系统 Python 3.12，并以服务用户执行产物的 `commerce-ops --version`。核对本轮变更的已安装源码/静态资源与 Git 源文件校验和；仅 `.git/HEAD` 一致不足以证明打包正确。同一提交重新构建时使用新的 release ID，避免部署指纹判定为无变化。重启后等待 HTTP 就绪再验收，systemd active 不等于已经监听端口。这是操作规程，构建脚本尚未自动强制上述环境变量。

- 前置：仓库根含 `.git` 与 `commerce-ops/uv.lock`；**Git 工作树干净**（拒绝 tracked
  修改/未跟踪文件，release 只从干净基线构建）；构建机可用 `git` / `uv` / python 3.12。
- 只接受**绝对输出目录**；拒绝符号链接目标、已存在非空目标（空目录目标允许并原子替换）。
- 构建：`uv venv`（python 3.12）+ `VIRTUAL_ENV=… uv sync --project commerce-ops
  --active --frozen --no-dev --no-editable`——以 `commerce-ops/uv.lock` frozen 安装，
  dev 组排除，项目与全部本地路径依赖（product-core / product-ingest / mercado-ops /
  paris-ops）以 non-editable 实体装入 `release/venv`（运行期不依赖源码树）。
  frozen 安装/构建 wheel 需要构建机访问包索引（与生产数据/写门禁无关）。
- **位置无关 wrapper**：uv 生成的 venv 控制台脚本带构建机绝对 shebang（staging 路径），
  构建器将其改写为 POSIX shell wrapper——运行时从自身位置解析 `venv/bin/python` 并执行
  `python -m commerce_ops.cli.main`；构建在**同父目录隐藏 staging** 完成后**原子 rename**，
  随后实际执行 `--version` 冒烟证明移动后可运行（禁止依赖构建机绝对 shebang）。
- **最小只读基线**：release 根写入 `.git/HEAD`（detached 当前 commit，0444）与
  `commerce-ops/uv.lock`（源码锁副本，0444），保证 RuntimeBindingProbe 以 release 根为
  repo_root 时可复算 `source_commit` / `deps_lock_sha`（S7-05A 启动授权复验）。
- 部署资产（install.sh/README/env/units/caddy）复制到 `release/share/deploy`。
- 失败自动清理 staging 与半成品；绝不读取 workspace/secrets/state/.env。
- 退出码：0 成功 / 1 前置、构建或冒烟失败 / 2 用法错误 / 3 目标目录配置错误。

### 9.2 部署入口前置校验（install.sh 与 deploy install/update/doctor）

在任何复制/系统动作之前，部署入口要求 release 满足（受控拒绝，配置错误）：

1. `venv/bin/commerce-ops`：普通文件、可执行、非符号链接；首行 shebang 必须为位置无关
   启动器（`/usr/bin/env` / `sh` / `bash` / `dash` 等白名单）；其他**绝对解释器 shebang**
   （pip/uv 旧式 console script 形态）判为旧式绝对 shebang（reason `release_legacy_shebang`）；
2. `venv/bin/python` 存在且可执行（uv venv 形态：允许指向真实解释器的符号链接；
   reason `release_venv_invalid`）；
3. `share/deploy` 必需部署资产齐全；
4. 最小基线 `.git/HEAD`（真实目录内普通文件；内容为 40/64 位 hex detached commit 或
   `ref:` 引用）与 `commerce-ops/uv.lock`（普通文件、非符号链接、非空）——缺任一即伪
   release（reason `release_baseline_missing`）。

`install.sh --release-dir` 在 shell 侧做同样只读预检（exit 3）；`commerce-ops
install/update --release-dir` 在任何复制/服务账号/CSRF/目录动作前预检（dry-run 同样拒绝），
复制仍以同目录 staging + 原子 rename + 失败回滚执行；`deploy doctor` 报告已安装 release
的 `release_layout` 检查项。

## 8. 商品入库（Intake）远端模型配置（非敏感；S7-01ac）

`commerce-ops.env` 新增三项**非敏感**运行配置，`web serve` 在**实际分派时**从同一 environ
解析并装配真实 Intake 服务（缺少任何一项或配置非法 → 启动即 `configuration_error`，不降级）：

| 环境键 | 含义 | 说明 |
| --- | --- | --- |
| `INTAKE_AI_BASE_URL` | 远端 OpenAI-compatible 端点根地址 | 只允许 **HTTPS 且非本地回环**（拒绝 HTTP remote / 127.0.0.1 / localhost） |
| `INTAKE_AI_MODEL` | 远端模型标识 | 只允许字母数字与 `. _ : / + -`；非敏感，不含账号口令 |
| `INTAKE_AI_CREDENTIAL_REF` | secrets 根中凭证的**引用名** | 只保存引用、永不写 key 本身 |

约束与运维要点：

- env 模板默认值只用 `example.invalid` 保留域名与占位形态（
  `INTAKE_AI_BASE_URL=https://intake-models.example.invalid/v1` 等），**不含真实域名、
  模型账号或任何 secret**；正式部署前必须替换为真实模型网关与模型标识。
- **API key 不落 env**：由 root 执行
  `commerce-ops credential put <INTAKE_AI_CREDENTIAL_REF 值> --kind ai_api_key` 写入
  secrets 根（`/etc/commerce-ops-platform/secrets/credentials/`）；web/worker 只在实际
  推理时经只读凭证解析面按该引用读取，任何阶段都不把 key 放进 env、文档或交付物。
- 受控 prompt、模型 Profile/provider/capabilities、prompt·schema 版本与超时均来自代码内
  受控常量（`commerce_ops.cli.intake_settings`），**env 不能注入任意 prompt 或 secret**。
- 变更 env 后执行 `commerce-ops deploy apply` 生效；`web serve` 缺三项、base URL 非
  HTTPS/回环、坏 model/ref 或内置商品类型目录为空时，都会在引导/业务写之前稳定失败。

## 8.1 渠道属性辅助模型覆盖（可选）

部署 env 可选成对配置 `CHANNEL_ATTRIBUTE_AI_MODE=text_p2` 与
`CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna`。模板中只注释示范这对设置，新安装默认沿用
既有 profile；需要启用时应在 env 文件中取消注释并保留成对值。两项规则由
`commerce_ops.cli.channel_attribute_settings.resolve_channel_attribute_settings` 校验；
缺少两键时保留既有渠道属性 profile，半配或空值会 fail-closed，未知键仍拒绝。旧 env
缺少这两项时，`deploy update` 不会补写键，成功更新与失败
回滚都会保留当前解析结果。该设置只影响渠道属性辅助，不改变 Intake 模型配置。

`CHANNEL_ATTRIBUTE_AI_MODE=bound_vision_p2` 启用商品资料＋已确认短证据＋对应变体主图。
图片仅支持颜色/图案；未获取有效绑定图时可降级文本，身份/版本错误仍拒绝。
主图只读，不修改 SKU 或绑定。目的地与凭证引用继承已配置 AI 服务。
该模式自动选择 `channel_attributes_bound_p2_v1`；部署 env 不需要添加 prompt 键。
回退只需将 mode 改回 `text_p2` 并通过既有部署流程应用，model 保持不变。
