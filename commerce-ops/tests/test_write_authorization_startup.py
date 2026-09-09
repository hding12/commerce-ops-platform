"""S7-05B2 Web/Worker 启动接线到单一启动授权复验服务的 CLI/组合级测试。

范围与边界（本文件即 S7-05B2 接线测试面；规则/健康/降级判定本身由
``test_write_authorization_startup_service`` 覆盖，本文件只验证**接线**）：

- ``cli.bootstrap`` 组合面：``derive_release_root``（从复制后的 release 内模块
  路径向上确定 git 根，测试可注入；缺失 → 稳定 token）、
  ``revalidate_writable_startup``（真实 SQLite 依赖组合 + 惰性证据源；只读首启
  零证据 IO/零写/零审计；WRITE_ENABLED 无授权 → 原子降级只读并审计可追溯；
  坏 ``release_root`` → 稳定配置错误；规则本身不在此复制）。
- ``cli.web`` ``serve``：open/recover 之后、业务装配与 app/uvicorn 之前调用一次
  启动复验；复验异常 → 启动失败（runner/app 零调用、退出 3），绝不沿用历史
  WRITE_ENABLED 继续跑服务。
- ``cli.worker`` ``run``：启动恢复之后、业务执行环工厂之前调用一次启动复验；
  复验异常 → 工厂零调用、启动失败；有效同绑定重启保持可写；漂移启动后持久只读
  并有 FAILURE 审计；再次启动（已只读）零新事件。
- 只使用 tmp_path 显式临时数据根 + 合成 final report/证据 bundle（B1 同款
  受控构造）；绝不读取/写入正式 data root / workspace / secrets / 凭证。

真实复验路径（未注入 ``revalidate`` seam）用 B1 真实 SQLite 依赖 + 真实
``RuntimeStartupEvidenceSource``/健康源端到端验证；只读首启路径不需要 release
根（证据采集惰性——复验在只读状态直接返回，release 根缺失不影响只读启动）。
"""

from __future__ import annotations

import datetime as _dt
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from commerce_ops.application.acceptance import (
    Binding,
    ReportKind,
    assemble_report,
    canonical_dumps,
)
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Source
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.system import SystemRuntimeMode, SystemRuntimeState
from commerce_ops.application.system.write_authorization import (
    ACTION_REVALIDATE,
    TOKEN_ACTIVE_AUTHORIZATION_MISSING,
    ActiveAuthorization,
    manifest_sha256,
)
from commerce_ops.cli import ExitCode, Registrar
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.cli import web as cli_web
from commerce_ops.cli import worker as worker_mod
from commerce_ops.cli.main import main
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.system import (
    EvidenceBundleReader,
    RuntimeBindingProbe,
    SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore,
)

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_COMMIT = "0" * 39 + "1"
_T0 = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)
_CSRF = b"test-csrf-secret-0123456789abcdef"
_HOSTS = ("example.com",)


# ---------------------------------------------------------------------------
# 合成 final report / 证据 bundle / release 根（B1 同款受控构造）
# ---------------------------------------------------------------------------


def _at(seconds: int = 0) -> _dt.datetime:
    return _T0 + _dt.timedelta(seconds=seconds)


def _evidence(dimension: str) -> dict[str, object]:
    return {
        "evidence_id": f"s7.{dimension}.01",
        "dimension": dimension,
        "contract_ref": "2.1",
        "test_type": "unit",
        "command": ["pytest", "-q"],
        "exit_code": 0,
        "status": "passed",
        "artifacts": [],
        "note": "",
        "duration_ms": 5,
    }


def _fake_git_repo(repo_root: str) -> None:
    """在 tmp release 根造最小 git（HEAD + refs；与 B1 同形态）。"""
    os.makedirs(os.path.join(repo_root, ".git", "refs", "heads"), exist_ok=True)
    with open(os.path.join(repo_root, ".git", "HEAD"), "wb") as handle:
        handle.write(b"ref: refs/heads/main\n")
    with open(os.path.join(repo_root, ".git", "refs", "heads", "main"), "wb") as handle:
        handle.write(f"{_COMMIT}\n".encode("utf-8"))


def _write_file(path: str, content: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)


