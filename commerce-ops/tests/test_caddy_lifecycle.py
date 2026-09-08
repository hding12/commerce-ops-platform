"""Caddy 受管生命周期真实 runner 定向测试（test_caddy_lifecycle，S7-01a6b）。

覆盖（全部使用注入 fake executor / 本机回环探测 / 真实子进程只跑
``sys.executable`` 与无害命令；**绝不调用真实 caddy / systemctl**）：

- 常量与构造校验：默认与 ``cli.deploy_assets`` 冻结部署默认对齐；config/bin 相对
  路径、非法 adapter/admin 地址、非正超时、executor/active_probe 类型错误 →
  稳定 ConfigurationError/TypeError；``CaddyLifecycleRunner`` 满足冻结
  ``CaddyLifecycle`` Port。
- 命令面：``validate``/``reload`` 使用**无 shell 参数数组**且每条只执行单条命令
  （绝不自行触发另一条）；argv 冻结（reload 带 ``--address``）；固定超时透传。
- 失败归一（不抛异常）：非零退出 → ``*_rejected``；二进制缺失 → ``*_unavailable``；
  超时/执行器违约 → ``*_timeout``/``*_error``；``last_diagnostic`` 只保留失败
  脱敏文本（成功清空）。
- ``active``：注入替身；默认探测本机 Caddy admin API（真实回环 HTTP server /
  拒绝端口 → False），探测只产出 bool。
- ``CaddyPasswordHasher``：明文只经 **stdin**（argv 绝不含明文）；stdout 取首个
  受限 hash token 并复验；失败/输出非法 → 稳定 ConfigurationError（不回显明文/
  hash）；bcrypt 72 字节上限。
- ``SubprocessCommandExecutor``：真实子进程执行（无 shell 注入、stdin bytes、
  固定超时、输出脱敏、启动失败归一）。
- ``SystemOperatorAuthorization``：root / 允许用户放行；其它用户 fail-closed
  （``os_user_not_authorized``）；判定源注入（测试不需要真实 root）。

本文件只用 tmp_path/标准库/本机回环；不读取正式数据根 / secrets / state / 日志。
"""

from __future__ import annotations

import http.server
import os
import subprocess
import sys
import threading
import time

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system.user_management import (
    CaddyLifecycle,
    CaddyRunResult,
)
from commerce_ops.infrastructure.caddy import (
    CaddyLifecycleRunner,
    CaddyPasswordHasher,
    CommandExecutor,
    CommandOutcome,
    SubprocessCommandExecutor,
    SystemOperatorAuthorization,
    sanitize_output,
)
from commerce_ops.infrastructure.caddy import lifecycle as lc_module

CONFIG = "/etc/commerce-ops-platform/caddy/Caddyfile"
HASH_A = "$2a$10$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123"


# ---------------------------------------------------------------------------
# fake executor（记录 argv/stdin/超时；按脚本返回 outcome 或抛异常）
# ---------------------------------------------------------------------------


class RecordingExecutor:
    """注入的 fake 执行器：记录调用并按构造策略返回结果。"""

    def __init__(self, *, outcome: CommandOutcome | None = None) -> None:
        self.outcome = outcome
        self.calls: list[tuple[tuple[str, ...], bytes | None, float]] = []
        self.raise_exception: BaseException | None = None

    def execute(
        self,
        argv,
        *,
        stdin_bytes,
        timeout,
    ) -> CommandOutcome:
        self.calls.append((tuple(argv), stdin_bytes, timeout))
        if self.raise_exception is not None:
            raise self.raise_exception
        if self.outcome is not None:
            return self.outcome
        return CommandOutcome(exit_code=0)

    @property
    def argv_list(self) -> list[tuple[str, ...]]:
        return [argv for argv, _stdin, _timeout in self.calls]


