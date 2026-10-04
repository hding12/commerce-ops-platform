# 商品分类机器访问第一版本地验收

状态：本地实现与闭环通过，生产部署待网络恢复。正式业务数据、用户账号和生产写门禁未改动；未推送 GitHub。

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

## 未完成与下一步

服务器 SSH 连接超时，沙箱外重试同样失败，HTTP healthz 也超时；因此没有远端 Linux 构建、正式 schema 21 迁移、Caddy 更新、受限 SSH 账号开通、正式机器凭证签发或账号写权限复核。

恢复连接后按既有 Linux 发布流程：备份与维护 → 构建/迁移/发布 → 当前代码与配置绑定验收 → Admin 显式恢复写入 → 配置专用无 shell SSH 转发账号 → 签发最小范围凭证 → 只读验证正式分类查询及 mingyue/dzk 既有权限。业务写闭环已用合成数据验证，不为验收随意改正式商品分类。SSH 的实际禁 shell/禁其它端口仍属部署验收待办，不能用文档配置代替验证。
