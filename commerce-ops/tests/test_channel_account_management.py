"""渠道账户配置 Application 服务测试（S7 渠道账户配置）。

覆盖（真实 tmp_path 临时数据根 + 合成值；确定性小规模正反例，无 fuzz）：

- Admin 能力门禁、维护只读门禁（``channel.account.write``）在任何存储 IO 前生效；
- 创建/更新/幂等重放（同配置不产生重复账号、不重复写库、不追加审计）；
- 身份不可改写（channel 漂移 → ``ConflictError``；``channel_account_key`` 为主键）；
- ``status=None`` 保留既有状态（已停用账号不被静默重新启用）；
- 按渠道 ``config_profile`` 明确校验（Mercado ``listing_type_id`` 官方值、Paris
  HTTPS ``public_base_url``/``bff_base_url``），敏感键与未知键拒绝；
- ``credential_ref`` 只接受与 ``CredentialStore`` 同规则的不透明引用；
- 审计与账号行**同一事务**：审计追加失败（重复 event_id）整体回滚、账号零变化；
  每次真实变化独立留痕（``A→B→A`` 记 3 条）、重复无变化不追加；注入审计要求
  store 提供原子复合写；
- 真实 ``SQLiteChannelStore`` 持久化后可由既有 ``ChannelQueryService``（channel
  overview 的读取面）读到。

敏感路径声明：只使用 ``tmp_path`` 临时数据根与合成值；不触碰正式 workspace /
state / secrets / 日志 / 网络 / 渠道 API。
"""

from __future__ import annotations

import datetime as dt
import itertools
from collections.abc import Sequence

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.account_management import (
    CHANNEL_ACCOUNT_WRITE_OPERATION,
    ChannelAccountManagementService,
)
from commerce_ops.application.channel.services import (
    ChannelCommandService,
    ChannelQueryService,
)
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    PermissionDeniedError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteChannelStore, SQLiteDatabase

_ENV_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_ENV_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_ML_CONFIG = {"listing_type_id": "gold_special", "site_id": "MLC"}
_PARIS_CONFIG = {"public_base_url": "https://paris.example.test/api"}
_FIXED_TS = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _temp_roots(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """显式临时数据根（测试纪律；本套用例不读取 env，仅作确定性隔离）。"""
    monkeypatch.setenv(_ENV_DATA_ROOT, str(tmp_path / "data"))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(tmp_path / "secrets"))


# ---------------------------------------------------------------------------
# 替身与真实环境
# ---------------------------------------------------------------------------


class FakeAccountStore:
    """窄 ``ChannelAccountStore`` 内存替身（list/get/save；无原子审计面）。"""

    def __init__(self) -> None:
        self._accounts: dict[str, object] = {}
        self.save_calls = 0

    def list_accounts(self) -> Sequence[object]:
        return tuple(self._accounts[key] for key in sorted(self._accounts))

    def get_account(self, channel_account_key):  # type: ignore[no-untyped-def]
        return self._accounts.get(channel_account_key)

    def save_account(self, account) -> None:  # type: ignore[no-untyped-def]
        self.save_calls += 1
        self._accounts[account.channel_account_key] = account


class FakeWriteGate:
    """``ChannelWriteGate`` 替身：可切换维护只读拒绝并记录 operation token。"""

    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.operations: list[str] = []

    def require_write_allowed(self, context: object, operation: str) -> None:
        self.operations.append(operation)
        if not self.allowed:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )


class FakeAuditRepository:
    """``AuditEventRepository`` 内存替身（仅用于构造期形状校验反例）。"""

    def __init__(self) -> None:
        self.events: dict[str, object] = {}

    def append(self, event) -> None:  # type: ignore[no-untyped-def]
        self.events[event.event_id] = event

    def get(self, event_id: str):  # type: ignore[no-untyped-def]
        return self.events.get(event_id)

    def list(self, *, limit: int):  # type: ignore[no-untyped-def]
        return tuple(tuple(self.events.values())[:limit])


def admin_context(actor: str = "admin:cli") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )


