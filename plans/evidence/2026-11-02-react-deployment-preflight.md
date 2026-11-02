# React 集成版部署预检（2026-11-02）

用户已授权尝试部署。候选发布源码为 `86ce2746`（`42853bbe` 整合基线加已上线类目热修复）；React 仅提供 `/preview/react`，旧业务入口保留。尚未执行真实 `deploy update`、重启、写授权变更或任何渠道写操作，也未远程推送。

## 已验证

- 通过既有管理员 SSH 客户端连接已确认服务器；不读取凭证或环境文件正文。`deploy status`、`deploy doctor` 退出0，Web/Worker/Caddy 均 active。
- 经 systemd 既有 EnvironmentFile 机制执行只读 `system status --json`：`write_enabled`，schema 53/53，4 项检查通过，无 pending mutation journal。
- 只读核对安装代码哈希，找回已部署而尚未纳入 Git 的类目热修复；相关来源、35 项 Python 与24项 Node测试见同日整合证据。
- 使用 clean Git bundle 在服务器 `/tmp` 隔离构建；Node 24.14.1 与本地验证一致，Linux工具包按官方 SHA256 校验。构建运行 `UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1 deploy/commerce-ops/build-release.sh /tmp/react-release-build-86ce2746`，退出0；CLI `--version`、`--help` 冒烟通过。临时工具不安装到系统路径。
- 现有官方 CLI 执行 `deploy update --release-dir /tmp/react-release-build-86ce2746 --dry-run`，退出0。计划为原子替换 release、保留 env、渲染配置、验证 Caddy、重启三单元和 postflight；未执行写阶段。
- 生产服务仍保持原版本、原可写模式。候选包保留在上述服务器临时路径，构建日志为 `/tmp/react-release-build-86ce2746.log`。

## 切换前尚缺

候选源码 commit 与当前持久写授权绑定不同。启动复验会将漂移授权降为维护只读；`deploy update` 的服务 postflight 通过并不等于业务可写。依据最终验收合同，必须准备与候选源码、依赖、配置、数据根及 schema 绑定的完整最终门禁证据，并验证备份与回滚恢复路径，再由 Admin 经正式 `system enable-writes` 恢复写入。

本轮集成测试、构建和 dry-run 不能替代完整13维门禁报告。旧报告不得通过改写绑定或机械将各维标为通过来代替重新验收。因此部署停在正式切换前，未宣称上线成功。后续继续应先完成该门禁及恢复闭环，再复核候选包和运行态是否漂移。
