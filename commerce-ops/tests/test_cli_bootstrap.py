"""S7-01 A2 生产 bootstrap 定向测试（``cli.bootstrap`` 真实运行时依赖图）。

范围与边界（只测试 ``commerce_ops.cli.bootstrap`` 公开面）：

- import 零 env/文件/网络副作用（不导入 fastapi/starlette/httpx、不创建目录）；
  配置只在显式调用（``resolve_config`` / Mapping 注入）时解析。
- 只读 ``inspect_runtime`` 与显式 ``initialize_runtime`` 严格分离：inspect 零写
  副作用；initialize 只创建数据根布局并把**新空** DB 迁移到注册表尾部；幂等；
  从不创建/写入 secrets_root；绝不静默 enable-writes（首启持久
  ``maintenance_read_only``）。
- schema 落后（BEHIND）只返回只读/needs_migration 事实，初始化/打开一律
  fail-closed、绝不自动迁移既有 DB；损坏/无法识别文件 → ``unreadable``；
  在用数据根缺库（内容目录非空）拒绝凭空造库。
- 真实 Repository/Application 服务按既有 Port 装配（SQLite/Files/锁/审计/门禁/
  ``MutationRecoveryService``），Web 依赖可直接传给 ``create_app``（真实用户
  resolver + CSRF fail-closed），Worker bundle 与 Web 依赖共享同一 DB/数据根。
- 公开对象 repr / 受控错误不暴露根路径、secret 或凭据。

测试只用 ``tmp_path`` 显式临时数据根与合成依赖；不读取/写入任何正式运行态。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3

import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.mutation.recovery_service import MutationRecoveryService
from commerce_ops.application.system import MaintenanceWriteGate, SystemRuntimeMode
from commerce_ops.application.system.users import UserAccount
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import (
    MediaBlobFileRepository,
    RevisionFileRepository,
)
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMutationUnitOfWork,
    SQLiteUserRepository,
    current_schema_version,
)
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)
from commerce_ops.infrastructure.system import SQLiteSystemStateRepository
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore
from commerce_ops.infrastructure.sqlite.hero_repository import SQLiteHeroVersionRepository
from commerce_ops.infrastructure.sqlite.gallery_repository import (
    SQLiteProductGalleryRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_repository import (
    SQLiteInventoryLedgerRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_cost_repository import (
    SQLitePurchaseCostRepository,
)

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_CSRF = "bootstrap-test-csrf-secret-0123456789abcdef"
_MARKER = "PROD-ROOT-MARKER-7f2a"  # 伪装路径/凭据文本：只作泄漏探针


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _config(tmp_path, name: str = "root") -> RuntimeConfig:
    """一个显式临时数据根配置（data/secrets 分置、绝不嵌套）。"""
    data_root = str(tmp_path / f"{name}-data")
    secrets_root = str(tmp_path / f"{name}-secrets")
    return RuntimeConfig(data_root=data_root, secrets_root=secrets_root)


def _env(data_root: str, secrets_root: str) -> dict[str, str]:
    return {_DATA_ROOT: data_root, _SECRETS_ROOT: secrets_root}


def _account(username: str, role: Role, *, enabled: bool = True) -> UserAccount:
    return UserAccount(
        username=username,
        role=role,
        enabled=enabled,
        created_at=_T0,
        created_by="bootstrap-test",
        updated_at=_T0,
        updated_by="bootstrap-test",
    )


def _craft_behind_db(database_path: str, version: int = 3) -> None:
    """构造一个 schema 落后于注册表尾部的既有 DB（只含台账行；本模块只读它）。"""
    conn = sqlite3.connect(database_path)
    try:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
        conn.commit()
    finally:
        conn.close()


def _raw_read(database_path: str) -> bytes:
    with open(database_path, "rb") as handle:
        return handle.read()


def _seeded_runtime(tmp_path) -> "bootstrap.Runtime":
    """初始化数据根并打开真实 Runtime；预置 alice(viewer)/bob(editor) 用户。"""
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    runtime.user_repository.add(_account("alice", Role.VIEWER))
    runtime.user_repository.add(_account("bob", Role.EDITOR))
    return runtime


# ---------------------------------------------------------------------------
# 1. import 零副作用 / 配置解析
# ---------------------------------------------------------------------------


def test_module_import_has_zero_env_file_network_side_effects(tmp_path) -> None:
    """隔离子进程导入验证：零 env/文件/网络副作用，不引入 web/网络依赖。

    用当前解释器 + ``PYTHONPATH`` 指向 ``commerce-ops/src`` 的子进程（只导入
    ``commerce_ops.cli.bootstrap``，无 pytest 收集污染、不触发网络/缓存）。
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    src = str(Path(__file__).resolve().parents[2] / "src")
    script = (
        "import sys, os;"
        " import commerce_ops.cli.bootstrap as b;"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " assert 'httpx' not in sys.modules;"
        " print('import-ok')"
    )
    probe_dir = tmp_path / "probe"
    env = {
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.environ.get("PATH", ""),
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(probe_dir) if probe_dir.exists() else str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout
    # 导入不创建任何目录/文件（tmp_path 下无探针目录以外的产物）
    assert not probe_dir.exists()


def test_resolve_config_from_mapping_injection() -> None:
    """显式 Mapping 注入：两值规范化；缺失变量 fail-closed 且不泄漏值。"""
    data = "/tmp/x-data"
    secrets = "/tmp/x-secrets"
    config = bootstrap.resolve_config(_env(data, secrets))
    assert isinstance(config, RuntimeConfig)
    assert config.data_root == data and config.secrets_root == secrets

    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.resolve_config({_DATA_ROOT: data})
    error = exc_info.value
    assert error.public_code == "configuration_error"
    assert sorted(error.details["variables"]) == [_SECRETS_ROOT]
    blob = f"{error} | {json.dumps(error.details)}"
    assert data not in blob and "/tmp" not in blob
    assert error.details["reason"] == "missing"


def test_resolve_config_rejects_invalid_values_without_echoing_them() -> None:
    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.resolve_config(_env("/not/absolute", "relative-secrets"))
    blob = f"{exc_info.value} | {json.dumps(exc_info.value.details)}"
    assert "relative-secrets" not in blob
    assert exc_info.value.details["reason"] in ("not_absolute", "invalid")
    # 两个根相同/嵌套也 fail-closed
    with pytest.raises(ConfigurationError):
        bootstrap.resolve_config(_env("/a/data", "/a/data"))


def test_resolve_config_defaults_to_process_environment(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(_DATA_ROOT, str(tmp_path / "env-data"))
    monkeypatch.setenv(_SECRETS_ROOT, str(tmp_path / "env-secrets"))
    config = bootstrap.resolve_config()
    assert config.data_root == str(tmp_path / "env-data")
    assert config.secrets_root == str(tmp_path / "env-secrets")


# ---------------------------------------------------------------------------
# 2. 只读 inspect 与显式 initialize 严格分离
# ---------------------------------------------------------------------------


def test_inspect_is_read_only_and_reports_uninitialized(tmp_path) -> None:
    config = _config(tmp_path)
    facts = bootstrap.inspect_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.NOT_INITIALIZED
    assert facts.layout_ready is False
    assert facts.database_version is None
    assert facts.registry_version == current_schema_version()
    assert facts.needs_initialize is True and facts.needs_migration is False
    # inspect 零写副作用：不创建任何目录/文件
    assert not os.path.exists(config.data_root)
    assert not os.path.exists(config.secrets_root)


def test_inspect_reports_missing_database_when_layout_present(tmp_path) -> None:
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    facts = bootstrap.inspect_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.MISSING_DATABASE
    assert facts.layout_ready is True
    assert facts.needs_initialize is True
    assert not os.path.exists(paths.db_path)


def test_inspect_never_touches_secrets_root(tmp_path) -> None:
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    assert not os.path.exists(config.secrets_root)


def test_initialize_creates_layout_migrates_empty_db_to_registry_tail(tmp_path) -> None:
    config = _config(tmp_path)
    facts = bootstrap.initialize_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.CURRENT
    assert facts.database_version == current_schema_version()
    assert facts.registry_version == current_schema_version()
    assert facts.layout_ready is True
    # 首启持久模式 = maintenance_read_only（绝不静默 enable-writes）
    assert facts.persisted_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    paths = DataPaths(config)
    assert os.path.exists(paths.db_path)
    assert os.path.isdir(paths.revisions_root)
    assert os.path.isdir(paths.media_blobs_root)
    assert not os.path.exists(config.secrets_root)
    # 受管目录 0o700
    assert (os.stat(paths.revisions_root).st_mode & 0o777) == 0o700


def test_initialize_is_idempotent(tmp_path) -> None:
    config = _config(tmp_path)
    first = bootstrap.initialize_runtime(config)
    second = bootstrap.initialize_runtime(config)
    assert second.schema_status is bootstrap.SchemaStatus.CURRENT
    assert second == first
    # 幂等：schema 不推进、不重复迁移（版本仍为注册表尾部）
    database = SQLiteDatabase(DataPaths(config).db_path)
    assert database.schema_version() == current_schema_version()


def test_initialize_recovers_interrupted_bootstrap_on_empty_db_file(tmp_path) -> None:
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    # 中断引导残留：0 字节 db 文件（无任何表）——显式初始化允许收敛到尾部
    open(paths.db_path, "wb").close()
    facts = bootstrap.initialize_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.CURRENT
    assert facts.database_version == current_schema_version()


def test_open_runtime_first_boot_is_maintenance_read_only(tmp_path) -> None:
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert runtime.maintenance_gate is not None
    assert runtime.persisted_state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    # 未 enable 前 runtime 事实仍是 maintenance
    assert runtime.system_state_repository.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    # 打开运行时零持久副作用：锁文件只在进入锁区间时才创建，打开过程绝不造锁文件
    assert not os.path.exists(runtime.data_paths.db_path + ".lock")


def test_open_runtime_fails_closed_before_initialize(tmp_path) -> None:
    config = _config(tmp_path)
    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.open_runtime(config)
    assert exc_info.value.details["reason"] == "not_initialized"
    blob = f"{exc_info.value} | {json.dumps(exc_info.value.details)}"
    assert config.data_root not in blob


# ---------------------------------------------------------------------------
# 3. schema 落后 / 损坏 fail-closed（绝不自动迁移既有 DB）
# ---------------------------------------------------------------------------


def test_schema_behind_reports_read_only_fact_and_refuses_to_migrate(tmp_path) -> None:
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    _craft_behind_db(paths.db_path, version=3)
    before = _raw_read(paths.db_path)
    facts = bootstrap.inspect_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.BEHIND
    assert facts.database_version == 3
    assert facts.registry_version == current_schema_version()
    assert facts.needs_migration is True
    assert facts.persisted_mode is None  # 不可安全读持久状态 → None（调用方 fail-closed）
    # 显式初始化也拒绝：既有 DB 绝不自动迁移
    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.initialize_runtime(config)
    error = exc_info.value
    assert error.details["reason"] == "needs_migration"
    assert error.details["database_version"] == 3
    assert error.details["registry_version"] == current_schema_version()
    blob = f"{error} | {json.dumps(error.details)}"
    assert config.data_root not in blob and "/tmp/" not in blob
    assert _raw_read(paths.db_path) == before  # 数据库文件未被触碰
    assert facts.database_version == 3
    # open 同样 fail-closed
    with pytest.raises(ConfigurationError) as exc_info_open:
        bootstrap.open_runtime(config)
    assert exc_info_open.value.details["reason"] == "needs_migration"


def test_unreadable_database_file_fails_closed_without_touching_it(tmp_path) -> None:
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    garbage = b"definitely not a sqlite database \x00\x01\x02" + _MARKER.encode()
    with open(paths.db_path, "wb") as handle:
        handle.write(garbage)
    facts = bootstrap.inspect_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.UNREADABLE
    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.initialize_runtime(config)
    assert exc_info.value.details["reason"] == "unreadable_database"
    assert _raw_read(paths.db_path) == garbage  # 原样保留
    with pytest.raises(ConfigurationError):
        bootstrap.open_runtime(config)


def test_initialize_refuses_fresh_database_over_nonempty_data_root(tmp_path) -> None:
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    # 在用数据根：存在权威 Revision 内容，但数据库文件缺失/空
    revision_dir = os.path.join(paths.revisions_root, "cal-0001", "rev-0001")
    os.makedirs(revision_dir)
    with open(os.path.join(revision_dir, "product.json"), "w", encoding="utf-8") as handle:
        handle.write("{}")
    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.initialize_runtime(config)
    assert exc_info.value.details["reason"] == "nonempty_data_root"
    assert os.path.exists(os.path.join(revision_dir, "product.json"))


def test_initialize_refuses_fresh_db_file_with_over_nonempty_data_root(tmp_path) -> None:
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    open(paths.db_path, "wb").close()  # 空 db 文件
    os.makedirs(os.path.join(paths.revisions_root, "cal-0002"))
    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap.initialize_runtime(config)
    assert exc_info.value.details["reason"] == "nonempty_data_root"


# ---------------------------------------------------------------------------
# 4. 真实运行时图 / 用户 resolver / Web 依赖
# ---------------------------------------------------------------------------


def test_runtime_graph_is_real_and_repr_hides_paths(tmp_path) -> None:
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    # 共享基础与真实仓库装配（不复制领域规则；全部为既有实现类型）
    assert isinstance(runtime.data_paths, DataPaths)
    assert isinstance(runtime.database, SQLiteDatabase)
    assert isinstance(runtime.revision_files, RevisionFileRepository)
    assert isinstance(runtime.media_blob_files, MediaBlobFileRepository)
    assert isinstance(runtime.journal_repository, SQLiteMutationJournalRepository)
    assert isinstance(runtime.revision_metadata_repository, SQLiteRevisionMetadataRepository)
    assert isinstance(runtime.mutation_unit_of_work, SQLiteMutationUnitOfWork)
    assert isinstance(runtime.audit_repository, SQLiteAuditEventRepository)
    assert isinstance(runtime.system_state_repository, SQLiteSystemStateRepository)
    assert isinstance(runtime.user_repository, SQLiteUserRepository)
    assert isinstance(runtime.maintenance_gate, MaintenanceWriteGate)
    assert isinstance(runtime.recovery_service, MutationRecoveryService)
    # 真实领域仓库单例（同一 Runtime 供 Web/Worker 复用）
    assert isinstance(runtime.channel_store, SQLiteChannelStore)
    assert isinstance(runtime.hero_versions, SQLiteHeroVersionRepository)
    assert isinstance(runtime.product_gallery, SQLiteProductGalleryRepository)
    assert isinstance(runtime.inventory_ledger, SQLiteInventoryLedgerRepository)
    assert isinstance(runtime.purchase_costs, SQLitePurchaseCostRepository)
    # repr 不暴露根路径/数据库路径
    for value in (runtime, runtime.facts, runtime.config, runtime.data_paths, runtime.lock):
        blob = repr(value)
        assert config.data_root not in blob
        assert config.secrets_root not in blob
    assert repr(runtime.data_paths) == "DataPaths()"


def test_user_resolver_is_real_and_fail_closed(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    runtime.user_repository.add(_account("carol", Role.PUBLISHER))
    runtime.user_repository.add(_account("eve", Role.ADMIN, enabled=False))
    resolver = runtime.user_resolver
    assert resolver.resolve("alice") is Role.VIEWER
    assert resolver.resolve("bob") is Role.EDITOR
    assert resolver.resolve("carol") is Role.PUBLISHER
    assert resolver.resolve("eve") is None  # 禁用 → fail-closed
    assert resolver.resolve("mallory") is None  # 未知 → fail-closed
    assert resolver.resolve("bad actor") is None  # 非法 actor → fail-closed
    assert repr(resolver) == "DatabaseUserResolver()"


def test_web_group_blockers_lists_verified_missing_production_symbols() -> None:
    """公开阻塞符号表：只含已核实缺失生产实现的组与符号（绝不 fake/None 冒充）。

    media 与 inventory 均已合入真实生产组合（``cli.media_composition`` /
    ``cli.inventory_composition``，经 ``cli.bootstrap`` 默认装配，见
    ``test_cli_bootstrap_media`` 与 ``test_cli_bootstrap_inventory``），不再出现
    在 blockers；其余两组均做过方法面核实：intake/channel 缺对应生产 Port 实现。
    """
    blockers = bootstrap.web_group_blockers()
    assert set(blockers) == {"intake", "channel"}
    assert "media" not in blockers and "inventory" not in blockers
    for symbol in (
        "IntakeProposalValidationPort",
        "IntakeGenerationConfigResolver",
        "ProductTypeResolver",
        "ProductKeyAllocator",
        "SnapshotFactory",
        "IntakeTemporaryStorage",
        "IntakeRecoveryService",
        "IntakeProductApplyExecutor",
    ):
        assert symbol in blockers["intake"]
    assert "PlanPayloadComposer" in blockers["channel"]
    assert any("ChannelAdapter" in symbol for symbol in blockers["channel"])


def test_web_dependencies_default_requires_all_groups_fail_closed(tmp_path) -> None:
    """默认不再静默返回全 None bundle：缺组即 fail-closed 并给出精确阻塞符号。

    media/inventory 组为真实默认装配，不在缺组集合；intake/channel 仍为 blocker。
    """
    runtime = _seeded_runtime(tmp_path)
    with pytest.raises(ConfigurationError) as exc_info:
        runtime.web_dependencies()
    error = exc_info.value
    assert error.details["reason"] == "unavailable_dependencies"
    assert sorted(error.details["groups"]) == [
        "channel_services",
        "intake_services",
    ]
    blockers = error.details["blockers"]
    assert set(blockers) == {"intake", "channel"}
    assert "IntakeProposalValidationPort" in blockers["intake"]
    assert "PlanPayloadComposer" in blockers["channel"]
    blob = f"{error} | {json.dumps(error.details)}"
    assert _config(tmp_path).data_root not in blob
    # 部分注入也 fail-closed（不允许半启用静默缺口）；media/inventory 已默认装配
    # 故不在缺组集合
    with pytest.raises(ConfigurationError) as exc_info_partial:
        runtime.web_dependencies(csrf_secret=_CSRF)
    assert exc_info_partial.value.details["reason"] == "unavailable_dependencies"
    assert "media_services" not in exc_info_partial.value.details["groups"]
    assert "inventory_services" not in exc_info_partial.value.details["groups"]


def test_web_dependencies_explicit_partial_allows_empty_web(tmp_path) -> None:
    """显式 require_all_groups=False 才允许部分/空 Web（不静默）。

    media/inventory 组属真实默认装配随 partial 一起给出（真实非 None bundle），
    未注入的 intake/channel 保持 None（详见 ``test_cli_bootstrap_media`` 与
    ``test_cli_bootstrap_inventory``）。
    """
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(require_all_groups=False)
    kwargs = deps.to_create_app_kwargs()
    assert kwargs["csrf_secret"] is None  # 未显式注入 secret → 写面关闭
    assert kwargs["intake_services"] is None
    assert kwargs["channel_services"] is None
    # media/inventory 组默认装配真实非 None bundle（字段完整生产服务，绝不
    # None/fake）
    from commerce_ops.web.api import InventoryApiServices, MediaApiServices

    media = kwargs["media_services"]
    assert isinstance(media, MediaApiServices)
    assert media.detail_action is not None
    assert media.gallery_upload is not None
    assert media.gallery_query is not None
    assert media.hero_query is not None
    assert media.hero_mutation is not None
    assert media.workspace_query is not None
    inventory = kwargs["inventory_services"]
    assert isinstance(inventory, InventoryApiServices)
    assert inventory.inventory_query is not None
    assert inventory.inventory_commands is not None
    assert inventory.allocation_query is not None
    assert inventory.allocation_commands is not None
    assert inventory.product_workspace_query is not None
    # 缺省只信回环代理；允许 Host 空集（fail-closed，须显式放行）
    assert kwargs["trusted_proxy_hosts"] == {"127.0.0.1", "::1"}
    assert kwargs["allowed_hosts"] == frozenset()
    assert kwargs["csrf_max_age_seconds"] > 0
    deps_hosts = runtime.web_dependencies(
        require_all_groups=False,
        allowed_hosts={"TESTserver", " 127.0.0.1 "},
        trusted_proxy_hosts={"TestClient", "::1"},
    )
    assert deps_hosts.allowed_hosts == {"testserver", "127.0.0.1"}
    assert deps_hosts.trusted_proxy_hosts == {"testclient", "::1"}


def test_web_dependencies_accept_only_explicit_csrf_value_or_provider(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    by_value = runtime.web_dependencies(require_all_groups=False, csrf_secret=_CSRF)
    assert by_value.csrf_secret == _CSRF
    seen = []

    def provider() -> bytes:
        seen.append(1)
        return _CSRF.encode("utf-8")

    by_provider = runtime.web_dependencies(require_all_groups=False, csrf_secret_provider=provider)
    assert by_provider.csrf_secret == _CSRF.encode("utf-8")
    assert len(seen) == 1  # 恰好调用一次
    # 冲突 / 类型不符 fail-closed
    with pytest.raises(ConfigurationError) as exc:
        runtime.web_dependencies(require_all_groups=False, csrf_secret=_CSRF, csrf_secret_provider=provider)
    assert exc.value.details["reason"] == "conflicting_secrets"
    with pytest.raises(ConfigurationError) as exc:
        runtime.web_dependencies(require_all_groups=False, csrf_secret_provider=lambda: 42)
    assert exc.value.details["reason"] == "invalid_secret"
    with pytest.raises(ConfigurationError) as exc:
        runtime.web_dependencies(require_all_groups=False, csrf_secret=123)
    assert exc.value.details["reason"] == "invalid_secret"


def test_web_dependencies_reject_wrong_group_bundle_shapes(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    for label in ("intake_services", "media_services", "inventory_services", "channel_services"):
        with pytest.raises(ConfigurationError) as exc:
            runtime.web_dependencies(require_all_groups=False, csrf_secret=_CSRF, **{label: object()})
        assert exc.value.details["reason"] == "dependency_invalid"
        assert exc.value.details["field"] == label


def test_web_dependencies_repr_never_leaks_secret_or_paths(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient"},
    )
    blob = repr(deps)
    config = _config(tmp_path)
    assert _CSRF not in blob
    assert config.data_root not in blob
    assert "users=<redacted>" in blob and "csrf_secret=<redacted>" in blob
    # 无 secret 的缺省依赖同样不回显路径
    assert "<redacted>" in repr(runtime.web_dependencies(require_all_groups=False))
    # 公开字符串面（str/repr）一致；kwargs 字典是传给 create_app 的载体，secret
    # 必须原样在内（本断言只针对公开 repr 面）。
    assert str(deps) == blob
    assert _CSRF not in blob


def test_web_dependencies_forward_to_create_app_with_real_resolver_and_csrf(
    tmp_path,
) -> None:
    """Web bundle 可直接传给 create_app：真实 DB 身份解析 + CSRF fail-closed。"""
    from fastapi import Depends, Request  # noqa: F401
    from fastapi.testclient import TestClient  # noqa: F401
    from commerce_ops.web import (  # noqa: F401
        X_AUTHENTICATED_USER,
        X_CSRF_TOKEN,
        X_IDEMPOTENCY_KEY,
        create_app,
        require_capability,
    )
    from commerce_ops.application.contracts import Capability

    runtime = _seeded_runtime(tmp_path)

    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=None,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    app = create_app(**deps.to_create_app_kwargs())
    _mount_probe(app, suffix="1")

    # 未携带身份 → 401（中间件）；真实 resolver：alice/bob 解析到既有用户
    with TestClient(app) as client:
        err = _error(client, "get", "/probe-read-1")
        assert err["details"]["reason"] == "missing_header"
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        data = client.get("/probe-read-1").json()["data"]
        assert data["actor"] == "alice"
    with TestClient(app, headers={X_AUTHENTICATED_USER: "mallory"}) as client:
        err = _error(client, "get", "/probe-read-1")
        assert err["details"]["reason"] == "unknown_user"
    # CSRF secret 未注入 → 写面 fail-closed（csrf_unavailable），即使带任意 token
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
        resp = client.post(
            "/probe-write-1",
            headers={
                X_IDEMPOTENCY_KEY: "req-csrf-off",
                X_CSRF_TOKEN: "any-token",
                "Origin": "http://testserver",
            },
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["details"]["reason"] == "csrf_unavailable"

    # 显式注入 CSRF secret → token 流程可用；bob(editor) 可写、alice(viewer) 被拒
    deps_on = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    app_on = create_app(**deps_on.to_create_app_kwargs())
    _mount_probe(app_on, suffix="2")
    with TestClient(app_on, headers={X_AUTHENTICATED_USER: "bob"}) as client:
        token = app_on.state.csrf.issue(actor="bob", host="testserver")
        resp = client.post(
            "/probe-write-2",
            headers={
                X_IDEMPOTENCY_KEY: "req-csrf-on",
                X_CSRF_TOKEN: token,
                "Origin": "http://testserver",
            },
        )
        assert resp.status_code == 200
        page = client.get("/")
        assert _CSRF not in page.text  # secret 不进任何响应
    with TestClient(app_on, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        token = app_on.state.csrf.issue(actor="alice", host="testserver")
        resp = client.post(
            "/probe-write-2",
            headers={
                X_IDEMPOTENCY_KEY: "req-viewer",
                X_CSRF_TOKEN: token,
                "Origin": "http://testserver",
            },
        )
        assert resp.status_code == 403  # viewer 无 product.write（能力门禁，非 CSRF）


# ---------------------------------------------------------------------------
# 5. Worker bundle 与三入口同根
# ---------------------------------------------------------------------------


def test_worker_bundle_reuses_same_database_data_root_and_execution_services(
    tmp_path,
) -> None:
    runtime = _seeded_runtime(tmp_path)
    runtime.web_dependencies(require_all_groups=False, csrf_secret=_CSRF)
    bundle = runtime.worker_bundle()
    # 同一 DB / 数据根（与 Web 依赖同源）
    assert bundle.database is runtime.database
    assert bundle.data_paths is runtime.data_paths
    assert bundle.config is runtime.config
    assert bundle.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    # 既有执行服务复用（同一实例，不复制）
    assert bundle.recovery_service is runtime.recovery_service
    assert bundle.maintenance_gate is runtime.maintenance_gate
    assert bundle.lock is runtime.lock
    assert bundle.user_repository is runtime.user_repository
    assert bundle.audit_repository is runtime.audit_repository
    # 真实领域仓库单例共享（Worker 执行服务可直接装配；同一 DB/数据根）
    assert bundle.channel_store is runtime.channel_store
    assert bundle.hero_versions is runtime.hero_versions
    assert bundle.product_gallery is runtime.product_gallery
    assert bundle.inventory_ledger is runtime.inventory_ledger
    assert bundle.purchase_costs is runtime.purchase_costs
    # 启动恢复：委托既有 MutationRecoveryService（空库零 pending → 零动作）
    summary = bundle.recover_pending()
    assert summary.scanned == 0
    assert summary.items == ()
    assert summary.requires_attention is False
    # repr 不含路径/凭据
    tmp_root = str(tmp_path)
    for value in (bundle, runtime.user_resolver, bootstrap.SystemClock()):
        blob = repr(value)
        assert tmp_root not in blob and _MARKER not in blob


def test_recovery_service_wiring_reuses_real_ports_and_does_not_create_writes(
    tmp_path,
) -> None:
    """真实恢复服务按既有 Port 装配；无 pending 时不产生任何业务写入。"""
    runtime = _seeded_runtime(tmp_path)
    journal = runtime.journal_repository
    assert journal.list_pending() == ()
    audit_before = runtime.audit_repository.list(limit=100)
    bundle = runtime.worker_bundle()
    summary = bundle.recover_pending()
    assert summary.scanned == 0
    audit_after = runtime.audit_repository.list(limit=100)
    assert audit_after == audit_before  # 零审计写入
    assert journal.list_pending() == ()


def test_three_entrypoints_resolve_the_same_data_root(tmp_path) -> None:
    """CLI/Web/Worker 三入口（本任务契约面）解析到同一数据根/同一 DB 文件。"""
    data_root = str(tmp_path / "shared-data")
    secrets_root = str(tmp_path / "shared-secrets")
    environ = _env(data_root, secrets_root)
    # 每个入口各自独立解析配置（同一进程环境注入，得到同一规范化根）
    cli_config = bootstrap.resolve_config(environ)
    web_config = bootstrap.resolve_config(environ)
    worker_config = bootstrap.resolve_config(environ)
    assert cli_config == web_config == worker_config
    bootstrap.initialize_runtime(cli_config)
    # 两个独立 Runtime（模拟 web 进程与 worker 进程）指向同一 DB 文件
    web_runtime = bootstrap.open_runtime(web_config)
    worker_runtime = bootstrap.open_runtime(worker_config)
    assert web_runtime.data_paths.db_path == worker_runtime.data_paths.db_path
    assert web_runtime.facts.database_version == current_schema_version()
    # worker 进程 bundle 与 web 进程依赖共享同一数据根事实（跨实例根一致）
    assert worker_runtime.worker_bundle().data_paths.db_path == web_runtime.data_paths.db_path
    assert web_runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert worker_runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY


def test_runtime_error_surfaces_never_leak_paths_or_markers(tmp_path) -> None:
    """受控错误 / repr / facts 的公开面不含数据根路径或凭据文本。"""
    config = _config(tmp_path)
    paths = DataPaths(config)
    paths.initialize()
    _craft_behind_db(paths.db_path, version=2)
    try:
        bootstrap.open_runtime(config)
        raise AssertionError("expected needs_migration")
    except ConfigurationError as exc:
        blob = f"{exc} | {exc!r} | {json.dumps(exc.details)}"
        assert config.data_root not in blob
        assert config.secrets_root not in blob
        assert _MARKER not in blob
    facts = bootstrap.inspect_runtime(config)
    assert config.data_root not in repr(facts)
    assert _MARKER not in repr(facts)
    assert str(facts.database_version) == "2"


# ---------------------------------------------------------------------------
# Web 探针装配（复用既有安全中间件/ExecutionContext，不属于业务路由）
# ---------------------------------------------------------------------------


def _load_web_names() -> None:
    """惰性装载 web/FastAPI 符号到模块全局（供惰性注解解析；不污染收集期）。

    本模块使用 ``from __future__ import annotations``，FastAPI 依赖类型注解的
    **模块全局**名称解析，因此与既有 Web fixture 一致把按需导入的符号写回
    ``globals()``。
    """
    from fastapi import Depends, Request  # noqa: F401
    from commerce_ops.web import require_capability  # noqa: F401
    from commerce_ops.application.contracts import Capability  # noqa: F401

    g = globals()
    for name in ("Depends", "Request", "require_capability", "Capability"):
        if name not in g:
            g[name] = locals()[name]


def _mount_probe(app: object, *, suffix: str) -> None:
    """挂载最小读写探针：证明身份解析/CSRF/能力链路的读可用与写被拒。"""
    _load_web_names()

    @app.get(f"/probe-read-{suffix}")
    def probe_read(request: Request, ctx=Depends(require_capability(Capability.READ))) -> dict:
        return {"data": {"actor": ctx.actor}}

    @app.post(f"/probe-write-{suffix}")
    def probe_write(ctx=Depends(require_capability(Capability.PRODUCT_WRITE))) -> dict:
        return {"data": {"ok": True}}


def _error(client: object, method: str, path: str) -> dict:
    resp = getattr(client, method)(path)
    assert resp.status_code < 500
    body = resp.json()
    assert set(body) == {"error"}
    return body["error"]