def viewer_context(actor: str = "viewer:cli") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.VIEWER),
    )


def build_service(
    *,
    store: object | None = None,
    gate: FakeWriteGate | None = None,
) -> tuple[ChannelAccountManagementService, FakeAccountStore, FakeWriteGate]:
    fake_store = store if store is not None else FakeAccountStore()
    fake_gate = gate if gate is not None else FakeWriteGate()
    service = ChannelAccountManagementService(
        store=fake_store,  # type: ignore[arg-type]
        write_gate=fake_gate,
    )
    return service, fake_store, fake_gate  # type: ignore[return-value]


def real_store(tmp_path) -> SQLiteChannelStore:  # type: ignore[no-untyped-def]
    database = SQLiteDatabase(str(tmp_path / "commerce-ops.sqlite3"))
    database.migrate()
    return SQLiteChannelStore(database)


def real_env(tmp_path):  # type: ignore[no-untyped-def]
    database = SQLiteDatabase(str(tmp_path / "commerce-ops.sqlite3"))
    database.migrate()
    return SQLiteChannelStore(database), SQLiteAuditEventRepository(database)


def seeded_event(event_id: str, object_id: str = "other") -> AuditEvent:
    return AuditEvent.from_context(
        admin_context(),
        event_id=event_id,
        action="channel.account.upsert",
        object_type="channel.account",
        object_id=object_id,
        result=AuditResult.SUCCESS,
        occurred_at=_FIXED_TS,
    )


# ---------------------------------------------------------------------------
# 创建 / 更新 / 幂等
# ---------------------------------------------------------------------------


def test_upsert_creates_mercadolibre_account() -> None:
    service, store, gate = build_service()
    result = service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="longsee-cl",
        display_name="Longsee Chile",
        credential_ref="ml-longsee-cl",
        config_profile=_ML_CONFIG,
    )
    assert result.created is True and result.changed is True
    assert result.account.channel_account_key == "longsee-cl"
    assert result.account.channel.value == "mercado_libre"
    assert result.account.status.value == "enabled"  # 新建缺省 enabled
    assert dict(result.account.config_profile) == _ML_CONFIG
    assert gate.operations == [CHANNEL_ACCOUNT_WRITE_OPERATION]
    assert store.save_calls == 1
    public = result.to_public()
    assert public["created"] is True and public["changed"] is True
    assert "credential_ref" in public


def test_upsert_is_idempotent_and_does_not_duplicate() -> None:
    service, store, _gate = build_service()
    kwargs = dict(
        channel="mercado_libre",
        channel_account_key="longsee-cl",
        display_name="Longsee Chile",
        credential_ref="ml-longsee-cl",
        config_profile=_ML_CONFIG,
    )
    first = service.upsert_account(admin_context(), **kwargs)
    second = service.upsert_account(admin_context(), **kwargs)
    assert first.created is True and first.changed is True
    assert second.created is False and second.changed is False
    assert second.account == first.account
    assert store.save_calls == 1
    assert len(tuple(store.list_accounts())) == 1


def test_upsert_updates_mutable_fields_and_keeps_created_at() -> None:
    service, store, _gate = build_service()
    created = service.upsert_account(
        admin_context(),
        channel="paris",
        channel_account_key="paris-main",
        display_name="Paris Main",
        credential_ref="paris-ref-1",
        config_profile=_PARIS_CONFIG,
    )
    updated = service.upsert_account(
        admin_context(),
        channel="paris",
        channel_account_key="paris-main",
        display_name="Paris Main Renamed",
        credential_ref="paris-ref-2",
        status="disabled",
        config_profile={"public_base_url": "https://paris.example.test/v2"},
    )
    assert updated.created is False and updated.changed is True
    assert updated.account.display_name == "Paris Main Renamed"
    assert updated.account.credential_ref == "paris-ref-2"
    assert updated.account.status.value == "disabled"
    assert updated.account.created_at == created.account.created_at
    assert store.save_calls == 2