def _final_report(binding: Binding, *, report_id: str = "final-0001") -> object:
    """用真实绑定组装 migration_replica 最终报告（维度全 passed）。"""
    from commerce_ops.application.acceptance import DIMENSION_ORDER

    evidence = [_evidence(dimension) for dimension in DIMENSION_ORDER]
    return assemble_report(
        report_id=report_id,
        kind=ReportKind.MIGRATION_REPLICA,
        binding=binding,
        evidence=evidence,
        generated_by={"actor": "codex", "source": "codex_manual"},
        generated_at="2026-09-08T10:00:00+00:00",
    )


def _write_bundle(bundle_dir: str, report: object) -> object:
    """写证据 bundle（report + 空 manifest）；返回读取后的 EvidenceBundleData。"""
    _write_file(
        os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json
    )
    _write_file(
        os.path.join(bundle_dir, "evidence-manifest.json"),
        canonical_dumps({}),
    )
    return EvidenceBundleReader().read(bundle_dir)


# ---------------------------------------------------------------------------
# 授权环境装配（真实 SQLite 仓库 + tmp release 根 + 证据 bundle）
# ---------------------------------------------------------------------------


class _Authorized:
    """一个已授权 write_enabled 的临时数据根 + 配套 release 根/证据文件。

    每次 ``open_runtime()`` 模拟一次新进程启动（同一数据根/release 形态）。
    """

    def __init__(self, tmp_path: Path) -> None:
        config = RuntimeConfig(
            data_root=str(tmp_path / "root-data"),
            secrets_root=str(tmp_path / "root-secrets"),
        )
        bootstrap.initialize_runtime(config)
        runtime = bootstrap.open_runtime(config)
        repo_root = str(tmp_path / "repo")
        os.makedirs(repo_root, exist_ok=True)
        _fake_git_repo(repo_root)
        _write_file(os.path.join(repo_root, "uv.lock"), b"lock-bytes-v1\n")
        # 先探测真实绑定（manifest 指纹 = {}），再用它组装有效最终报告。
        probe0 = RuntimeBindingProbe(
            repo_root=repo_root,
            config=config,
            manifest_sha256=manifest_sha256({}),
        )
        real_binding = probe0.current_binding()
        report = _final_report(real_binding)
        bundle_dir = str(tmp_path / "evidence-bundle")
        bundle = _write_bundle(bundle_dir, report)
        authorization = ActiveAuthorization(
            report_sha256=report.report_sha256,
            binding=real_binding,
            bundle_dir=bundle_dir,
            bundle_manifest_sha256=bundle.manifest_sha256,
            authorized_by="admin-1",
            authorized_at=_at(1),
            reason="stage 7 gates passed",
        )
        SQLiteWriteAuthorizationStore(runtime.database).commit_authorization(
            SystemRuntimeState(
                mode=SystemRuntimeMode.WRITE_ENABLED,
                updated_at=_at(1),
                updated_by="admin-1",
                reason="stage 7 gates passed",
            ),
            authorization,
            AuditEvent(
                event_id="evt-enable-1",
                actor="admin-1",
                source=Source.CLI,
                action="system.enable_writes",
                object_type="system.authorization",
                object_id="active",
                result=AuditResult.SUCCESS,
                reason="stage 7 gates passed",
                occurred_at=_at(1),
            ),
        )
        self.config = config
        self.repo_root = repo_root
        self.bundle_dir = bundle_dir

    # ---- 只读视图 / 测试显式改动 ----

    def open_runtime(self) -> object:
        """重开同一数据根（模拟新进程启动）。"""
        return bootstrap.open_runtime(self.config)

    def drift_release(self) -> None:
        """把 release 的 uv.lock 改掉 → 当前绑定 deps_lock_sha 漂移。"""
        _write_file(os.path.join(self.repo_root, "uv.lock"), b"lock-bytes-v2\n")

    def persisted_mode(self) -> SystemRuntimeMode:
        runtime = self.open_runtime()
        return SQLiteSystemStateRepository(runtime.database).get().mode  # type: ignore[union-attr]

    def revalidation_events(self) -> list[object]:
        """追加的启动复验审计事件列表（按发生顺序）。"""
        runtime = self.open_runtime()
        return [
            event
            for event in SQLiteAuditEventRepository(runtime.database).list(  # type: ignore[union-attr]
                limit=100
            )
            if event.action == ACTION_REVALIDATE
        ]


