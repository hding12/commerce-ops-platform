"""``commerce_ops.cli.web`` S7-01 A3 ``web serve`` 进程叶定向测试。

范围与边界（覆盖任务验收标准）：

- **导入/帮助零副作用**：导入 ``commerce_ops.cli.web``（及构建 ``web`` 命令/
  ``--help``）零 env/文件/网络副作用，不引入 ``commerce_ops.web`` / fastapi /
  starlette / httpx / uvicorn；只有 ``serve`` 叶分派才解析配置、引导、恢复与构建。
- **命令面**：``web serve [--host 127.0.0.1] [--port 8000]``；默认值；IPv4/IPv6
  回环均接受；``0.0.0.0``、主机名与非法端口由 argparse（用法错误退出 2）及核心
  校验（受控 ``ConfigurationError``）拒绝。
- **坏 env / 未初始化 / schema 落后**：稳定退出码 3，公开信息不含路径；落后 DB
  不被自动迁移。
- **启动顺序（恢复先于 app）**：显式 initialize → open → **恰好一次**启动恢复 →
  完整 Web 依赖 → app 构造 → runner；只读恢复/检查先于任何服务组校验。
- **生产组合 fail-closed**：缺 CSRF / 缺完整 intake+channel bundle → 稳定
  ``configuration_error``（reason ``csrf_secret_required`` /
  ``unavailable_dependencies``），绝不 fake/静默 None/固定 secret；media/inventory
  由生产代码默认装配真实 bundle。
- **完整依赖传递**：显式注入的 CSRF/组/可信代理/允许 Host 原样进入 app 构造；
  缺省 app 工厂能构造真实 FastAPI（健康检查可达）；uvicorn 以 app 实例单进程
  惰性运行（无 workers/reload 参数、不暴露公网绑定）。
- **安全错误面与信号**：未知异常/绑定失败只输出固定安全文案或安全标量（无路径/
  secret/token/traceback）；``KeyboardInterrupt`` → 130；正常 → 0。

全部测试只使用 ``tmp_path`` 显式临时 data/secrets 根与合成依赖（不读取真实数据、
凭证，不启动真实外网；uvicorn 以 sys.modules 替身或注入 runner 拦截）。
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import ConfigurationError
from commerce_ops.cli import web as cli_web
from commerce_ops.cli._errors import ExitCode
from commerce_ops.cli.main import Registrar, main
from commerce_ops.config import RuntimeConfig

ENV_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
ENV_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"
ENV_WEB_BIND = "WEB_BIND"
ENV_ALLOWED_HOSTS = "WEB_ALLOWED_HOSTS"
ENV_INTAKE_BASE_URL = "INTAKE_AI_BASE_URL"
ENV_INTAKE_MODEL = "INTAKE_AI_MODEL"
ENV_INTAKE_CREDENTIAL_REF = "INTAKE_AI_CREDENTIAL_REF"

#: 合成 Intake 远端模型配置（example.invalid；非敏感引用值，不触真实模型/凭证）。
_GOOD_BASE_URL = "https://intake-models.example.invalid/v1"
_GOOD_MODEL = "intake-proposal-model-e2e"
_GOOD_REF = "ai-intake-e2e-key"

#: 合成 CSRF 测试键（tests 专用 fixture；与既有 web 组合测试同一引用模式）。
_CSRF = b"test-csrf-secret-0123456789abcdef"

#: 测试常用 Host allowlist（HTTP :8080 形态同时含裸域名与带端口两种，见任务验收）。
_TEST_HOSTS = "example.com, example.com:8080"


# --------------------------------------------------------------------------- #
# 共享 helper（全部显式临时根 / 合成依赖）
# --------------------------------------------------------------------------- #


def _config(tmp_path, name: str = "root") -> RuntimeConfig:
    """一个显式临时数据根配置（data/secrets 分置、绝不嵌套）。"""
    data_root = str(tmp_path / f"{name}-data")
    secrets_root = str(tmp_path / f"{name}-secrets")
    return RuntimeConfig(data_root=data_root, secrets_root=secrets_root)


def _env(data_root: str, secrets_root: str) -> dict[str, str]:
    return {ENV_DATA_ROOT: data_root, ENV_SECRETS_ROOT: secrets_root}


def _serve_env(
    config: RuntimeConfig,
    *,
    hosts: str = _TEST_HOSTS,
    bind: str | None = None,
    intake: bool = False,
) -> dict[str, str]:
    """完整 serve 环境映射：数据根 + Host allowlist（+ 可选 WEB_BIND / Intake env）。

    ``intake=True`` 时补入三项合法 Intake env（S7-01ac 生产缺省装配需要）；缺省
    不加，供“显式注入优先/缺 Intake env”等用例控制。
    """
    env = _env(config.data_root, config.secrets_root)
    env[ENV_ALLOWED_HOSTS] = hosts
    if bind is not None:
        env[ENV_WEB_BIND] = bind
    if intake:
        env[ENV_INTAKE_BASE_URL] = _GOOD_BASE_URL
        env[ENV_INTAKE_MODEL] = _GOOD_MODEL
        env[ENV_INTAKE_CREDENTIAL_REF] = _GOOD_REF
    return env


def _serve_env_with_intake(
    config: RuntimeConfig,
    *,
    hosts: str = _TEST_HOSTS,
    base_url: str = _GOOD_BASE_URL,
    model: str = _GOOD_MODEL,
    ref: str = _GOOD_REF,
) -> dict[str, str]:
    """serve 环境 + 可定制的三项 Intake env（负例用坏值驱动）。"""
    env = _serve_env(config, hosts=hosts, intake=True)
    env[ENV_INTAKE_BASE_URL] = base_url
    env[ENV_INTAKE_MODEL] = model
    env[ENV_INTAKE_CREDENTIAL_REF] = ref
    return env


def _set_env(monkeypatch: pytest.MonkeyPatch, config: RuntimeConfig) -> None:
    monkeypatch.setenv(ENV_DATA_ROOT, config.data_root)
    monkeypatch.setenv(ENV_SECRETS_ROOT, config.secrets_root)


def _set_serve_env(
    monkeypatch: pytest.MonkeyPatch,
    config: RuntimeConfig,
    *,
    hosts: str = _TEST_HOSTS,
    bind: str | None = None,
    intake: bool = False,
) -> None:
    """设置完整 serve 进程 env（数据根 + WEB_ALLOWED_HOSTS + 可选 WEB_BIND /
    Intake env）。"""
    _set_env(monkeypatch, config)
    monkeypatch.setenv(ENV_ALLOWED_HOSTS, hosts)
    if bind is not None:
        monkeypatch.setenv(ENV_WEB_BIND, bind)
    else:
        monkeypatch.delenv(ENV_WEB_BIND, raising=False)
    if intake:
        monkeypatch.setenv(ENV_INTAKE_BASE_URL, _GOOD_BASE_URL)
        monkeypatch.setenv(ENV_INTAKE_MODEL, _GOOD_MODEL)
        monkeypatch.setenv(ENV_INTAKE_CREDENTIAL_REF, _GOOD_REF)
    else:
        monkeypatch.delenv(ENV_INTAKE_BASE_URL, raising=False)
        monkeypatch.delenv(ENV_INTAKE_MODEL, raising=False)
        monkeypatch.delenv(ENV_INTAKE_CREDENTIAL_REF, raising=False)


def _csrf_file_path(config: RuntimeConfig) -> str:
    return os.path.join(config.secrets_root, "web", "csrf.secret")


def _write_csrf_secret(
    config: RuntimeConfig,
    *,
    size: int = 48,
    mode: int = 0o600,
) -> str:
    """在显式临时 secrets 根写一个测试自建受控 CSRF 文件（默认 0o600/48B）。"""
    path = _csrf_file_path(config)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"t" * size)
    os.chmod(path, mode)
    return path


def _web_registrar(**seams: Any) -> Registrar:
    """含 ``web`` 命令的 Registrar（seams 同 ``cli_web.make_command`` 注入）。"""
    registrar = Registrar()
    cli_web.register(registrar, **seams)
    return registrar


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


def _noop_revalidate(runtime: Any, release_root: str | None = None) -> None:
    """启动授权复验替身：保持既有持久模式（替身 runtime 的注入优先级/启动顺序
    用例用）；默认真实复验接线语义由 test_write_authorization_startup 覆盖。"""
    return None


def _ns(*members: str) -> SimpleNamespace:
    """结构 conform runtime Protocol 的最小合成对象（方法面只要求存在）。"""
    return SimpleNamespace(**{name: _noop for name in members})


# ChannelApiServices 八个服务字段的最小 Protocol 方法面（只用于构造期 isinstance
# 校验；测试不发起任何渠道 API 调用）。
_CHANNEL_QUERY_MEMBERS = (
    "list_accounts",
    "get_account",
    "get_plan",
    "list_plans_for_account",
    "get_listing",
    "list_listings_for_account",
    "list_submissions_for_listing",
    "list_submissions_for_plan",
    "expected_listing_members_for_plan",
    "list_submissions_for_account",
    "get_submission",
    "list_jobs_for_submission",
    "list_jobs_for_account",
    "get_job",
    "list_prices_for_account",
)
_CHANNEL_COMMAND_MEMBERS = (
    "set_channel_price",
    "create_plan_draft",
    "update_plan_draft",
    "clone_plan",
    "confirm_plan",
    "cancel_plan",
    "cancel_submission",
    "requeue_submission",
    "resubmit_submission",
    "reconcile_submission",
)


def _intake_services() -> Any:
    from commerce_ops.web.api import IntakeApiServices

    # 构造期（create_app）只消费 generation_complete（默认线程调度器）；其余字段
    # 只被请求处理器使用，本测试不发起请求 → 允许 None（合成依赖）。
    complete = SimpleNamespace(complete=_noop)
    return IntakeApiServices(
        query=None,
        create=None,
        generation_start=None,
        generation_complete=complete,
        review=None,
        validation=None,
        submission=None,
        media=None,
        product_types=None,
    )


def _channel_services() -> Any:
    from commerce_ops.web.api import ChannelApiServices

    class _MediaPreparation:
        """结构 conform ``ChannelMediaPreparationService``（S7-01o 组合启用必需字段）。

        本测试不发起渠道请求：只要求构造期形状满足 Web 组合校验。
        """

        def inspect(self, plan: object) -> object:
            return _noop()

        def prepare(self, plan: object) -> object:
            return _noop()

    return ChannelApiServices(
        query=_ns(*_CHANNEL_QUERY_MEMBERS),
        commands=_ns(*_CHANNEL_COMMAND_MEMBERS),
        account_checks=_ns("check"),
        live_queries=_ns("query"),
        catalog=_ns("search_categories", "attribute_schema"),
        plan_checks=_ns("run"),
        payload_composer=_ns("compose"),
        ai=_ns("suggest_category_search_terms"),
        media_preparation=_MediaPreparation(),
    )


def _full_injections() -> dict[str, Any]:
    """一套让生产组合完整的合成注入（CSRF + intake + channel bundle）。"""
    return {
        "csrf_secret": _CSRF,
        "intake_services": _intake_services(),
        "channel_services": _channel_services(),
    }


def _craft_behind_db(database_path: str, version: int = 3) -> None:
    """构造一个 schema 落后于注册表尾部的既有 DB（只含台账行；serve 只读它）。"""
    import sqlite3

    conn = sqlite3.connect(database_path)
    try:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 导入 / 命令面 / 默认值 / 帮助零副作用
# --------------------------------------------------------------------------- #


def test_module_import_has_zero_env_file_network_side_effects(tmp_path) -> None:
    """隔离子进程导入验证：导入 web 叶不引入 web/网络依赖、不改环境/文件。"""
    src = str(tmp_path)
    script = (
        "import sys, os;"
        " import commerce_ops.cli.web as w;"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " assert 'httpx' not in sys.modules and 'uvicorn' not in sys.modules;"
        " assert w.NAME == 'web' and w.DEFAULT_HOST == '127.0.0.1';"
        " print('import-ok')"
    )
    env = {
        "PYTHONPATH": os.pathsep.join(
            [
                str(tmp_path / "src"),
                os.environ.get("PYTHONPATH", ""),
            ]
        ),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.environ.get("PATH", ""),
    }
    # -I 隔离模式依赖 site-packages 中已安装的 commerce-ops（本测试环境已同步）。
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout


def test_web_command_help_zero_side_effect(capsys: pytest.CaptureFixture[str]) -> None:
    """web / web serve 帮助不需要 env/数据根，正常退出 0。"""
    registrar = _web_registrar()
    assert main(["web", "-h"], registrar=registrar) == int(ExitCode.OK)
    out = capsys.readouterr().out
    assert "serve" in out and "Web 服务进程" in out
    assert main(["web", "serve", "--help"], registrar=registrar) == int(ExitCode.OK)
    out = capsys.readouterr().out
    assert "--host" in out and "--port" in out
    assert "127.0.0.1" in out and "8000" in out
    # 帮助不输出任何错误/配置文本
    captured = capsys.readouterr()
    assert captured.err == ""


def test_web_without_leaf_is_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    registrar = _web_registrar()
    assert main(["web"], registrar=registrar) == int(ExitCode.USAGE)
    captured = capsys.readouterr()
    assert "serve" in captured.err or "required" in captured.err


def test_parse_explicit_flags_only_not_defaults() -> None:
    """argparse 不预先填充默认值：未显式给出 --host/--port 时 Namespace 不含对应
    属性（默认绑定由分派从 WEB_BIND/冻结默认解析）；显式回环/边界值照常接受。"""
    registrar = _web_registrar()
    parser = registrar.build_parser()
    ns = parser.parse_args(["web", "serve"])
    assert not hasattr(ns, "host") and not hasattr(ns, "port")
    # IPv6 回环与边界端口（显式给出才出现）
    for host in ("127.0.0.1", "::1"):
        ns = parser.parse_args(["web", "serve", "--host", host, "--port", "1"])
        assert ns.host == host and ns.port == 1
    ns = parser.parse_args(["web", "serve", "--host", "::1", "--port", "65535"])
    assert ns.host == "::1" and ns.port == 65535
    ns = parser.parse_args(["web", "serve", "--host", "127.0.0.1"])
    assert ns.host == "127.0.0.1" and not hasattr(ns, "port")
    ns = parser.parse_args(["web", "serve", "--port", "8000"])
    assert ns.port == 8000 and not hasattr(ns, "host")


def test_resolve_env_bind_unit_cases() -> None:
    """WEB_BIND 环境解析：缺失/空白 → None（冻结默认）；回环+端口通过；非法拒绝。"""
    assert cli_web.resolve_env_bind({}) is None
    assert cli_web.resolve_env_bind({ENV_WEB_BIND: "  "}) is None
    assert cli_web.resolve_env_bind({ENV_WEB_BIND: "127.0.0.1:8000"}) == (
        "127.0.0.1",
        8000,
    )
    assert cli_web.resolve_env_bind({ENV_WEB_BIND: "[::1]:9000"}) == ("::1", 9000)
    for bad in (
        "0.0.0.0:8000",
        "localhost:8000",
        "example.com:8000",
        "::1:9000",  # 未括 IPv6
        "127.0.0.1:0",
        "127.0.0.1",
        "127.0.0.1:99999",
        "x",
    ):
        with pytest.raises(ConfigurationError) as exc:
            cli_web.resolve_env_bind({ENV_WEB_BIND: bad})
        assert exc.value.details["reason"] == "invalid_web_bind"
        if bad not in ("127.0.0.1", "::1"):  # 固定文案含允许回环字面量，非回显
            assert bad not in exc.value.message  # 不回显环境值


def test_resolve_env_allowed_hosts_unit_cases() -> None:
    """WEB_ALLOWED_HOSTS 环境解析：规范化通过；缺失/空白/非法/重复 → 稳定 reason。"""
    assert cli_web.resolve_env_allowed_hosts(
        {ENV_ALLOWED_HOSTS: "Example.com, example.com:8080"}
    ) == ("example.com", "example.com:8080")
    for missing in (None, "", "   "):
        env = {} if missing is None else {ENV_ALLOWED_HOSTS: missing}
        with pytest.raises(ConfigurationError) as exc:
            cli_web.resolve_env_allowed_hosts(env)
        assert exc.value.details["reason"] == "allowed_hosts_required"
    for bad in ("http://example.com", "example.com/path", "*.example.com", "a,,b"):
        with pytest.raises(ConfigurationError) as exc:
            cli_web.resolve_env_allowed_hosts({ENV_ALLOWED_HOSTS: bad})
        assert exc.value.details["reason"] == "invalid_allowed_hosts"
        assert bad not in exc.value.message
    with pytest.raises(ConfigurationError) as exc:
        cli_web.resolve_env_allowed_hosts({ENV_ALLOWED_HOSTS: "example.com,EXAMPLE.com"})
    assert exc.value.details["reason"] == "invalid_allowed_hosts"


def _dispatch_bootless(
    environ: dict[str, str],
    argv: list[str],
) -> tuple[int, dict[str, Any], list[tuple[Any, Any]]]:
    """用替身 initialize/open/recover/app/runner 驱动 dispatch，捕获流入 serve 的值。

    记录：``record["web_kwargs"]`` = 注入 ``runtime.web_dependencies`` 的参数；
    ``runs`` = runner 收到的 ``(host, port)``。数据根只做词法校验，不真实引导。
    """
    record: dict[str, Any] = {}
    runs: list[tuple[Any, Any]] = []

    class _Deps:
        def to_create_app_kwargs(self) -> dict[str, Any]:
            return dict(record.get("web_kwargs", {}))

    def fake_web_dependencies(**kwargs: Any) -> _Deps:
        record["web_kwargs"] = kwargs
        return _Deps()

    registrar = _web_registrar()
    parser = registrar.build_parser()
    ns = parser.parse_args(argv)
    rc = cli_web.dispatch(
        ns,
        environ=environ,
        csrf_secret=_CSRF,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        initialize=_noop,
        open_runtime=lambda _cfg: SimpleNamespace(web_dependencies=fake_web_dependencies),
        recover=_noop,
        revalidate=_noop,
        app_factory=lambda **_kwargs: object(),
        runner=lambda _app, *, host, port: runs.append((host, port)),
    )
    return rc, record, runs


def test_dispatch_bind_env_and_cli_override(tmp_path) -> None:
    """serve 实际分派时 WEB_BIND 生效；显式 CLI --host/--port 逐字段覆盖环境值。"""
    config = _config(tmp_path)

    # 无 WEB_BIND → 冻结默认 127.0.0.1:8000
    rc, record, runs = _dispatch_bootless(_serve_env(config), ["web", "serve"])
    assert rc == int(ExitCode.OK)
    assert runs == [(cli_web.DEFAULT_HOST, cli_web.DEFAULT_PORT)]
    assert record["web_kwargs"]["allowed_hosts"] == (
        "example.com",
        "example.com:8080",
    )

    # WEB_BIND 生效：IPv6 回环 + 9000
    rc, _record, runs = _dispatch_bootless(
        _serve_env(config, bind="[::1]:9000"), ["web", "serve"]
    )
    assert rc == int(ExitCode.OK)
    assert runs == [("::1", 9000)]

    # 显式 --host 覆盖主机部分；端口仍来自环境
    rc, _record, runs = _dispatch_bootless(
        _serve_env(config, bind="[::1]:9000"), ["web", "serve", "--host", "127.0.0.1"]
    )
    assert rc == int(ExitCode.OK)
    assert runs == [("127.0.0.1", 9000)]

    # 显式 --port 覆盖端口部分；主机仍来自环境
    rc, _record, runs = _dispatch_bootless(
        _serve_env(config, bind="[::1]:9000"), ["web", "serve", "--port", "7000"]
    )
    assert rc == int(ExitCode.OK)
    assert runs == [("::1", 7000)]

    # 显式 --host 与 --port 同时覆盖环境
    rc, _record, runs = _dispatch_bootless(
        _serve_env(config, bind="[::1]:9000"),
        ["web", "serve", "--host", "::1", "--port", "8001"],
    )
    assert rc == int(ExitCode.OK)
    assert runs == [("::1", 8001)]


def test_dispatch_bad_web_bind_env_exit_3(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """WEB_BIND 非回环/非法 → configuration_error（退出 3），不回显环境值。"""
    config = _config(tmp_path)
    env = _serve_env(config, bind="0.0.0.0:8000")
    rc, _record, runs = _dispatch_bootless(env, ["web", "serve"])
    assert rc == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert runs == []
    assert "0.0.0.0" not in captured.err
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err


def test_dispatch_missing_or_invalid_hosts_env_exit_3(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Host allowlist 缺失/非法 → 稳定 configuration_error（退出 3）。"""
    config = _config(tmp_path)
    # 缺失
    env = _env(config.data_root, config.secrets_root)
    rc, _record, runs = _dispatch_bootless(env, ["web", "serve"])
    assert rc == int(ExitCode.CONFIGURATION)
    assert runs == []
    captured = capsys.readouterr()
    assert ENV_ALLOWED_HOSTS in captured.err  # 只允许安全变量名
    assert "Traceback" not in captured.err
    # 非法（scheme）与重复歧义
    for bad in ("http://example.com", "example.com,example.com"):
        rc, _record, runs = _dispatch_bootless(
            _serve_env(config, hosts=bad), ["web", "serve"]
        )
        assert rc == int(ExitCode.CONFIGURATION)
        assert runs == []
        captured = capsys.readouterr()
        assert bad not in captured.err  # 不回显输入
        assert "Traceback" not in captured.err