def test_upsert_omitted_config_preserves_existing_profile() -> None:
    service, _store, _gate = build_service()
    service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-1",
        display_name="ML 1",
        credential_ref="ref-1",
        config_profile=_ML_CONFIG,
    )
    updated = service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-1",
        display_name="ML 1 renamed",
        credential_ref="ref-1",
    )
    assert dict(updated.account.config_profile) == _ML_CONFIG


def test_upsert_status_none_preserves_disabled_account() -> None:
    service, _store, _gate = build_service()
    service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-1",
        display_name="ML 1",
        credential_ref="ref-1",
        status="disabled",
        config_profile=_ML_CONFIG,
    )
    updated = service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-1",
        display_name="ML 1 renamed",
        credential_ref="ref-1",
    )
    # status=None 保留现状：绝不静默重新启用已停用账号。
    assert updated.account.status.value == "disabled"


def test_upsert_explicit_status_reenables_account() -> None:
    service, _store, _gate = build_service()
    service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-1",
        display_name="ML 1",
        credential_ref="ref-1",
        status="disabled",
        config_profile=_ML_CONFIG,
    )
    updated = service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-1",
        display_name="ML 1",
        credential_ref="ref-1",
        status="enabled",
    )
    assert updated.account.status.value == "enabled"


def test_upsert_rejects_channel_identity_change() -> None:
    service, _store, _gate = build_service()
    service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="shared-key",
        display_name="Shared",
        credential_ref="ref-1",
        config_profile=_ML_CONFIG,
    )
    with pytest.raises(ConflictError) as excinfo:
        service.upsert_account(
            admin_context(),
            channel="paris",
            channel_account_key="shared-key",
            display_name="Shared",
            credential_ref="ref-1",
            config_profile=_PARIS_CONFIG,
        )
    assert excinfo.value.details.get("reason") == "account_channel_immutable"


# ---------------------------------------------------------------------------
# 门禁与能力
# ---------------------------------------------------------------------------


def test_upsert_requires_admin_capability() -> None:
    service, store, gate = build_service()
    with pytest.raises(PermissionDeniedError) as excinfo:
        service.upsert_account(
            viewer_context(),
            channel="mercado_libre",
            channel_account_key="ml-1",
            display_name="ML 1",
            credential_ref="ref-1",
            config_profile=_ML_CONFIG,
        )
    assert excinfo.value.details.get("reason") == "admin_required"
    assert gate.operations == []
    assert store.save_calls == 0


def test_upsert_denied_in_maintenance_before_any_store_io() -> None:
    gate = FakeWriteGate(allowed=False)
    store = FakeAccountStore()
    service = ChannelAccountManagementService(store=store, write_gate=gate)
    with pytest.raises(PermissionDeniedError) as excinfo:
        service.upsert_account(
            admin_context(),
            channel="mercado_libre",
            channel_account_key="ml-1",
            display_name="ML 1",
            credential_ref="ref-1",
            config_profile=_ML_CONFIG,
        )
    assert excinfo.value.details.get("reason") == "maintenance_read_only"
    assert gate.operations == [CHANNEL_ACCOUNT_WRITE_OPERATION]
    assert store.save_calls == 0


def test_upsert_rejects_non_execution_context() -> None:
    service, store, _gate = build_service()
    with pytest.raises(InvalidArgumentError):
        service.upsert_account(
            object(),
            channel="mercado_libre",
            channel_account_key="ml-1",
            display_name="ML 1",
            credential_ref="ref-1",
            config_profile=_ML_CONFIG,
        )
    assert store.save_calls == 0


# ---------------------------------------------------------------------------
# 字段校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"config_profile": {"listing_type_id": "not_official"}}, "listing_type_invalid"),
        ({"config_profile": {"site_id": "MLC"}}, "missing"),
        ({"config_profile": {"listing_type_id": "gold_special", "extra": "x"}}, "unsupported_key"),
        ({"config_profile": {"listing_type_id": "gold_special", "api_token": "x"}}, "sensitive_key"),
    ],
)
def test_upsert_rejects_invalid_mercadolibre_config(
    kwargs: dict[str, object], reason: str
) -> None:
    service, store, _gate = build_service()
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.upsert_account(
            admin_context(),
            channel="mercado_libre",
            channel_account_key="ml-1",
            display_name="ML 1",
            credential_ref="ref-1",
            **kwargs,
        )
    assert excinfo.value.details.get("reason") == reason
    assert store.save_calls == 0