# ---------------------------------------------------------------------------
# web serve 端到端驱动（替身 app/runner；真实 initialize/open/recover/复验）
# ---------------------------------------------------------------------------


def _serve_authorized(auth: _Authorized, **serve_seams: object) -> list[object]:
    """真实 web.serve：在授权数据根上跑完整启动（替身 intake/channel/app/runner）。"""
    runner_apps: list[object] = []

    def capture_runner(app: object, *, host: str, port: int) -> None:
        runner_apps.append(app)

    cli_web.serve(
        auth.config,
        csrf_secret=_CSRF,
        allowed_hosts=_HOSTS,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        release_root=auth.repo_root,
        app_factory=lambda **_kwargs: object(),
        runner=capture_runner,
        **serve_seams,  # type: ignore[arg-type]
    )
    return runner_apps


def _web_dispatch(
    auth: _Authorized,
    *,
    environ: dict[str, str],
    runner: object = None,
    **seams: object,
) -> int:
    """经 dispatch（冻结退出码路径）驱动 web serve；``runner`` 缺省记录。"""
    runs: list[object] = []

    def default_runner(app: object, *, host: str, port: int) -> None:
        runs.append(app)

    registrar = Registrar()
    cli_web.register(registrar)
    parser = registrar.build_parser()
    ns = parser.parse_args(["web", "serve"])
    return cli_web.dispatch(
        ns,
        environ=environ,
        csrf_secret=_CSRF,
        allowed_hosts=_HOSTS,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        app_factory=lambda **_kwargs: object(),
        runner=runner if runner is not None else default_runner,
        **seams,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# worker run 端到端驱动（真实 initialize/open/recover/复验；合成执行环）
# ---------------------------------------------------------------------------


class _Installer:
    """注入的 signal installer：记录 on_signal；不触碰真实信号。"""

    def __init__(self) -> None:
        self.handler = None
        self.restore_called = False

    def __call__(self, on_signal):
        self.handler = on_signal
        return self._restore

    def _restore(self) -> None:
        self.restore_called = True

    def stop(self, signum: int) -> None:
        if self.handler is not None:
            self.handler(signum, None)


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Sleeper:
    def __init__(self, clock: _Clock) -> None:
        self.clock = clock

    def __call__(self, seconds: float) -> None:
        self.clock.t += float(seconds)


class _Ring:
    """合成执行环：recover/run_once 记录（run_once 恒返回 False：无 Job）。"""

    def __init__(self) -> None:
        self.events: list[str] = []

    def recover(self) -> int:
        self.events.append("ring-recover")
        return 0

    def run_once(self) -> bool:
        self.events.append("run_once")
        return False


def _env(config: RuntimeConfig) -> dict[str, str]:
    return {_DATA_ROOT: config.data_root, _SECRETS_ROOT: config.secrets_root}


_CHANNEL_QUERY_MEMBERS = (
    "account_list",
    "plan_list",
    "plan_detail",
    "submission_list",
    "submission_detail",
    "listing_list",
    "listing_detail",
    "account_availability",
)
_CHANNEL_COMMAND_MEMBERS = (
    "clone_plan",
    "confirm_plan",
    "cancel_plan",
    "cancel_submission",
    "requeue_submission",
    "resubmit_submission",
    "reconcile_submission",
)


def _intake_services() -> object:
    """合成 IntakeApiServices（构造期形状；不发请求；与既有 web 组合测试同款）。"""
    from commerce_ops.web.api import IntakeApiServices

    complete = SimpleNamespace(complete=lambda *a, **k: None)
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


def _channel_services() -> object:
    """合成 ChannelApiServices（构造期形状；不发请求；与既有 web 组合测试同款）。"""
    from commerce_ops.web.api import ChannelApiServices

    class _MediaPreparation:
        def inspect(self, plan: object) -> object:
            return None

        def prepare(self, plan: object) -> object:
            return None

    def _ns(*members: str) -> SimpleNamespace:
        return SimpleNamespace(**{name: (lambda *a, **k: None) for name in members})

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


def _worker_drive(
    argv: list[str],
    *,
    config: RuntimeConfig,
    ring: _Ring,
    **seams: object,
) -> int:
    """注册 worker 命令并经 main 驱动（冻结退出码路径；合成时钟/信号替身）。"""
    installer = _Installer()
    clock = _Clock()
    registrar = Registrar()
    registrar.register(
        worker_mod.worker_command(
            worker_factory=lambda _bundle: ring,
            environ=_env(config),
            sleeper=_Sleeper(clock),
            clock=clock,
            signal_installer=installer,
            **seams,  # type: ignore[arg-type]
        )
    )
    return main(argv, registrar=registrar)


def _raising_revalidate(reason: str = "persist_failed"):
    def revalidate(runtime: object, release_root: str | None = None) -> object:
        raise ConfigurationError(
            "startup revalidation failed to persist the downgrade",
            details={"reason": reason},
        )

    return revalidate


# ===========================================================================
# 1. bootstrap 组合面（derive_release_root / revalidate_writable_startup）
# ===========================================================================


def test_derive_release_root_finds_nearest_git_ancestor(tmp_path) -> None:
    """从模块/目录路径向上找最近含 .git 的祖先（普通目录与 gitdir 指针文件）。"""
    (tmp_path / "release" / "commerce-ops").mkdir(parents=True)
    (tmp_path / "release" / ".git").mkdir()
    module = (
        tmp_path / "release" / "commerce-ops" / "src" / "commerce_ops" / "cli"
        / "bootstrap.py"
    )
    os.makedirs(module.parent, exist_ok=True)
    derived = bootstrap.derive_release_root(module_path=str(module))
    assert derived == str((tmp_path / "release").resolve())

    # gitdir: 指针文件（worktree 形态）同样接受
    worktree = tmp_path / "wt"
    (worktree / "commerce-ops").mkdir(parents=True)
    _write_file(str(worktree / ".git"), b"gitdir: /elsewhere/.git\n")
    derived2 = bootstrap.derive_release_root(
        module_path=str(worktree / "commerce-ops" / "cli" / "web.py")
    )
    assert derived2 == str(worktree.resolve())


def test_derive_release_root_missing_is_stable_fail_closed(tmp_path) -> None:
    """无 .git 祖先 → 稳定 configuration_error（reason release_source_missing）。"""
    bare = tmp_path / "no-git"
    os.makedirs(bare, exist_ok=True)
    with pytest.raises(ConfigurationError) as exc:
        bootstrap.derive_release_root(module_path=str(bare / "x" / "module.py"))
    assert exc.value.details["reason"] == "release_source_missing"


def test_revalidate_read_only_first_boot_zero_evidence_zero_write_zero_audit(
    tmp_path,
) -> None:
    """首启/只读：复验接线零证据 IO（不推导 release 根）、零写、零审计。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    before = len(runtime.audit_repository.list(limit=100))
    result = bootstrap.revalidate_writable_startup(
        runtime, actor="system:test-entry"
    )
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert len(runtime.audit_repository.list(limit=100)) == before
    # 零证据 IO：release 根缺失/数据根形态与此无关；连 <db>.lock 也不创建
    assert not os.path.exists(runtime.data_paths.db_path + ".lock")


def test_revalidate_write_enabled_without_authorization_downgrades(
    tmp_path,
) -> None:
    """WRITE_ENABLED 却无活动授权（不一致状态）→ 原子降级只读并审计。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    SQLiteSystemStateRepository(runtime.database).replace(
        SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_at(1),
            updated_by="admin-1",
            reason="seeded for startup test",
        )
    )
    result = bootstrap.revalidate_writable_startup(
        runtime,
        actor="system:test-entry",
        occurred_at=_at(9),
        event_id="evt-startup-missing",
    )
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    failure = runtime.audit_repository.get("evt-startup-missing")
    assert failure is not None
    assert failure.result is AuditResult.FAILURE
    assert failure.actor == "system:test-entry"
    assert failure.action == ACTION_REVALIDATE
    checks = [str(item) for item in failure.change_summary["checks"]]
    assert TOKEN_ACTIVE_AUTHORIZATION_MISSING in checks


