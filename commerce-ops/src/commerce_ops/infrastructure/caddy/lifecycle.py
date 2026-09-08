"""Caddy 受管生命周期真实 runner / 口令 hash runner / OS 用户门禁（S7-01a6b）。

本模块在 ``application.system.user_management`` 冻结的 ``CaddyLifecycle`` Port
之上提供 **真实但可注入** 的 Caddy 侧实现（供用户管理 CLI 接线；应用协调方只
消费 Port，见 ``user_management`` 模块 docstring）：

- ``CaddyLifecycleRunner``：对磁盘上**主配置**（``Caddyfile``，``basic_auth``
  块内 ``import`` 当前 users.caddy）执行 ``caddy validate`` / ``caddy reload``。
  构造冻结主配置路径、caddy 二进制、adapter、admin 端点与**固定超时**；命令一律
  以**无 shell 参数数组**（``shell=False``）执行，stdout/stderr 被捕获并脱敏
  （去控制字符 + 上限截断）。任何命令级失败（二进制缺失/超时/非零退出/异常）都
  归一为 ``CaddyRunResult`` ``ok=False`` + 稳定 reason token，**绝不抛异常**——
  协调方据 ``ok`` 判定并执行补偿，抛异常会绕过补偿路径（重要不变量）。只有
  构造期的词法配置错误抛 ``ConfigurationError``。
- ``CaddyPasswordHasher``：调用 ``caddy hash-password`` 生成 Basic-Auth hash。
  **明文只经 stdin 传给子进程**（绝不进入 argv/结果/错误/日志），stdout 只取
  首个受限 hash token（复用 ``is_valid_hash_token`` 复验，构造/错误不回显明文与
  hash）。任何失败抛稳定 ``ConfigurationError``，reason token 机器可判定。
- ``SystemOperatorAuthorization``：真实默认 **OS 用户/root 门禁** —— 有效
  euid 为 0（root）或当前登录用户名在显式允许集合（默认 ``commerce-ops`` /
  ``caddy`` 部署服务用户）内才放行；否则抛稳定 ``ConfigurationError``
  （``os_user_not_authorized``）。判定源（uid/用户名探测）可注入，测试用 fake，
  生产默认取真实 OS 事实（``os.geteuid`` + ``pwd``）。
- ``SubprocessCommandExecutor``：真实子进程执行器（argv 数组、可选 stdin bytes、
  固定超时、捕获输出、脱敏）；命令级失败归一为 ``CommandOutcome``（不抛），
  供上述 runner/hasher 与未来 deploy 生命周期复用同一执行面。

本模块不读取环境变量、不读取数据根、不触碰正式运行态；路径/二进制/端点/超时都
由构造参数显式给定。默认值与 ``cli.deploy_assets`` 冻结部署默认一致（infra 不
反向导入 cli，常量在此镜像并注释对齐）。
"""

from __future__ import annotations

import os
import pwd
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib import request as _url_request
from urllib.error import HTTPError

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system.user_management import (
    CaddyRunResult,
    is_valid_hash_token,
)

# ---------------------------------------------------------------------------
# 冻结默认（镜像 cli.deploy_assets 部署默认；本模块不反向导入 cli）
# ---------------------------------------------------------------------------

DEFAULT_CADDY_BIN = "/usr/bin/caddy"  # 与 deploy_assets.DEFAULT_CADDY_BIN 一致
DEFAULT_CADDY_ADAPTER = "caddyfile"
DEFAULT_ADMIN_ADDRESS = "127.0.0.1:2019"  # Caddy 默认 admin API（reload --address 形态）
RUN_TIMEOUT_SECONDS = 30.0  # validate/reload/hash 固定默认超时
PROBE_TIMEOUT_SECONDS = 2.0  # active 探测固定短超时
MAX_DIAGNOSTIC_CHARS = 2000  # 脱敏诊断输出上限

