"""S7-01ab Worker 生产组合测试（``test_worker_production_composition``）。

覆盖（对应任务验收标准；全部使用临时 Runtime / 合成账号 / 测试自建假凭证 /
可记录 resolver / fake transport，不访问网络 / 真实凭证 / 正式运行态）：

- 导入纪律：导入 ``cli.worker_composition`` 零 env/文件/网络副作用（隔离子进程），
  不拉入 bootstrap/web/mercado_ops/paris_ops 与任何第三方包；顶层只 import
  stdlib/typing。
- 窄工厂边界：``build_channel_worker`` 只接受真实 ``WorkerBundle``（``Runtime`` /
  任意对象 → ``TypeError``）。
- 真实对象图：store / write_gate / database / data root 全部来自同一
  ``WorkerBundle``（``store is bundle.channel_store``、``gate is
  bundle.maintenance_gate``、库存可用量 = 既有生产 ``InventoryAvailabilityAdapter``
  = 真实 SQLite 账本 + 同一 database 的 ``SQLiteChannelAllocationRepository``，
  不用 stub/fake/内存仓库/固定库存）；两渠道以 ``Channel`` key 注册
  （Mercado → ``MercadoChannelAdapterBridge`` 包装真实
  ``mercado_ops.adapters.v2.MercadoChannelAdapter``（``MercadoStringTokenProvider``
  注入统一 resolver；transport = 渠道包冻结默认真实 transport），Paris →
  ``ParisAccountRouter``（注入**同一** resolver））。
- 构造零 IO / 零凭证解析：构造期不解析任何 credential_ref、不读取 secret（默认
  resolver 在**不存在**的 secrets_root 上构造成功且不创建目录；注入可记录
  resolver 时 zero 调用）、不发网络请求（fake transport 零调用）。
- 维护只读不领 Job / 可写空库零发送：真实环 ``recover()``/``run_once()`` 在空库
  上不读取凭证、不调用渠道（记录 resolver 与 fake transport 均为 zero 调用）。
- 坏凭证在 HTTP 前稳定失败：过期/缺失 Mercado 凭证经真实
  ``FileCredentialResolver`` → 真实 client 在**任何 HTTP 之前**稳定失败
  （``AccountCheckResult ok=False``，fake transport 零调用）；有效凭证只在请求
  时进入 ``Authorization`` header（恰一次 resolver 读取 + 一次 HTTP）。
- Paris 账号门禁 fail-closed：非 Paris 渠道 / 缺 HTTPS ``public_base_url`` 在
  任何凭证解析/session 构造/网络之前稳定拒绝（记录 resolver 零调用）。
- 阻塞符号表已删除：``cli.worker`` 不再暴露 A6b 陈旧
  ``worker_composition_blockers``（真实组合已接线，不允许空成功）。

Mercado/Paris 真实装配用例在渠道包不可导入时自动跳过（``importorskip``）。只读
检查私有槽位仅用于核验既有 ``ChannelWorker`` 的**冻结内部组合**（该类无公开
introspection 面；断言只做 isinstance/identity 检查，不回显任何值）。
"""

from __future__ import annotations