def test_revalidate_rejects_non_absolute_injected_release_root(tmp_path) -> None:
    """注入非绝对 release_root → 稳定配置错误（绝不静默回退模块推导）。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    with pytest.raises(ConfigurationError) as exc:
        bootstrap.revalidate_writable_startup(
            runtime, actor="system:test", release_root="relative/repo"
        )
    assert exc.value.details["reason"] == "not_absolute"


def test_revalidate_valid_same_binding_keeps_write_enabled_zero_new_audit(
    tmp_path,
) -> None:
    """有效同绑定重启（真实证据源/健康源端到端）：保持可写、零新审计。"""
    auth = _Authorized(tmp_path)
    runtime = auth.open_runtime()
    result = bootstrap.revalidate_writable_startup(
        runtime,
        actor="system:test-entry",
        release_root=auth.repo_root,
        occurred_at=_at(9),
        event_id="evt-startup-valid",
    )
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    assert auth.persisted_mode() is SystemRuntimeMode.WRITE_ENABLED
    assert auth.revalidation_events() == []


# ===========================================================================
# 2. cli.web serve 接线
# ===========================================================================


def test_web_serve_revalidates_after_open_recover_before_app(tmp_path) -> None:
    """serve 启动顺序：initialize → open → recover → 复验 → app → runner。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    events: list[str] = []

    def record_init(cfg: RuntimeConfig) -> object:
        events.append("initialize")
        return cli_web._default_initialize(cfg)

    def record_open(cfg: RuntimeConfig) -> object:
        events.append("open")
        return cli_web._default_open_runtime(cfg)

    def record_recover(runtime: object) -> object:
        events.append("recover")
        return runtime.recovery_service.recover_pending()  # type: ignore[attr-defined]

    def record_revalidate(runtime: object, release_root: str | None = None) -> None:
        events.append("revalidate")

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        allowed_hosts=_HOSTS,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        initialize=record_init,
        open_runtime=record_open,
        recover=record_recover,
        revalidate=record_revalidate,
        app_factory=lambda **_kwargs: events.append("app") or object(),
        runner=lambda _app, *, host, port: events.append("runner"),
    )
    assert events == [
        "initialize", "open", "recover", "revalidate", "app", "runner",
    ]