def test_upsert_rejects_missing_mercadolibre_config_for_new_account() -> None:
    service, _store, _gate = build_service()
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.upsert_account(
            admin_context(),
            channel="mercado_libre",
            channel_account_key="ml-1",
            display_name="ML 1",
            credential_ref="ref-1",
        )
    assert excinfo.value.details.get("reason") == "missing"


@pytest.mark.parametrize(
    "config_profile",
    [
        {},
        {"bff_base_url": "https://paris.example.test/bff"},
        {"public_base_url": "http://paris.example.test"},
        {"public_base_url": "https://paris.example.test?x=1"},
        {"public_base_url": "https://user:pass@paris.example.test"},
        {"public_base_url": "https://paris.example.test", "secret_key": "x"},
    ],
)
def test_upsert_rejects_invalid_paris_config(config_profile: dict[str, str]) -> None:
    service, store, _gate = build_service()
    with pytest.raises(InvalidArgumentError):
        service.upsert_account(
            admin_context(),
            channel="paris",
            channel_account_key="paris-1",
            display_name="Paris 1",
            credential_ref="ref-1",
            config_profile=config_profile,
        )
    assert store.save_calls == 0


def test_upsert_accepts_paris_config_with_optional_bff_url() -> None:
    service, _store, _gate = build_service()
    result = service.upsert_account(
        admin_context(),
        channel="paris",
        channel_account_key="paris-1",
        display_name="Paris 1",
        credential_ref="ref-1",
        config_profile={
            "public_base_url": "https://paris.example.test/api",
            "bff_base_url": "https://paris.example.test/bff",
        },
    )
    assert result.created is True


@pytest.mark.parametrize("credential_ref", ["", " has-space", "../escape", "a/b", "a:b", "."])
def test_upsert_validates_credential_ref(credential_ref: str) -> None:
    service, store, _gate = build_service()
    with pytest.raises(InvalidArgumentError):
        service.upsert_account(
            admin_context(),
            channel="mercado_libre",
            channel_account_key="ml-1",
            display_name="ML 1",
            credential_ref=credential_ref,
            config_profile=_ML_CONFIG,
        )
    assert store.save_calls == 0


# ---------------------------------------------------------------------------
# 审计：同事务原子性 + 每次真实变化独立留痕
# ---------------------------------------------------------------------------


def test_audit_repository_requires_atomic_store() -> None:
    with pytest.raises(InvalidArgumentError):
        ChannelAccountManagementService(
            store=FakeAccountStore(),
            write_gate=FakeWriteGate(),
            audit_repository=FakeAuditRepository(),  # type: ignore[arg-type]
        )