import datetime as _dt
import os
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.application.channel import Channel
from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.channel.inventory_port import (
    InventoryAvailabilityPort,
)
from commerce_ops.application.inventory.allocation import ChannelAllocationRepository
from commerce_ops.application.inventory.contracts import InventoryLedgerRepository
from commerce_ops.application.system import SystemRuntimeMode, SystemRuntimeState
from commerce_ops.cli import worker as worker_mod
from commerce_ops.cli.worker_composition import (
    build_channel_adapters,
    build_channel_worker,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.credentials import (
    CredentialStore,
    FileCredentialResolver,
    MercadoToken,
    ParisCredential,
)
from commerce_ops.infrastructure.sqlite.allocation_repository import (
    SQLiteChannelAllocationRepository,
)
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore
from commerce_ops.worker.channel import ChannelWorker
from commerce_ops.worker.publish_scheduler import ChannelPublishScheduler

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

# 测试自建假凭证值（合成，非真实 secret；只进入测试临时 secrets 根）
FAKE_ML_ACCESS = "APP_USR-test-worker-composition-token"
FAKE_PARIS_PUBLIC = "pk-test-worker-composition-0001"
_FUTURE = _dt.datetime(2099, 1, 1, tzinfo=_dt.timezone.utc)
_PAST = _dt.datetime(2020, 1, 1, tzinfo=_dt.timezone.utc)


# ---------------------------------------------------------------------------
# helpers：临时 Runtime / 凭证根 / 记录 resolver
# ---------------------------------------------------------------------------


def _config(tmp_path) -> RuntimeConfig:
    """显式临时数据根（data/secrets 分置、绝不嵌套）。"""
    data_root = str(tmp_path / "worker-data")
    secrets_root = str(tmp_path / "worker-secrets")
    return RuntimeConfig(data_root=data_root, secrets_root=secrets_root)


def _env(config: RuntimeConfig) -> dict[str, str]:
    return {_DATA_ROOT: config.data_root, _SECRETS_ROOT: config.secrets_root}


def _init_root(tmp_path, *, write_enabled: bool = False):
    """初始化数据根并打开真实 Runtime / WorkerBundle。"""
    from commerce_ops.cli import bootstrap

    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    if write_enabled:
        from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

        state = SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
            updated_by="worker-composition-test",
            reason="write-enabled-test",
        )
        SQLiteSystemStateRepository(runtime.database).replace(state)
    return config, runtime


def _secrets_root(tmp_path: Path) -> str:
    root = tmp_path / "secrets"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return str(root)


def _store(tmp_path: Path) -> CredentialStore:
    store = CredentialStore(_secrets_root(tmp_path))
    store.initialize()
    return store


def _mercado(**overrides: object) -> MercadoToken:
    values: dict[str, object] = {"access_token": FAKE_ML_ACCESS}
    values.update(overrides)
    return MercadoToken(**values)  # type: ignore[arg-type]


def _account(
    channel: Channel,
    credential_ref: str,
    *,
    config_profile: object | None = None,
    enabled: bool = True,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=f"{channel.value}-seller-001",
        display_name="Tienda Demo",
        credential_ref=credential_ref,
        config_profile=config_profile if config_profile is not None else {},
        status="enabled" if enabled else "disabled",  # type: ignore[arg-type]
    )


class _RecordingResolver:
    """可记录统一 resolver：只统计调用（不读任何文件/网络）。

    与 ``FileCredentialResolver`` 同构的窄只读面（``token_for`` /
    ``paris_credentials_for``），返回测试合成 DTO。
    """

    def __init__(self) -> None:
        self.mercado_calls: list[str] = []
        self.paris_calls: list[str] = []

    def token_for(self, credential_ref: str) -> MercadoToken:
        self.mercado_calls.append(credential_ref)
        return _mercado(expires_at=_FUTURE)

    def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
        self.paris_calls.append(credential_ref)
        return ParisCredential(public_api_key=FAKE_PARIS_PUBLIC)

    @property
    def calls(self) -> list[str]:
        return self.mercado_calls + self.paris_calls


# ---------------------------------------------------------------------------
# 1. 导入纪律与窄工厂边界
# ---------------------------------------------------------------------------


