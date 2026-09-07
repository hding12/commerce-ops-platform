"""统一 ``commerce-ops`` CLI 骨架测试（S7-01 A1）。

覆盖：帮助/版本、未知命令、注册与分派、重复命令冲突、配置错误/业务错误/未知异常
的安全映射、注入 registrar/dispatch 的单元测试路径、导入零副作用。只使用
``tmp_path``/``monkeypatch``/内存状态，不触碰任何正式数据或凭证。
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from commerce_ops.application.contracts import (
    ConfigurationError,
    NotFoundError,
)
from commerce_ops.cli import (
    RESERVED_EXIT_CODES,
    DuplicateCommandError,
    Command,
    ExitCode,
    Registrar,
)
from commerce_ops.cli.main import main

PROG = "commerce-ops"


# --------------------------------------------------------------------------- #
# 帮助 / 版本 / 无副作用
# --------------------------------------------------------------------------- #
def test_version_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == int(ExitCode.OK)
    out = capsys.readouterr().out
    assert f"{PROG} 0.1.0" in out


def test_help_long_and_short(capsys: pytest.CaptureFixture[str]) -> None:
    for flag in ("-h", "--help"):
        assert main([flag]) == int(ExitCode.OK)
        out = capsys.readouterr().out
        assert PROG in out
        assert "Commerce Ops Platform 统一命令行工具" in out
        assert "命令" in out  # 中文帮助


def test_no_command_prints_chinese_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == int(ExitCode.OK)
    out = capsys.readouterr().out
    assert "usage: commerce-ops" in out
    assert "Commerce Ops Platform" in out


def test_main_default_argv_reads_sys_argv(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", [PROG, "--version"])
    assert main() == int(ExitCode.OK)
    out = capsys.readouterr().out
    assert f"{PROG} 0.1.0" in out


def test_unknown_command_is_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bogus"]) == int(ExitCode.USAGE)  # 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error" in captured.err.lower() or "错误" in captured.err


def test_import_has_no_env_file_or_network_side_effect() -> None:
    """子进程内导入 commerce_ops.cli.main 并跑 --version：
    不改动环境变量、不新增任何第三方/非标准库模块、不依赖数据根。"""
    code = (
        "import os, sys\n"
        "env_before = dict(os.environ)\n"
        "def third():\n"
        "    return {name for name in sys.modules\n"
        "            if not name.startswith('commerce_ops')\n"
        "            and name.split('.')[0] not in sys.stdlib_module_names\n"
        "            and not name.startswith('_')}\n"
        "third_before = third()\n"
        "import importlib\n"
        "module = importlib.import_module('commerce_ops.cli.main')\n"
        "result = module.main(['--version'])\n"
        "assert result == 0, result\n"
        "assert env_before == dict(os.environ), 'env changed on import'\n"
        "assert third() == third_before, 'unexpected third-party import'\n"
        "print('OK')\n"
    )
    env = dict(os.environ)
    # 显式给定非空数据根哨兵：导入/版本不得依赖或读取它们。
    env["COMMERCE_OPS_DATA_ROOT"] = "/tmp/sentinel-data"
    env["COMMERCE_OPS_SECRETS_ROOT"] = "/tmp/sentinel-secrets"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


# --------------------------------------------------------------------------- #
# 退出码契约
# --------------------------------------------------------------------------- #
def test_reserved_exit_codes_frozen() -> None:
    assert set(RESERVED_EXIT_CODES) == {0, 1, 2, 3, 130, 143}


# --------------------------------------------------------------------------- #
# 注册 / 分派
# --------------------------------------------------------------------------- #
def test_registration_and_dispatch(capsys: pytest.CaptureFixture[str]) -> None:
    registrar = Registrar()

    def greet(_ns: object) -> int:
        print("hello")
        return int(ExitCode.OK)

    registrar.register(Command(name="greet", help="打招呼", handler=greet))

    assert [c.name for c in registrar.commands] == ["greet"]
    assert main(["greet"], registrar=registrar) == int(ExitCode.OK)
    assert "hello" in capsys.readouterr().out


def test_registrar_sorts_commands_deterministically() -> None:
    registrar = Registrar()

    def handler(_ns: object) -> int:
        return int(ExitCode.OK)

    registrar.register(Command(name="zebra", help="z", handler=handler))
    registrar.register(Command(name="alpha", help="a", handler=handler))
    assert [c.name for c in registrar.commands] == ["alpha", "zebra"]


def test_command_decorator_registers(monkeypatch: pytest.MonkeyPatch) -> None:
    registrar = Registrar()
    monkeypatch.setattr(sys, "argv", [PROG])
    registrar.command(name="ping", help="探测")(lambda _ns: int(ExitCode.OK))
    assert [c.name for c in registrar.commands] == ["ping"]
    assert main(["ping"], registrar=registrar) == int(ExitCode.OK)


def test_configure_adds_subcommand_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    registrar = Registrar()

    def echo(ns) -> int:  # type: ignore[no-untyped-def]
        print(ns.msg)
        return int(ExitCode.OK)

    def configure(subparser) -> None:  # type: ignore[no-untyped-def]
        subparser.add_argument("--msg", required=True)

    registrar.register(
        Command(name="echo", help="回显", handler=echo, configure=configure)
    )
    assert main(["echo", "--msg", "你好"], registrar=registrar) == int(ExitCode.OK)
    assert "你好" in capsys.readouterr().out


def test_duplicate_registration_conflict() -> None:
    registrar = Registrar()

    def handler(_ns: object) -> int:
        return int(ExitCode.OK)

    registrar.register(Command(name="dup", help="x", handler=handler))
    with pytest.raises(DuplicateCommandError):
        registrar.register(Command(name="dup", help="y", handler=handler))


def test_command_field_validation() -> None:
    def handler(_ns: object) -> int:
        return int(ExitCode.OK)

    with pytest.raises(ValueError):
        Command(name="bad name", help="x", handler=handler)  # 空白
    with pytest.raises(ValueError):
        Command(name="", help="x", handler=handler)
    with pytest.raises(TypeError):
        Command(name="x", help="x", handler="not-callable")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 受控 / 未知异常安全映射
# --------------------------------------------------------------------------- #
def _registrar_with(handler) -> Registrar:  # type: ignore[no-untyped-def]
    registrar = Registrar()
    registrar.register(Command(name="run", help="执行", handler=handler))
    return registrar


def test_configuration_error_maps_to_exit_3(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(_ns: object) -> int:
        raise ConfigurationError("配置错误：数据根未正确解析。")

    registrar = _registrar_with(boom)
    assert main(["run"], registrar=registrar) == int(ExitCode.CONFIGURATION)  # 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "配置错误：数据根未正确解析。" in captured.err
    assert "Traceback" not in captured.err


def test_business_error_maps_to_exit_1(capsys: pytest.CaptureFixture[str]) -> None:
    def boom(_ns: object) -> int:
        raise NotFoundError("记录不存在。")

    registrar = _registrar_with(boom)
    assert main(["run"], registrar=registrar) == int(ExitCode.ERROR)  # 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "记录不存在。" in captured.err
    assert "NotFoundError" not in captured.err
    assert "Traceback" not in captured.err


def test_unknown_exception_safe_surface(capsys: pytest.CaptureFixture[str]) -> None:
    def boom(_ns: object) -> int:
        raise RuntimeError("秘密 /tmp/secret/泄漏内容")

    registrar = _registrar_with(boom)
    assert main(["run"], registrar=registrar) == int(ExitCode.ERROR)  # 1
    captured = capsys.readouterr()
    assert captured.out == ""
    # 不得泄漏消息、路径、异常名或 traceback。
    assert "秘密" not in captured.err
    assert "/tmp" not in captured.err
    assert "RuntimeError" not in captured.err
    assert "Traceback" not in captured.err
    # 只出现固定安全文案。
    assert "发生未预期的内部错误。" in captured.err


def test_keyboard_interrupt_maps_to_130() -> None:
    def boom(_ns: object) -> int:
        raise KeyboardInterrupt

    registrar = _registrar_with(boom)
    assert main(["run"], registrar=registrar) == int(ExitCode.SIGINT)  # 130


# --------------------------------------------------------------------------- #
# 注入 dispatch 的单元测试路径
# --------------------------------------------------------------------------- #
def test_injected_dispatch_success(capsys: pytest.CaptureFixture[str]) -> None:
    def dispatch(_ns: object) -> int:
        print("dispatched")
        return int(ExitCode.OK)

    assert main([], dispatch=dispatch) == int(ExitCode.OK)
    assert "dispatched" in capsys.readouterr().out


def test_injected_dispatch_config_error(capsys: pytest.CaptureFixture[str]) -> None:
    def dispatch(_ns: object) -> int:
        raise ConfigurationError("配置错误。")

    assert main([], dispatch=dispatch) == int(ExitCode.CONFIGURATION)  # 3
    captured = capsys.readouterr()
    assert "配置错误。" in captured.err


def test_injected_dispatch_unknown_exception(capsys: pytest.CaptureFixture[str]) -> None:
    def dispatch(_ns: object) -> int:
        raise ValueError("内部值 123")

    assert main([], dispatch=dispatch) == int(ExitCode.ERROR)  # 1
    captured = capsys.readouterr()
    assert "123" not in captured.err
    assert "发生未预期的内部错误。" in captured.err
