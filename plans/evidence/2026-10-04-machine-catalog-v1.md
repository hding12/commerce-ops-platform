# 商品分类机器访问第一版验收与部署

状态：2026-10-05 完成 Linux 部署、schema 21 迁移与专用机器入口开通。部署源码 `c7bad27c857284ff9dc6af824c7bdf0ec736c94c`；Admin 按验收门禁恢复写入，重启后 mingyue/dzk 均可写。未推送 GitHub。

## 交付

- [架构与实施合同](../machine-access/2026-10-04-catalog-v1.md)
- [界面 vs 机器能力及约束台账](../machine-access/catalog-ui-machine-parity.md)
- [凭证、SSH 隧道与客户端操作](../machine-access/operations.md)

共享现有分类 Application/SQLite 写服务；增加机器身份生命周期、scope 与角色交集、精确路由白名单、精简分页查询和标准库客户端。schema 21 仅新增机器凭证与生命周期审计，摘要存储；角色、商品分类限制、CAS、幂等、原子审计、维护门禁不变。浏览器认证和 CSRF 保留。

## 验收证据

执行环境：macOS arm64，Python 3.12，隔离 worktree，显式 `/private/tmp` 或 pytest 临时合成数据根。浏览器 fixture 自建随机临时根并拒绝正式根环境变量。正式仓库 venv 曾含旧 product-core 安装，隔离 `-I` 导入测试改用已同步依赖的本任务 venv 后通过；未修改正式环境依赖。

测试命令均使用显式测试文件及 `pytest -q -p no:cacheprovider`，日志位于 `/private/tmp/machine-catalog-check/`。下列批次有重叠，不相加声称独立测试总数：

| 范围 | 结果 / 证据 |
| --- | --- |
| `test_deploy_assets.py`、`test_ops_client.py`、`test_catalog_classification_api.py` | 156 passed，exit 0；`client-deploy-tests.log` |
| `test_machine_identity.py`、`test_machine_catalog_api.py` 最终补丁 | 31 passed，exit 0；`final-identity-api-tests.log` |
| SQLite 迁移、CLI 主入口、Web 启动、Web 安全验收等集成批次 | 首轮 134 passed / 2 failed；失败分别为随机 ID 以 `-` 开头和旧 venv 导入。ID 已固定前缀并增加确定性反例；前项纳入上行最终测试，隔离导入复测 1 passed / exit 0，见 `import-check.log`。其它通过证据复用，见 `integration-tests.log` |
| bootstrap、Web 组合、部署与写授权迁移 | 112 passed / 1 failed；仅最新 schema 期望 20 需同步为 21，修正后纳入下行；`boundary-tests.log` |
| 写授权迁移、维护门禁、能力、角色/维护/错误脱敏安全验收 | 126 passed，exit 0；`auth-gate-tests.log` |
| Stage 0 安全扫描测试 | `python3 -m unittest discover -s scripts/security/tests -v`；49 passed，exit 0；`security-tests.log` |
| Caddy 真实代理验收 | `MACHINE_TEST_CADDY=<已校验的2.6.2二进制> ... pytest ... test_machine_proxy.py`；1 passed，exit 0。官方 SHA512 校验后实际解析/启动，验证回环绑定、公网机器路径 404、普通路径 Basic Auth、身份头覆盖及内部标记隔离 |

真实浏览器与真实 HTTP 客户端闭环（均为合成数据，`browser-e2e.json`）：

1. 浏览器为 `calzas-rojas` 归类并刷新，版本为 1；机器客户端读取相同分类。
2. 机器 Admin 新建合成二级类目，树版本从 1 到 2；机器把两件商品批量归类。
3. 浏览器刷新后原商品卡片显示机器分类结果，原 SKU 数与 Revision 显示不变。
4. 浏览器再次调整该商品，机器读到新分类与版本 3。
5. 原机器请求和原幂等键重放返回旧结果，但当前浏览器修改仍为版本 3，未被覆盖。
6. 通过 Application 吊销合成机器凭证，下一次真实 Caddy/HTTP 请求立即 401。