def test_web_serve_revalidation_failure_blocks_startup(tmp_path, capsys) -> None:
    """复验异常（降级持久化失败等）→ 启动失败：runner/app 零调用、退出 3；即使
    持久状态仍写着 WRITE_ENABLED，也绝不沿用历史授权继续跑服务。"""
    auth = _Authorized(tmp_path)
    runner_calls: list[object] = []

    def runner(app: object, *, host: str, port: int) -> None:
        runner_calls.append(app)

    rc = _web_dispatch(
        auth,
        environ=_env(auth.config),
        runner=runner,
        revalidate=_raising_revalidate(),
    )
    assert rc == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    assert runner_calls == []
    assert "Traceback" not in captured.err
    assert auth.persisted_mode() is SystemRuntimeMode.WRITE_ENABLED  # 未被降级


def test_web_serve_first_boot_read_only_real_revalidation(tmp_path) -> None:
    """首启只读（默认真实复验、无 release 根注入）：照常就绪；状态保持只读、
    零审计；证据采集惰性（release 根缺失不影响只读启动）。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    runner_apps: list[object] = []

    def capture_runner(app: object, *, host: str, port: int) -> None:
        runner_apps.append(app)

    cli_web.serve(
        config,
        csrf_secret=_CSRF,
        allowed_hosts=_HOSTS,
        intake_services=_intake_services(),
        channel_services=_channel_services(),
        app_factory=lambda **_kwargs: object(),
        runner=capture_runner,
    )
    assert len(runner_apps) == 1
    runtime = bootstrap.open_runtime(config)
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert len(runtime.audit_repository.list(limit=100)) == 0


def test_web_serve_valid_same_binding_restart_keeps_write_enabled(tmp_path) -> None:
    """默认真实复验 + 注入 release 根：有效同绑定重启保持可写、零新审计、照常启动。"""
    auth = _Authorized(tmp_path)
    runner_apps = _serve_authorized(auth)
    assert len(runner_apps) == 1  # runner 被调用（服务正常启动）
    assert auth.persisted_mode() is SystemRuntimeMode.WRITE_ENABLED
    assert auth.revalidation_events() == []


def test_web_serve_drift_startup_downgrades_persistently_with_audit(tmp_path) -> None:
    """漂移启动（uv.lock 被改）：web 启动即原子降级只读并写 FAILURE 审计；服务以
    只读照常启动（runner 仍被调用）；再次启动（已只读）零新事件。"""
    auth = _Authorized(tmp_path)
    auth.drift_release()
    runner_apps = _serve_authorized(auth)
    assert len(runner_apps) == 1
    assert auth.persisted_mode() is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    failures = auth.revalidation_events()
    assert len(failures) == 1
    assert failures[0].result is AuditResult.FAILURE
    assert failures[0].actor == cli_web.STARTUP_REVALIDATION_ACTOR
    checks = [str(item) for item in failures[0].change_summary["checks"]]
    assert any("binding_drift" in item for item in checks)
    # 再次启动：已只读 → 零新复验事件
    _serve_authorized(auth)
    assert len(auth.revalidation_events()) == 1


# ===========================================================================
# 3. cli.worker run 接线
# ===========================================================================


def test_worker_order_recovery_then_revalidate_then_factory(tmp_path) -> None:
    """worker 显式事件顺序：recover → revalidate → factory（--once 只读零领取）。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    bootstrap.initialize_runtime(config)
    events: list[str] = []
    ring = _Ring()

    def recovery_runner(bundle: object) -> None:
        events.append("recover")

    def record_revalidate(runtime: object, release_root: str | None = None) -> None:
        events.append("revalidate")

    installer = _Installer()
    clock = _Clock()
    registrar = Registrar()
    registrar.register(
        worker_mod.worker_command(
            worker_factory=lambda _bundle: events.append("factory") or ring,
            environ=_env(config),
            sleeper=_Sleeper(clock),
            clock=clock,
            signal_installer=installer,
            recovery_runner=recovery_runner,
            revalidate=record_revalidate,
        )
    )
    rc = main(["worker", "run", "--once"], registrar=registrar)
    assert rc == int(ExitCode.OK)
    assert events == ["recover", "revalidate", "factory"]
    assert ring.events == ["ring-recover"]  # 只读零领取


