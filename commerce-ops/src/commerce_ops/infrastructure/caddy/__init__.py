"""Caddy 基础设施包（``commerce_ops.infrastructure.caddy``，S7-01a6a/01a6b）。

范围（S7-01 用户管理可恢复事务内核的 Caddy 侧落地）：

- ``.users``：users.caddy（Caddy Basic Auth 凭据 snippet）确定性文件存储
  ——实现 ``application.system.user_management`` 冻结的 ``CaddyUsersStore``
  Port。冻结文件语法：只含 ``username hash`` 行（冻结 username 规则 + 受限
  单行 hash token），按 username 字节升序，无注释/无其它内容；读取/写入拒绝
  符号链接、未知格式、多行注入与宽权限；写入固定 0640、同目录原子
  replace + fsync（文件与父目录），绝不留下半成品。hash/密码从不写入 SQLite。
  恢复（``restore``）按字节确定性回到旧快照（原缺失则删除回），供可恢复
  事务补偿使用。
- ``.lifecycle``：真实但可注入的 Caddy 受管生命周期实现 ——
  ``CaddyLifecycleRunner``（``caddy validate`` / ``caddy reload`` / active 探测，
  无 shell 参数数组、固定超时、捕获并脱敏输出，命令级失败归一为
  ``CaddyRunResult(ok=False)`` 而不抛）、``CaddyPasswordHasher``（``caddy
  hash-password``，明文只经 stdin，绝不进入 argv/结果/日志）、
  ``SubprocessCommandExecutor``（可注入子进程执行面）与
  ``SystemOperatorAuthorization``（真实默认 OS 用户/root 门禁）。三者共同实现
  ``application.system.user_management`` 冻结的 ``CaddyLifecycle`` Port 与 CLI
  接线所需执行面。

本包不读取环境变量，不触碰正式运行态；所有路径/二进制/端点/超时都由构造参数
显式给定（默认与 ``cli.deploy_assets`` 冻结部署默认一致）。
"""

from __future__ import annotations

from .lifecycle import (
    AUTHORIZED_OS_USERS,
    CaddyLifecycleRunner,
    CaddyPasswordHasher,
    CommandExecutor,
    CommandOutcome,
    DEFAULT_ADMIN_ADDRESS,
    DEFAULT_CADDY_ADAPTER,
    DEFAULT_CADDY_BIN,
    MAX_DIAGNOSTIC_CHARS,
    PROBE_TIMEOUT_SECONDS,
    RUN_TIMEOUT_SECONDS,
    SubprocessCommandExecutor,
    SystemOperatorAuthorization,
    probe_admin_api,
    sanitize_output,
)
from .users import (
    CaddyUsersStore,
    REASON_DIRECTORY_MISSING,
    REASON_DIRECTORY_SYMLINK,
    REASON_INVALID_FORMAT,
    REASON_IO,
    REASON_NOT_REGULAR,
    REASON_SYMLINK,
    REASON_WIDE_PERMISSIONS,
    SNIPPET_FILE_MODE,
    parse_snippet_bytes,
    render_snippet,
)

__all__ = [
    # users.caddy snippet 存储
    "CaddyUsersStore",
    "SNIPPET_FILE_MODE",
    "REASON_DIRECTORY_MISSING",
    "REASON_DIRECTORY_SYMLINK",
    "REASON_SYMLINK",
    "REASON_NOT_REGULAR",
    "REASON_WIDE_PERMISSIONS",
    "REASON_INVALID_FORMAT",
    "REASON_IO",
    "render_snippet",
    "parse_snippet_bytes",
    # 受管生命周期 / hash runner / OS 用户门禁 / 执行面
    "DEFAULT_CADDY_BIN",
    "DEFAULT_CADDY_ADAPTER",
    "DEFAULT_ADMIN_ADDRESS",
    "RUN_TIMEOUT_SECONDS",
    "PROBE_TIMEOUT_SECONDS",
    "MAX_DIAGNOSTIC_CHARS",
    "AUTHORIZED_OS_USERS",
    "CommandOutcome",
    "CommandExecutor",
    "SubprocessCommandExecutor",
    "CaddyLifecycleRunner",
    "CaddyPasswordHasher",
    "SystemOperatorAuthorization",
    "probe_admin_api",
    "sanitize_output",
]