def test_upsert_audit_is_atomic_on_create(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store, audit = real_env(tmp_path)
    audit.append(seeded_event("fixed-event"))
    service = ChannelAccountManagementService(
        store=store,
        write_gate=FakeWriteGate(),
        audit_repository=audit,
        event_id_factory=lambda: "fixed-event",
    )
    with pytest.raises(ConflictError):
        service.upsert_account(
            admin_context(),
            channel="mercado_libre",
            channel_account_key="ml-atomic",
            display_name="ML Atomic",
            credential_ref="ref-1",
            config_profile=_ML_CONFIG,
        )
    # 审计追加失败 → 账号行与审计同一事务整体回滚：账号零变化。
    assert store.get_account("ml-atomic") is None


def test_upsert_audit_is_atomic_on_update(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store, audit = real_env(tmp_path)
    service = ChannelAccountManagementService(store=store, write_gate=FakeWriteGate())
    service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-upd",
        display_name="Before",
        credential_ref="ref-1",
        config_profile=_ML_CONFIG,
    )
    audit.append(seeded_event("dup-event"))
    failing = ChannelAccountManagementService(
        store=store,
        write_gate=FakeWriteGate(),
        audit_repository=audit,
        event_id_factory=lambda: "dup-event",
    )
    with pytest.raises(ConflictError):
        failing.upsert_account(
            admin_context(),
            channel="mercado_libre",
            channel_account_key="ml-upd",
            display_name="After",
            credential_ref="ref-1",
            config_profile=_ML_CONFIG,
        )
    assert store.get_account("ml-upd").display_name == "Before"  # 账号行未改变


def test_upsert_records_each_real_change_and_skips_no_change(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store, audit = real_env(tmp_path)
    counter = itertools.count(1)
    service = ChannelAccountManagementService(
        store=store,
        write_gate=FakeWriteGate(),
        audit_repository=audit,
        event_id_factory=lambda: f"evt-{next(counter)}",
    )
    kwargs = dict(
        channel="mercado_libre",
        channel_account_key="ml-aba",
        credential_ref="ref-1",
        config_profile=_ML_CONFIG,
    )
    service.upsert_account(admin_context(), display_name="A", **kwargs)
    service.upsert_account(admin_context(), display_name="B", **kwargs)
    service.upsert_account(admin_context(), display_name="A", **kwargs)
    # A→B→A：每次真实变化各自独立留痕（内容哈希会让第三次变化漏记）。
    events = audit.list(limit=10)
    assert len(events) == 3
    assert len({event.event_id for event in events}) == 3
    # 重复无变化：不写库、不追加审计。
    replay = service.upsert_account(admin_context(), display_name="A", **kwargs)
    assert replay.created is False and replay.changed is False
    assert len(audit.list(limit=10)) == 3


def test_upsert_without_audit_repository_is_supported() -> None:
    service, _store, _gate = build_service()
    result = service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-no-audit",
        display_name="ML No Audit",
        credential_ref="ref-1",
        config_profile=_ML_CONFIG,
    )
    assert result.created is True


# ---------------------------------------------------------------------------
# 真实 SQLite 持久化 + 既有只读查询面
# ---------------------------------------------------------------------------


def test_sqlite_store_persists_and_query_service_reads_account(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = real_store(tmp_path)
    service = ChannelAccountManagementService(store=store, write_gate=FakeWriteGate())
    result = service.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="longsee-cl",
        display_name="Longsee Chile",
        credential_ref="ml-longsee-cl",
        config_profile=_ML_CONFIG,
    )
    assert result.created is True
    # 既有 overview 读取面（ChannelQueryService）读到同一持久化账号。
    query = ChannelQueryService(store=store)
    accounts = query.list_accounts(viewer_context())
    assert [account.channel_account_key for account in accounts] == ["longsee-cl"]
    assert query.get_account(viewer_context(), "longsee-cl").display_name == "Longsee Chile"
    # 重开进程视角（同一 DB 新连接）仍可见。
    reopened = ChannelQueryService(
        store=SQLiteChannelStore(SQLiteDatabase(str(tmp_path / "commerce-ops.sqlite3")))
    )
    assert len(tuple(reopened.list_accounts(viewer_context()))) == 1


def test_command_service_upsert_account_delegates_to_management(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = real_store(tmp_path)
    commands = ChannelCommandService(store=store, write_gate=FakeWriteGate())
    result = commands.upsert_account(
        admin_context(),
        channel="mercado_libre",
        channel_account_key="ml-cmd",
        display_name="ML Command",
        credential_ref="ref-cmd",
        config_profile=_ML_CONFIG,
    )
    assert result.created is True
    assert store.get_account("ml-cmd") is not None


def test_command_service_upsert_requires_admin(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = real_store(tmp_path)
    commands = ChannelCommandService(store=store, write_gate=FakeWriteGate())
    with pytest.raises(PermissionDeniedError):
        commands.upsert_account(
            viewer_context(),
            channel="mercado_libre",
            channel_account_key="ml-cmd",
            display_name="ML Command",
            credential_ref="ref-cmd",
            config_profile=_ML_CONFIG,
        )
    assert store.get_account("ml-cmd") is None