def test_dispatch_injected_allowed_hosts_seam_wins_over_env(tmp_path) -> None:
    """显式注入 allowed_hosts seams 优先于环境解析（注入优先）。"""
    config = _config(tmp_path)
    env = _serve_env(config, hosts="http://would-fail-if-read")
    record: dict[str, Any] = {}
    runs: list[tuple[Any, Any]] = []

    class _Deps:
        def to_create_app_kwargs(self) -> dict[str, Any]:
            return dict(record.get("web_kwargs", {}))

    def fake_web_dependencies(**kwargs: Any) -> _Deps:
        record["web_kwargs"] = kwargs
        return _Deps()

    registrar = _web_registrar()
    parser = registrar.build_parser()
    ns = parser.parse_args(["web", "serve"])
    rc = cli_web.dispatch(
        ns,
        environ=env,
        allowed_hosts={"seam.example.com"},
        csrf_secret=_CSRF,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        initialize=_noop,
        open_runtime=lambda _cfg: SimpleNamespace(web_dependencies=fake_web_dependencies),
        recover=_noop,
        revalidate=_noop,
        app_factory=lambda **_kwargs: object(),
        runner=lambda _app, *, host, port: runs.append((host, port)),
    )
    assert rc == int(ExitCode.OK)
    assert record["web_kwargs"]["allowed_hosts"] == {"seam.example.com"}


