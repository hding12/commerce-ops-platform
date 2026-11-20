"""S7-01A7 ``commerce-ops deploy`` 生命周期命令定向测试（test_cli_deploy）。

覆盖（对应任务验收标准）：

- 冻结八类生命周期动词 + ``--dry-run``；系统动作仅经无 shell 的注入 runner；
  生产路径（无前缀）root 门禁 fail-closed；测试前缀只落在临时根；
- install：账号/目录/权限、release 原子安装、env 落盘、数据根初始化、候选配置；
  幂等 no-op、env 冲突/缺 token 拒绝；
- apply：preflight 先行、users gate、原子落盘 + daemon-reload/enable/start/postflight、
  首次未运行服务走 start、相同内容 no-op、配置漂移检测、失败回滚（文件与单元状态）；
- update：release 原子替换 + env token 改写 + 状态回滚指针；失败回滚后重新 update 可修复；
  no-op（同 release 同 token）；
- uninstall：只移除程序与受管配置；**保留** data/secrets/backups；dry-run 零副作用；
- restart/logs/status/doctor：只读/系统动作语义、降级退出码；
- S7-01ag：可迁移 release 预检——位置无关 wrapper / venv python / share/deploy /
  最小 .git/HEAD / commerce-ops/uv.lock 在任何复制/系统动作前受控要求；旧式绝对
  shebang 与缺基线伪 release 在 install/update（含 dry-run）受控拒绝；install 把
  基线随 release 复制；doctor 报告 release_layout；既有回滚/no-op 不回归；
- 80/443 与非 loopback upstream 持续 fail-closed（install/apply 拒绝）；
- CLI 接线：经 Registrar/main 的嵌套动词解析、未知动词退出 2、无 root 生产写拒绝。

只使用 ``tmp_path`` 合成资产/env/假 caddy/记录型 runner；不调用真实 systemctl、
caddy、useradd、journalctl；不触碰任何正式运行态、secrets、日志、媒体或业务数据。
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidStateError,
)
from commerce_ops.cli import deploy as m
from commerce_ops.cli import deploy_assets as da
from commerce_ops.cli.main import Registrar, main

RELEASE_ID = "rel-v1"
APP_VERSION = "0.1.0"
CADDY_TEMPLATE = (
    "# Commerce Ops Platform Caddy 主配置模板（测试合成资产；禁用面字面量缺省）。\n"
    "__CADDY_PUBLIC_ADDR__ {\n"
    "\t@derived {\n"
    "\t\tmethod GET HEAD\n"
    "\t\tpath_regexp derived ^/public/channel-media/dmr-[0-9a-f]{24}/[0-9a-f]{64}\\.jpg$\n"
    "\t}\n"
    "\thandle @derived {\n"
    "\t\treverse_proxy __CADDY_UPSTREAM__ {\n"
    "\t\t\theader_up -X-Authenticated-User\n"
    "\t\t\theader_up -X-Commerce-Machine-Transport\n"
    "\t\t}\n"
    "\t}\n"
    "\t@machine path /machine /machine/*\n"
    "\thandle @machine {\n"
    "\t\trespond 404\n"
    "\t}\n"
    "\thandle {\n"
    "\t\tbasic_auth {\n"
    "\t\t\timport __CADDY_USERS_FILE__\n"
    "\t\t}\n"
    "\t\treverse_proxy __CADDY_UPSTREAM__ {\n"
    "\t\t\theader_up X-Authenticated-User {http.auth.user.id}\n"
    "\t\t\theader_up -X-Commerce-Machine-Transport\n"
    "\t\t}\n"
    "\t}\n"
    "}\n"
    "http://127.0.0.1:8081 {\n"
    "\tbind 127.0.0.1\n"
    "\t@machine path /machine/v1/*\n"
    "\thandle @machine {\n"
    "\t\treverse_proxy __CADDY_UPSTREAM__ {\n"
    "\t\t\theader_up Host machine.internal\n"
    "\t\t\theader_up -X-Authenticated-User\n"
    "\t\t\theader_up X-Commerce-Machine-Transport loopback-proxy-v1\n"
    "\t\t}\n"
    "\t}\n"
    "\thandle {\n"
    "\t\trespond 404\n"
    "\t}\n"
    "}\n"
)

WEB_UNIT = (
    "[Unit]\n"
    "Description=Commerce Ops Platform Web (FastAPI, loopback only)\n"
    "After=network.target\n"
    "\n"
    "[Service]\n"
    "Type=simple\n"
    "User=commerce-ops\n"
    "Group=commerce-ops\n"
    "EnvironmentFile=__ENV_FILE__\n"
    "ExecStart=__CLI_BIN__ web serve\n"
    "Restart=on-failure\n"
    "RestartSec=3\n"
    "KillSignal=SIGTERM\n"
    "TimeoutStopSec=30\n"
    "NoNewPrivileges=true\n"
    "ProtectHome=true\n"
    "PrivateTmp=true\n"
    "ProtectSystem=full\n"
    "ReadWritePaths=__DATA_ROOT__\n"
    "CapabilityBoundingSet=\n"
    "\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)
WORKER_UNIT = WEB_UNIT.replace("web serve", "worker run")
CADDY_UNIT = (
    "[Unit]\n"
    "Description=Commerce Ops Platform Caddy (HTTP reverse proxy + basic auth)\n"
    "After=network.target\n"
    "\n"
    "[Service]\n"
    "Type=simple\n"
    "User=commerce-ops\n"
    "Group=commerce-ops\n"
    "EnvironmentFile=__ENV_FILE__\n"
    "ExecStart=__CADDY_BIN__ run --config __CADDY_CONFIG__\n"
    "Restart=on-failure\n"
    "RestartSec=3\n"
    "KillSignal=SIGTERM\n"
    "TimeoutStopSec=30\n"
    "NoNewPrivileges=true\n"
    "ProtectHome=true\n"
    "PrivateTmp=true\n"
    "ProtectSystem=full\n"
    "ReadOnlyPaths=__CADDY_CONFIG__\n"
    "CapabilityBoundingSet=\n"
    "\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)
ENV_TEMPLATE = (
    "COMMERCE_OPS_DATA_ROOT=" + da.DEFAULT_DATA_ROOT + "\n"
    "COMMERCE_OPS_SECRETS_ROOT=" + da.DEFAULT_SECRETS_ROOT + "\n"
    "COMMERCE_OPS_CADDY_USERS_FILE=" + da.DEFAULT_CADDY_USERS_FILE + "\n"
    "WEB_BIND=" + da.DEFAULT_WEB_BIND + "\n"
    "WEB_ALLOWED_HOSTS=\n"
    "CADDY_PUBLIC_ADDR=" + da.DEFAULT_CADDY_PUBLIC_ADDR + "\n"
    "CADDY_UPSTREAM=" + da.DEFAULT_CADDY_UPSTREAM + "\n"
    "CADDY_BIN=" + da.DEFAULT_CADDY_BIN + "\n"
    "RELEASE_ID=__RELEASE_ID__\n"
    "APP_VERSION=__APP_VERSION__\n"
)
WEB_NAME = "commerce-ops-web.service"
WORKER_NAME = "commerce-ops-worker.service"
CADDY_NAME = "commerce-ops-caddy.service"
UNIT_NAMES = (WEB_NAME, WORKER_NAME, CADDY_NAME)

_SYS_ACTIONS = (
    "daemon_reload",
    "enable_unit",
    "start_unit",
    "stop_unit",
    "disable_unit",
    "restart_unit",
)


# ---------------------------------------------------------------------------
# 记录型 runner（无任何真实系统副作用）
# ---------------------------------------------------------------------------


class FakeRunner:
    """deploy 引擎测试替身：记录调用、维护假单元状态、可注入失败/冒烟模式。"""

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.accounts: set[str] = set()
        self.exists: set[str] = set()
        self.enabled: set[str] = set()
        self.active: set[str] = set()
        self.fail_on: dict[str, object] = {}
        # 冒烟失败模式：start 成功后仍不 active（postflight 冒烟失败路径）
        self.silent_start = False
        self.log_lines = ["fixture-log-line-1", "fixture-log-line-2"]

    # ---- 记录 ----
    def _record(self, name: str, *args: object) -> None:
        self.calls.append((name,) + args)

    def sys_calls(self, since: int = 0) -> list[tuple[object, ...]]:
        return [c for c in self.calls[since:] if c[0] in _SYS_ACTIONS]

    def _inject(self, name: str, *args: object) -> None:
        rule = self.fail_on.get(name)
        if rule is None:
            return
        if rule is True or args in rule:
            raise InvalidStateError("injected system failure", details={"reason": "injected"})

    # ---- 账号 / 所有权 ----
    def user_exists(self, user: str) -> bool:
        return user in self.accounts

    def create_service_account(self, user: str, group: str) -> None:
        self._record("create_service_account", user)
        self.accounts.add(user)

    def apply_ownership(self, path: str, *, owner: str, group: str, mode: int) -> None:
        self._record("apply_ownership", owner, group, mode)

    def chown_tree(self, path: str, *, owner: str, group: str) -> None:
        self._record("chown_tree", owner)

    # ---- systemd 只读 ----
    def unit_exists(self, name: str) -> bool:
        return name in self.exists

    def unit_enabled(self, name: str) -> bool:
        return name in self.enabled

    def unit_active(self, name: str) -> bool:
        return name in self.active

    # ---- systemd 动作 ----
    def daemon_reload(self) -> None:
        self._record("daemon_reload")
        self._inject("daemon_reload")

    def enable_unit(self, name: str) -> None:
        self._record("enable_unit", name)
        self._inject("enable_unit", name)
        self.exists.add(name)
        self.enabled.add(name)

    def start_unit(self, name: str) -> None:
        self._record("start_unit", name)
        self._inject("start_unit", name)
        self.exists.add(name)
        if not self.silent_start:
            self.active.add(name)

    def stop_unit(self, name: str) -> None:
        self._record("stop_unit", name)
        self._inject("stop_unit", name)
        self.active.discard(name)

    def disable_unit(self, name: str) -> None:
        self._record("disable_unit", name)
        self._inject("disable_unit", name)
        self.enabled.discard(name)

    def restart_unit(self, name: str) -> None:
        self._record("restart_unit", name)
        self._inject("restart_unit", name)
        self.exists.add(name)
        self.active.add(name)

    # ---- caddy / 日志 ----
    def caddy_validate(self, caddy_bin: str, config_path: str) -> None:
        self._record("caddy_validate")
        self._inject("caddy_validate")

    def read_logs(self, unit_name: str, *, tail: int, follow: bool) -> Iterable[str]:
        self._record("read_logs", unit_name, tail, follow)
        return iter(self.log_lines)


# ---------------------------------------------------------------------------
# 合成 release / env fixture（只写 tmp；不读取仓库 deploy 资产）
# ---------------------------------------------------------------------------


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def build_release(
    base: Path,
    *,
    marker: str = "v1",
    caddy_template: str = CADDY_TEMPLATE,
) -> Path:
    """合成一个可迁移 release 目录（S7-01ag：venv CLI + venv python +
    share/deploy 必需资产 + 最小 .git/HEAD + commerce-ops/uv.lock）。"""
    release = base / "release"
    venv_bin = release / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    cli = venv_bin / "commerce-ops"
    cli.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    # S7-01ag：venv python 与最小可迁移基线（wrapper 位置无关 + 基线可复算）
    py = venv_bin / "python"
    py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py.chmod(0o755)
    (release / ".git").mkdir(parents=True)
    (release / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
    (release / "commerce-ops").mkdir(parents=True)
    (release / "commerce-ops" / "uv.lock").write_text(
        f"# fixture uv.lock ({marker})\n", encoding="utf-8"
    )
    share = release / "share" / "deploy"
    (share / "env").mkdir(parents=True)
    (share / "units").mkdir(parents=True)
    (share / "caddy").mkdir(parents=True)
    (share / "install.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (share / "README.md").write_text("# fixture deploy assets\n", encoding="utf-8")
    (share / "env" / "commerce-ops.env.template").write_text(ENV_TEMPLATE, encoding="utf-8")
    (share / "units" / "commerce-ops-web.service").write_text(WEB_UNIT, encoding="utf-8")
    (share / "units" / "commerce-ops-worker.service").write_text(WORKER_UNIT, encoding="utf-8")
    (share / "units" / "commerce-ops-caddy.service").write_text(CADDY_UNIT, encoding="utf-8")
    (share / "caddy" / "Caddyfile.template").write_text(
        f"# {marker} marker line\n" + caddy_template, encoding="utf-8"
    )
    return release


def write_env_file(
    path: Path,
    *,
    fake_caddy: Path,
    release_id: str = RELEASE_ID,
    app_version: str = APP_VERSION,
    public_addr: str = ":8080",
    upstream: str = "127.0.0.1:8000",
    allowed_hosts: str = "",
) -> None:
    """写完整 env 文件（默认值 + 假 caddy 路径；键序与冻结键集一致）。"""
    pairs = (
        ("COMMERCE_OPS_DATA_ROOT", da.DEFAULT_DATA_ROOT),
        ("COMMERCE_OPS_SECRETS_ROOT", da.DEFAULT_SECRETS_ROOT),
        ("COMMERCE_OPS_CADDY_USERS_FILE", da.DEFAULT_CADDY_USERS_FILE),
        ("WEB_BIND", da.DEFAULT_WEB_BIND),
        ("WEB_ALLOWED_HOSTS", allowed_hosts),
        ("CADDY_PUBLIC_ADDR", public_addr),
        ("CADDY_UPSTREAM", upstream),
        ("CADDY_BIN", str(fake_caddy)),
        ("RELEASE_ID", release_id),
        ("APP_VERSION", app_version),
    )
    path.write_text("".join(f"{k}={v}\n" for k, v in pairs), encoding="utf-8")


@pytest.fixture()
def fake_caddy(tmp_path: Path) -> Path:
    binary = _real(tmp_path) / "fake-caddy-bin"
    binary.write_bytes(b"#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    return binary


@pytest.fixture()
def release1(tmp_path: Path) -> Path:
    return build_release(_real(tmp_path) / "src1", marker="v1")


@pytest.fixture()
def release2(tmp_path: Path) -> Path:
    return build_release(_real(tmp_path) / "src2", marker="v2")


def make_env(
    tmp_path: Path, fake_caddy: Path, *, name: str = "env-file"
) -> tuple[Path, da.DeployRoots, FakeRunner]:
    """标准测试环境：临时前缀 roots + runner + env 文件路径。"""
    rt = _real(tmp_path)
    roots = da.DeployRoots.from_prefix(str(rt / "prefix"))
    env_file = rt / name
    write_env_file(env_file, fake_caddy=fake_caddy)
    return env_file, roots, FakeRunner()


def run(ctx: m.DeployContext, verb: str, **kwargs: object) -> int:
    """按动词调用引擎函数（捕获 StringIO 输出）。"""
    if verb == "install":
        return m.cmd_install(ctx, release_dir=kwargs.get("release_dir"), env_file=kwargs.get("env_file"), release_id=kwargs.get("release_id"), app_version=kwargs.get("app_version"), dry_run=bool(kwargs.get("dry_run", False)))  # type: ignore[arg-type]
    if verb == "apply":
        return m.cmd_apply(ctx, dry_run=bool(kwargs.get("dry_run", False)))
    if verb == "update":
        return m.cmd_update(ctx, release_dir=kwargs.get("release_dir"), release_id=kwargs.get("release_id"), app_version=kwargs.get("app_version"), dry_run=bool(kwargs.get("dry_run", False)))  # type: ignore[arg-type]
    if verb == "uninstall":
        return m.cmd_uninstall(ctx, dry_run=bool(kwargs.get("dry_run", False)))
    if verb == "restart":
        return m.cmd_restart(ctx, dry_run=bool(kwargs.get("dry_run", False)))
    if verb == "status":
        return m.cmd_status(ctx)
    if verb == "doctor":
        return m.cmd_doctor(ctx)
    if verb == "logs":
        return m.cmd_logs(ctx, role=str(kwargs.get("role", "web")), tail=int(kwargs.get("tail", 100)), follow=bool(kwargs.get("follow", False)))
    raise AssertionError(verb)


def installed_ctx(
    tmp_path: Path,
    fake_caddy: Path,
    *,
    runner: FakeRunner | None = None,
    release: Path | None = None,
    env_file: Path | None = None,
    release_id: str | None = None,
    app_version: str | None = None,
    dry_run: bool = False,
) -> tuple[m.DeployContext, da.DeployRoots, Path, Path]:
    """安装一个 release 并返回 (ctx, roots, config_root, release_root)。"""
    env_path, roots, default_runner = make_env(tmp_path, fake_caddy)
    runner = runner if runner is not None else default_runner
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    src = release if release is not None else build_release(_real(tmp_path) / "install-src")
    rc = run(
        ctx,
        "install",
        release_dir=str(src),
        env_file=str(env_file if env_file is not None else env_path),
        release_id=release_id,
        app_version=app_version,
        dry_run=dry_run,
    )
    assert rc == 0, ctx.out.getvalue()
    return ctx, roots, Path(roots.config_root), Path(roots.release_root)


def add_users_file(config_root: Path) -> Path:
    users = config_root / "caddy" / "users.caddy"
    users.parent.mkdir(parents=True, exist_ok=True)
    users.write_text(
        "admin $2y$05$synthetichashnotasecret0123456789abcdef012345\n", encoding="utf-8"
    )
    return users


def applied_ctx(
    tmp_path: Path,
    fake_caddy: Path,
    *,
    runner: FakeRunner | None = None,
) -> tuple[m.DeployContext, da.DeployRoots, Path, Path]:
    """install + users + apply 的标准环境。"""
    ctx, roots, config_root, release_root = installed_ctx(tmp_path, fake_caddy, runner=runner)
    add_users_file(config_root)
    rc = run(ctx, "apply", dry_run=False)
    assert rc == 0, ctx.out.getvalue()
    return ctx, roots, config_root, release_root


def state_of(config_root: Path) -> m.DeployedState:
    return m.DeployedState.from_file(str(config_root / "deployed-version.json"))


def assert_config_error(exc: CommerceOpsError, reason: str) -> None:
    assert isinstance(exc, ConfigurationError)
    assert exc.public_code == "configuration_error"
    assert exc.details["reason"] == reason
    assert "\n" not in exc.message


# ---------------------------------------------------------------------------
# A. 冻结动词面 / 导入零副作用 / CLI 接线
# ---------------------------------------------------------------------------


def test_lifecycle_verbs_frozen() -> None:
    assert m.LIFECYCLE_VERBS == (
        "install",
        "apply",
        "status",
        "restart",
        "logs",
        "update",
        "doctor",
        "uninstall",
    )
    assert m.ROLE_ORDER == ("web", "worker", "caddy")
    assert [m.unit_file_name(r) for r in m.ROLE_ORDER] == list(UNIT_NAMES)


def test_import_deploy_zero_side_effect() -> None:
    """子进程导入 deploy 模块不改环境、不加第三方模块、不依赖数据根。"""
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
        "module = importlib.import_module('commerce_ops.cli.deploy')\n"
        "assert env_before == dict(os.environ), 'env changed on import'\n"
        "assert third() == third_before, 'unexpected third-party import'\n"
        "assert module.LIFECYCLE_VERBS\n"
        "print('OK')\n"
    )
    env = dict(os.environ)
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


def test_deploy_help_and_unknown_verb_exit_codes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    registrar = Registrar()
    m.register_deploy(registrar, runner=FakeRunner())
    assert [c.name for c in registrar.commands] == ["deploy"]
    assert main(["deploy", "--help"], registrar=registrar) == 0
    help_text = capsys.readouterr().out
    assert "install" in help_text and "uninstall" in help_text
    # 未知动词 → argparse 用法错误退出 2
    assert main(["deploy", "bogus"], registrar=registrar) == 2
    capsys.readouterr()
    # 无动词 → 给出指引并退出 2
    assert main(["deploy"], registrar=registrar) == 2
    out = capsys.readouterr().out
    assert "install" in out


# ---------------------------------------------------------------------------
# B. dry-run：零写入、零系统动作、不要求 root
# ---------------------------------------------------------------------------


def test_install_dry_run_is_read_only(tmp_path: Path, fake_caddy: Path, release1: Path) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), env_file=str(env_file), dry_run=True)
    assert rc == 0
    assert "dry-run" in ctx.out.getvalue()
    assert runner.calls == []
    # 前缀下不得创建任何目录/文件
    assert not Path(roots.config_root).exists()
    assert not Path(roots.release_root).exists()
    assert not Path(roots.data_root).exists()
    assert not Path(roots.secrets_root).exists()


def test_mutating_verbs_dry_run_no_system_actions(
    tmp_path: Path, fake_caddy: Path, release1: Path, release2: Path
) -> None:
    ctx, roots, config_root, _release_root = installed_ctx(tmp_path, fake_caddy)
    add_users_file(config_root)
    calls_before = runner_calls(ctx)
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())
    # apply / update / uninstall / restart dry-run：无系统动作、无文件变化
    assert run(ctx2, "apply", dry_run=True) == 0
    assert run(ctx2, "update", release_dir=str(release2), release_id="rel-v2", dry_run=True) == 0
    assert run(ctx2, "uninstall", dry_run=True) == 0
    assert ctx2.runner.sys_calls(calls_before) == []  # type: ignore[attr-defined]
    assert (config_root / "deployed-version.json").exists()
    assert Path(roots.release_root).exists()


def runner_calls(ctx: m.DeployContext) -> int:
    return len(ctx.runner.calls)  # type: ignore[attr-defined]


def test_dry_run_via_main_and_prefix_env_var(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_caddy: Path,
    release1: Path,
) -> None:
    """CLI 级：COMMERCE_OPS_DEPLOY_PREFIX 前缀注入；dry-run 零副作用。"""
    rt = _real(tmp_path)
    prefix = rt / "prefix"
    monkeypatch.setenv(m.ENV_PREFIX, str(prefix))
    env_file = rt / "env-file"
    write_env_file(env_file, fake_caddy=fake_caddy)
    registrar = Registrar()
    m.register_deploy(registrar, runner=FakeRunner())
    rc = main(
        ["deploy", "install", "--release-dir", str(release1), "--env-file", str(env_file), "--dry-run"],
        registrar=registrar,
    )
    assert rc == 0
    assert not Path(prefix).exists()


# ---------------------------------------------------------------------------
# C. install
# ---------------------------------------------------------------------------


def test_install_lands_full_layout(tmp_path: Path, fake_caddy: Path, release1: Path) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
    assert rc == 0
    config_root = Path(roots.config_root)
    release_root = Path(roots.release_root)

    # release 原子安装（含 venv CLI 与随包资产）
    cli = release_root / "venv" / "bin" / "commerce-ops"
    assert cli.exists() and os.access(cli, os.X_OK)
    store = release_root / "share" / "deploy"
    template = (store / "caddy" / "Caddyfile.template").read_text(encoding="utf-8")
    assert "# v1 marker line" in template
    assert (store / "env" / "commerce-ops.env.template").is_file()

    # env 落盘 = --env-file 内容；候选配置渲染并落盘
    assert (config_root / "commerce-ops.env").exists()
    cfg, _mapping = m.parse_env_config((config_root / "commerce-ops.env").read_text(encoding="utf-8"), roots)
    assert cfg.release_id == RELEASE_ID
    caddy_text = (config_root / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert cfg.caddy_users_file in caddy_text  # import 指向 remap 后实际路径
    assert "# v1 marker line" in caddy_text
    for name in UNIT_NAMES:
        assert (config_root / "units" / name).is_file()
    # systemd 集成目录：install 不写（候选阶段）
    systemd_dir = Path(ctx.systemd_unit_dir)
    assert not (systemd_dir / WEB_NAME).exists()

    # 数据根初始化（空根建库）+ 专用账号/权限动作 + secrets 空容器
    db_dir = Path(roots.data_root) / "db"
    assert db_dir.is_dir() and any(db_dir.iterdir())
    assert "create_service_account" in [c[0] for c in runner.calls]
    assert ("chown_tree", "commerce-ops") in runner.calls
    assert Path(roots.secrets_root).is_dir()
    # S7-01l：secrets 容器 0750（root 管理写、组只读遍历），并记录矩阵落位
    secrets_mode = os.stat(roots.secrets_root).st_mode & 0o777
    assert secrets_mode == 0o750
    assert ("apply_ownership", "root", "commerce-ops", 0o750) in runner.calls
    # 候选阶段不得 enable/start/reload
    assert runner.sys_calls() == []

    state = state_of(config_root)
    assert state.status == "installed"
    assert state.release_id == RELEASE_ID
    assert state.app_version == APP_VERSION
    assert state.applied_at is None
    assert not state.pending_reload
    assert set(state.asset_hashes) == set(da.REQUIRED_ASSETS)
    assert set(state.config_hashes) == {"env", "caddy", "unit.web", "unit.worker", "unit.caddy"}
    assert "安装（候选配置已落盘" in ctx.out.getvalue() or "install：完成" in ctx.out.getvalue()


def test_install_noop_second_run(tmp_path: Path, fake_caddy: Path, release1: Path) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy, release=release1)
    env_file = _real(tmp_path) / "env-file"
    write_env_file(env_file, fake_caddy=fake_caddy)
    env_bytes_before = (config_root / "commerce-ops.env").read_bytes()
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "install", release_dir=str(release1), env_file=str(env_file))
    assert rc == 0
    assert "no-op" in ctx2.out.getvalue()
    assert ctx2.runner.calls[calls_before:] == []  # type: ignore[attr-defined]
    assert (config_root / "commerce-ops.env").read_bytes() == env_bytes_before
    # 无 staging 残留
    assert not list(Path(roots.release_root).parent.glob("commerce-ops.staging-*"))


def test_install_requires_env_source(tmp_path: Path, fake_caddy: Path, release1: Path) -> None:
    _, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(release1))  # 无 env-file、无 token
    assert err.value.details["reason"] == m.REASON_RELEASE_TOKENS_REQUIRED
    assert not Path(roots.config_root).exists()


def test_install_env_conflict_when_env_exists(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    _, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    env_file = _real(tmp_path) / "env-file"
    write_env_file(env_file, fake_caddy=fake_caddy)
    assert run(ctx, "install", release_dir=str(release1), env_file=str(env_file)) == 0
    other = _real(tmp_path) / "other-env"
    write_env_file(other, fake_caddy=fake_caddy, release_id="rel-other")
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(release1), env_file=str(other))
    assert err.value.details["reason"] == m.REASON_ENV_CONFLICT


def test_install_renders_template_default_when_tokens_given(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    """无 --env-file 时用模板 + --release-id/--app-version 渲染 env。"""
    _, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), release_id="rel-tpl", app_version="9.9.9")
    assert rc == 0
    config_root = Path(roots.config_root)
    state = state_of(config_root)
    assert state.release_id == "rel-tpl" and state.app_version == "9.9.9"
    env_text = (config_root / "commerce-ops.env").read_text(encoding="utf-8")
    assert "RELEASE_ID=rel-tpl" in env_text


# ---------------------------------------------------------------------------
# CSRF secret 幂等原子 ensure（S7-01v；install/apply 写路径内）
# ---------------------------------------------------------------------------


def _csrf_file(roots: da.DeployRoots) -> Path:
    return Path(roots.secrets_root) / "web" / "csrf.secret"


def _stat_mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


def test_install_creates_csrf_secret_managed_file(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
    assert rc == 0
    csrf = _csrf_file(roots)
    assert csrf.is_file() and not csrf.is_symlink()
    assert _stat_mode(csrf) == 0o640  # root 语义在 runner；本地测试只验证模式落位
    assert _stat_mode(csrf.parent) == 0o750
    assert csrf.stat().st_size == da.CSRF_SECRET_GENERATED_BYTES  # 高熵长度
    # 归属动作已委托 runner（root:commerce-ops 0640 / 0750）
    assert ("apply_ownership", "root", "commerce-ops", 0o640) in runner.calls
    assert ("apply_ownership", "root", "commerce-ops", 0o750) in runner.calls
    # 输出/实现不回显文件路径或内容
    out = ctx.out.getvalue()
    assert "csrf.secret" not in out and str(csrf) not in out


def test_install_creates_service_account_before_first_group_chown(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    """反例（S7-01v 返修）：首次全新安装时专用账号/组必须先于任何
    ``apply_ownership(group=commerce-ops)`` 创建，否则 root 下 chgrp 会因组不存在
    失败。FakeRunner 记录调用顺序：create_service_account 必须位于首次组归属之前。"""
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
    assert rc == 0
    calls = list(runner.calls)
    account_index = calls.index(("create_service_account", "commerce-ops"))
    first_group_ownership = next(
        i
        for i, c in enumerate(calls)
        if c[0] == "apply_ownership" and len(c) >= 3 and c[2] == "commerce-ops"
    )
    assert account_index < first_group_ownership
    # 账号创建在 csrf ensure 的 chown 之前，且 ensure 只发生在写阶段（非 dry-run）
    csrf = _csrf_file(roots)
    assert csrf.is_file() and _stat_mode(csrf) == 0o640


def test_install_noop_does_not_touch_existing_csrf(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    ctx, roots, _cfg, _rel = installed_ctx(tmp_path, fake_caddy, release=release1)
    csrf = _csrf_file(roots)
    before = csrf.read_bytes()
    env_file = _real(tmp_path) / "env-file"
    write_env_file(env_file, fake_caddy=fake_caddy)
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "install", release_dir=str(release1), env_file=str(env_file))
    assert rc == 0 and "no-op" in ctx2.out.getvalue()
    assert ctx2.runner.calls[calls_before:] == []  # type: ignore[attr-defined]
    assert csrf.read_bytes() == before  # 绝不轮换/重写


def test_apply_preserves_existing_safe_csrf_no_rotate(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    before = csrf.read_bytes()
    add_users_file(config_root)
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "apply")
    assert rc == 0
    assert csrf.read_bytes() == before  # 已存在且安全 → 绝不轮换


def test_apply_recreates_missing_csrf_secret(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    csrf.unlink()
    assert not csrf.exists()
    add_users_file(config_root)
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "apply")
    assert rc == 0
    assert csrf.is_file() and csrf.stat().st_size == da.CSRF_SECRET_GENERATED_BYTES
    assert _stat_mode(csrf) == 0o640


def _assert_csrf_unsafe_config_error(err: BaseException) -> None:
    assert isinstance(err, ConfigurationError)
    assert err.details["reason"] == da.REASON_CSRF_SECRET_UNSAFE
    assert "csrf.secret" not in err.message  # 不回显路径


def test_apply_fails_closed_on_weak_mode_csrf_without_repair(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    csrf.chmod(0o666)  # 弱权限（其它可读写）
    before = csrf.read_bytes()
    add_users_file(config_root)
    runner = ctx.runner  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "apply")
    _assert_csrf_unsafe_config_error(err.value)
    # fail-closed：不修复/不轮换、零系统动作、状态/配置未推进
    assert _stat_mode(csrf) == 0o666 and csrf.read_bytes() == before
    assert runner.sys_calls() == []
    assert state_of(config_root).status == "installed"


def test_apply_fails_closed_on_symlink_csrf(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    real = _real(tmp_path) / "outside-secret"
    real.write_bytes(b"x" * 64)
    real.chmod(0o600)
    csrf.unlink()
    csrf.symlink_to(real)
    add_users_file(config_root)
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "apply")
    _assert_csrf_unsafe_config_error(err.value)
    assert csrf.is_symlink()  # 未替换符号链接
    assert state_of(config_root).status == "installed"


def test_install_fails_closed_on_short_csrf_before_any_write(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    csrf.parent.mkdir(parents=True)
    csrf.write_bytes(b"short")
    csrf.chmod(0o600)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
    _assert_csrf_unsafe_config_error(err.value)
    assert csrf.read_bytes() == b"short"  # 绝不轮换/覆盖
    # fail-closed：账号创建先于 ensure（幂等且无害），但 secret 未写/未 chown，
    # env/状态/release 未落盘，零系统动作（测试自建 secrets 父目录除外）
    config_root = Path(roots.config_root)
    assert runner.calls == [("create_service_account", "commerce-ops")]
    assert not any(c[0] == "apply_ownership" for c in runner.calls)
    assert runner.sys_calls() == []
    assert not (config_root / "commerce-ops.env").exists()
    assert not (config_root / "deployed-version.json").exists()
    assert not Path(roots.release_root).exists()


def test_dry_run_install_never_creates_csrf(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), env_file=str(env_file), dry_run=True)
    assert rc == 0
    assert "CSRF secret" in ctx.out.getvalue()  # 计划可见
    assert not _csrf_file(roots).exists()
    assert not Path(roots.secrets_root).exists()


def test_install_rejects_invalid_allowed_hosts_env(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    write_env_file(env_file, fake_caddy=fake_caddy, allowed_hosts="http://example.com")
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
    assert err.value.details["reason"] == da.REASON_ALLOWED_HOST_INVALID
    assert not Path(roots.config_root).exists()
    assert runner.calls == []


# ---------------------------------------------------------------------------
# D. apply
# ---------------------------------------------------------------------------


def test_apply_first_run_starts_never_running_units(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    add_users_file(config_root)
    rc = run(ctx, "apply")
    assert rc == 0
    names = [c[1] for c in ctx.runner.calls if c[0] == "start_unit"]  # type: ignore[attr-defined]
    assert names == list(UNIT_NAMES)
    assert [c[1] for c in ctx.runner.calls if c[0] == "restart_unit"] == []  # type: ignore[attr-defined]
    # enable + start + postflight 顺序；集成单元副本就位
    sys_calls = [c[0] for c in ctx.runner.sys_calls()]  # type: ignore[attr-defined]
    assert sys_calls.index("daemon_reload") < sys_calls.index("enable_unit")
    for unit in UNIT_NAMES:
        assert (Path(ctx.systemd_unit_dir) / unit).is_file()
    state = state_of(config_root)
    assert state.status == "applied"
    assert state.applied_at is not None
    assert not state.pending_reload
    # 落盘前有自动备份
    backups = config_root / "backups"
    assert backups.is_dir() and any(backups.iterdir())


def test_apply_noop_when_identical_and_running(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = applied_ctx(tmp_path, fake_caddy)
    backups = config_root / "backups"
    backup_entries = sorted(p.name for p in backups.iterdir())
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "apply")
    assert rc == 0
    assert "no-op" in ctx2.out.getvalue()
    # 仅允许 CSRF ensure 的归属/权限矩阵校正（幂等 no-op 的既定例外）
    new_calls = ctx2.runner.calls[calls_before:]  # type: ignore[attr-defined]
    assert sorted(new_calls) == [
        ("apply_ownership", "root", "commerce-ops", 0o640),
        ("apply_ownership", "root", "commerce-ops", 0o750),
    ]
    assert ctx2.runner.sys_calls(calls_before) == []  # type: ignore[attr-defined]
    assert sorted(p.name for p in backups.iterdir()) == backup_entries


def test_apply_noop_recreates_missing_csrf_secret(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """已 applied/运行中安装丢失 csrf.secret：no-op apply 仍须重建（S7-01v 返修）。"""
    ctx, roots, config_root, _rel = applied_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    assert csrf.is_file()
    csrf.unlink()
    backups = config_root / "backups"
    backup_entries = sorted(p.name for p in backups.iterdir())
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    caddy_before = (config_root / "caddy" / "Caddyfile").read_bytes()
    state_before = state_of(config_root)
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "apply")
    assert rc == 0
    assert "no-op" in ctx2.out.getvalue()
    assert csrf.is_file() and not csrf.is_symlink()
    assert csrf.stat().st_size == da.CSRF_SECRET_GENERATED_BYTES
    assert _stat_mode(csrf) == 0o640
    # 无备份/系统动作/配置写入；仅 CSRF ensure 的归属校正
    new_calls = ctx2.runner.calls[calls_before:]  # type: ignore[attr-defined]
    assert all(c[0] == "apply_ownership" for c in new_calls)
    assert ctx2.runner.sys_calls(calls_before) == []  # type: ignore[attr-defined]
    assert sorted(p.name for p in backups.iterdir()) == backup_entries
    assert (config_root / "caddy" / "Caddyfile").read_bytes() == caddy_before
    assert state_of(config_root) == state_before


def test_apply_noop_unsafe_csrf_fails_closed_without_actions(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """已 applied/运行中安装的 csrf.secret 变弱权限：no-op apply 稳定 fail-closed，
    无备份/系统动作，不修复/不轮换（S7-01v 返修）。"""
    ctx, roots, config_root, _rel = applied_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    csrf.chmod(0o666)
    before = csrf.read_bytes()
    backups = config_root / "backups"
    backup_entries = sorted(p.name for p in backups.iterdir())
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "apply")
    _assert_csrf_unsafe_config_error(err.value)
    assert "no-op" not in ctx2.out.getvalue()  # ensure 失败先于 no-op 行
    assert _stat_mode(csrf) == 0o666 and csrf.read_bytes() == before  # 不修复/不轮换
    assert ctx2.runner.calls[calls_before:] == []  # type: ignore[attr-defined]
    assert ctx2.runner.sys_calls(calls_before) == []  # type: ignore[attr-defined]
    assert sorted(p.name for p in backups.iterdir()) == backup_entries
    assert state_of(config_root).status == "applied"  # 状态未推进/未回退


def test_apply_noop_safe_csrf_never_rotated(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """已 applied/运行中 + 安全 csrf.secret：内容绝不变更，无系统/备份动作
    （归属/权限矩阵校正可接受）。"""
    ctx, roots, config_root, _rel = applied_ctx(tmp_path, fake_caddy)
    csrf = _csrf_file(roots)
    before = csrf.read_bytes()
    backups = config_root / "backups"
    backup_entries = sorted(p.name for p in backups.iterdir())
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "apply")
    assert rc == 0
    assert "no-op" in ctx2.out.getvalue()
    assert csrf.read_bytes() == before  # 绝不轮换
    new_calls = ctx2.runner.calls[calls_before:]  # type: ignore[attr-defined]
    assert sorted(new_calls) == [
        ("apply_ownership", "root", "commerce-ops", 0o640),
        ("apply_ownership", "root", "commerce-ops", 0o750),
    ]
    assert ctx2.runner.sys_calls(calls_before) == []  # type: ignore[attr-defined]
    assert sorted(p.name for p in backups.iterdir()) == backup_entries
    assert state_of(config_root).status == "applied"


def test_apply_requires_enabled_user(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, _roots, _config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "apply")
    assert err.value.details["reason"] == m.REASON_USERS_MISSING


def test_apply_detects_drift_and_lands_config(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, roots, config_root, _rel = applied_ctx(tmp_path, fake_caddy)
    caddy = config_root / "caddy" / "Caddyfile"
    before = caddy.read_bytes()
    caddy.chmod(0o600)  # 模拟管理员本地改动（文件只读 0440）
    caddy.write_bytes(before + b"# local drift line\n")
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    calls_before = len(ctx2.runner.calls)  # type: ignore[attr-defined]
    rc = run(ctx2, "apply")
    assert rc == 0
    new_calls = ctx2.runner.calls[calls_before:]  # type: ignore[attr-defined]
    # 漂移 → candidate validate + 落盘 + 已运行单元 restart（而非 start）
    assert "caddy_validate" in [c[0] for c in new_calls]
    assert "restart_unit" in [c[0] for c in new_calls]
    assert caddy.read_bytes() == before  # 漂移已被规范渲染内容覆盖
    assert state_of(config_root).status == "applied"


def test_apply_failure_rolls_back_config_and_unit_state(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    add_users_file(config_root)
    caddy = config_root / "caddy" / "Caddyfile"
    tampered = caddy.read_bytes() + b"# operator local tweak\n"
    caddy.chmod(0o600)  # 模拟管理员本地改动
    caddy.write_bytes(tampered)
    state_before = state_of(config_root)
    runner = ctx.runner  # type: ignore[attr-defined]
    runner.fail_on = {"start_unit": {("commerce-ops-worker.service",)}}
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(InvalidStateError) as err:
        run(ctx2, "apply")
    assert err.value.details["reason"] == m.REASON_APPLY_FAILED
    assert "已回滚" in err.value.message
    # 文件恢复为动作前（含本地 tweak）快照；状态恢复 installed
    assert caddy.read_bytes() == tampered
    restored = state_of(config_root)
    assert restored.status == state_before.status
    assert restored.release_id == state_before.release_id
    # 回滚记录：曾启动/启用的单元被 stop+disable；未运行单元不得 restart
    all_names = [c[1] for c in runner.calls if c[0] in ("stop_unit", "disable_unit", "restart_unit") and isinstance(c[1], str)]
    for unit in UNIT_NAMES:
        assert ("stop_unit", unit) in runner.calls
        assert ("disable_unit", unit) in runner.calls
    assert "restart_unit" not in [c[0] for c in runner.calls]
    # 单元最终不运行、未启用
    assert all(not runner.unit_active(u) for u in UNIT_NAMES)
    assert all(not runner.unit_enabled(u) for u in UNIT_NAMES)


def test_apply_postflight_failure_rolls_back(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    add_users_file(config_root)
    runner = ctx.runner  # type: ignore[attr-defined]
    runner.silent_start = True  # start 成功但单元不 active → postflight 失败
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(InvalidStateError) as err:
        run(ctx2, "apply")
    assert err.value.details["reason"] == m.REASON_APPLY_FAILED
    assert err.value.details["cause_reason"] == m.REASON_POSTFLIGHT_FAILED
    assert "已回滚" in err.value.message
    restored = state_of(config_root)
    assert restored.status == "installed"  # 状态未推进为 applied
    assert "stop_unit" in [c[0] for c in runner.calls]


# ---------------------------------------------------------------------------
# E. update
# ---------------------------------------------------------------------------


def test_update_success_swaps_release_and_tokens(
    tmp_path: Path, fake_caddy: Path, release2: Path
) -> None:
    ctx, roots, config_root, release_root = applied_ctx(tmp_path, fake_caddy)
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "update", release_dir=str(release2), release_id="rel-v2", app_version="0.2.0")
    assert rc == 0
    state = state_of(config_root)
    assert state.release_id == "rel-v2"
    assert state.app_version == "0.2.0"
    assert state.status == "applied"
    assert state.updated_from == "rel-v1"
    env_text = (config_root / "commerce-ops.env").read_text(encoding="utf-8")
    assert "RELEASE_ID=rel-v2" in env_text and "APP_VERSION=0.2.0" in env_text
    store_template = (release_root / "share" / "deploy" / "caddy" / "Caddyfile.template").read_text(encoding="utf-8")
    assert "# v2 marker line" in store_template
    caddy_text = (config_root / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "# v2 marker line" in caddy_text
    # 已运行单元重启（enable+restart）
    sys_calls = [c[0] for c in ctx2.runner.calls[calls_before:]]  # type: ignore[attr-defined]
    assert "restart_unit" in sys_calls and "daemon_reload" in sys_calls
    # update 落盘后必须重新应用受管文件所有权，确保 commerce-ops Caddy 可读配置。
    assert ("apply_ownership", "root", "commerce-ops", 0o440) in ctx2.runner.calls[calls_before:]  # type: ignore[attr-defined]
    # 无 staging / previous 残留
    parent = Path(roots.release_root).parent
    assert not list(parent.glob("commerce-ops.staging-*"))
    assert not list(parent.glob("commerce-ops.previous-*"))


def test_update_preserves_channel_attribute_profile_in_env(
    tmp_path: Path, fake_caddy: Path, release2: Path
) -> None:
    """真实 update 序列化应保留显式渠道属性模型覆盖。"""
    ctx, roots, config_root, _release_root = applied_ctx(tmp_path, fake_caddy)
    env_path = config_root / "commerce-ops.env"
    env_path.write_text(
        env_path.read_text(encoding="utf-8")
        + "CHANNEL_ATTRIBUTE_AI_MODE=text_p2\n"
        + "CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna\n",
        encoding="utf-8",
    )
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]

    assert run(
        ctx2,
        "update",
        release_dir=str(release2),
        release_id="rel-v2",
        app_version="0.2.0",
    ) == 0

    env_text = env_path.read_text(encoding="utf-8")
    assert "CHANNEL_ATTRIBUTE_AI_MODE=text_p2\n" in env_text
    assert "CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna\n" in env_text


def test_update_noop_same_release(tmp_path: Path, fake_caddy: Path, release1: Path) -> None:
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy, release=release1)
    add_users_file(config_root)
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "update", release_dir=str(release1), release_id=RELEASE_ID, app_version=APP_VERSION)
    assert rc == 0
    assert "no-op" in ctx2.out.getvalue()
    assert ctx2.runner.calls[calls_before:] == []  # type: ignore[attr-defined]


def test_update_does_not_noop_when_release_baseline_changes(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    """wrapper/资产字节不变但源码基线变化时，必须切换并重启新 release。"""
    ctx, roots, _config_root, release_root = applied_ctx(tmp_path, fake_caddy,)
    incoming = _real(tmp_path) / "release-same-assets-new-baseline"
    shutil.copytree(release1, incoming)
    (incoming / ".git" / "HEAD").write_text("b" * 40 + "\n", encoding="utf-8")
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]

    rc = run(ctx2, "update", release_dir=str(incoming), release_id=RELEASE_ID, app_version=APP_VERSION)

    assert rc == 0
    assert "no-op" not in ctx2.out.getvalue()
    assert (release_root / ".git" / "HEAD").read_text(encoding="utf-8").strip() == "b" * 40
    sys_calls = [c[0] for c in ctx2.runner.calls[calls_before:]]  # type: ignore[attr-defined]
    assert "restart_unit" in sys_calls


def test_update_rolls_back_release_env_config_on_failure(
    tmp_path: Path, fake_caddy: Path, release2: Path
) -> None:
    ctx, roots, config_root, release_root = applied_ctx(tmp_path, fake_caddy)
    env_path = config_root / "commerce-ops.env"
    env_path.write_text(
        env_path.read_text(encoding="utf-8")
        + "CHANNEL_ATTRIBUTE_AI_MODE=text_p2\n"
        + "CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna\n",
        encoding="utf-8",
    )
    env_before = env_path.read_bytes()
    state_before = state_of(config_root)
    caddy_before = (config_root / "caddy" / "Caddyfile").read_bytes()
    runner = ctx.runner  # type: ignore[attr-defined]
    # 注入失败点：release 已换入、env 已改写之后的 caddy validate 阶段
    runner.fail_on = {"caddy_validate": True}
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(InvalidStateError) as err:
        run(ctx2, "update", release_dir=str(release2), release_id="rel-v2", app_version="0.2.0")
    assert err.value.details["reason"] == m.REASON_UPDATE_FAILED
    assert err.value.details["cause_reason"] == "injected"
    assert "已回滚" in err.value.message
    # release 换回 v1、env/state/caddy 恢复
    store_template = (release_root / "share" / "deploy" / "caddy" / "Caddyfile.template").read_text(encoding="utf-8")
    assert "# v1 marker line" in store_template
    assert env_path.read_bytes() == env_before
    assert (config_root / "caddy" / "Caddyfile").read_bytes() == caddy_before
    restored = state_of(config_root)
    assert (restored.release_id, restored.app_version) == (state_before.release_id, state_before.app_version)
    # 修复：去掉注入故障后可再次成功 update
    runner.fail_on = {}
    ctx3 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    rc = run(ctx3, "update", release_dir=str(release2), release_id="rel-v2", app_version="0.2.0")
    assert rc == 0
    assert state_of(config_root).release_id == "rel-v2"
    assert "# v2 marker line" in (release_root / "share" / "deploy" / "caddy" / "Caddyfile.template").read_text(encoding="utf-8")


def test_update_requires_installed_and_release_dir(
    tmp_path: Path, fake_caddy: Path, release2: Path
) -> None:
    _, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "update", release_dir=str(release2), release_id="rel-v2")
    assert err.value.details["reason"] == m.REASON_NOT_INSTALLED
    # 已安装但缺 --release-dir
    ctx2, _roots2, _cfg, _rel = installed_ctx(tmp_path, fake_caddy)
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "update", release_id="rel-v2")
    assert err.value.details["reason"] == m.REASON_RELEASE_MISSING


# ---------------------------------------------------------------------------
# F. 端口 / 回环持续 fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad", "expected_reason"),
    [
        ("public_addr", ":443", da.REASON_PORT_FORBIDDEN),
        ("public_addr", ":80", da.REASON_PORT_FORBIDDEN),
        ("upstream", "10.0.0.1:8000", da.REASON_NOT_LOOPBACK),
        ("upstream", "0.0.0.1:8000", da.REASON_NOT_LOOPBACK),
        ("upstream", "example.com:8000", da.REASON_NOT_LOOPBACK),
    ],
)
def test_install_rejects_forbidden_port_or_nonloopback(
    tmp_path: Path,
    fake_caddy: Path,
    release1: Path,
    field: str,
    bad: str,
    expected_reason: str,
) -> None:
    env_file, roots, runner = make_env(tmp_path, fake_caddy, name="bad-env")
    if field == "public_addr":
        write_env_file(env_file, fake_caddy=fake_caddy, public_addr=bad)
    else:
        write_env_file(env_file, fake_caddy=fake_caddy, upstream=bad)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
    assert err.value.details["reason"] == expected_reason
    assert not Path(roots.config_root).exists()
    assert not Path(roots.release_root).exists()
    assert runner.calls == []


def test_apply_rejects_env_drift_to_forbidden_port_or_nonloopback(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """把已部署 env 改成 80/443 或非回环后 apply 必须 fail-closed（不改落盘内容）。"""
    ctx, roots, config_root, _rel = installed_ctx(tmp_path, fake_caddy)
    add_users_file(config_root)
    caddy_path = config_root / "caddy" / "Caddyfile"
    caddy_before = caddy_path.read_bytes()
    env_path = config_root / "commerce-ops.env"
    cases = (
        ({"public_addr": ":443"}, da.REASON_PORT_FORBIDDEN),
        ({"upstream": "10.0.0.1:8000"}, da.REASON_NOT_LOOPBACK),
    )
    for overrides, expected in cases:
        write_env_file(env_path, fake_caddy=fake_caddy, **overrides)  # type: ignore[arg-type]
        ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
        with pytest.raises(ConfigurationError) as err:
            run(ctx2, "apply")
        assert err.value.details["reason"] == expected
        assert caddy_path.read_bytes() == caddy_before
        assert state_of(config_root).status == "installed"


# ---------------------------------------------------------------------------
# G. restart / logs / status / doctor
# ---------------------------------------------------------------------------


def test_restart_restarts_active_and_starts_inactive(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, _cfg, _rel = applied_ctx(tmp_path, fake_caddy)
    runner = ctx.runner  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    n0 = len(runner.calls)
    assert run(ctx2, "restart") == 0
    assert [c[1] for c in runner.calls[n0:] if c[0] == "restart_unit"] == list(UNIT_NAMES)
    # 单元停止后再 restart → 走 start（未运行服务）
    runner.active.clear()
    n0 = len(runner.calls)
    ctx3 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    assert run(ctx3, "restart") == 0
    assert [c[1] for c in runner.calls[n0:] if c[0] == "start_unit"] == list(UNIT_NAMES)


def test_restart_without_installed_units_fails(
    tmp_path: Path, fake_caddy: Path
) -> None:
    _, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(InvalidStateError) as err:
        run(ctx, "restart")
    assert err.value.details["reason"] == m.REASON_UNIT_MISSING


def test_logs_passes_through_runner_lines(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, roots, _cfg, _rel = applied_ctx(tmp_path, fake_caddy)
    runner = ctx.runner  # type: ignore[attr-defined]
    out = io.StringIO()
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=out)
    rc = run(ctx2, "logs", role="web", tail=42, follow=False)
    assert rc == 0
    assert out.getvalue() == "fixture-log-line-1\nfixture-log-line-2\n"
    assert ("read_logs", "commerce-ops-web.service", 42, False) in runner.calls
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "logs", role="bogus")
    assert err.value.details["reason"] == m.REASON_INVALID_ARGUMENT


def test_status_applied_is_healthy(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, roots, _cfg, _rel = applied_ctx(tmp_path, fake_caddy)
    out = io.StringIO()
    rc = run(m.DeployContext(roots=roots, runner=ctx.runner, out=out), "status")  # type: ignore[attr-defined]
    assert rc == 0
    text = out.getvalue()
    assert "整体健康" in text
    assert f"release_id={RELEASE_ID}" in text
    assert "运行中" in text


def test_status_installed_only_is_degraded(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, roots, _cfg, _rel = installed_ctx(tmp_path, fake_caddy)
    out = io.StringIO()
    rc = run(m.DeployContext(roots=roots, runner=ctx.runner, out=out), "status")  # type: ignore[attr-defined]
    assert rc == 1
    text = out.getvalue()
    assert "存在异常" in text
    assert "未安装" in text


def test_doctor_green_and_red(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, roots, config_root, _rel = applied_ctx(tmp_path, fake_caddy)
    out = io.StringIO()
    rc = run(m.DeployContext(roots=roots, runner=ctx.runner, out=out), "doctor")  # type: ignore[attr-defined]
    assert rc == 0
    assert "[ok]" in out.getvalue() and "[fail]" not in out.getvalue()
    # 破坏：删除受管配置 → doctor 报 fail 并退出 1（不抛异常）
    (config_root / "caddy" / "Caddyfile").unlink()
    out2 = io.StringIO()
    rc2 = run(m.DeployContext(roots=roots, runner=ctx.runner, out=out2), "doctor")  # type: ignore[attr-defined]
    assert rc2 == 1
    assert "[fail] config_drift" in out2.getvalue()
    # 未安装（全新前缀，无 env/state）→ 状态/资产 fail
    roots2 = da.DeployRoots.from_prefix(str(_real(tmp_path) / "prefix-never-installed"))
    out3 = io.StringIO()
    rc3 = run(m.DeployContext(roots=roots2, runner=FakeRunner(), out=out3), "doctor")
    assert rc3 == 1
    assert "[fail] state_valid" in out3.getvalue()
    assert "[fail] env_valid" in out3.getvalue()


# ---------------------------------------------------------------------------
# H. uninstall
# ---------------------------------------------------------------------------


def test_uninstall_removes_program_and_managed_config_keeps_data_secrets_backups(
    tmp_path: Path, fake_caddy: Path
) -> None:
    ctx, roots, config_root, release_root = applied_ctx(tmp_path, fake_caddy)
    # 造数据根/备份/secret 容器内容（测试自建假 fixture）
    data_marker = Path(roots.data_root) / "business-data-marker.txt"
    data_marker.parent.mkdir(parents=True, exist_ok=True)
    data_marker.write_text("synthetic business data\n", encoding="utf-8")
    db_path = Path(roots.data_root) / "db"
    db_files_before = sorted(p.name for p in db_path.iterdir()) if db_path.is_dir() else []
    backup_file = config_root / "backups" / "keep-me"
    backup_file.parent.mkdir(parents=True, exist_ok=True)
    backup_file.write_text("backup must survive\n", encoding="utf-8")
    secrets_file = Path(roots.secrets_root) / "synthetic-note"
    secrets_file.parent.mkdir(parents=True, exist_ok=True)
    secrets_file.write_text("fake secrets container content\n", encoding="utf-8")

    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "uninstall")
    assert rc == 0
    # 程序与受管配置移除
    assert not release_root.exists()
    assert not (config_root / "commerce-ops.env").exists()
    assert not (config_root / "deployed-version.json").exists()
    assert not (config_root / "caddy" / "Caddyfile").exists()
    assert not (config_root / "units").exists()
    assert not (Path(ctx2.systemd_unit_dir) / WEB_NAME).exists()
    # 单元停止/禁用已记录
    sys_calls = [c[0] for c in ctx2.runner.sys_calls()]  # type: ignore[attr-defined]
    assert "stop_unit" in sys_calls and "disable_unit" in sys_calls
    # 保留 data / secrets / backups（绝无 purge）
    assert data_marker.exists()
    assert data_marker.read_text(encoding="utf-8") == "synthetic business data\n"
    if db_files_before:
        assert sorted(p.name for p in db_path.iterdir()) == db_files_before
    assert backup_file.exists()
    assert secrets_file.exists()
    assert not ctx2.runner.unit_active(WEB_NAME)  # type: ignore[attr-defined]


def test_uninstall_dry_run_removes_nothing(tmp_path: Path, fake_caddy: Path) -> None:
    ctx, roots, config_root, release_root = applied_ctx(tmp_path, fake_caddy)
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    rc = run(ctx2, "uninstall", dry_run=True)
    assert rc == 0
    assert "dry-run" in ctx2.out.getvalue()
    assert ctx2.runner.calls[calls_before:] == []  # type: ignore[attr-defined]
    assert release_root.exists()
    assert (config_root / "deployed-version.json").exists()


# ---------------------------------------------------------------------------
# H2. S7-01ag：release 可迁移性预检（install/update/doctor；伪 release 受控拒绝）
# ---------------------------------------------------------------------------


def _legacy_abs_shebang_release(base: Path, marker: str = "legacy") -> Path:
    """把合成 release 的 wrapper 改写成旧式绝对解释器 shebang（pip/uv console
    script 形态：``#!<构建机绝对 venv python>``）。"""
    release = build_release(_real(base) / "legacy-src", marker=marker)
    cli = release / "venv" / "bin" / "commerce-ops"
    cli.write_text(
        "#!/opt/commerce-ops/.venv/bin/python\nimport sys; sys.exit(0)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    return release


def _assert_no_staging(roots: da.DeployRoots) -> None:
    assert not list(Path(roots.release_root).parent.glob("commerce-ops.staging-*"))


def test_install_rejects_legacy_abs_shebang_before_any_write(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """旧式绝对 shebang release：install 在任何复制/系统动作前受控拒绝（S7-01ag）。"""
    legacy = _legacy_abs_shebang_release(tmp_path)
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(legacy), env_file=str(env_file))
    assert err.value.details["reason"] == m.REASON_RELEASE_LEGACY_SHEBANG
    # 未发生任何复制/目录/账号/CSRF 动作
    assert not Path(roots.config_root).exists()
    assert not Path(roots.release_root).exists()
    assert not Path(roots.data_root).exists()
    assert not Path(roots.secrets_root).exists()
    assert runner.calls == []
    _assert_no_staging(roots)


def test_install_dry_run_rejects_pseudo_release(tmp_path: Path, fake_caddy: Path) -> None:
    """dry-run 同样在只读预检阶段拒绝旧式绝对 shebang（零写语义保持）。"""
    legacy = _legacy_abs_shebang_release(tmp_path)
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(legacy), env_file=str(env_file), dry_run=True)
    assert err.value.details["reason"] == m.REASON_RELEASE_LEGACY_SHEBANG
    assert runner.calls == []
    assert not Path(roots.config_root).exists()
    assert not Path(roots.release_root).exists()