#: 稳定 reason token（本模块冻结；新增须 Codex 审核）。
REASON_UNAVAILABLE = "unavailable"
REASON_TIMEOUT = "timeout"
REASON_ERROR = "error"

# bcrypt 明文长度上限（caddy bcrypt 截断行为；冻结规则，防止静默截断）。
_BCRYPT_MAX_PLAINTEXT_BYTES = 72
# caddy hash-password --algorithm 冻结取值。
_ALLOWED_HASH_ALGORITHMS = frozenset(("bcrypt", "scrypt"))

_ADMIN_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._-]+(?::[0-9]+)?$")


def _config_error(reason: str, message: str) -> ConfigurationError:
    return ConfigurationError(message, details={"reason": reason})


def _require_absolute(value: object, *, field: str) -> str:
    """词法校验绝对路径（非空、无控制字符、os.path.isabs）；不回显值。"""
    if not isinstance(value, str) or not value.strip():
        raise _config_error("invalid_path", f"{field} must be a non-empty path")
    stripped = value.strip()
    if not os.path.isabs(stripped):
        raise _config_error(
            "invalid_path", f"{field} must be an absolute path"
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise _config_error("invalid_path", f"{field} is invalid")
    return stripped


def _require_token(value: object, *, field: str) -> str:
    """词法校验短 token（字母数字点连字符下划线；不回显值）。"""
    if not isinstance(value, str):
        raise _config_error("invalid_token", f"{field} must be a string")
    stripped = value.strip()
    if not stripped or not re.fullmatch(r"[A-Za-z0-9._-]+", stripped):
        raise _config_error("invalid_token", f"{field} is invalid")
    return stripped


def _require_positive(value: object, *, field: str) -> float:
    """校验正有限超时秒数（bool 拒绝；不回显值）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _config_error("invalid_timeout", f"{field} must be a number")
    number = float(value)
    if not number > 0:
        raise _config_error("invalid_timeout", f"{field} must be positive")
    return number


def sanitize_output(text: str) -> str:
    """脱敏命令输出：去控制字符（保留换行）、上限截断（供诊断；不落原始输出）。

    只处理字符串形态；decode 失败由调用方以 ``errors="replace"`` 先行归一。
    """
    cleaned = "".join(
        ch for ch in text if ch == "\n" or (ord(ch) >= 0x20 and ord(ch) != 0x7F)
    )
    if len(cleaned) > MAX_DIAGNOSTIC_CHARS:
        cleaned = cleaned[:MAX_DIAGNOSTIC_CHARS] + "…"
    return cleaned


def _decode_bytes(data: bytes | None) -> str:
    return sanitize_output(
        (b"" if data is None else data).decode("utf-8", errors="replace")
    )


# ---------------------------------------------------------------------------
# 子进程执行面（可注入；真实实现只包 subprocess）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    """一次子进程执行的确定性结果（不抛异常表示命令级失败）。

    - ``exit_code``：进程退出码；启动失败/超时（未产生退出码）为 ``None``。
    - ``error``：命令级失败稳定 token（``None`` = 进程正常启动并退出）；取值
      ``unavailable``（二进制缺失）/ ``timeout``（固定超时）/ ``error``（其它
      OSError 或执行器内部故障）。
    - ``stdout``/``stderr``：已脱敏文本（诊断用；hash/密码永不出现于 argv 与
      stdout 之外，明文只经 stdin 传递）。
    """

    exit_code: int | None
    error: str | None = None
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.error is None and self.exit_code == 0

    def __post_init__(self) -> None:
        if self.exit_code is not None and not isinstance(self.exit_code, int):
            raise InvalidArgumentError(
                "exit_code must be an integer or None",
                details={"reason": "invalid_exit_code"},
            )
        if self.error is not None and self.error not in (
            REASON_UNAVAILABLE,
            REASON_TIMEOUT,
            REASON_ERROR,
        ):
            raise InvalidArgumentError(
                "error must be a stable failure token or None",
                details={"reason": "invalid_error_token"},
            )
        if self.error is None and self.exit_code is None:
            raise InvalidArgumentError(
                "a started process must have an exit code",
                details={"reason": "invalid_exit_code"},
            )


@runtime_checkable
class CommandExecutor(Protocol):
    """无 shell 子进程执行 Port（真实实现 ``SubprocessCommandExecutor``）。

    约定：任何命令级失败都归一为 ``CommandOutcome``（不抛）；只有执行器自身的
    契约/编程错误才抛异常。
    """

    def execute(
        self,
        argv: Sequence[str],
        *,
        stdin_bytes: bytes | None,
        timeout: float,
    ) -> CommandOutcome: ...


class SubprocessCommandExecutor:
    """真实子进程执行器：argv 数组（``shell=False``）+ 可选 stdin bytes + 固定
    超时 + 捕获输出并脱敏；启动失败/超时归一为 ``CommandOutcome``（不抛）。"""

    __slots__ = ()

    def execute(
        self,
        argv: Sequence[str],
        *,
        stdin_bytes: bytes | None,
        timeout: float,
    ) -> CommandOutcome:
        args = tuple(argv)
        if not args or not all(isinstance(part, str) for part in args):
            raise TypeError("argv must be a sequence of strings")
        if stdin_bytes is not None and not isinstance(stdin_bytes, bytes):
            raise TypeError("stdin_bytes must be bytes or None")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not float(timeout) > 0:
            raise ValueError("timeout must be a positive number")
        try:
            proc = subprocess.run(
                list(args),
                shell=False,
                input=stdin_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=float(timeout),
            )
        except FileNotFoundError:
            return CommandOutcome(
                exit_code=None,
                error=REASON_UNAVAILABLE,
                stderr="executable not found",
            )
        except subprocess.TimeoutExpired as exc:
            return CommandOutcome(
                exit_code=None,
                error=REASON_TIMEOUT,
                stdout=_decode_bytes(exc.stdout),
                stderr=_decode_bytes(exc.stderr) or "command timed out",
            )
        except OSError:
            return CommandOutcome(
                exit_code=None,
                error=REASON_ERROR,
                stderr="command execution failed",
            )
        return CommandOutcome(
            exit_code=proc.returncode,
            stdout=_decode_bytes(proc.stdout),
            stderr=_decode_bytes(proc.stderr),
        )

    def __repr__(self) -> str:
        return "SubprocessCommandExecutor()"


# ---------------------------------------------------------------------------
# active 探测（真实默认：回环本机 Caddy admin API；可注入替身）
# ---------------------------------------------------------------------------


def probe_admin_api(
    address: str = DEFAULT_ADMIN_ADDRESS,
    timeout: float = PROBE_TIMEOUT_SECONDS,
) -> bool:
    """真实 active 探测：GET ``http://<address>/config/``。

    - 有 HTTP 响应（含 4xx/5xx）⇒ Caddy admin API 存活 ⇒ ``True``；
    - 连接拒绝 / 超时 / 域名失败 / 其它网络错误 ⇒ ``False``（inactive 方向
      fail-safe：协调方不 reload、结果记 ``pending_apply``，绝不伪称成功）。
    - 只访问回环本机固定 admin 端点；不解析环境变量、不联网外发。
    """
    if not isinstance(address, str) or not address.strip():
        raise _config_error("invalid_address", "admin address is invalid")
    endpoint = "http://" + address.strip().rstrip("/") + "/config/"
    try:
        with _url_request.urlopen(endpoint, timeout=timeout) as response:
            response.read()
        return True
    except HTTPError:
        # 4xx/5xx 同样说明 admin API 存活（caddy 正在运行）。
        return True
    except Exception:  # noqa: BLE001 —— 探测只产出 bool；任何网络错误都归 inactive
        return False


# ---------------------------------------------------------------------------
# CaddyLifecycle 真实实现（先 validate 后 reload 的先后次序由协调方保证；
# 本 runner 只执行单条命令，绝不自行触发另一条命令）
# ---------------------------------------------------------------------------


class CaddyLifecycleRunner:
    """``CaddyLifecycle`` Port 的真实 runner（validate/reload/active）。

    构造只做词法校验与依赖注入；不执行任何命令、不读文件。每次 ``validate`` /
    ``reload`` 都以固定超时执行**单条** caddy 命令（argv 数组、无 shell），
    命令级失败归一为 ``CaddyRunResult(ok=False, reason=<token>)`` 而不抛异常。
    ``active()`` 默认探测本机 admin API（可注入替身）。最近一次失败诊断以脱敏
    文本保存在 ``last_diagnostic``（不进入结果/异常）。
    """

    def __init__(
        self,
        *,
        config_path: str,
        caddy_bin: str = DEFAULT_CADDY_BIN,
        adapter: str = DEFAULT_CADDY_ADAPTER,
        admin_address: str = DEFAULT_ADMIN_ADDRESS,
        timeout: float = RUN_TIMEOUT_SECONDS,
        executor: CommandExecutor | None = None,
        active_probe: Callable[[], bool] | None = None,
    ) -> None:
        self._config_path = _require_absolute(config_path, field="config_path")
        self._caddy_bin = _require_absolute(caddy_bin, field="caddy_bin")
        self._adapter = _require_token(adapter, field="adapter")
        if not isinstance(admin_address, str) or not _ADMIN_ADDRESS_RE.fullmatch(
            admin_address.strip()
        ):
            raise _config_error(
                "invalid_address", "admin_address must be host:port"
            )
        self._admin_address = admin_address.strip()
        self._timeout = _require_positive(timeout, field="timeout")
        self._executor = executor if executor is not None else SubprocessCommandExecutor()
        if not isinstance(self._executor, CommandExecutor):
            raise TypeError("executor must be a CommandExecutor")
        if active_probe is not None and not callable(active_probe):
            raise TypeError("active_probe must be callable or None")
        self._active_probe = active_probe
        self._last_diagnostic = ""

    # ------------------------------------------------------------ Port 面

    def validate(self) -> CaddyRunResult:
        """执行 ``caddy validate --config <主配置> --adapter <adapter>``。

        校验的是磁盘上当前候选组合（主配置 + 已替换的 users.caddy）；本方法
        绝不触发 reload（先后次序由协调方保证）。
        """
        argv = [
            self._caddy_bin,
            "validate",
            "--config",
            self._config_path,
            "--adapter",
            self._adapter,
        ]
        return self._run_command(argv, family="caddy_validate")

    def active(self) -> bool:
        """Caddy 是否 active：默认探测本机 admin API；可注入替身（如测试）。"""
        probe = self._active_probe
        if probe is None:
            probe = lambda: probe_admin_api(  # noqa: E731 —— 构造期冻结探测
                self._admin_address, PROBE_TIMEOUT_SECONDS
            )
        return bool(probe())

    def reload(self) -> CaddyRunResult:
        """执行 ``caddy reload --config <主配置> --adapter <adapter>
        --address <admin>``（把磁盘当前配置加载到运行中的 Caddy）。

        只应由协调方在 ``validate()`` 通过且 ``active()`` 为真后调用。
        """
        argv = [
            self._caddy_bin,
            "reload",
            "--config",
            self._config_path,
            "--adapter",
            self._adapter,
            "--address",
            self._admin_address,
        ]
        return self._run_command(argv, family="caddy_reload")

    # ------------------------------------------------------------ 内部

    @property
    def last_diagnostic(self) -> str:
        """最近一次命令失败的脱敏诊断文本（成功时清空；不含密码/hash）。"""
        return self._last_diagnostic

    def _run_command(
        self, argv: Sequence[str], *, family: str
    ) -> CaddyRunResult:
        try:
            outcome = self._executor.execute(
                argv, stdin_bytes=None, timeout=self._timeout
            )
        except Exception:  # noqa: BLE001 —— 执行器违约抛异常：仍归一为失败结果
            self._last_diagnostic = "executor failed"
            return CaddyRunResult(ok=False, reason=f"{family}_{REASON_ERROR}")
        # 诊断只保留失败文本（脱敏）；成功即清空。
        self._last_diagnostic = "" if outcome.ok else (outcome.stderr or outcome.stdout)
        if outcome.ok:
            return CaddyRunResult(ok=True)
        if outcome.error is None:
            return CaddyRunResult(ok=False, reason=f"{family}_rejected")
        return CaddyRunResult(ok=False, reason=f"{family}_{outcome.error}")

    def __repr__(self) -> str:
        return f"CaddyLifecycleRunner(config=<redacted>, bin=<redacted>)"


# ---------------------------------------------------------------------------
# caddy hash-password 真实 runner（明文只走 stdin，绝不进 argv/结果/错误）
# ---------------------------------------------------------------------------


def _first_valid_hash_token(stdout: str) -> str | None:
    """从脱敏 stdout 中取首个受限 hash token 行；找不到返回 None。"""
    for line in stdout.splitlines():
        token = line.strip()
        if token and is_valid_hash_token(token):
            return token
    return None


class CaddyPasswordHasher:
    """真实口令 hash runner：执行 ``caddy hash-password``（bcrypt 默认）。

    - 明文以 ``<明文>\\n`` 只经 **stdin** 传入子进程；argv 只含固定参数（无
      ``--plaintext``），明文绝不进入 argv/结果/错误/日志。
    - stdout 只取**首个受限单行 hash token**（``is_valid_hash_token`` 复验），
      返回该 token；取不到 / 命令失败 / 超时 / 二进制缺失 → 稳定
      ``ConfigurationError``（reason token 可判定，不回显明文与 hash）。
    - CLI/应用层不自行实现任何散列算法；hash 只经本 runner（或注入替身）取得。
    """

    def __init__(
        self,
        *,
        caddy_bin: str = DEFAULT_CADDY_BIN,
        algorithm: str = "bcrypt",
        timeout: float = RUN_TIMEOUT_SECONDS,
        executor: CommandExecutor | None = None,
    ) -> None:
        self._caddy_bin = _require_absolute(caddy_bin, field="caddy_bin")
        if algorithm not in _ALLOWED_HASH_ALGORITHMS:
            raise _config_error(
                "invalid_algorithm", "hash algorithm must be bcrypt or scrypt"
            )
        self._algorithm = algorithm
        self._timeout = _require_positive(timeout, field="timeout")
        self._executor = executor if executor is not None else SubprocessCommandExecutor()
        if not isinstance(self._executor, CommandExecutor):
            raise TypeError("executor must be a CommandExecutor")

    def hash_password(self, plaintext: object) -> str:
        """把明文口令哈希为受限单行 token（bcrypt ≤72 字节冻结规则）。"""
        if not isinstance(plaintext, str):
            raise InvalidArgumentError(
                "a password string is required",
                details={"reason": "password_required"},
            )
        if not plaintext:
            raise InvalidArgumentError(
                "the password must not be empty",
                details={"reason": "empty_password"},
            )
        if len(plaintext.encode("utf-8")) > _BCRYPT_MAX_PLAINTEXT_BYTES:
            raise InvalidArgumentError(
                "the password is too long (bcrypt truncates beyond 72 bytes)",
                details={"reason": "password_too_long"},
            )
        argv = [self._caddy_bin, "hash-password", "--algorithm", self._algorithm]
        stdin_bytes = plaintext.encode("utf-8") + b"\n"
        try:
            outcome = self._executor.execute(
                argv, stdin_bytes=stdin_bytes, timeout=self._timeout
            )
        except Exception as exc:  # noqa: BLE001 —— 执行器违约抛异常
            raise _config_error(
                "caddy_hash_error", "failed to hash the password"
            ) from exc
        if not outcome.ok:
            if outcome.error is None:
                reason = "caddy_hash_rejected"
            else:
                reason = f"caddy_hash_{outcome.error}"
            raise _config_error(reason, "caddy failed to hash the password")
        token = _first_valid_hash_token(outcome.stdout)
        if token is None:
            raise _config_error(
                "caddy_hash_invalid_output",
                "caddy returned an invalid password hash",
            )
        return token

    def __repr__(self) -> str:
        return f"CaddyPasswordHasher(bin=<redacted>)"


# ---------------------------------------------------------------------------
# OS 用户/root 门禁（真实默认；判定源可注入）
# ---------------------------------------------------------------------------

#: 显式允许的非 root 部署服务用户（部署 layout 由 cli.deploy_assets 冻结；
#: root 由 euid==0 分支放行，不在该集合内表示）。
AUTHORIZED_OS_USERS: tuple[str, ...] = ("commerce-ops", "caddy")


class SystemOperatorAuthorization:
    """真实默认 OS 用户/root 门禁。

    规则（冻结，默认拒绝）：有效 euid 为 0（root），或当前登录用户名在构造给定
    的允许集合内（默认 ``commerce-ops`` / ``caddy``）→ 放行；否则抛稳定
    ``ConfigurationError``（``os_user_not_authorized``，不回显用户名/uid）。
    ``principal_username()`` 返回已授权主身份的显示名（root 分支取登录名，
    无法解析时回落 ``"root"``），供 CLI 作为审计 actor 默认值。
    """

    def __init__(
        self,
        *,
        allowed_users: Sequence[str] = AUTHORIZED_OS_USERS,
        euid_probe: Callable[[], int] | None = None,
        username_probe: Callable[[], str | None] | None = None,
    ) -> None:
        names = tuple(dict.fromkeys(allowed_users))
        if not names or not all(
            isinstance(name, str)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name)
            for name in names
        ):
            raise _config_error(
                "invalid_user", "allowed OS users are invalid"
            )
        self._allowed_users = names
        self._euid_probe = euid_probe if euid_probe is not None else os.geteuid
        self._username_probe = username_probe if username_probe is not None else _default_username_probe
        if not callable(self._euid_probe) or not callable(self._username_probe):
            raise TypeError("uid/username probes must be callable")

    def require_system_operator(self) -> None:
        """显式 OS 用户/root 授权检查：未授权抛 ``os_user_not_authorized``。"""
        try:
            uid = int(self._euid_probe())
        except (TypeError, ValueError):
            uid = -1
        if uid == 0:
            return
        username = self._username_probe()
        if isinstance(username, str) and username in self._allowed_users:
            return
        raise ConfigurationError(
            "this operation must be run by an authorized OS user (root or the"
            " commerce-ops service user)",
            details={"reason": "os_user_not_authorized"},
        )

    def principal_username(self) -> str:
        """已授权 OS 主身份显示名（调用方应先通过 ``require_system_operator``）。"""
        try:
            uid = int(self._euid_probe())
        except (TypeError, ValueError):
            uid = -1
        username = self._username_probe()
        if uid == 0:
            return username if isinstance(username, str) and username else "root"
        if isinstance(username, str) and username in self._allowed_users:
            return username
        raise ConfigurationError(
            "an authorized OS user is required",
            details={"reason": "os_user_not_authorized"},
        )

    def __repr__(self) -> str:
        return "SystemOperatorAuthorization()"


def _default_username_probe() -> str | None:
    """真实默认用户名探测：``pwd`` 按有效 uid 解析；失败返回 None（root 分支由
    euid 判定，容器无 passwd 条目时回落 ``"root"``）。"""
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except (KeyError, OSError):
        return None


__all__ = [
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
