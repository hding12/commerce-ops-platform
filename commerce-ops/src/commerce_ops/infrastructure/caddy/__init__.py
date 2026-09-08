"""Caddy 基础设施包（``commerce_ops.infrastructure.caddy``，S7-01a6a）。

范围（S7-01 用户管理可恢复事务内核的 Caddy 侧落地）：

- ``.users``：users.caddy（Caddy Basic Auth 凭据 snippet）确定性文件存储
  ——实现 ``application.system.user_management`` 冻结的 ``CaddyUsersStore``
  Port。冻结文件语法：只含 ``username hash`` 行（冻结 username 规则 + 受限
  单行 hash token），按 username 字节升序，无注释/无其它内容；读取/写入拒绝
  符号链接、未知格式、多行注入与宽权限；写入固定 0640、同目录原子
  replace + fsync（文件与父目录），绝不留下半成品。hash/密码从不写入 SQLite。
  恢复（``restore``）按字节确定性回到旧快照（原缺失则删除回），供可恢复
  事务补偿使用。

本包不实现真实 Caddy 命令执行（validate/reload 由未来 CLI 接线经注入的
``CaddyLifecycle`` 实现方封装）；不读取环境变量，不触碰正式运行态。
"""

from __future__ import annotations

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
]
