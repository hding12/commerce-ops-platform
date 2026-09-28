# 入库通用修复交付证据

2026-09-29，Codex 验收后部署；运行源码 `5065a524039b6f71df8ccef99ea22c19372e31fa`，发布 `intake-repair-5065a52`，schema 19。本文为后续文档提交，不改变运行代码。

## 交付与限制

完成通用字段确定性整理、显式审核处置、SKU 编译预检和失败提交关联返审；管理员维护模式 CLI 可在严格无正式副作用证明后终止失败事务。原会话、失败原因与证据保留；不自动 Apply，不推断名称中的颜色，不新增库存。普通网页用户不能终止事务。已有正式副作用的旧子会话不自动处置。

本次指定失败事务已受控终止并创建唯一 REVIEW 子会话；原会话版本与文档摘要不变，无正式商品 revision。未决事务为 0。最终维度未保存的历史根因按用户要求排后，见 `../backlog/2026-09-28-intake-dimension-persistence.md`。

## 验收证据

- Linux 源码 `9607a3d` 执行 `pytest -q -p no:cacheprovider commerce-ops/tests`：8876 passed、5 failed、1 skipped。三个媒体测试为已有资源版本参数断言滞后，一个仓储测试未包含新终态，一个安装环境断言不适用于源码 PYTHONPATH。
- `5065a52` 相对上述基线仅修改两个测试文件。实际安装发行环境复核媒体、仓储与整个 core revision adapter 测试文件：49 passed；隔离执行被跳过的 import 测试：1 passed。命令均退出 0；安装产物指纹与源码一致。原全量失败日志保留，不表述为一次全绿全量运行。
- Linux 原始及复核日志：`/tmp/intake-repair-linux-evidence/` 下 `full-tests-run.json`、`tests.log`、`tests-run.json`、`final-check-0.log` 至 `final-check-2.log`。
- 真实浏览器合成数据验收：自动整理、映射/备注/忽略、刷新持久化、旧稿升级、新生成事实保留、正常入库两 SKU、维护模式返审拒绝、管理员终止后编辑/入库与重复打开同一子会话。证据：本机 `/private/tmp/intake-repair-evidence/browser-fields.json`、`browser-controlled-recovery.json`。
- 正式最终门禁 13/13，通过官方 `system enable-writes` 恢复。证据目录 `/var/lib/commerce-ops-evidence/intake-repair-5065a52`，启用后不得改写。报告 SHA256：`44e05425049d4159a9a36069bbcc8f5bce9b90d97526ca59310ea4acbae61ea1`。
- web/worker 实际重启后重新核对：write_enabled，两个指定运营账号均为 enabled publisher，返审页面 HTTP 200 且 app_can_write=true，未决事务 0，web/worker/caddy active。首次紧随重启的 HTTP 检查早于服务就绪而连接拒绝，就绪后只读复核通过。

## 运维记录

schema 18→19 已通过 integrity 与外键检查。旧发行版及 SQLite 在线备份保留在 `/var/backups/commerce-ops-intake-5065a52/`，未下载生产数据库。

首次发行构建引用 ubuntu 私有目录中的 uv Python，服务账号不能执行；部署工具自动回滚。改用系统 Python 重建同一源码，并先以服务账号执行版本检查，再部署成功。后续 Linux 构建应设置 `UV_PYTHON_PREFERENCE=only-system UV_PYTHON_DOWNLOADS=never` 并优先 `/usr/bin`；发行前必须进行服务账号解释器可执行检查。

本轮两个临时发行构建目录已清理，保留正式发行、回滚备份与验收证据。清理后磁盘约 2.8 GB 可用、91% 使用；本次不删除未知归属历史文件。

开发与自动测试均使用临时合成数据/凭证/媒体。生产读取与受控修复限定用户授权对象；未导出凭证、买家数据或媒体内容，未执行渠道 API 写入，未变更生产库存。自动审批拒绝扩大普通用户终止权限及放宽副作用证明，最终保留 Admin CLI 和严格校验。