def test_install_rejects_missing_release_baseline(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """缺最小 .git/HEAD 或 commerce-ops/uv.lock 的伪 release 受控拒绝（S7-01ag）。"""
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    # 缺 .git/HEAD
    no_head = build_release(_real(tmp_path) / "no-head-src")
    shutil.rmtree(no_head / ".git")
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(no_head), env_file=str(env_file))
    assert err.value.details["reason"] == m.REASON_RELEASE_BASELINE_MISSING
    assert runner.calls == []
    assert not Path(roots.release_root).exists()
    # 缺 commerce-ops/uv.lock
    no_lock = build_release(_real(tmp_path) / "no-lock-src")
    (no_lock / "commerce-ops" / "uv.lock").unlink()
    ctx2 = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "install", release_dir=str(no_lock), env_file=str(env_file))
    assert err.value.details["reason"] == m.REASON_RELEASE_BASELINE_MISSING
    assert runner.calls == []


def test_install_rejects_missing_venv_python(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """release 缺少 venv/bin/python：受控拒绝且无任何写动作（S7-01ag）。"""
    broken = build_release(_real(tmp_path) / "no-python-src")
    (broken / "venv" / "bin" / "python").unlink()
    env_file, roots, runner = make_env(tmp_path, fake_caddy)
    ctx = m.DeployContext(roots=roots, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        run(ctx, "install", release_dir=str(broken), env_file=str(env_file))
    assert err.value.details["reason"] == m.REASON_RELEASE_VENV_INVALID
    assert runner.calls == []
    assert not Path(roots.release_root).exists()


def test_update_rejects_legacy_and_baseline_release(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """update 对旧式绝对 shebang / 缺基线 source release 受控拒绝（既有安装不动）。"""
    ctx, roots, config_root, release_root = applied_ctx(tmp_path, fake_caddy)
    state_before = state_of(config_root)
    calls_before = len(ctx.runner.calls)  # type: ignore[attr-defined]
    # 旧式绝对 shebang
    legacy = _legacy_abs_shebang_release(tmp_path, marker="legacy-v9")
    ctx2 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as err:
        run(ctx2, "update", release_dir=str(legacy), release_id="rel-v9")
    assert err.value.details["reason"] == m.REASON_RELEASE_LEGACY_SHEBANG
    assert ctx2.runner.calls[calls_before:] == []  # type: ignore[attr-defined]
    _assert_no_staging(roots)
    # 缺基线（删除 .git/HEAD）
    no_head = build_release(_real(tmp_path) / "no-head-src")
    (no_head / ".git" / "HEAD").unlink()
    ctx3 = m.DeployContext(roots=roots, runner=ctx.runner, out=io.StringIO())  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as err:
        run(ctx3, "update", release_dir=str(no_head))
    assert err.value.details["reason"] == m.REASON_RELEASE_BASELINE_MISSING
    # 既有安装原样保留（store 仍是 v1、状态未推进）
    assert (release_root / "share" / "deploy" / "caddy" / "Caddyfile.template").read_text(
        encoding="utf-8"
    ).startswith("# v1 marker line")
    assert state_of(config_root) == state_before
    _assert_no_staging(roots)


def test_install_copies_release_baseline_into_release_root(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    """install 成功后 release 基线（.git/HEAD、commerce-ops/uv.lock、venv python）
    随 release 复制到 release_root（RuntimeBindingProbe 可复算）。"""
    ctx, roots, _config_root, release_root = installed_ctx(
        tmp_path, fake_caddy, release=release1
    )
    head = release_root / ".git" / "HEAD"
    assert head.is_file() and not head.is_symlink()
    assert head.read_text(encoding="utf-8").strip() == "a" * 40
    lock = release_root / "commerce-ops" / "uv.lock"
    assert lock.is_file() and not lock.is_symlink()
    assert lock.read_bytes() == (release1 / "commerce-ops" / "uv.lock").read_bytes()
    py = release_root / "venv" / "bin" / "python"
    assert py.exists() and os.access(py, os.X_OK)
    cli = release_root / "venv" / "bin" / "commerce-ops"
    assert cli.is_file() and not cli.is_symlink() and os.access(cli, os.X_OK)


def test_doctor_reports_broken_installed_release_layout(
    tmp_path: Path, fake_caddy: Path
) -> None:
    """doctor 对已安装 release 的可迁移布局/基线缺失报告 [fail] release_layout。"""
    ctx, roots, _config_root, release_root = applied_ctx(tmp_path, fake_caddy)
    out = io.StringIO()
    rc = run(m.DeployContext(roots=roots, runner=ctx.runner, out=out), "doctor")  # type: ignore[attr-defined]
    assert rc == 0
    assert "[ok] release_layout" in out.getvalue()
    (release_root / ".git" / "HEAD").unlink()
    out2 = io.StringIO()
    rc2 = run(m.DeployContext(roots=roots, runner=ctx.runner, out=out2), "doctor")  # type: ignore[attr-defined]
    assert rc2 == 1
    assert "[fail] release_layout" in out2.getvalue()


# ---------------------------------------------------------------------------
# I. 生产 root 门禁（无前缀 = 真实系统目标）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root 环境下无法验证非 root 门禁")
@pytest.mark.parametrize("verb", ["install", "apply", "update", "uninstall", "restart"])
def test_production_roots_require_root_for_mutating_verbs(
    tmp_path: Path, fake_caddy: Path, release1: Path, verb: str
) -> None:
    """生产默认 roots（无前缀）+ 非 root → 写动词在动手前 fail-closed。"""
    production = da.DeployRoots.production()
    runner = FakeRunner()
    ctx = m.DeployContext(roots=production, runner=runner, out=io.StringIO())
    with pytest.raises(ConfigurationError) as err:
        if verb == "install":
            env_file = _real(tmp_path) / "env-file"
            write_env_file(env_file, fake_caddy=fake_caddy)
            run(ctx, "install", release_dir=str(release1), env_file=str(env_file))
        elif verb == "apply":
            run(ctx, "apply")
        elif verb == "update":
            run(ctx, "update", release_dir=str(release1))
        elif verb == "uninstall":
            run(ctx, "uninstall")
        elif verb == "restart":
            run(ctx, "restart")
    assert err.value.details["reason"] == m.REASON_ROOT_REQUIRED
    assert runner.calls == []  # 门禁先于任何动作（含只读查询不落盘）


def test_dry_run_mutating_verbs_do_not_require_root_on_production_roots(
    tmp_path: Path, fake_caddy: Path, release1: Path
) -> None:
    """生产 roots + --dry-run：只读预览，无 root 要求、零写入。"""
    production = da.DeployRoots.production()
    env_file = _real(tmp_path) / "env-file"
    write_env_file(env_file, fake_caddy=fake_caddy)
    ctx = m.DeployContext(roots=production, runner=FakeRunner(), out=io.StringIO())
    rc = run(ctx, "install", release_dir=str(release1), env_file=str(env_file), dry_run=True)
    assert rc == 0
    assert "dry-run" in ctx.out.getvalue()


def test_command_runner_is_never_required_in_tests() -> None:
    """测试面只依赖注入 runner；生产 CommandRunner 不在此触发。"""
    registrar = Registrar()
    command = m.make_deploy_command(runner=FakeRunner(), prefix="/tmp/never-created")
    registrar.register(command)
    assert command.name == "deploy"


# ---------------------------------------------------------------------------
# J. 生产 CommandRunner 定向测试（mock subprocess；绝不执行真实 systemctl）
# ---------------------------------------------------------------------------


def _completed(argv: list[str], rc: int, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=argv, returncode=rc, stdout=stdout, stderr=""
    )


def _make_command_runner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[m.CommandRunner, Path, list[list[str]]]:
    """构造 CommandRunner：systemctl/journalctl 指向 tmp 假路径 + mock subprocess.run。

    返回 (runner, 假 systemctl 路径, 记录 argv 的列表)。本测试不调用真实二进制。
    """
    rt = _real(tmp_path)
    fake_systemctl = rt / "systemctl"
    fake_journalctl = rt / "journalctl"
    monkeypatch.setenv(m.ENV_SYSTEMCTL, str(fake_systemctl))
    monkeypatch.setenv(m.ENV_JOURNALCTL, str(fake_journalctl))
    runner = m.CommandRunner()
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        verb = argv[1] if len(argv) > 1 else ""
        if verb == "cat":
            return _completed(argv, 0 if argv[-1] == "commerce-ops-web.service" else 1)
        if verb == "is-active":
            return _completed(argv, 0 if argv[-1] in ("commerce-ops-web.service", "commerce-ops-caddy.service") else 1, stdout="active" if argv[-1] == "commerce-ops-web.service" else "inactive")
        if verb == "is-enabled":
            return _completed(argv, 0, stdout="enabled" if argv[-1] == "commerce-ops-web.service" else "disabled")
        if verb == "daemon-reload":
            return _completed(argv, 0 if argv[-1] == "daemon-reload" else 1)
        return _completed(argv, 1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return runner, fake_systemctl, calls


def test_command_runner_unit_exists_uses_injected_systemctl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """真实 CommandRunner.unit_exists：经注入二进制 argv 调用，按 returncode 判定。"""
    runner, fake_systemctl, calls = _make_command_runner(monkeypatch, tmp_path)
    assert runner.unit_exists("commerce-ops-web.service") is True
    assert runner.unit_exists("missing.service") is False
    assert calls == [
        [str(fake_systemctl), "cat", "commerce-ops-web.service"],
        [str(fake_systemctl), "cat", "missing.service"],
    ]
    # 读操作不要求 root、不抛错
    assert runner.unit_active("commerce-ops-web.service") is True
    assert runner.unit_active("commerce-ops-worker.service") is False
    assert runner.unit_enabled("commerce-ops-web.service") is True
    assert runner.unit_enabled("commerce-ops-caddy.service") is False


def test_command_runner_daemon_reload_success_and_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """真实 CommandRunner.daemon_reload：rc=0 成功；rc!=0 抛受控 invalid_state。"""
    runner, fake_systemctl, calls = _make_command_runner(monkeypatch, tmp_path)
    # 只读门禁替换：daemon-reload 属写动作，非 root 需先放行以验证子进程面
    monkeypatch.setattr(m.CommandRunner, "_require_root", lambda self, action: None)
    runner.daemon_reload()  # 不抛即通过
    assert calls == [[str(fake_systemctl), "daemon-reload"]]
    calls.clear()

    def fake_fail(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return _completed(argv, 1, stdout="Failed")

    monkeypatch.setattr(subprocess, "run", fake_fail)
    with pytest.raises(InvalidStateError) as err:
        runner.daemon_reload()
    assert err.value.public_code == "invalid_state"
    assert err.value.details["reason"] == m.REASON_SYSTEM_ACTION_FAILED
    assert calls == [[str(fake_systemctl), "daemon-reload"]]


def test_command_runner_caddy_validate_uses_caddyfile_adapter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner, _fake_systemctl, calls = _make_command_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(m.CommandRunner, "_require_root", lambda self, action: None)

    def fake_validate(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return _completed(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_validate)
    runner.caddy_validate("/usr/bin/caddy", "/tmp/Caddyfile.candidate")
    assert calls == [[
        "/usr/bin/caddy",
        "validate",
        "--config",
        "/tmp/Caddyfile.candidate",
        "--adapter",
        "caddyfile",
    ]]


@pytest.mark.skipif(os.geteuid() == 0, reason="root 环境下无法验证非 root 门禁")
def test_command_runner_mutating_action_root_gate_before_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """真实 CommandRunner 写动作：非 root 在调用子进程前 fail-closed。"""
    runner, _fake_systemctl, calls = _make_command_runner(monkeypatch, tmp_path)

    def boom(_argv: object, **_kwargs: object) -> object:
        raise AssertionError("root 门禁必须拦截在子进程之前")

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(ConfigurationError) as err:
        runner.daemon_reload()
    assert err.value.details["reason"] == m.REASON_ROOT_REQUIRED
    assert calls == []