def _runner(
    executor: RecordingExecutor | None = None,
    *,
    active: bool = True,
    **kwargs,
) -> CaddyLifecycleRunner:
    return CaddyLifecycleRunner(
        config_path=CONFIG,
        executor=executor if executor is not None else RecordingExecutor(),
        active_probe=lambda: active,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 常量与构造校验
# ---------------------------------------------------------------------------


def test_defaults_align_with_deploy_assets() -> None:
    from commerce_ops.cli.deploy_assets import DEFAULT_CADDY_BIN as DEPLOY_BIN

    assert lc_module.DEFAULT_CADDY_BIN == DEPLOY_BIN
    assert lc_module.DEFAULT_ADMIN_ADDRESS == "127.0.0.1:2019"


def test_runner_conforms_to_frozen_lifecycle_port() -> None:
    runner = _runner()
    assert isinstance(runner, CaddyLifecycle)  # runtime_checkable Protocol


@pytest.mark.parametrize(
    "field,value",
    [
        ("config_path", "relative/Caddyfile"),
        ("config_path", ""),
        ("config_path", "/etc/\x00bad"),
        ("caddy_bin", "caddy"),
        ("adapter", "bad adapter!"),
        ("adapter", ""),
        ("admin_address", "not-an-address:abc"),
        ("admin_address", ""),
        ("timeout", 0),
        ("timeout", -1.0),
        ("timeout", True),
    ],
)
def test_runner_rejects_invalid_construction(field, value) -> None:
    kwargs = {
        "config_path": CONFIG,
        "caddy_bin": lc_module.DEFAULT_CADDY_BIN,
        "adapter": lc_module.DEFAULT_CADDY_ADAPTER,
        "admin_address": lc_module.DEFAULT_ADMIN_ADDRESS,
        "timeout": lc_module.RUN_TIMEOUT_SECONDS,
    }
    kwargs[field] = value
    with pytest.raises((ConfigurationError, TypeError)):
        CaddyLifecycleRunner(**kwargs)


def test_runner_rejects_bad_executor_and_probe_types() -> None:
    with pytest.raises(TypeError):
        CaddyLifecycleRunner(config_path=CONFIG, executor="not-executor")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        CaddyLifecycleRunner(config_path=CONFIG, active_probe="nope")  # type: ignore[arg-type]


def test_hasher_rejects_invalid_algorithm() -> None:
    with pytest.raises(ConfigurationError) as err:
        CaddyPasswordHasher(algorithm="md5")
    assert err.value.details["reason"] == "invalid_algorithm"


# ---------------------------------------------------------------------------
# validate / reload 命令面（无 shell 数组、单命令、固定超时、失败归一）
# ---------------------------------------------------------------------------


def test_validate_uses_frozen_no_shell_argv() -> None:
    executor = RecordingExecutor(outcome=CommandOutcome(exit_code=0))
    runner = _runner(executor)
    result = runner.validate()
    assert result == CaddyRunResult(ok=True)
    assert executor.argv_list == [
        ("/usr/bin/caddy", "validate", "--config", CONFIG, "--adapter", "caddyfile")
    ]
    # 固定超时透传给执行器
    (_argv, _stdin, timeout), = executor.calls
    assert timeout == lc_module.RUN_TIMEOUT_SECONDS
    # validate 绝不自行触发 reload
    assert len(executor.calls) == 1


def test_reload_uses_frozen_no_shell_argv_with_admin_address() -> None:
    executor = RecordingExecutor(outcome=CommandOutcome(exit_code=0))
    runner = _runner(executor)
    assert runner.reload().ok is True
    assert executor.argv_list == [
        (
            "/usr/bin/caddy",
            "reload",
            "--config",
            CONFIG,
            "--adapter",
            "caddyfile",
            "--address",
            "127.0.0.1:2019",
        )
    ]


def test_validate_custom_bin_address_and_timeout() -> None:
    executor = RecordingExecutor(outcome=CommandOutcome(exit_code=0))
    runner = CaddyLifecycleRunner(
        config_path=CONFIG,
        caddy_bin="/opt/caddy/bin/caddy",
        admin_address="127.0.0.1:2099",
        timeout=7.5,
        executor=executor,
        active_probe=lambda: True,
    )
    assert runner.validate().ok is True
    (argv, _stdin, timeout), = executor.calls
    assert argv[0] == "/opt/caddy/bin/caddy"
    assert timeout == 7.5
    assert runner.reload().ok is True
    assert executor.calls[-1][0][-2:] == ("--address", "127.0.0.1:2099")


def test_validate_nonzero_exit_is_rejected_result_without_raise() -> None:
    executor = RecordingExecutor(
        outcome=CommandOutcome(exit_code=1, stderr="Caddyfile:3 unknown directive\n")
    )
    runner = _runner(executor)
    result = runner.validate()
    assert result.ok is False
    assert result.reason == "caddy_validate_rejected"
    assert runner.last_diagnostic == "Caddyfile:3 unknown directive\n"


def test_validate_missing_binary_is_unavailable_result() -> None:
    # 真实执行器 + 不存在的二进制：归一为 unavailable（不抛异常）。
    runner = CaddyLifecycleRunner(
        config_path=CONFIG,
        caddy_bin="/nonexistent/definitely-not-caddy",
        executor=SubprocessCommandExecutor(),
        active_probe=lambda: True,
    )
    result = runner.validate()
    assert result.ok is False
    assert result.reason == "caddy_validate_unavailable"


def test_validate_timeout_is_mapped_without_raise() -> None:
    # 执行器直接抛 TimeoutExpired（真实执行器不会；模拟违约面 → *_error）。
    executor = RecordingExecutor()
    executor.raise_exception = subprocess.TimeoutExpired(cmd=["caddy"], timeout=1)
    runner = _runner(executor)
    result = runner.validate()
    assert result.ok is False
    assert result.reason == "caddy_validate_error"


def test_reload_failures_mapped_per_family() -> None:
    for outcome, expected in (
        (CommandOutcome(exit_code=2, stderr="boom"), "caddy_reload_rejected"),
        (
            CommandOutcome(exit_code=None, error="unavailable"),
            "caddy_reload_unavailable",
        ),
        (
            CommandOutcome(exit_code=None, error="timeout"),
            "caddy_reload_timeout",
        ),
        (
            CommandOutcome(exit_code=None, error="error", stderr="io"),
            "caddy_reload_error",
        ),
    ):
        executor = RecordingExecutor(outcome=outcome)
        runner = _runner(executor)
        result = runner.reload()
        assert result.ok is False
        assert result.reason == expected


def test_success_clears_last_diagnostic() -> None:
    executor = RecordingExecutor(
        outcome=CommandOutcome(exit_code=0, stdout="Valid configuration\n")
    )
    runner = _runner(executor)
    assert runner.validate().ok is True
    assert runner.last_diagnostic == ""


def test_sanitize_output_strips_control_chars_and_caps() -> None:
    raw = "a\x00b\x1b[31msecret\x7f" + "x" * 5000
    cleaned = sanitize_output(raw)
    assert "\x00" not in cleaned
    assert "\x1b" not in cleaned
    assert "\x7f" not in cleaned
    assert "secret" in cleaned  # 控制字符被去掉但正文保留
    assert len(cleaned) <= lc_module.MAX_DIAGNOSTIC_CHARS + 1
    assert cleaned.endswith("…")


# ---------------------------------------------------------------------------
# active 探测
# ---------------------------------------------------------------------------


def test_active_uses_injected_probe() -> None:
    assert _runner(active=True).active() is True
    assert _runner(active=False).active() is False


def test_active_default_probe_hits_admin_api(monkeypatch) -> None:
    seen: list[str] = []

    def fake_probe(address: str, timeout: float) -> bool:
        seen.append(address)
        return True

    monkeypatch.setattr(lc_module, "probe_admin_api", fake_probe)
    runner = CaddyLifecycleRunner(config_path=CONFIG)  # 不注入 active_probe
    assert runner.active() is True
    assert seen == ["127.0.0.1:2019"]


class _ProbeHandler(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):  # noqa: N802 —— http.server 回调命名
        body = b"{}"
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静音
        pass


def _start_probe_server(status: int) -> tuple[http.server.HTTPServer, threading.Thread]:
    handler = type("Handler", (_ProbeHandler,), {"status": status})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_real_probe_reports_active_for_live_admin() -> None:
    server, thread = _start_probe_server(200)
    try:
        address = f"127.0.0.1:{server.server_port}"
        assert lc_module.probe_admin_api(address, timeout=1.0) is True
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_real_probe_reports_active_on_http_error_status() -> None:
    # 4xx/5xx 同样说明 admin API 存活（caddy 正在运行）。
    server, thread = _start_probe_server(500)
    try:
        address = f"127.0.0.1:{server.server_port}"
        assert lc_module.probe_admin_api(address, timeout=1.0) is True
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_real_probe_reports_inactive_when_nothing_listens() -> None:
    server, thread = _start_probe_server(200)
    port = server.server_port
    server.shutdown()
    thread.join(timeout=2)
    # 端口已释放：拒绝连接 → inactive（fail-safe 方向）。
    assert lc_module.probe_admin_api(f"127.0.0.1:{port}", timeout=0.5) is False


# ---------------------------------------------------------------------------
# SubprocessCommandExecutor（真实子进程；只跑无害命令）
# ---------------------------------------------------------------------------


def test_executor_runs_no_shell_argv_without_injection() -> None:
    executor = SubprocessCommandExecutor()
    marker = "/tmp/commerce-ops-caddy-inject-probe-does-not-exist"
    bad_arg = "$(touch " + marker + ");echo ${HOME};*"
    outcome = executor.execute(
        [sys.executable, "-c", "import sys;print(sys.argv[1])", bad_arg],
        stdin_bytes=None,
        timeout=5.0,
    )
    assert outcome.ok is True
    assert outcome.exit_code == 0
    assert outcome.stdout == bad_arg + "\n"  # 字面量原样：无 shell 解释
    assert not os.path.exists(marker)  # 未执行注入


def test_executor_passes_stdin_bytes() -> None:
    executor = SubprocessCommandExecutor()
    payload = b"secret-line\n"
    outcome = executor.execute(
        [sys.executable, "-c", "import sys;sys.stdout.write(sys.stdin.read())"],
        stdin_bytes=payload,
        timeout=5.0,
    )
    assert outcome.ok is True
    assert outcome.stdout == "secret-line\n"


def test_executor_missing_binary_is_unavailable() -> None:
    outcome = SubprocessCommandExecutor().execute(
        ["/nonexistent/definitely-not-a-binary"], stdin_bytes=None, timeout=5.0
    )
    assert outcome.ok is False
    assert outcome.error == "unavailable"
    assert outcome.exit_code is None


def test_executor_enforces_fixed_timeout() -> None:
    started = time.monotonic()
    outcome = SubprocessCommandExecutor().execute(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin_bytes=None,
        timeout=0.4,
    )
    elapsed = time.monotonic() - started
    assert outcome.ok is False
    assert outcome.error == "timeout"
    assert elapsed < 10.0  # 子进程被按时终止


# ---------------------------------------------------------------------------
# CaddyPasswordHasher（明文只走 stdin；绝不进 argv/结果/错误）
# ---------------------------------------------------------------------------


def test_hash_password_passes_plaintext_only_via_stdin() -> None:
    executor = RecordingExecutor(
        outcome=CommandOutcome(exit_code=0, stdout=HASH_A + "\n")
    )
    hasher = CaddyPasswordHasher(executor=executor)
    token = hasher.hash_password("s3cret-pw")
    assert token == HASH_A
    ((argv, stdin_bytes, _timeout),) = executor.calls
    assert "s3cret-pw" not in argv  # 明文绝不进 argv
    assert "s3cret-pw" not in " ".join(argv)
    assert stdin_bytes == b"s3cret-pw\n"
    assert tuple(argv) == ("/usr/bin/caddy", "hash-password", "--algorithm", "bcrypt")


def test_hash_password_reads_first_valid_token_line() -> None:
    executor = RecordingExecutor(
        outcome=CommandOutcome(
            exit_code=0,
            stdout="warning line\n" + HASH_A + "\n",
            stderr="",
        )
    )
    hasher = CaddyPasswordHasher(executor=executor)
    assert hasher.hash_password("pw") == HASH_A


@pytest.mark.parametrize(
    "outcome,reason",
    [
        (CommandOutcome(exit_code=1, stderr="bad"), "caddy_hash_rejected"),
        (
            CommandOutcome(exit_code=None, error="unavailable"),
            "caddy_hash_unavailable",
        ),
        (CommandOutcome(exit_code=None, error="timeout"), "caddy_hash_timeout"),
        (CommandOutcome(exit_code=None, error="error"), "caddy_hash_error"),
    ],
)
def test_hash_password_failures_are_stable_config_errors(
    outcome, reason
) -> None:
    executor = RecordingExecutor(outcome=outcome)
    hasher = CaddyPasswordHasher(executor=executor)
    with pytest.raises(ConfigurationError) as err:
        hasher.hash_password("pw")
    assert err.value.details["reason"] == reason
    # 不回显明文
    assert "pw" not in str(err.value)
    assert "pw" not in repr(err.value)


def test_hash_password_invalid_output_fails_closed() -> None:
    executor = RecordingExecutor(
        outcome=CommandOutcome(exit_code=0, stdout="not-a-hash\n")
    )
    hasher = CaddyPasswordHasher(executor=executor)
    with pytest.raises(ConfigurationError) as err:
        hasher.hash_password("pw")
    assert err.value.details["reason"] == "caddy_hash_invalid_output"


def test_hash_password_rejects_bad_inputs() -> None:
    executor = RecordingExecutor(outcome=CommandOutcome(exit_code=0, stdout=HASH_A))
    hasher = CaddyPasswordHasher(executor=executor)
    with pytest.raises(InvalidArgumentError) as err:
        hasher.hash_password("")
    assert err.value.details["reason"] == "empty_password"
    with pytest.raises(InvalidArgumentError) as err:
        hasher.hash_password("x" * 73)  # 超过 bcrypt 72 字节
    assert err.value.details["reason"] == "password_too_long"
    with pytest.raises(InvalidArgumentError):
        hasher.hash_password(123)  # type: ignore[arg-type]
    assert executor.calls == []  # 非法输入不触发子进程


def test_hash_password_never_leaks_into_repr() -> None:
    hasher = CaddyPasswordHasher(
        executor=RecordingExecutor(
            outcome=CommandOutcome(exit_code=0, stdout=HASH_A)
        )
    )
    assert HASH_A not in repr(hasher)
    assert "<redacted>" in repr(hasher)


# ---------------------------------------------------------------------------
# SystemOperatorAuthorization（显式 OS 用户/root 门禁；判定源注入）
# ---------------------------------------------------------------------------


def test_root_euid_is_authorized_regardless_of_username() -> None:
    auth = SystemOperatorAuthorization(
        euid_probe=lambda: 0,
        username_probe=lambda: None,
    )
    auth.require_system_operator()  # 不抛
    assert auth.principal_username() == "root"


def test_service_user_is_authorized() -> None:
    auth = SystemOperatorAuthorization(
        euid_probe=lambda: 1001,
        username_probe=lambda: "commerce-ops",
    )
    auth.require_system_operator()
    assert auth.principal_username() == "commerce-ops"


def test_unrelated_os_user_is_denied() -> None:
    auth = SystemOperatorAuthorization(
        euid_probe=lambda: 1002,
        username_probe=lambda: "someone-else",
    )
    with pytest.raises(ConfigurationError) as err:
        auth.require_system_operator()
    assert err.value.details["reason"] == "os_user_not_authorized"
    with pytest.raises(ConfigurationError):
        auth.principal_username()


def test_authorization_never_echoes_username_in_error() -> None:
    auth = SystemOperatorAuthorization(
        euid_probe=lambda: 1002,
        username_probe=lambda: "someone-else",
    )
    try:
        auth.require_system_operator()
    except ConfigurationError as exc:
        assert "someone-else" not in str(exc)
        assert "someone-else" not in repr(exc)
        assert "1002" not in str(exc)
    else:
        raise AssertionError("expected denial")
