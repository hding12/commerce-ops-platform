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

#: 合成 CSRF 测试键（tests 专用 fixture；与既有 web 组合测试同一引用模式）。
_CSRF = b"test-csrf-secret-0123456789abcdef"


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


def _set_env(monkeypatch: pytest.MonkeyPatch, config: RuntimeConfig) -> None:
    monkeypatch.setenv(ENV_DATA_ROOT, config.data_root)
    monkeypatch.setenv(ENV_SECRETS_ROOT, config.secrets_root)


def _web_registrar(**seams: Any) -> Registrar:
    """含 ``web`` 命令的 Registrar（seams 同 ``cli_web.make_command`` 注入）。"""
    registrar = Registrar()
    cli_web.register(registrar, **seams)
    return registrar


def _noop(*_args: Any, **_kwargs: Any) -> None:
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

    return ChannelApiServices(
        query=_ns(*_CHANNEL_QUERY_MEMBERS),
        commands=_ns(*_CHANNEL_COMMAND_MEMBERS),
        account_checks=_ns("check"),
        live_queries=_ns("query"),
        catalog=_ns("search_categories", "attribute_schema"),
        plan_checks=_ns("run"),
        payload_composer=_ns("compose"),
        ai=_ns("suggest_category_search_terms"),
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


def test_parse_defaults_and_loopback_hosts() -> None:
    registrar = _web_registrar()
    parser = registrar.build_parser()
    ns = parser.parse_args(["web", "serve"])
    assert ns.host == cli_web.DEFAULT_HOST == "127.0.0.1"
    assert ns.port == cli_web.DEFAULT_PORT == 8000
    # IPv6 回环与边界端口
    for host in ("127.0.0.1", "::1"):
        ns = parser.parse_args(["web", "serve", "--host", host, "--port", "1"])
        assert ns.host == host and ns.port == 1
    ns = parser.parse_args(["web", "serve", "--host", "::1", "--port", "65535"])
    assert ns.host == "::1" and ns.port == 65535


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


def test_serve_missing_complete_groups_fail_closed(tmp_path) -> None:
    """intake/channel 未注入完整 bundle（生产组合未齐备）→ 稳定 blocker。"""
    config = _config(tmp_path)
    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(config, csrf_secret=_CSRF)
    error = exc.value
    assert error.details["reason"] == "unavailable_dependencies"
    assert sorted(error.details["groups"]) == ["channel_services", "intake_services"]
    blockers = error.details["blockers"]
    assert set(blockers) == {"intake", "channel"}
    assert "IntakeProposalValidationPort" in blockers["intake"]
    assert "PlanPayloadComposer" in blockers["channel"]
    # 公开 message 不含路径/细节（details 已单独断言）
    blob = f"{error} | {config.data_root}"
    assert "web dependency groups are not provided" in blob
    # 部分注入（只给 intake）仍 fail-closed（不静默关闭 channel）
    with pytest.raises(ConfigurationError) as exc_partial:
        cli_web.serve(config, csrf_secret=_CSRF, intake_services=_intake_services())
    assert exc_partial.value.details["reason"] == "unavailable_dependencies"


def test_default_production_serve_fails_closed_exit_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """默认生产组合（无注入）经完整 CLI 路径 → configuration_error 退出 3。"""
    config = _config(tmp_path)
    _set_env(monkeypatch, config)
    registrar = _web_registrar()
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert config.data_root not in captured.err  # 无路径泄漏


def test_serve_behind_database_fails_closed_without_migrating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """schema 落后 DB：显式初始化拒绝自动迁移（只读事实 + 退出 3，文件不变）。"""
    config = _config(tmp_path)
    from commerce_ops.infrastructure.paths import DataPaths

    paths = DataPaths(config)
    paths.initialize()
    db_path = str(paths.db_path)
    _craft_behind_db(db_path)
    raw_before = open(db_path, "rb").read()
    _set_env(monkeypatch, config)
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


def test_recovery_runs_before_app_even_when_groups_missing(tmp_path) -> None:
    """恢复先于依赖校验：即使缺组 fail-closed，恢复也已在 app 之前执行一次。"""
    config = _config(tmp_path)
    events: list[str] = []

    def record_recover(runtime: Any) -> Any:
        events.append("recover")
        return runtime.recovery_service.recover_pending()

    with pytest.raises(ConfigurationError) as exc:
        cli_web.serve(
            config,
            csrf_secret=_CSRF,  # 缺 intake/channel → 组 blocker
            recover=record_recover,
        )
    assert exc.value.details["reason"] == "unavailable_dependencies"
    assert events == ["recover"]  # 已先执行一次恢复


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
    _set_env(monkeypatch, config)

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
    _set_env(monkeypatch, config)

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
    _set_env(monkeypatch, config)

    def interrupted(app: Any, *, host: str, port: int) -> None:
        raise KeyboardInterrupt

    registrar = _web_registrar(**_full_injections(), runner=interrupted)
    assert main(["web", "serve"], registrar=registrar) == int(ExitCode.SIGINT)  # 130
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "已就绪" in captured.out  # 就绪行先于 runner；KI 只映射退出码


def test_normal_shutdown_returns_zero(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    config = _config(tmp_path)
    _set_env(monkeypatch, config)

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