def test_worker_revalidation_failure_blocks_startup(tmp_path, capsys) -> None:
    """worker 复验异常 → 启动失败：工厂零调用（无业务环）、退出 3；不领取。"""
    auth = _Authorized(tmp_path)
    ring = _Ring()
    code = _worker_drive(
        ["worker", "run", "--once"],
        config=auth.config,
        ring=ring,
        revalidate=_raising_revalidate(),
    )
    assert code == int(ExitCode.CONFIGURATION)
    blob = capsys.readouterr().out + capsys.readouterr().err
    assert "Traceback" not in blob and auth.config.data_root not in blob
    assert ring.events == []  # 工厂/环/领取全部未发生
    assert auth.persisted_mode() is SystemRuntimeMode.WRITE_ENABLED


def test_worker_valid_same_binding_restart_keeps_write_enabled(tmp_path) -> None:
    """worker --once 默认真实复验 + release 根：有效重启保持可写、至多一次领取。"""
    auth = _Authorized(tmp_path)
    ring = _Ring()
    code = _worker_drive(
        ["worker", "run", "--once"],
        config=auth.config,
        ring=ring,
        release_root=auth.repo_root,
    )
    assert code == int(ExitCode.OK)
    assert ring.events == ["ring-recover", "run_once"]
    assert auth.persisted_mode() is SystemRuntimeMode.WRITE_ENABLED
    assert auth.revalidation_events() == []


def test_worker_drift_startup_downgrades_persistently_with_audit(tmp_path) -> None:
    """漂移启动：worker --once 启动即降级只读并审计；只读下零领取、成功退出。"""
    auth = _Authorized(tmp_path)
    auth.drift_release()
    ring = _Ring()
    code = _worker_drive(
        ["worker", "run", "--once"],
        config=auth.config,
        ring=ring,
        release_root=auth.repo_root,
    )
    assert code == int(ExitCode.OK)
    assert ring.events == ["ring-recover"]  # 只读零领取（不沿用历史 WRITE_ENABLED）
    assert auth.persisted_mode() is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    failures = auth.revalidation_events()
    assert len(failures) == 1
    assert failures[0].result is AuditResult.FAILURE
    assert failures[0].actor == worker_mod.STARTUP_REVALIDATION_ACTOR
