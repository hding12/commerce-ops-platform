"""commerce_ops.cli.user —— 用户管理 ``add`` / ``update`` / ``disable`` CLI 子树。

定位与边界（S7-01a6b；在已合入 ``UserManagementService`` /
``SQLiteUserTransaction`` / ``CaddyUsersStore`` 之上接线；**不注册 main.py**）：

- 本模块提供**可供最终 registrar 接线**的 ``user`` 命令子树（嵌套
  ``add`` / ``update`` / ``disable`` 三个叶子）与确定性参数合同；接线入口为
  ``user_command(context)``（返回冻结 ``Command``）或 ``run(argv, context)``
  （独立解析/分派入口，稳定退出码）。所有叶子都经注入的
  ``UserManagementService`` 执行，**不直接操作 Repository/SQLite/users.caddy/
  平台 API**，不复制领域规则。
- **显式 OS 用户/root 授权检查**：每个叶子在读取口令/执行任何系统动作之前先
  调用注入的 ``authorization.require_system_operator()``（真实默认
  ``infrastructure.caddy.lifecycle.SystemOperatorAuthorization``：root 或
  部署服务用户放行，否则 fail-closed ``os_user_not_authorized``），判定源可
  注入（测试用 fake）。
- **明文口令纪律**：口令只从 ``--password-file``（拒绝符号链接/宽权限/多行/
  超限/非 UTF-8）或交互 prompt（``--prompt``，要求真实终端）读取；**绝不进入
  argv/日志/结果/异常**（hash 亦不输出）。``--password-file`` 与 ``--prompt``
  互斥；``add`` 必须二选一，``update`` 提供口令才选。
- **hash 纪律**：口令 hash 只经注入的 hash provider（真实默认
  ``CaddyPasswordHasher`` = ``caddy hash-password``，明文只走 stdin）取得后传给
  Application；本模块与 SQLite 均**不实现/不保存任何散列算法或 hash**。
- 成功输出 stdout 单行 canonical JSON（``UserChangeResult.to_public()``，不含
  hash/口令/路径）；受控失败抛 ``CommerceOpsError``（由 main 或 ``run`` 映射
  稳定退出码：配置类 3、运行态 1、用法 2）；未知异常不输出 traceback/路径。
  ``pending_apply``（Caddy inactive）作为成功结果状态原样透出。
- 本模块导入零 env/文件/网络副作用；数据根/路径解析只在显式调用
  ``build_default_context`` 时发生。
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.system.user_management import (
    UserChangeResult,
    UserManagementService,
)

# ---------------------------------------------------------------------------
# 冻结常量与稳定 reason token（本模块冻结；新增须 Codex 审核）
# ---------------------------------------------------------------------------

PROG_USER = "commerce-ops user"

#: 角色选择与冻结合同一致（viewer → editor → publisher → admin）。
ROLE_CHOICES: tuple[str, ...] = tuple(role.value for role in Role)

#: 口令文件字节上限（防异常大文件读入）。
_MAX_PASSWORD_FILE_BYTES = 4096
#: 明文口令 UTF-8 字节上限（bcrypt 截断边界，与 hash runner 冻结规则一致）。
_MAX_PLAINTEXT_BYTES = 72

REASON_PASSWORD_REQUIRED = "password_required"
REASON_PASSWORD_TOO_LONG = "password_too_long"
REASON_PASSWORD_INVALID_CHARS = "password_invalid_chars"
REASON_PASSWORD_FILE_SYMLINK = "password_file_symlink"
REASON_PASSWORD_FILE_INVALID_PATH = "password_file_invalid_path"
REASON_PASSWORD_FILE_NOT_REGULAR = "password_file_not_regular"
REASON_PASSWORD_FILE_WIDE_PERMISSIONS = "password_file_wide_permissions"
REASON_PASSWORD_FILE_TOO_LARGE = "password_file_too_large"
REASON_PASSWORD_FILE_ENCODING = "password_file_encoding"
REASON_PASSWORD_FILE_MULTILINE = "password_file_multiline"
REASON_PASSWORD_FILE_EMPTY = "password_file_empty"
REASON_INTERACTIVE_UNAVAILABLE = "interactive_password_unavailable"


def _config_error(reason: str, message: str) -> ConfigurationError:
    return ConfigurationError(message, details={"reason": reason})


def _invalid(reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"reason": reason})


# ---------------------------------------------------------------------------
# 注入面（上下文）
# ---------------------------------------------------------------------------


@runtime_checkable
class HashProvider(Protocol):
    """口令 hash provider Port（真实默认 ``CaddyPasswordHasher``）。

    ``hash_password(plaintext)`` 返回受限单行 Basic-Auth hash token；明文只经
    stdin/注入面传递，绝不进入 argv/结果/日志。CLI 不自行实现散列算法。
    """

    def hash_password(self, plaintext: object) -> str: ...


@runtime_checkable
class OsAuthorization(Protocol):
    """显式 OS 用户/root 授权检查 Port（真实默认
    ``SystemOperatorAuthorization``；未授权抛 ``os_user_not_authorized``）。"""

    def require_system_operator(self) -> None: ...


@dataclass(frozen=True, slots=True)
class UserCommandContext:
    """user 子树的依赖上下文（全部可注入；生产默认见 ``build_default_context``）。

    - ``service``：``UserManagementService``（可恢复事务内核；叶子唯一业务入口）。
    - ``hasher``：口令 hash provider（真实默认 caddy hash-password）。
    - ``authorization``：OS 用户/root 门禁（叶子执行前显式检查）。
    - ``actor``：无 ``--actor`` 时的审计 actor 解析（默认取已授权 OS 主身份）。
    - ``prompt``：交互口令读取（``account`` → 明文）；无终端时抛稳定错误。
    """

    service: UserManagementService
    hasher: HashProvider
    authorization: OsAuthorization
    actor: Callable[[], str]
    prompt: Callable[[str], str]


# ---------------------------------------------------------------------------
# 明文口令读取（只允许 prompt / --password-file；拒绝 symlink 等）
# ---------------------------------------------------------------------------


def _require_no_symlink_ancestors(path: str) -> None:
    """词法 = realpath ⇒ 路径任何组件（含目标自身）都不是符号链接。"""
    if os.path.realpath(path) != os.path.normpath(path):
        raise _config_error(
            REASON_PASSWORD_FILE_SYMLINK,
            "the password file must not be a symbolic link",
        )


def read_password_file(path: object) -> str:
    """读取 ``--password-file`` 明文口令（只读；零写副作用）。

    拒绝：符号链接（含祖先）、非普通文件、组/其它可读（宽权限）、超限、
    非 UTF-8、多行与空文件；公开错误不含路径值与文件内容。返回单行明文
    （去掉行尾单个换行）。
    """
    if not isinstance(path, str) or not path.strip():
        raise _config_error(
            "password_file_required", "a password file path is required"
        )
    stripped = path.strip()
    if not os.path.isabs(stripped):
        raise _config_error(
            "password_file_required",
            "the password file path must be absolute",
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise _config_error(
            REASON_PASSWORD_FILE_INVALID_PATH, "the password file path is invalid"
        )
    _require_no_symlink_ancestors(stripped)
    try:
        info = os.lstat(stripped)
    except FileNotFoundError:
        raise _config_error(
            REASON_PASSWORD_FILE_NOT_REGULAR,
            "the password file does not exist",
        ) from None
    except OSError as exc:
        raise _config_error(
            REASON_PASSWORD_FILE_NOT_REGULAR,
            "the password file is not accessible",
        ) from exc
    if not stat.S_ISREG(info.st_mode):
        raise _config_error(
            REASON_PASSWORD_FILE_NOT_REGULAR,
            "the password file must be a regular file",
        )
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise _config_error(
            REASON_PASSWORD_FILE_WIDE_PERMISSIONS,
            "the password file permissions are too permissive (0600 required)",
        )
    if info.st_size > _MAX_PASSWORD_FILE_BYTES:
        raise _config_error(
            REASON_PASSWORD_FILE_TOO_LARGE, "the password file is too large"
        )
    try:
        fd = os.open(stripped, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _config_error(
            REASON_PASSWORD_FILE_NOT_REGULAR,
            "the password file is not readable",
        ) from exc
    try:
        data = bytearray()
        while True:
            chunk = os.read(fd, 1 << 12)
            if not chunk:
                break
            data.extend(chunk)
    except OSError as exc:
        raise _config_error(
            REASON_PASSWORD_FILE_NOT_REGULAR,
            "the password file is not readable",
        ) from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(data) > _MAX_PASSWORD_FILE_BYTES:
        raise _config_error(
            REASON_PASSWORD_FILE_TOO_LARGE, "the password file is too large"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _config_error(
            REASON_PASSWORD_FILE_ENCODING,
            "the password file must be valid UTF-8",
        ) from exc
    if text.endswith("\n"):
        text = text[:-1]
    if text.endswith("\r"):
        text = text[:-1]
    if not text:
        raise _config_error(
            REASON_PASSWORD_FILE_EMPTY, "the password file is empty"
        )
    if "\n" in text or "\r" in text:
        raise _config_error(
            REASON_PASSWORD_FILE_MULTILINE,
            "the password file must contain a single line",
        )
    return _validate_plaintext(text)


def interactive_password(account: str) -> str:
    """默认交互口令读取：要求真实终端（stdin tty），经 ``getpass`` 读取。

    非终端一律拒绝（绝不静默从管道读取——明文口令只允许显式 prompt 或
    ``--password-file`` 来源）。
    """
    import getpass

    if not sys.stdin.isatty():
        raise _config_error(
            REASON_INTERACTIVE_UNAVAILABLE,
            "an interactive terminal is required to enter a password",
        )
    try:
        value = getpass.getpass(f"Enter password for {account}: ")
    except (EOFError, OSError) as exc:
        raise _config_error(
            REASON_INTERACTIVE_UNAVAILABLE,
            "failed to read the password from the terminal",
        ) from exc
    return _validate_plaintext(value)


def _validate_plaintext(plaintext: str) -> str:
    """明文口令确定性校验（非空、无换行/NUL、UTF-8 长度 ≤ 冻结上限）。"""
    if not isinstance(plaintext, str) or not plaintext:
        raise _invalid(REASON_PASSWORD_REQUIRED, "a password is required")
    if "\n" in plaintext or "\r" in plaintext or "\x00" in plaintext:
        raise _invalid(
            REASON_PASSWORD_INVALID_CHARS,
            "the password must not contain line breaks or NUL",
        )
    if len(plaintext.encode("utf-8")) > _MAX_PLAINTEXT_BYTES:
        raise _invalid(
            REASON_PASSWORD_TOO_LONG,
            "the password is too long (72 UTF-8 bytes maximum)",
        )
    return plaintext


def _resolve_actor(namespace: argparse.Namespace, context: UserCommandContext) -> str:
    """审计 actor：显式 ``--actor`` 优先，否则取已授权 OS 主身份（默认）。"""
    explicit = getattr(namespace, "actor", None)
    if explicit is not None:
        return explicit
    return context.actor()


def _read_plaintext(
    namespace: argparse.Namespace,
    account: str,
    context: UserCommandContext,
) -> str:
    """按叶子参数取明文口令（password_file 与 prompt 互斥由 parser 保证）。"""
    password_file = getattr(namespace, "password_file", None)
    if password_file is not None:
        return read_password_file(password_file)
    if getattr(namespace, "prompt", False):
        return context.prompt(account)
    raise _config_error(
        REASON_PASSWORD_REQUIRED,
        "a password is required (use --password-file or --prompt)",
    )


# ---------------------------------------------------------------------------
# 叶子 handlers（只抛受控错误 / 返回 0；打印只写 stdout JSON）
# ---------------------------------------------------------------------------


def _emit_result(result: UserChangeResult) -> None:
    payload = json.dumps(
        result.to_public(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    sys.stdout.write(payload + "\n")


def _handle_add(namespace: argparse.Namespace, context: UserCommandContext) -> int:
    """``user add``：新增用户（SQLite + users.caddy 可恢复事务）。"""
    context.authorization.require_system_operator()
    username = namespace.username
    plaintext = _read_plaintext(namespace, username, context)
    password_hash = context.hasher.hash_password(plaintext)
    actor = _resolve_actor(namespace, context)
    result = context.service.add(
        username,
        role=namespace.role,
        hash=password_hash,
        enabled=not bool(getattr(namespace, "disabled", False)),
        created_by=actor,
        updated_by=actor,
    )
    _emit_result(result)
    return 0


def _handle_update(namespace: argparse.Namespace, context: UserCommandContext) -> int:
    """``user update``：更新角色 / 启用态 / Basic-Auth 口令（至少一项）。

    是否缺变更由 Application（``UserManagementService``）判定（与冻结合同一致：
    全部未提供 → ``missing_change``），CLI 不复制该规则。
    """
    context.authorization.require_system_operator()
    username = namespace.username
    role: str | None = getattr(namespace, "role", None)
    enabled_setting: bool | None = None
    if getattr(namespace, "enabled_flag", False):
        enabled_setting = True
    elif getattr(namespace, "disabled_flag", False):
        enabled_setting = False
    password_hash: str | None = None
    wants_password = (
        getattr(namespace, "password_file", None) is not None
        or bool(getattr(namespace, "prompt", False))
    )
    if wants_password:
        plaintext = _read_plaintext(namespace, username, context)
        password_hash = context.hasher.hash_password(plaintext)
    actor = _resolve_actor(namespace, context)
    result = context.service.update(
        username,
        role=role,
        enabled=enabled_setting,
        hash=password_hash,
        updated_by=actor,
    )
    _emit_result(result)
    return 0


def _handle_disable(namespace: argparse.Namespace, context: UserCommandContext) -> int:
    """``user disable``：只更新 SQLite enabled=false（保留 snippet 凭据行）。"""
    context.authorization.require_system_operator()
    username = namespace.username
    actor = _resolve_actor(namespace, context)
    result = context.service.disable(username, updated_by=actor)
    _emit_result(result)
    return 0


_HANDLERS: dict[str, Callable[[argparse.Namespace, UserCommandContext], int]] = {
    "add": _handle_add,
    "update": _handle_update,
    "disable": _handle_disable,
}


# ---------------------------------------------------------------------------
# argparse 组装（独立入口与最终 registrar 接线共用同一 configure）
# ---------------------------------------------------------------------------


def _add_secret_options(parser: argparse.ArgumentParser, *, required: bool) -> None:
    """口令来源互斥组：``--password-file PATH`` 或 ``--prompt``。"""
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument(
        "--password-file",
        metavar="PATH",
        default=None,
        help="从指定文件读取明文口令（拒绝符号链接/宽权限/多行；文件需 0600）",
    )
    group.add_argument(
        "--prompt",
        action="store_true",
        default=False,
        help="从交互终端提示输入明文口令（需要真实终端）",
    )


def configure_user_parser(parser: argparse.ArgumentParser) -> None:
    """给 ``user`` 子命令 parser 追加嵌套 ``add``/``update``/``disable`` 子命令。

    与冻结合同一致：``add`` 必填 ``--role``（viewer/editor/publisher/admin）与
    口令来源；``update`` 至少提供 role/enabled/disabled/口令之一；``disable``
    只接受 username。每个叶子可选 ``--actor``（缺省取已授权 OS 主身份）。
    """
    actions = parser.add_subparsers(
        dest="user_action",
        metavar="ACTION",
        title="用户操作",
        description="add/update/disable（用户管理可恢复事务）。",
    )

    add = actions.add_parser(
        "add",
        help="新增用户（SQLite + users.caddy 两侧可恢复事务）",
        description="新增用户：只接受经 hash runner 生成的受限 hash；hash 不写 SQLite。",
    )
    add.add_argument("username", metavar="USERNAME", help="目标用户名（冻结 username 规则）")
    add.add_argument(
        "--role",
        required=True,
        choices=ROLE_CHOICES,
        metavar="ROLE",
        help="角色：" + " → ".join(ROLE_CHOICES),
    )
    add.add_argument(
        "--disabled",
        action="store_true",
        default=False,
        help="以禁用状态创建账号（默认启用）",
    )
    add.add_argument("--actor", metavar="ACTOR", default=None,
                     help="审计 actor（缺省为当前已授权 OS 主身份）")
    _add_secret_options(add, required=True)

    update = actions.add_parser(
        "update",
        help="更新角色 / 启用态 / Basic-Auth 口令",
        description="至少提供 role、enabled/disabled 或口令之一；无实际变化时幂等 no-op。",
    )
    update.add_argument("username", metavar="USERNAME", help="目标用户名")
    update.add_argument("--role", choices=ROLE_CHOICES, metavar="ROLE", default=None,
                        help="新角色（viewer/editor/publisher/admin）")
    state = update.add_mutually_exclusive_group()
    state.add_argument("--enabled", dest="enabled_flag", action="store_true",
                       default=False, help="启用账号（重新启用已禁用账号）")
    state.add_argument("--disabled", dest="disabled_flag", action="store_true",
                       default=False, help="禁用账号（等效 disable；保留 snippet 行）")
    update.add_argument("--actor", metavar="ACTOR", default=None,
                        help="审计 actor（缺省为当前已授权 OS 主身份）")
    _add_secret_options(update, required=False)

    disable = actions.add_parser(
        "disable",
        help="禁用用户（只更新 SQLite enabled=false）",
        description="禁用用户：不删除/不改写 users.caddy 凭据行（Web resolver 每请求现读 SQLite）。",
    )
    disable.add_argument("username", metavar="USERNAME", help="目标用户名")
    disable.add_argument("--actor", metavar="ACTOR", default=None,
                         help="审计 actor（缺省为当前已授权 OS 主身份）")


def build_parser(*, prog: str = PROG_USER) -> argparse.ArgumentParser:
    """独立 ``commerce-ops user`` 解析器（测试与直接调用入口）。"""
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Commerce Ops Platform 用户管理（add/update/disable）。",
    )
    configure_user_parser(parser)
    return parser


# ---------------------------------------------------------------------------
# 分派 / 独立入口 / registrar 接线
# ---------------------------------------------------------------------------


def _dispatch(
    namespace: argparse.Namespace,
    context: UserCommandContext | None = None,
) -> int:
    """按命名空间分派到叶子动作（add/update/disable）。

    ``context=None``（main 默认 registrar 接线形态）时只在**确有动作执行**时才经
    ``build_default_context()`` 惰性构造真实默认上下文：无动作 / 帮助路径零 env /
    数据根副作用；显式传入 ``context`` 的行为与既有测试一致。
    """
    action = getattr(namespace, "user_action", None)
    handler = _HANDLERS.get(action)
    if handler is None:
        build_parser().print_help(sys.stdout)
        return 0
    effective = context if context is not None else build_default_context()
    return handler(namespace, effective)


def _map_error(error: CommerceOpsError) -> int:
    if error.code is ErrorCode.CONFIGURATION:
        return 3
    return 1


def run(
    argv: Sequence[str] | None = None,
    *,
    context: UserCommandContext,
) -> int:
    """独立运行入口：解析 argv 并分派到叶子，映射稳定退出码。

    ``argv=None`` 取 ``sys.argv[1:]``。成功 0；``CommerceOpsError`` → 配置类 3 /
    运行态 1（错误只写安全公开 message）；argparse 用法错误 2；SIGINT 130；
    未知异常只输出固定安全文案（1）。叶子本身可被 main 的 Registrar 直接复用
    （经 ``user_command`` 接线），此时由 main 负责同款映射。
    """
    effective = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        namespace = parser.parse_args(effective)
    except SystemExit as exc:  # argparse -h/用法错误
        code = exc.code
        return code if isinstance(code, int) else (2 if code else 0)
    try:
        return _dispatch(namespace, context)
    except CommerceOpsError as exc:
        sys.stderr.write(exc.message + "\n")
        return _map_error(exc)
    except KeyboardInterrupt:
        return 130
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (2 if code else 0)
    except Exception:  # noqa: BLE001 —— 未知异常：安全面，无 traceback/路径/repr
        sys.stderr.write("发生未预期的内部错误。\n")
        return 1


def user_command(context: UserCommandContext | None = None) -> Any:
    """返回可注册进 main ``Registrar`` 的冻结 ``Command``（延迟导入避免包级耦合）。

    - ``context`` 缺省 / ``None``：真实默认上下文（``build_default_context``）在
      **首次实际执行**叶子动作时才构造——注册、``--help``、根帮助与无动作帮助
      零 env / 数据根 / SQLite 副作用（main 默认 registrar 即以此形态接线）。
    - 显式传入 ``context`` 的行为保持不变（测试注入 fake 上下文；与既有
      ``user_command(context)`` 调用面完全兼容）。
    """
    from commerce_ops.cli.main import Command

    return Command(
        name="user",
        help="用户管理（add/update/disable）",
        description="用户管理可恢复事务：add/update/disable（详见各 ACTION 帮助）。",
        handler=lambda namespace: _dispatch(namespace, context),
        configure=configure_user_parser,
    )


# ---------------------------------------------------------------------------
# 真实默认组合（显式调用才读 env / 打开数据根；测试一律显式注入 fake）
# ---------------------------------------------------------------------------


def build_default_context(
    *,
    config: Any | None = None,
    users_file: str | None = None,
    caddy_config: str | None = None,
    caddy_bin: str | None = None,
) -> UserCommandContext:
    """真实默认上下文（供最终 registrar 接线；显式调用才解析 env / 打开数据根）。

    - 授权门禁：真实 OS 用户/root 检查（root 或部署服务用户，否则 fail-closed）。
    - users.caddy / 主 Caddyfile / caddy 二进制：显式参数 > 环境变量
      ``COMMERCE_OPS_CADDY_USERS_FILE`` > ``deploy_assets`` 冻结生产默认。
    - 数据根经 ``bootstrap.resolve_config`` / ``open_runtime`` 打开（要求 schema
      已 CURRENT；**绝不自动迁移**既有 DB）；用户显式事务复用同一
      ``SQLiteDatabase``（``SQLiteUserTransaction``）。
    - actor 缺省取已授权 OS 主身份；prompt 为真实终端读取。
    """
    from commerce_ops.cli import deploy_assets
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.infrastructure.caddy import (
        CaddyLifecycleRunner,
        CaddyPasswordHasher,
        CaddyUsersStore,
        SystemOperatorAuthorization,
    )
    from commerce_ops.infrastructure.sqlite import SQLiteUserTransaction

    runtime_config = config if config is not None else resolve_config()
    runtime = open_runtime(runtime_config)
    snippet_path = (
        users_file
        or os.environ.get("COMMERCE_OPS_CADDY_USERS_FILE")
        or deploy_assets.DEFAULT_CADDY_USERS_FILE
    )
    config_path = caddy_config or deploy_assets.DEFAULT_CADDY_CONFIG
    bin_path = caddy_bin or deploy_assets.DEFAULT_CADDY_BIN
    authorization = SystemOperatorAuthorization()
    service = UserManagementService(
        users=SQLiteUserTransaction(runtime.database),
        snippet=CaddyUsersStore(snippet_path),
        caddy=CaddyLifecycleRunner(config_path=config_path, caddy_bin=bin_path),
    )
    return UserCommandContext(
        service=service,
        hasher=CaddyPasswordHasher(caddy_bin=bin_path),
        authorization=authorization,
        actor=authorization.principal_username,
        prompt=interactive_password,
    )


__all__ = [
    "PROG_USER",
    "ROLE_CHOICES",
    "UserCommandContext",
    "HashProvider",
    "OsAuthorization",
    "read_password_file",
    "interactive_password",
    "configure_user_parser",
    "build_parser",
    "run",
    "user_command",
    "build_default_context",
]