def test_core_bind_validation_fail_closed() -> None:
    for bad_host in ("0.0.0.0", "localhost", "::", "127.0.0.2"):
        with pytest.raises(ConfigurationError) as exc:
            cli_web._validate_bind(bad_host, 8000)
        assert exc.value.details["reason"] == "non_loopback_host"
    for bad_port in (0, -1, 65536, "8000", True):
        with pytest.raises(ConfigurationError) as exc:
            cli_web._validate_bind("127.0.0.1", bad_port)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_port"
    # 合法回环不抛
    cli_web._validate_bind("127.0.0.1", 1)
    cli_web._validate_bind("::1", 65535)


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "localhost", "::", "example.com", "127.0.0.2", ""])
def test_non_loopback_host_rejected_as_usage_error(
    capsys: pytest.CaptureFixture[str], bad_host: str
) -> None:
    registrar = _web_registrar()
    assert main(["web", "serve", "--host", bad_host], registrar=registrar) == int(
        ExitCode.USAGE
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err != ""


@pytest.mark.parametrize("bad_port", ["0", "-1", "65536", "abc", "1.5", "8000x", ""])
def test_invalid_port_rejected_as_usage_error(
    capsys: pytest.CaptureFixture[str], bad_port: str
) -> None:
    registrar = _web_registrar()
    assert main(["web", "serve", "--port", bad_port], registrar=registrar) == int(
        ExitCode.USAGE
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" not in captured.err


# --------------------------------------------------------------------------- #
# CSRF 生产默认来源（S7-01v）：只读 <secrets_root>/web/csrf.secret，注入优先
# --------------------------------------------------------------------------- #


def test_production_csrf_read_ok_and_safe_surfaces(tmp_path) -> None:
    """合法文件 → 返回内容（48B）；错误消息不回显路径/内容。"""
    config = _config(tmp_path)
    _write_csrf_secret(config)
    data = cli_web.read_production_csrf_secret(config)
    assert len(data) == 48


def test_production_csrf_missing_maps_to_csrf_secret_required(tmp_path) -> None:
    config = _config(tmp_path)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(config)
    error = exc.value
    assert error.details["reason"] == "csrf_secret_required"
    blob = f"{error}"
    assert config.secrets_root not in blob  # 不回显路径
    assert "csrf.secret" not in blob  # 不回显文件名/路径片段


@pytest.mark.parametrize("mode", [0o666, 0o664, 0o644, 0o604])
def test_production_csrf_weak_mode_fails_closed(tmp_path, mode: int) -> None:
    config = _config(tmp_path)
    _write_csrf_secret(config, mode=mode)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(config)
    error = exc.value
    assert error.details["reason"] == "csrf_secret_invalid"
    assert config.secrets_root not in f"{error}"


def test_production_csrf_symlink_directory_short_fail_closed(tmp_path) -> None:
    config = _config(tmp_path)
    # 符号链接
    _write_csrf_secret(config)
    real = _csrf_file_path(config)
    link = real + ".link"
    os.symlink(real, link)
    link_config = _config(tmp_path, name="linked")
    os.makedirs(os.path.dirname(_csrf_file_path(link_config)), exist_ok=True)
    os.symlink(real, _csrf_file_path(link_config))
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(link_config)
    assert exc.value.details["reason"] == "csrf_secret_invalid"
    # 目录占位
    dir_config = _config(tmp_path, name="dir")
    os.makedirs(_csrf_file_path(dir_config), exist_ok=True)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(dir_config)
    assert exc.value.details["reason"] == "csrf_secret_invalid"
    # 内容过短
    short_config = _config(tmp_path, name="short")
    _write_csrf_secret(short_config, size=8)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(short_config)
    assert exc.value.details["reason"] == "csrf_secret_invalid"


def test_production_csrf_oversized_rejected(tmp_path) -> None:
    """内容超过安全最大长度 → fail-closed（csrf_secret_invalid），不回显路径。"""
    from commerce_ops.cli import deploy_assets as _da

    config = _config(tmp_path)
    _write_csrf_secret(config, size=_da.CSRF_SECRET_MAX_BYTES + 1)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(config)
    assert exc.value.details["reason"] == "csrf_secret_invalid"
    assert config.secrets_root not in f"{exc.value}"


def test_csrf_read_rejects_swap_to_symlink_between_open_and_fstat(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU 反例：旧实现 lstat 校验与 open 之间存在替换窗口。新实现以
    ``os.open(O_NOFOLLOW)`` + 同一 fd 复核：在 open 前一刻把目标替换为符号链接
    （指向另一个合法 secret）也必须稳定 ``csrf_secret_invalid``，绝不跟随读取。"""
    config = _config(tmp_path)
    path = _write_csrf_secret(config)  # 初始为普通 48B 文件（旧实现 lstat 会通过）
    real_open = os.open
    swapped = False

    def racing_open(target: str, flags: int, *args: object) -> int:
        nonlocal swapped
        if not swapped and os.path.abspath(target) == os.path.abspath(path):
            swapped = True
            os.unlink(path)
            other = path + ".other"
            with open(other, "wb") as handle:
                handle.write(b"o" * 48)
            os.chmod(other, 0o600)
            os.symlink(other, path)
        return real_open(target, flags, *args)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(config)
    assert exc.value.details["reason"] == "csrf_secret_invalid"
    assert swapped
    # 文件保持符号链接原样（未读/未改）
    assert os.path.islink(path)


def test_csrf_read_swap_to_different_regular_file_still_verified(tmp_path, monkeypatch) -> None:
    """同一 fd 复核反例：open 前把文件替换为另一个**普通但超长/弱权限**的文件，
    fstat 必须基于被打开的那个 inode 拒绝（而非路径上的新状态）。"""
    config = _config(tmp_path)
    path = _write_csrf_secret(config)
    real_open = os.open
    swapped = False

    def racing_open(target: str, flags: int, *args: object) -> int:
        nonlocal swapped
        if not swapped and os.path.abspath(target) == os.path.abspath(path):
            swapped = True
            os.unlink(path)
            other = path + ".other"
            with open(other, "wb") as handle:
                handle.write(b"x" * 5000)  # 超过安全最大长度
            os.chmod(other, 0o666)  # 且弱权限
            os.replace(other, path)
        return real_open(target, flags, *args)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.read_production_csrf_secret(config)
    assert exc.value.details["reason"] == "csrf_secret_invalid"
    assert swapped


def test_production_default_csrf_file_reaches_channel_settings_gate(tmp_path) -> None:
    """生产缺省 CSRF 文件合法且 intake 已注入：读文件成功后进入 channel 默认装配
    可行性门禁（未注入 channel_services 也未提供已解析设置 → 稳定
    ``channel_settings_required``，证明 CSRF 文件已被接受且不静默关闭渠道组）。"""
    config = _config(tmp_path)
    _write_csrf_secret(config)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(config, intake_services=_intake_services())
    error = exc.value
    assert error.details["reason"] == "channel_settings_required"
    assert error.details["field"] == "channel_services"
    blob = f"{error}"
    assert config.secrets_root not in blob
    assert config.data_root not in blob


def test_injected_csrf_secret_priority_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """完整 CLI 路径：注入 csrf_secret（symlink 占位文件存在）→ 正常启动到 runner。"""
    config = _config(tmp_path)
    real = os.path.join(config.secrets_root, "web", "real-secret.bin")
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, "wb") as handle:
        handle.write(b"r" * 48)
    os.chmod(real, 0o600)
    os.symlink(real, _csrf_file_path(config))

    _set_serve_env(monkeypatch, config)
    registrar = _web_registrar(**_full_injections(), runner=_noop)
    rc = main(["web", "serve"], registrar=registrar)
    assert rc == int(ExitCode.OK)
    captured = capsys.readouterr()
    assert "已就绪" in captured.out
    assert "Traceback" not in captured.err
    # 文件保持符号链接原样（绝未读/未改）
    assert os.path.islink(_csrf_file_path(config))


def test_injected_csrf_provider_priority(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """显式注入 csrf_secret_provider 时同样不读文件（provider 返回值生效）。"""
    config = _config(tmp_path)
    _write_csrf_secret(config, mode=0o666)  # 弱权限：若读文件必失败
    called: list[bool] = []

    def provider() -> bytes:
        called.append(True)
        return _CSRF

    registrar = _web_registrar(
        csrf_secret_provider=provider,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        runner=_noop,
    )
    _set_serve_env(monkeypatch, config)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.OK)
    assert called == [True]


def test_explicit_intake_services_ignore_bad_intake_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """显式注入 intake_services 时**不要求/不解析**三项 Intake env（S7-01ac）：
    环境里即使放 HTTP remote / 带空白 model 等坏值也不读取、照常启动。"""
    config = _config(tmp_path)
    _set_serve_env(monkeypatch, config)  # 不含 Intake env
    monkeypatch.setenv(ENV_INTAKE_BASE_URL, "http://insecure.example.invalid/v1")
    monkeypatch.setenv(ENV_INTAKE_MODEL, "bad model name")
    monkeypatch.setenv(ENV_INTAKE_CREDENTIAL_REF, "bad ref")
    registrar = _web_registrar(**_full_injections(), runner=_noop)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.OK)
    captured = capsys.readouterr()
    assert "已就绪" in captured.out
    assert "Traceback" not in captured.err


# --------------------------------------------------------------------------- #
# 坏 env / 未初始化 / schema 落后 → 稳定退出码 3，无路径泄漏
# --------------------------------------------------------------------------- #


def test_serve_bad_env_missing_vars_exit_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(ENV_DATA_ROOT, raising=False)
    monkeypatch.delenv(ENV_SECRETS_ROOT, raising=False)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert ENV_DATA_ROOT in captured.err  # 只允许安全变量名
    assert "Traceback" not in captured.err


def test_serve_bad_env_invalid_roots_exit_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(ENV_DATA_ROOT, "relative/data")  # 非绝对路径
    monkeypatch.setenv(ENV_SECRETS_ROOT, str("/tmp/not-secrets"))
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert "relative" not in captured.err  # 不回显路径值
    assert "Traceback" not in captured.err


def test_serve_requires_csrf_before_any_boot(tmp_path) -> None:
    """未注入 CSRF secret → 稳定 configuration_error/csrf_secret_required。"""
    config = _config(tmp_path)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(config)
    error = exc.value
    assert error.details["reason"] == "csrf_secret_required"
    assert _config(tmp_path).data_root not in f"{error}"


def test_bad_build_channel_services_seam_fail_closed(tmp_path) -> None:
    """serve 的 ``build_channel_services`` seam 非窄可调用 → 启动恢复后稳定
    ``dependency_invalid`` fail-closed（坏 builder 不静默切回/fake、不打到
    web_dependencies/app）。"""
    from commerce_ops.cli import intake_settings as intake_settings_mod

    config = _config(tmp_path)
    settings = intake_settings_mod.resolve_intake_production_settings(
        {
            ENV_INTAKE_BASE_URL: _GOOD_BASE_URL,
            ENV_INTAKE_MODEL: _GOOD_MODEL,
            ENV_INTAKE_CREDENTIAL_REF: _GOOD_REF,
        }
    )
    events: list[str] = []

    def record_recover(runtime: Any) -> Any:
        events.append("recover")
        return runtime.recovery_service.recover_pending()

    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(
            config,
            csrf_secret=_CSRF,
            intake_services=_intake_services(),
            intake_settings=settings,
            build_channel_services=object(),  # 非可调用窄 seam → fail-closed
            recover=record_recover,
        )
    error = exc.value
    assert error.details["reason"] == "dependency_invalid"
    assert error.message == "build_channel_services 必须可调用"
    assert events == ["recover"]  # 恢复先于装配门禁；坏 seam 在装配处 fail-closed
    blob = f"{error}"
    assert config.data_root not in blob
    assert _GOOD_BASE_URL not in blob


def test_serve_without_intake_bundle_or_settings_fails_before_boot(tmp_path) -> None:
    """serve 直接调用且既未注入 intake bundle 也未提供已解析生产设置 → 稳定
    ``intake_settings_required``，在任何引导 IO/业务写之前 fail-closed。"""
    config = _config(tmp_path)
    events: list[str] = []
    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(
            config,
            csrf_secret=_CSRF,
            initialize=lambda _cfg: events.append("initialize"),
        )
    error = exc.value
    assert error.details["reason"] == "intake_settings_required"
    assert error.details["field"] == "intake_services"
    assert events == []  # 未执行任何引导
    blob = f"{error}"
    assert config.data_root not in blob
    assert "\n" not in error.message


def test_default_production_serve_fails_closed_exit_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """默认生产组合（无 seams）经完整 CLI 路径：Host allowlist 与 Intake env 合法
    但 secrets 根 CSRF 文件缺失 → 生产默认 provider fail-closed（退出 3）。"""
    config = _config(tmp_path)
    _set_serve_env(monkeypatch, config, intake=True)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert "CSRF" in captured.err  # 明确指向 CSRF 默认来源缺失
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err  # 无路径泄漏
    assert config.secrets_root not in captured.err


def test_default_production_serve_missing_hosts_first_exit_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Host allowlist 未配置时在 CSRF/引导前先 fail-closed（缺失 → 退出 3）。"""
    config = _config(tmp_path)
    _set_env(monkeypatch, config)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert ENV_ALLOWED_HOSTS in captured.err
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err


def test_default_production_missing_intake_env_exit_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """生产缺省（无 seams）缺三项 Intake env → dispatch 阶段 configuration_error
    （退出 3；先于 CSRF/引导任何 IO；安全变量名可出现在错误面，值绝不回显）。"""
    config = _config(tmp_path)
    _write_csrf_secret(config)  # 若解析漏过必先被 CSRF 拦截；缺 Intake env 应先报
    _set_serve_env(monkeypatch, config)  # 不含 Intake env
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert ENV_INTAKE_BASE_URL in captured.err  # 只允许安全变量名
    assert ENV_INTAKE_MODEL in captured.err
    assert ENV_INTAKE_CREDENTIAL_REF in captured.err
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err
    assert not os.path.exists(config.data_root)  # 未发生任何引导写入


def test_default_production_http_intake_base_url_exit_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """生产缺省 Intake base URL 为 HTTP remote → configuration_error（退出 3），
    公开错误不回显 URL 值。"""
    config = _config(tmp_path)
    _write_csrf_secret(config)
    bad_url = "http://models.example.invalid/v1"
    _set_serve_env(monkeypatch, config)
    monkeypatch.setenv(ENV_INTAKE_BASE_URL, bad_url)
    monkeypatch.setenv(ENV_INTAKE_MODEL, _GOOD_MODEL)
    monkeypatch.setenv(ENV_INTAKE_CREDENTIAL_REF, _GOOD_REF)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert ENV_INTAKE_BASE_URL in captured.err
    assert bad_url not in captured.err  # 不回显值
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err
    assert not os.path.exists(config.data_root)


def test_default_production_bad_model_or_ref_exit_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """生产缺省坏 model / 坏 credential_ref → configuration_error（退出 3），
    公开错误不回显值、不自动切模型/降级。"""
    config = _config(tmp_path)
    _write_csrf_secret(config)
    _set_serve_env(monkeypatch, config)
    monkeypatch.setenv(ENV_INTAKE_MODEL, "bad model name")
    monkeypatch.setenv(ENV_INTAKE_CREDENTIAL_REF, _GOOD_REF)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert ENV_INTAKE_MODEL in captured.err
    assert "bad model name" not in captured.err
    assert "Traceback" not in captured.err
    monkeypatch.setenv(ENV_INTAKE_MODEL, _GOOD_MODEL)
    monkeypatch.setenv(ENV_INTAKE_CREDENTIAL_REF, "bad ref")
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert ENV_INTAKE_CREDENTIAL_REF in captured.err
    assert "bad ref" not in captured.err
    assert "Traceback" not in captured.err


def test_serve_behind_database_fails_closed_without_migrating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """schema 落后 DB：显式初始化拒绝自动迁移（只读事实 + 退出 3，文件不变）。"""
    config = _config(tmp_path)
    _write_csrf_secret(config)  # 越过生产默认 CSRF 门禁，直达引导
    from commerce_ops.infrastructure.paths import DataPaths

    paths = DataPaths(config)
    paths.initialize()
    db_path = str(paths.db_path)
    _craft_behind_db(db_path)
    raw_before = open(db_path, "rb").read()
    _set_serve_env(monkeypatch, config, intake=True)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err
    assert open(db_path, "rb").read() == raw_before  # 未迁移、未写入


# --------------------------------------------------------------------------- #
# 启动顺序：恢复先于 app；完整依赖传递；uvicorn 单进程参数
# --------------------------------------------------------------------------- #


def test_boot_order_recovery_before_app_and_once(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """真实引导：initialize → open → 恰好一次 recover → deps → app → runner。"""
    config = _config(tmp_path)
    events: list[str] = []

    def record_init(cfg: RuntimeConfig) -> Any:
        events.append("initialize")
        return cli_web._default_initialize(cfg)

    def record_open(cfg: RuntimeConfig) -> Any:
        events.append("open")
        return cli_web._default_open_runtime(cfg)

    def record_recover(runtime: Any) -> Any:
        events.append("recover")
        return runtime.recovery_service.recover_pending()

    def record_app(**kwargs: Any) -> Any:
        events.append("app")
        return object()

    def record_runner(app: Any, *, host: str, port: int) -> None:
        events.append("runner")
        assert app is not None

    cli_web.serve(
        config,
        **_full_injections(),
        initialize=record_init,
        open_runtime=record_open,
        recover=record_recover,
        app_factory=record_app,
        runner=record_runner,
    )
    assert events == ["initialize", "open", "recover", "app", "runner"]
    # 无遗留 pending → 不输出恢复行；输出就绪行（安全标量）
    out = capsys.readouterr().out
    assert "127.0.0.1:8000" in out
    assert "启动恢复" not in out


def test_recovery_runs_before_app_even_when_channel_group_missing(tmp_path) -> None:
    """恢复先于 app 构造：即使 channel 默认装配在依赖阶段 fail-closed，恢复也已在
    app 之前执行一次（不因任何依赖失败跳过启动恢复）。"""
    config = _config(tmp_path)
    events: list[str] = []

    def record_recover(runtime: Any) -> Any:
        events.append("recover")
        return runtime.recovery_service.recover_pending()

    def boom_builder(runtime: Any, ai_profile: Any) -> Any:
        raise AssertionError("should not reach a healthy default channel builder")

    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(
            config,
            csrf_secret=_CSRF,
            intake_settings=object(),  # 坏 settings/profile → 派生 fail-closed
            intake_services=_intake_services(),
            build_channel_services=boom_builder,
            recover=record_recover,
        )
    assert exc.value.details["reason"] == "dependency_invalid"
    assert events == ["recover"]  # 恢复已先执行一次；派生失败才 fail-closed


def test_default_intake_env_parsed_and_assembled_after_recovery(tmp_path) -> None:
    """生产缺省（无 intake seams）：dispatch 从同一 environ 解析三项 Intake env，
    serve 在 open/recover **之后**用同一 Runtime + 已解析设置装配真实 bundle
    （装配先于 web_dependencies / app / runner；显式 seam 只作记录替身）。"""
    config = _config(tmp_path)
    env = _serve_env(config, intake=True)
    events: list[str] = []
    received: dict[str, Any] = {}

    def fake_web_dependencies(**kwargs: Any) -> Any:
        events.append("deps")
        received["web_kwargs"] = kwargs
        return SimpleNamespace(to_create_app_kwargs=lambda: dict(kwargs))

    fake_runtime = SimpleNamespace(web_dependencies=fake_web_dependencies)

    def record_open(_cfg: RuntimeConfig) -> Any:
        events.append("open")
        return fake_runtime

    def record_recover(_runtime: Any) -> Any:
        events.append("recover")
        return SimpleNamespace(scanned=0)

    def record_revalidate(runtime: Any, release_root: str | None = None) -> Any:
        events.append("revalidate")
        assert runtime is fake_runtime
        assert release_root is None

    def record_build(runtime: Any, settings: Any) -> Any:
        events.append("build")
        received["runtime"] = runtime
        received["settings"] = settings
        return _intake_services()

    def record_app(**kwargs: Any) -> Any:
        events.append("app")
        return object()

    registrar = _web_registrar()
    parser = registrar.build_parser()
    ns = parser.parse_args(["web", "serve"])
    rc = cli_web.dispatch(
        ns,
        environ=env,
        csrf_secret=_CSRF,
        channel_services=_channel_services(),
        build_intake_services=record_build,
        initialize=_noop,
        open_runtime=record_open,
        recover=record_recover,
        revalidate=record_revalidate,
        app_factory=record_app,
        runner=lambda _app, *, host, port: events.append("runner"),
    )
    assert rc == int(ExitCode.OK)
    assert events == [
        "open", "recover", "revalidate", "build", "deps", "app", "runner",
    ]
    assert received["runtime"] is fake_runtime  # 同一 Runtime 传入装配
    from commerce_ops.cli.intake_settings import IntakeProductionSettings

    settings = received["settings"]
    assert type(settings) is IntakeProductionSettings
    # 解析自同一 environ：三项引用值 + 运行时目录确定性派生行（正式 + 通用兼容）
    assert settings.env.base_url == _GOOD_BASE_URL
    assert settings.env.model == _GOOD_MODEL
    assert settings.env.credential_ref == _GOOD_REF
    from commerce_ops.cli.intake_settings import derive_intake_adapter_rows

    assert settings.adapter_rows == derive_intake_adapter_rows(settings.product_types)
    assert ("leggings", "1.0.0") in settings.adapter_rows
    assert ("shawl", "1.0.0") in settings.adapter_rows
    assert ("alfombras", "0.3.0") in settings.adapter_rows
    assert settings.generation_settings.profile.base_url == _GOOD_BASE_URL
    assert received["web_kwargs"]["intake_services"] is not None
    assert received["web_kwargs"]["channel_services"] is not None
    assert received["web_kwargs"]["allowed_hosts"] == (
        "example.com",
        "example.com:8080",
    )


def test_serve_default_settings_real_four_group_bundles(tmp_path) -> None:
    """serve 直接调用 + 已解析设置 + 无 builder seam：真实 open_runtime/恢复后，
    默认生产 builder 装配**真实** Intake 与 Channel bundle，四组到达
    web_dependencies（media/inventory 由生产代码默认装配真实 bundle）；注入
    app_factory/runner 拦截，不启动真实 uvicorn。"""
    from commerce_ops.application.system import SystemRuntimeMode
    from commerce_ops.cli import bootstrap as bootstrap_mod
    from commerce_ops.cli import channel_attribute_settings as attribute_settings_mod
    from commerce_ops.cli import intake_settings as intake_settings_mod
    from commerce_ops.web.api import (
        ChannelApiServices,
        IntakeApiServices,
        InventoryApiServices,
        MediaApiServices,
    )

    config = _config(tmp_path)
    settings = intake_settings_mod.resolve_intake_production_settings(
        {
            ENV_INTAKE_BASE_URL: _GOOD_BASE_URL,
            ENV_INTAKE_MODEL: _GOOD_MODEL,
            ENV_INTAKE_CREDENTIAL_REF: _GOOD_REF,
        }
    )
    deps: dict[str, Any] = {}
    events: list[str] = []

    def capture_app(**kwargs: Any) -> Any:
        deps.update(kwargs)
        events.append("app")
        return object()

    def capture_runner(app: Any, *, host: str, port: int) -> None:
        events.append("runner")

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        intake_settings=settings,
        app_factory=capture_app,
        runner=capture_runner,
    )
    assert events == ["app", "runner"]
    # 默认 Web 四组服务对象图完整且为真实 bundle（无 fake/None）
    assert isinstance(deps["intake_services"], IntakeApiServices)
    assert isinstance(deps["channel_services"], ChannelApiServices)
    assert isinstance(deps["media_services"], MediaApiServices)
    assert isinstance(deps["inventory_services"], InventoryApiServices)
    # 渠道 AI Profile 由同一已解析设置确定性派生（独立 task_type，连接复用）
    from commerce_ops.application.ai import ProfileSnapshot

    channel_profile = deps["channel_services"].ai._profile
    assert isinstance(channel_profile, ProfileSnapshot)
    assert channel_profile.task_type == cli_web.CHANNEL_AI_TASK_TYPE
    assert channel_profile.base_url == _GOOD_BASE_URL
    assert channel_profile.model == _GOOD_MODEL
    assert channel_profile.credential_ref == _GOOD_REF
    attribute_profile = deps["channel_services"].optional_attributes._profile
    assert attribute_profile is channel_profile
    # 服务启动未绕过维护只读门禁（重新打开后运行模式仍 MAINTENANCE_READ_ONLY）
    reopened = bootstrap_mod.open_runtime(config)
    assert reopened.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY

    # 显式文本协议只覆盖属性任务；同一 Runtime 重新装配不调用模型或读取凭证。
    attribute_settings = attribute_settings_mod.resolve_channel_attribute_settings(
        {
            attribute_settings_mod.CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
            attribute_settings_mod.CHANNEL_ATTRIBUTE_AI_MODEL: "openai/gpt-6-luna",
        }
    )
    deps.clear()
    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        intake_settings=settings,
        channel_attribute_settings=attribute_settings,
        app_factory=capture_app,
        runner=capture_runner,
    )
    channel_profile = deps["channel_services"].ai._profile
    attribute_profile = deps["channel_services"].optional_attributes._profile
    assert channel_profile.model == _GOOD_MODEL
    assert channel_profile.task_type == cli_web.CHANNEL_AI_TASK_TYPE
    assert attribute_profile.model == "openai/gpt-6-luna"
    assert attribute_profile.task_type == "channel_optional_attribute_suggestion"
    assert attribute_profile.prompt_version == "channel_attributes_p2_v1"
    assert attribute_profile.schema_version == "channel_attributes_evidence_v1"
    assert attribute_profile.credential_ref == _GOOD_REF
    blob = f"{settings!r} | {config.data_root} | {config.secrets_root}"
    assert _GOOD_BASE_URL not in blob


def test_dispatch_resolves_explicit_attribute_text_profile_from_same_environment(
    monkeypatch,
) -> None:
    """生产分派从同一 environ 解析属性 opt-in，并传给 serve；不构造运行时。"""
    from commerce_ops.cli import channel_attribute_settings as attribute_settings_mod

    captured: dict[str, Any] = {}

    def capture_serve(_config: RuntimeConfig, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(cli_web, "serve", capture_serve)
    environment = {
        ENV_DATA_ROOT: "/private/tmp/attribute-profile-data",
        ENV_SECRETS_ROOT: "/private/tmp/attribute-profile-secrets",
        "WEB_BIND": "127.0.0.1:8000",
        ENV_ALLOWED_HOSTS: "example.invalid",
        attribute_settings_mod.CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
        attribute_settings_mod.CHANNEL_ATTRIBUTE_AI_MODEL: "openai/gpt-6-luna",
    }
    result = cli_web.dispatch(
        SimpleNamespace(web_leaf=cli_web.SERVE_LEAF, host=None, port=None),
        environ=environment,
        csrf_secret=_CSRF,
        intake_settings=object(),
        intake_services=_intake_services(),
        channel_services=None,
    )
    assert result == 0
    settings = captured["channel_attribute_settings"]
    assert settings.model == "openai/gpt-6-luna"
    assert settings.prompt_version == "channel_attributes_p2_v1"
    assert settings.schema_version == "channel_attributes_evidence_v1"


def test_default_channel_assembled_after_recovery_on_same_runtime(tmp_path) -> None:
    """serve 未显式注入 channel_services 时，在 open/recover 之后用同一 Runtime +
    由已解析设置确定性派生的渠道 AI Profile 装配（窄 seam 记录）；显式注入
    channel_services 时不调用默认 builder（注入优先）。"""
    from commerce_ops.application.ai import ProfileSnapshot
    from commerce_ops.cli import intake_settings as intake_settings_mod

    config = _config(tmp_path)
    settings = intake_settings_mod.resolve_intake_production_settings(
        {
            ENV_INTAKE_BASE_URL: _GOOD_BASE_URL,
            ENV_INTAKE_MODEL: _GOOD_MODEL,
            ENV_INTAKE_CREDENTIAL_REF: _GOOD_REF,
        }
    )
    events: list[str] = []
    received: dict[str, Any] = {}

    def fake_web_dependencies(**kwargs: Any) -> Any:
        events.append("deps")
        received["web_kwargs"] = kwargs
        return SimpleNamespace(to_create_app_kwargs=lambda: dict(kwargs))

    fake_runtime = SimpleNamespace(web_dependencies=fake_web_dependencies)

    def record_open(_cfg: RuntimeConfig) -> Any:
        events.append("open")
        return fake_runtime

    def record_recover(_runtime: Any) -> Any:
        events.append("recover")
        return SimpleNamespace(scanned=0)

    def record_revalidate(runtime: Any, release_root: str | None = None) -> Any:
        events.append("revalidate")
        assert runtime is fake_runtime

    def record_channel(runtime: Any, ai_profile: Any) -> Any:
        events.append("build_channel")
        received["runtime"] = runtime
        received["ai_profile"] = ai_profile
        return _channel_services()

    def record_app(**kwargs: Any) -> Any:
        events.append("app")
        return object()

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        intake_services=_intake_services(),
        intake_settings=settings,
        build_channel_services=record_channel,
        initialize=_noop,
        open_runtime=record_open,
        recover=record_recover,
        revalidate=record_revalidate,
        app_factory=record_app,
        runner=lambda _app, *, host, port: events.append("runner"),
    )
    assert events == [
        "open", "recover", "revalidate", "build_channel", "deps", "app", "runner",
    ]
    assert received["runtime"] is fake_runtime  # 同一 Runtime 传入默认装配
    profile = received["ai_profile"]
    assert isinstance(profile, ProfileSnapshot)
    assert profile.profile_key == cli_web.CHANNEL_AI_PROFILE_KEY
    assert profile.task_type == cli_web.CHANNEL_AI_TASK_TYPE
    assert profile.credential_ref == _GOOD_REF
    assert profile.base_url == _GOOD_BASE_URL
    assert profile.model == _GOOD_MODEL
    assert received["web_kwargs"]["channel_services"] is not None
    assert received["web_kwargs"]["intake_services"] is not None

    # —— 显式注入 channel_services 优先：默认 builder（记录 seam）不被调用 ——
    events2: list[str] = []
    injected = _channel_services()
    captured: dict[str, Any] = {}

    def unused_channel(runtime: Any, ai_profile: Any) -> Any:
        events2.append("build_channel")
        return _channel_services()

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        intake_services=_intake_services(),
        channel_services=injected,
        build_channel_services=unused_channel,
        initialize=_noop,
        open_runtime=lambda _cfg: SimpleNamespace(
            web_dependencies=lambda **kw: SimpleNamespace(
                to_create_app_kwargs=lambda: (captured.update(kw) or dict(kw))
            )
        ),
        recover=_noop,
        revalidate=_noop_revalidate,
        app_factory=lambda **_kwargs: object(),
        runner=lambda _app, *, host, port: None,
    )
    assert events2 == []  # 显式注入时默认 channel builder 不被调用
    assert captured["channel_services"] is injected


def test_dispatch_resolves_intake_env_once_for_default_assembly(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """dispatch 只在 Intake/Channel 默认装配需要时解析一次同一 INTAKE_AI_* 设置；
    该设置同时驱动 intake 默认装配与渠道 AI Profile 派生（同一对象）。"""
    from commerce_ops.application.ai import ProfileSnapshot
    from commerce_ops.cli import intake_settings as intake_settings_mod

    config = _config(tmp_path)
    env = _serve_env(config, intake=True)
    calls: list[Any] = []
    real_resolve = intake_settings_mod.resolve_intake_production_settings

    def counting_resolve(e: object = None) -> Any:
        calls.append(e)
        return real_resolve(e)

    monkeypatch.setattr(
        intake_settings_mod, "resolve_intake_production_settings", counting_resolve
    )
    events: list[str] = []
    received: dict[str, Any] = {}

    def fake_web_dependencies(**kwargs: Any) -> Any:
        events.append("deps")
        received["web_kwargs"] = kwargs
        return SimpleNamespace(to_create_app_kwargs=lambda: dict(kwargs))

    fake_runtime = SimpleNamespace(web_dependencies=fake_web_dependencies)

    def record_open(_cfg: RuntimeConfig) -> Any:
        events.append("open")
        return fake_runtime

    def record_recover(_runtime: Any) -> Any:
        events.append("recover")
        return SimpleNamespace(scanned=0)

    def record_revalidate(runtime: Any, release_root: str | None = None) -> Any:
        events.append("revalidate")
        assert runtime is fake_runtime

    def build_intake(runtime: Any, settings: Any) -> Any:
        events.append("build_intake")
        received["settings"] = settings
        return _intake_services()

    def build_channel(runtime: Any, ai_profile: Any) -> Any:
        events.append("build_channel")
        received["ai_profile"] = ai_profile
        return _channel_services()

    registrar = _web_registrar()
    parser = registrar.build_parser()
    ns = parser.parse_args(["web", "serve"])
    rc = cli_web.dispatch(
        ns,
        environ=env,
        csrf_secret=_CSRF,
        build_intake_services=build_intake,
        build_channel_services=build_channel,
        initialize=_noop,
        open_runtime=record_open,
        recover=record_recover,
        revalidate=record_revalidate,
        app_factory=lambda **_kwargs: object(),
        runner=lambda _app, *, host, port: events.append("runner"),
    )
    assert rc == int(ExitCode.OK)
    assert len(calls) == 1  # 只解析一次同一 env
    assert events == [
        "open", "recover", "revalidate", "build_intake", "build_channel",
        "deps", "runner",
    ]
    from commerce_ops.cli.intake_settings import IntakeProductionSettings

    assert type(received["settings"]) is IntakeProductionSettings
    assert isinstance(received["ai_profile"], ProfileSnapshot)
    assert received["ai_profile"].task_type == cli_web.CHANNEL_AI_TASK_TYPE
    assert received["web_kwargs"]["intake_services"] is not None
    assert received["web_kwargs"]["channel_services"] is not None


def test_complete_dependencies_forwarded_to_app_factory(tmp_path) -> None:
    """显式注入的 CSRF/组/可信代理/允许 Host 原样进入 app 构造参数。"""
    config = _config(tmp_path)
    captured: dict[str, Any] = {}
    intake = _intake_services()
    channel = _channel_services()

    def capture_app(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    def noop_runner(app: Any, *, host: str, port: int) -> None:
        return None

    from commerce_ops.web.api import InventoryApiServices, MediaApiServices

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        intake_services=intake,
        channel_services=channel,
        allowed_hosts={"testserver", " 127.0.0.1 "},
        trusted_proxy_hosts={"testclient", "::1"},
        app_factory=capture_app,
        runner=noop_runner,
    )
    assert captured["csrf_secret"] == _CSRF
    assert captured["intake_services"] is intake
    assert captured["channel_services"] is channel
    # media/inventory 组由生产代码默认装配真实 bundle（非 None/fake）
    assert isinstance(captured["media_services"], MediaApiServices)
    assert isinstance(captured["inventory_services"], InventoryApiServices)
    # 规范化 host 集合 + 缺省只信回环代理（显式值覆盖后仍保留回环）
    assert captured["allowed_hosts"] == {"testserver", "127.0.0.1"}
    assert captured["trusted_proxy_hosts"] == {"testclient", "::1"}
    assert captured["clock"] is None


def test_uvicorn_runner_single_process_lazy_params(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """默认 runner：惰性导入 uvicorn，以 app 实例单进程运行（无 workers/reload）。"""
    config = _config(tmp_path)
    calls: list[tuple[Any, dict[str, Any]]] = []
    # 消除同文件其它真实引导测试可能留下的 uvicorn 模块（默认 runner 才惰性导入）
    sys.modules.pop("uvicorn", None)
    assert "uvicorn" not in sys.modules  # 模块导入面惰性：运行前不拉入 uvicorn

    class _FakeUvicorn:
        @staticmethod
        def run(app: Any, **kwargs: Any) -> None:
            calls.append((app, kwargs))

    monkeypatch.setitem(sys.modules, "uvicorn", _FakeUvicorn)

    # 默认 runner（= cli_web._default_runner）在本调用内惰性 import uvicorn → 命中替身
    cli_web.serve(config, **_full_injections())
    assert len(calls) == 1
    app, kwargs = calls[0]
    assert app is not None
    assert kwargs["host"] == cli_web.DEFAULT_HOST
    assert kwargs["port"] == cli_web.DEFAULT_PORT
    assert kwargs["proxy_headers"] is False
    # 固定单进程：不出现 workers/reload 覆写键（app 实例形态本身禁止多进程）
    assert "workers" not in kwargs
    assert "reload" not in kwargs


def test_default_app_factory_builds_real_app(tmp_path) -> None:
    """缺省 app 工厂（create_app）能构造真实 FastAPI；健康检查可达。"""
    config = _config(tmp_path)
    runner_apps: list[Any] = []

    def capture_runner(app: Any, *, host: str, port: int) -> None:
        runner_apps.append(app)

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        app_factory=cli_web._default_app_factory,
        runner=capture_runner,
    )
    assert len(runner_apps) == 1
    app = runner_apps[0]
    assert isinstance(app, FastAPI)
    with TestClient(app) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json()["data"]["status"] == "ok"


# --------------------------------------------------------------------------- #
# 安全错误面 / 信号语义
# --------------------------------------------------------------------------- #


def test_unknown_app_factory_error_safe_surface(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    _set_serve_env(monkeypatch, config)

    def boom(**_kwargs: Any) -> Any:
        raise RuntimeError(f"秘密 {config.data_root} 泄漏")

    registrar = _web_registrar(**_full_injections(), app_factory=boom)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.ERROR)
    captured = capsys.readouterr()
    assert config.data_root not in captured.err
    assert "秘密" not in captured.err
    assert "RuntimeError" not in captured.err
    assert "Traceback" not in captured.err
    assert "发生未预期的内部错误。" in captured.err


def test_bind_failure_safe_surface(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    _set_serve_env(monkeypatch, config)

    def bind_fail(app: Any, *, host: str, port: int) -> None:
        raise OSError(errno.EADDRINUSE, "Address already in use", "0.0.0.0", 8000)

    registrar = _web_registrar(**_full_injections(), runner=bind_fail)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.ERROR)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "无法在回环地址上启动服务" in captured.err
    # OSError 其它 errno → 固定安全文案
    def other_fail(app: Any, *, host: str, port: int) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    registrar2 = _web_registrar(**_full_injections(), runner=other_fail)
    assert main(["web", "serve"], registrar=registrar2) == int(ExitCode.ERROR)
    captured2 = capsys.readouterr()
    assert "no space" not in captured2.err
    assert "发生未预期的内部错误。" in captured2.err


def test_keyboard_interrupt_maps_to_sigint_130(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    _set_serve_env(monkeypatch, config)

    def interrupted(app: Any, *, host: str, port: int) -> None:
        raise KeyboardInterrupt

    registrar = _web_registrar(**_full_injections(), runner=interrupted)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.SIGINT)  # 130
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "已就绪" in captured.out  # 就绪行先于 runner；KI 只映射退出码


def test_normal_shutdown_returns_zero(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    config = _config(tmp_path)
    _set_serve_env(monkeypatch, config)

    def ok_runner(app: Any, *, host: str, port: int) -> None:
        return None

    registrar = _web_registrar(**_full_injections(), runner=ok_runner)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.OK)


def test_make_command_and_register_surface() -> None:
    registrar = Registrar()
    cli_web.register(registrar)
    names = [command.name for command in registrar.commands]
    assert names == [cli_web.NAME]
    command = registrar.commands[0]
    assert command.help == cli_web.HELP
    assert command.configure is cli_web.configure
    # 重复注册 → DuplicateCommandError（幂等性由 Registrar 保证）
    from commerce_ops.cli import DuplicateCommandError

    with pytest.raises(DuplicateCommandError):
        cli_web.register(registrar)