临时浏览器页面和服务已关闭，合成 token 已删除。实现未读取真实凭证内容、生产日志、订单或正式商品数据；连接探测仅使用既有 SSH key 路径，没有输出其内容。

## 远端 Linux 部署与验收（2026-10-05）

连接曾因直连路径不稳定中断；恢复后使用本次专用 SSH 复用连接。Linux 从同一提交干净副本按 `build-release.sh`、frozen / no-editable / 系统 Python 3.12 构建，13 个变更安装文件及部署模板逐字核对通过。相关 `pytest -q -p no:cacheprovider` 在显式临时数据/凭证根执行：**462 passed，2 个第三方弃用 warning，exit 0，32.47s**。测试范围包括机器身份、真实 Caddy、客户端、分类 API、SQLite 迁移、bootstrap、部署、写入授权、维护门禁与 security acceptance；不与本地重叠批次相加。

进入维护后停止 Web/Worker，备份旧 release、非秘密配置和 SQLite 一致快照，再经原迁移器在同一事务从 20 升至 21。迁移前后所有既有业务表内容指纹一致，integrity/foreign-key 检查通过，商品文件未修改。磁盘限制下没有复制 2.4 GB 商品文件；该数据库快照只用于本次切换阶段回退，**恢复写入后不得直接覆盖新业务数据**，后续回退须先核对新增写入并制定恢复方案。

官方 `deploy update` 成功，13 维验收报告通过，Admin `system enable-writes` 后重启 Web/Worker，实测：

- `write_enabled`，system status 4 项检查、0 errors、0 warnings；mingyue/dzk `can_write=true`。
- 普通未登录入口 401；公网 `/machine` 和 `/machine/v1/capabilities` 即使伪造内部身份头仍 404。
- FastAPI 8000 与机器代理 8081 均只监听 `127.0.0.1`；原公网入口 8080 保留。
- 新专用系统账号没有 shell/sudo，仅公钥认证、仅允许本地转发至 8081；真实 SSH shell、8000/22 转发及 reverse forwarding 均被拒绝。`sshd -t` 和有效配置核对通过，公钥文件 root 拥有且只读。
- 实际 `ops discover/catalog-list/classifications` 经受限 SSH 隧道成功。缺凭证 401，Origin 混入、Admin 类目管理、未知操作均 403。
- 短期验收凭证撤销后下一请求立即 401，临时明文清理；运营凭证 Editor + catalog.read/catalog.classify，有效期七天，保存在本机私有 0600 文件，服务器不保留明文。
- 渠道 AI 仍为 text_p2/openai/gpt-6-luna，Intake 仍为 qwen/qwen3.8-27b；部署前后非 release 配置不变。本轮无正式分类、商品、库存、SKU 或渠道 API 写入。

验收 bundle：`/var/lib/commerce-ops-evidence/machine-catalog-c7bad27`；报告哈希 `25294cec7e46ba86583a08c8049a77b5476cbb1ad87b842475725e165a2221c5`。上线运行检查、SSH/HTTP 拒绝与吊销证据另存 `machine-catalog-c7bad27-operations`，不改动已授权 bundle；回滚材料保存在 `machine-catalog-c7bad27-rollback`，不含真实业务内容的本地摘要在 `/private/tmp/machine-catalog-rollout`。

真实浏览器业务写闭环复用上方同版本合成验收；线上只读验证不随意改商品分类。未读取订单、生产日志或原始商品图片；本次仅按部署授权访问配置、数据库快照、机器凭证和分类只读摘要，凭证内容不进入聊天/文档/Git。

收尾：已清理本次远端源码副本、测试 venv、候选 release 和传输 bundle；保留正式 release 与回滚材料。最终根盘剩余约 2.8 GB（91% 使用），服务全部 active，schema 21/21，无 pending journal。