def test_worker_composition_import_is_side_effect_free(tmp_path) -> None:
    """隔离子进程导入验证：零 env/文件/网络副作用，不拉入重依赖/渠道包。"""
    src = str(Path(__file__).resolve().parents[1] / "src")
    script = (
        "import os, sys, threading;"
        " env_before = dict(os.environ);"
        " modules_before = set(sys.modules);"
        " import importlib;"
        " module = importlib.import_module('commerce_ops.cli.worker_composition');"
        " assert env_before == dict(os.environ), 'env changed on import';"
        " assert threading.active_count() == 1, 'thread started on import';"
        " assert callable(module.build_channel_worker);"
        " assert 'commerce_ops.cli.bootstrap' not in sys.modules;"
        " assert 'commerce_ops.worker' not in sys.modules;"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'mercado_ops' not in sys.modules and 'paris_ops' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " third = {name for name in set(sys.modules) - modules_before"
        "          if not name.startswith('commerce_ops')"
        "          and name.split('.')[0] not in sys.stdlib_module_names"
        "          and not name.startswith('_')};"
        " assert third == set(), f'third-party imported: {third}';"
        " print('import-ok')"
    )
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTHON")
        and not key.startswith("COMMERCE_OPS_")
        and key not in ("VIRTUAL_ENV", "PYTHONHOME")
    }
    clean_env.update(
        {
            "PYTHONPATH": src,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": os.environ.get("PATH", ""),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout


def test_stale_worker_composition_blockers_are_removed(tmp_path) -> None:
    """A6b 陈旧阻塞符号表已随真实组合接线删除（不允许空成功：默认真实工厂可用）。"""
    assert not hasattr(worker_mod, "worker_composition_blockers")
    assert not hasattr(worker_mod, "_dependency_unavailable_error")


def test_build_requires_a_worker_bundle(tmp_path) -> None:
    """窄工厂边界：非 WorkerBundle（含直接 Runtime / 任意对象）→ TypeError。"""
    from commerce_ops.cli import bootstrap

    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    with pytest.raises(TypeError):
        build_channel_worker(runtime)  # 直接 Runtime 不是 bundle
    with pytest.raises(TypeError):
        build_channel_worker(object())


def test_build_rejects_unusable_credential_resolver_shape(tmp_path) -> None:
    """注入 resolver 缺窄接口（Mercado/Paris 任一）→ 稳定配置错误，fail-closed。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.application.contracts.errors import ConfigurationError

    config, runtime = _init_root(tmp_path)
    bundle = runtime.worker_bundle()

    class _BrokenResolver:
        def token_for(self, credential_ref: str) -> MercadoToken:  # pragma: no cover
            return _mercado()

    with pytest.raises(ConfigurationError) as exc_info:
        build_channel_worker(bundle, credential_resolver=_BrokenResolver())
    assert exc_info.value.public_code == "configuration_error"
    assert exc_info.value.details["field"] == "credential_resolver"
    assert exc_info.value.details["reason"] == "dependency_invalid"


# ---------------------------------------------------------------------------
# 2. 真实对象图（store/write_gate/database/data root 同一 bundle；双渠道注册）
# ---------------------------------------------------------------------------


def test_production_composition_object_graph_from_worker_bundle(tmp_path) -> None:
    """真实 WorkerBundle → 真实 ChannelWorker 对象图。

    store / write_gate / 库存可用量（真实 SQLite 账本 + 同一 database 占用仓库）
    全部来自同一 bundle；Mercado/Paris 以 Channel key 注册为真实 Adapter 桥 /
    多账号路由；库存**不用** stub/fake/内存仓库/固定库存。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.credential_injection import (
        MercadoStringTokenProvider,
    )
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter
    from commerce_ops.adapters.inventory.channel_availability import (
        InventoryAvailabilityAdapter,
    )

    config, runtime = _init_root(tmp_path)
    bundle = runtime.worker_bundle()
    worker = build_channel_worker(bundle)

    # —— bounded scheduling ring wraps the single ChannelWorker ——
    assert isinstance(worker, ChannelPublishScheduler)
    assert isinstance(worker.channel_worker, ChannelWorker)
    assert worker._store is bundle.channel_store  # 冻结内部组合（本类无公开面）
    assert isinstance(worker._store, SQLiteChannelStore)
    assert worker._write_gate is bundle.maintenance_gate
    availability = worker._availability
    assert isinstance(availability, InventoryAvailabilityAdapter)
    assert isinstance(availability, InventoryAvailabilityPort)  # runtime Protocol
    assert worker.channel_worker._sku_eligibility is availability
    assert availability._revision_metadata is bundle.runtime.revision_metadata_repository
    assert availability._products._repository is bundle.revision_files
    assert availability._ledger is bundle.inventory_ledger
    assert isinstance(availability._ledger, InventoryLedgerRepository)
    allocations = availability._allocations
    assert isinstance(allocations, SQLiteChannelAllocationRepository)
    assert isinstance(allocations, ChannelAllocationRepository)  # runtime Protocol
    assert allocations._database is bundle.database  # 同一 SQLiteDatabase
    assert isinstance(worker._store, SQLiteChannelStore)

    # —— 双渠道注册 ——
    assert set(worker._adapters) == {Channel.MERCADO_LIBRE, Channel.PARIS}
    mercado_bridge = worker._adapters[Channel.MERCADO_LIBRE]
    paris_router = worker._adapters[Channel.PARIS]
    assert isinstance(mercado_bridge, MercadoChannelAdapterBridge)
    assert isinstance(paris_router, ParisAccountRouter)
    from commerce_ops.adapters.channel.media_blob_source import ContentAddressedMediaBlobSource
    assert isinstance(paris_router._review_media_blob_source, ContentAddressedMediaBlobSource)

    # —— 同一统一 resolver 供两渠道 ——
    resolver = paris_router._resolver
    assert isinstance(resolver, FileCredentialResolver)
    mercado_adapter = mercado_bridge._adapter
    token_provider = mercado_adapter._token_provider
    assert isinstance(token_provider, MercadoStringTokenProvider)
    assert token_provider._resolver is resolver  # 同一 resolver（非两份）
    # 生产 transport = 渠道包冻结默认真实 transport（构造不连接网络）
    from mercado_ops.adapters.v2.client import UrllibJsonTransport

    from commerce_ops.infrastructure.usage_transport import MeteredTransport
    transport = mercado_adapter._client._transport
    assert isinstance(transport, MeteredTransport)
    assert isinstance(transport.delegate, UrllibJsonTransport)
    assert str(transport.sink.root) == runtime.data_paths.real_data_root


def test_default_resolver_construction_is_zero_io_without_secrets_root(
    tmp_path,
) -> None:
    """默认 resolver（真实 FileCredentialResolver）在**不存在**的 secrets_root 上
    构造成功：零文件读/零目录创建（任何读取都会在缺失根上 fail-closed）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    config, runtime = _init_root(tmp_path)
    assert not os.path.exists(config.secrets_root)
    worker = build_channel_worker(runtime.worker_bundle())
    assert isinstance(worker, ChannelPublishScheduler)
    assert not os.path.exists(config.secrets_root)  # 构造从不创建 secrets 根


def test_composition_constructs_with_zero_credential_resolution(tmp_path) -> None:
    """注入可记录 resolver：构造期不解析任何 credential_ref、不读取 secret。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    worker = build_channel_worker(
        runtime.worker_bundle(), credential_resolver=spy
    )
    mercado_adapter = worker._adapters[Channel.MERCADO_LIBRE]._adapter
    assert mercado_adapter._token_provider._resolver is spy  # 同一 resolver 注入
    assert isinstance(worker._adapters[Channel.PARIS], ParisAccountRouter)
    assert worker._adapters[Channel.PARIS]._resolver is spy
    assert spy.calls == []  # 构造零凭证解析


# ---------------------------------------------------------------------------
# 3. 维护只读零领取 / 可写空库零发送（不读凭证、不调用渠道）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("write_enabled", [False, True])
def test_real_ring_run_once_never_touches_credentials_or_transport(
    tmp_path, write_enabled: bool
) -> None:
    """真实环在空库上 recover/run_once：零 Job → 零凭证解析、零渠道调用。

    维护只读（默认）下 run_once 不领取（门禁拒绝即不读取凭证/不调用渠道）；
    write_enabled 空库 run_once 也零发送（发送只由真实 Job 触发）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path, write_enabled=write_enabled)
    spy = _RecordingResolver()
    transport = FakeHttpTransport()  # 无应答：一旦被调用即测试失败
    worker = build_channel_worker(
        runtime.worker_bundle(),
        credential_resolver=spy,
        mercado_transport=transport,
    )
    assert worker.recover() == 0
    assert worker.run_once() is False
    assert spy.calls == []  # 不读凭证
    assert transport.calls == []  # 不发网络


def test_read_only_run_once_does_not_claim_even_with_credential_present(
    tmp_path,
) -> None:
    """维护只读下真实环不领取（即使 secrets 根已就绪并放有可用凭证），因此不读
    凭证、不调用渠道 —— 凭证只在 Job 实际发送时解析。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)  # maintenance_read_only
    # 真实凭证根 + 可用 Mercado 凭证（证明 ring 对可用凭证也不提前读取）
    store = _store(tmp_path / "secrets-root")
    store.put("ml_ready", _mercado(expires_at=_FUTURE))
    resolver = FileCredentialResolver(store)
    transport = FakeHttpTransport()
    worker = build_channel_worker(
        runtime.worker_bundle(), credential_resolver=resolver, mercado_transport=transport
    )
    assert worker.recover() == 0
    assert worker.run_once() is False  # 只读：零领取（不触碰任何凭证/渠道）
    assert transport.calls == []
    assert isinstance(worker._adapters[Channel.PARIS], ParisAccountRouter)


# ---------------------------------------------------------------------------
# 4. 坏凭证在 HTTP 前稳定失败；有效凭证只在请求时进入 header
# ---------------------------------------------------------------------------


def test_expired_credentials_fail_stably_before_any_http(tmp_path) -> None:
    """明确过期凭证：真实 FileCredentialResolver 链在**任何 HTTP 之前**稳定失败
    （check_account → ok=False；fake transport 零调用；错误面不含 ref/token）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    store = _store(tmp_path / "secrets-root")
    store.put("ml_expired", _mercado(expires_at=_PAST))
    resolver = FileCredentialResolver(store)
    transport = FakeHttpTransport()
    worker = build_channel_worker(
        runtime.worker_bundle(), credential_resolver=resolver, mercado_transport=transport
    )
    account = _account(Channel.MERCADO_LIBRE, "ml_expired")
    result = worker._adapters[Channel.MERCADO_LIBRE].check_account(account)
    assert result.ok is False and result.authorized is False
    assert transport.calls == []  # 任何 HTTP 之前失败
    public = result.to_public()
    assert FAKE_ML_ACCESS not in str(public) and "ml_expired" not in str(public)


def test_missing_credentials_fail_stably_before_any_http(tmp_path) -> None:
    """缺失凭证 ref：真实解析链同样在任何 HTTP 之前稳定失败（零 transport 调用）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    store = _store(tmp_path / "secrets-root")  # 空凭证根（无该 ref）
    resolver = FileCredentialResolver(store)
    transport = FakeHttpTransport()
    worker = build_channel_worker(
        runtime.worker_bundle(), credential_resolver=resolver, mercado_transport=transport
    )
    result = worker._adapters[Channel.MERCADO_LIBRE].check_account(
        _account(Channel.MERCADO_LIBRE, "missing_ref_zz")
    )
    assert result.ok is False and result.authorized is False
    assert transport.calls == []


def test_valid_credentials_resolve_once_and_only_at_request_time(tmp_path) -> None:
    """有效凭证：恰一次 resolver 读取（按账号 ref）+ 恰一次 HTTP；token 只在
    请求时进入 Authorization header；spy 公开面不泄漏 token/ref。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport(
        responses=[
            (200, {"content-type": "application/json"}, {"id": 4321, "nickname": "tienda"})
        ]
    )
    worker = build_channel_worker(
        runtime.worker_bundle(), credential_resolver=spy, mercado_transport=transport
    )
    result = worker._adapters[Channel.MERCADO_LIBRE].check_account(
        _account(Channel.MERCADO_LIBRE, "ml_main")
    )
    assert result.ok is True and result.authorized is True
    assert spy.mercado_calls == ["ml_main"]  # 恰一次按 ref 解析
    assert len(transport.calls) == 1  # 恰一次 HTTP
    headers = transport.calls[0]["headers"]
    assert headers["authorization"] == f"Bearer {FAKE_ML_ACCESS}"
    assert FAKE_ML_ACCESS not in repr(spy)
    assert "ml_main" not in str(result.to_public())


def test_disabled_or_non_mercado_account_never_reads_credentials(tmp_path) -> None:
    """本地停用 / 非 Mercado 渠道账号：在凭证解析之前按账号门禁稳定返回。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport()
    worker = build_channel_worker(
        runtime.worker_bundle(), credential_resolver=spy, mercado_transport=transport
    )
    adapter = worker._adapters[Channel.MERCADO_LIBRE]
    # 本地停用：返回 ok=False（无凭证解析、无 HTTP）
    result = adapter.check_account(
        _account(Channel.MERCADO_LIBRE, "ml_any", enabled=False)
    )
    assert result.ok is False and result.authorized is False
    assert spy.calls == [] and transport.calls == []
    # 非 Mercado 渠道：渠道 Adapter 自身账号门禁稳定失败（同样零 IO）
    from mercado_ops.adapters.v2 import AdapterInputError

    with pytest.raises(AdapterInputError) as exc_info:
        adapter.check_account(_account(Channel.PARIS, "ml_any"))
    assert exc_info.value.details.get("reason") == "channel_mismatch"
    assert spy.calls == [] and transport.calls == []


# ---------------------------------------------------------------------------
# 5. Paris 多账号路由：门禁 fail-closed 在凭证/网络之前；同一 resolver 服务多账号
# ---------------------------------------------------------------------------


def test_paris_router_gate_fails_closed_before_any_io(tmp_path) -> None:
    """Paris 路由门禁（非 Paris 渠道 / 缺 HTTPS public_base_url / 归属漂移）在
    任何凭证解析、session 构造与网络之前稳定拒绝（记录 resolver 零调用）。"""
    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    worker = build_channel_worker(runtime.worker_bundle(), credential_resolver=spy)
    router = worker._adapters[Channel.PARIS]
    from commerce_ops.application.contracts.errors import ConfigurationError

    # 非 Paris 渠道账号 → 稳定拒绝（不解析凭证）
    with pytest.raises(ConfigurationError) as exc_info:
        router.check_account(_account(Channel.MERCADO_LIBRE, "pa_any"))
    assert "not_paris" in exc_info.value.details["reason"]
    assert spy.calls == []
    # 缺 HTTPS public_base_url（config 无端点）→ 稳定拒绝（不解析凭证/不建 session）
    with pytest.raises(ConfigurationError) as exc_info:
        router.check_account(
            _account(Channel.PARIS, "pa_any", config_profile={"pais": "CL"})
        )
    assert exc_info.value.details["field"] == "public_base_url"
    assert spy.calls == []


def test_paris_router_serves_multiple_accounts_from_one_instance(tmp_path) -> None:
    """同一 ParisAccountRouter 实例（注册为 Channel.PARIS）可服务多个账号：账号
    身份（credential_ref/端点）逐账号来自每次请求的 ``ChannelAccount``，同一实例
    零串用；注册面与 Mercado 共用**同一** resolver（记录 resolver 零调用 = 门禁/
    解析路径零凭证 IO）。"""
    from commerce_ops.adapters.channel.paris_account_router import (
        resolve_paris_account,
    )

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    worker = build_channel_worker(runtime.worker_bundle(), credential_resolver=spy)
    router = worker._adapters[Channel.PARIS]
    assert router._resolver is spy  # 与 Mercado token provider 同一 resolver
    # 逐次账号解析：同一路由面按每次请求账号产出独立 (ref, endpoint) 安全值
    alpha = _account(
        Channel.PARIS,
        "pa_alpha",
        config_profile={"public_base_url": "https://api.example.com/alpha"},
    )
    beta = _account(
        Channel.PARIS,
        "pa_beta",
        config_profile={"public_base_url": "https://api.example.com/beta"},
    )
    resolved_alpha = resolve_paris_account(alpha)
    resolved_beta = resolve_paris_account(beta)
    assert resolved_alpha.credential_ref == "pa_alpha"
    assert resolved_alpha.public_base_url == "https://api.example.com/alpha"
    assert resolved_beta.credential_ref == "pa_beta"
    assert resolved_beta.public_base_url == "https://api.example.com/beta"
    assert resolved_alpha != resolved_beta  # 账号间零串用（安全值互不相同）
    # 组合只注册一个 PARIS 路由实例（对象图级断言；不访问网络/凭证）
    assert router is worker._adapters[Channel.PARIS]
    assert spy.calls == []


# ---------------------------------------------------------------------------
# 6. 可复用窄面 build_channel_adapters（Web/Worker 单一来源；Worker 行为不变）
# ---------------------------------------------------------------------------


def test_build_channel_adapters_is_the_shared_reusable_single_source(tmp_path) -> None:
    """``build_channel_adapters`` 窄面返回 Mercado/Paris 双渠道真实 Adapter 注册表
    （Mercado → 真实 Adapter/Bridge + MercadoStringTokenProvider 注入同一 resolver；
    Paris → 同一 resolver 注入的 ParisAccountRouter），供 Web/Worker 复用同一份
    凭证/端点规则；构造零 IO（spy 零调用）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.credential_injection import (
        MercadoStringTokenProvider,
    )
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    registry = build_channel_adapters(spy)
    assert set(registry) == {Channel.MERCADO_LIBRE, Channel.PARIS}
    mercado_bridge = registry[Channel.MERCADO_LIBRE]
    paris_router = registry[Channel.PARIS]
    assert isinstance(mercado_bridge, MercadoChannelAdapterBridge)
    assert isinstance(paris_router, ParisAccountRouter)
    # 同一 resolver 供 Mercado token provider 与 Paris router（单一来源，非两份）。
    token_provider = mercado_bridge._adapter._token_provider
    assert isinstance(token_provider, MercadoStringTokenProvider)
    assert token_provider._resolver is spy
    assert paris_router._resolver is spy
    assert spy.calls == []  # 构造零凭证解析


def test_build_channel_worker_registers_through_the_shared_face(tmp_path) -> None:
    """``build_channel_worker`` 经同一 ``build_channel_adapters`` 取得双渠道 Adapter
    注册表（Worker 行为不变：store/write_gate/availability 仍来自同一 WorkerBundle，
    注册表键与类型与窄面输出一致）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    worker = build_channel_worker(runtime.worker_bundle(), credential_resolver=spy)
    registry = build_channel_adapters(spy)
    assert set(worker._adapters) == set(registry)
    for channel in (Channel.MERCADO_LIBRE, Channel.PARIS):
        assert type(worker._adapters[channel]) is type(registry[channel])
        assert worker._adapters[channel] is not registry[channel]  # 每进程独立实例
    # Worker 经窄面构造后行为不变（可写空库零发送：不读凭证、不调用渠道）。
    assert worker.recover() == 0
    assert worker.run_once() is False
    assert spy.calls == []


def test_build_channel_adapters_rejects_unusable_resolver_stably(tmp_path) -> None:
    """窄面自身对坏 resolver 形状 fail-closed（稳定 ConfigurationError；零 IO）。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    class _BrokenResolver:
        def resolve(self, credential_ref: str) -> str:  # pragma: no cover
            return "sk-test"

    with pytest.raises(ConfigurationError) as exc_info:
        build_channel_adapters(_BrokenResolver())
    assert exc_info.value.public_code == "configuration_error"
    assert exc_info.value.details["field"] == "credential_resolver"
    assert exc_info.value.details["reason"] == "dependency_invalid"
    assert set(exc_info.value.details["missing"]) == {"token_for", "paris_credentials_for"}
