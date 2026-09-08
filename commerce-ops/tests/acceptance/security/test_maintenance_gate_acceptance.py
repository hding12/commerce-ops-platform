"""S7-03A 维护只读门禁跨模块验收：业务写在任何 IO 前被拒绝。

范围与定位：

- 把**真实** ``MaintenanceWriteGate``（application.system）接到各领域模块公开的
  operation token 与一个**真实写服务**（``GalleryUploadService``，
  application.media）上，验证两类跨模块不变量：
  1. 维护只读模式下，任何业务写 operation（media/inventory/allocation/channel/
     product 族）都被门禁拒绝，而 allowlist 维护操作（system.status/doctor/
     backup）精确放行；
  2. 拒绝发生在**任何业务 IO 之前**（用记录型假依赖断言服务依赖零调用），
     capability 授权失败先于维护门禁、维护门禁先于存储写入。
- 全部用内存假实现 / tmp 合成值；不读运行态，不调用真实 Provider/Repository。
"""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import sys as _sys
from typing import Any

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.media.gallery_service import (
    GALLERY_REGISTER_OPERATION,
    GalleryImageFacts,
    GalleryRegistrationResult,
    GalleryUploadCommand,
    GalleryUploadService,
)
from commerce_ops.application.system import (
    MAINTENANCE_READ_ONLY_ALLOWLIST,
    SystemRuntimeMode,
    SystemRuntimeState,
    WriteEnablePreconditions,
)

_HELPERS_FILE = pathlib.Path(__file__).resolve().parent / "_helpers.py"
_SPEC = importlib.util.spec_from_file_location("security_acceptance_helpers", _HELPERS_FILE)
assert _SPEC is not None and _SPEC.loader is not None
helpers = importlib.util.module_from_spec(_SPEC)
_sys.modules["security_acceptance_helpers"] = helpers
assert _SPEC.loader is not None
_SPEC.loader.exec_module(helpers)

utc_after = helpers.utc_after
make_context = helpers.make_context
build_memory_write_gate = helpers.build_memory_write_gate
MemorySystemStateRepository = helpers.MemorySystemStateRepository
MemoryStateAuditRepository = helpers.MemoryStateAuditRepository
MemoryAuditRepository = helpers.MemoryAuditRepository

T0 = utc_after(0)
_ADMIN_CLI = make_context("dana.admin", Role.ADMIN, source=Source.CLI)
_EDITOR = make_context("bob.editor", Role.EDITOR, idempotency_key="req-0001")
_VIEWER = make_context("alice.viewer", Role.VIEWER, idempotency_key="req-0001")

#: 各领域模块公开的业务写 operation token（代表覆盖：media×3、inventory×5、
#: allocation×1、channel×1、product apply×1）。断言它们全部被维护门禁拒绝，
#: 结构上保证「维护只读 = 任何业务写被拒」的跨模块一致性。
from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION
from commerce_ops.application.inventory.allocation_service import ALLOCATION_WRITE_OPERATION
from commerce_ops.application.inventory.service import (  # noqa: E402
    INVENTORY_COST_RECORD_OPERATION,
    INVENTORY_ISSUE_OPERATION,
    INVENTORY_RECEIVE_OPERATION,
    INVENTORY_RECLASSIFY_OPERATION,
    INVENTORY_STOCKTAKE_OPERATION,
)
from commerce_ops.application.media.detail_service import DETAIL_MEDIA_OPERATION
from commerce_ops.application.media.hero_service import HERO_MUTATION_OPERATION
from commerce_ops.application.product.apply import PRODUCT_APPLY_OPERATION

BUSINESS_WRITE_OPERATIONS = (
    HERO_MUTATION_OPERATION,
    DETAIL_MEDIA_OPERATION,
    GALLERY_REGISTER_OPERATION,
    INVENTORY_RECEIVE_OPERATION,
    INVENTORY_ISSUE_OPERATION,
    INVENTORY_STOCKTAKE_OPERATION,
    INVENTORY_RECLASSIFY_OPERATION,
    INVENTORY_COST_RECORD_OPERATION,
    ALLOCATION_WRITE_OPERATION,
    CHANNEL_WRITE_OPERATION,
    PRODUCT_APPLY_OPERATION,
)


def _full_preconditions() -> WriteEnablePreconditions:
    return WriteEnablePreconditions(
        migration_complete=True,
        migration_report_sha256="ab" * 32,
        schema_current=True,
        data_root_verified=True,
        write_lock_verified=True,
    )


# ---------------------------------------------------------------------------
# 状态机不变量
# ---------------------------------------------------------------------------


def test_new_system_starts_in_maintenance_read_only() -> None:
    gate, state_repo, _state_audit, _audit = build_memory_write_gate()
    assert state_repo.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    # allowlist 只读维护操作放行。
    for operation in sorted(MAINTENANCE_READ_ONLY_ALLOWLIST):
        gate.require_write_allowed(_ADMIN_CLI, operation)


def test_maintenance_rejects_every_cross_module_business_write() -> None:
    gate, _state_repo, _state_audit, _audit = build_memory_write_gate()
    # 业务写 token 必须全部在维护 allowlist 之外（结构性检查）。
    assert not (set(BUSINESS_WRITE_OPERATIONS) & set(MAINTENANCE_READ_ONLY_ALLOWLIST))
    for operation in BUSINESS_WRITE_OPERATIONS:
        with pytest.raises(PermissionDeniedError) as exc_info:
            gate.require_write_allowed(_EDITOR, operation)
        assert exc_info.value.details["reason"] == "maintenance_read_only"


def test_maintenance_allowlist_is_exact_match_no_prefix_spoofing() -> None:
    gate, _state_repo, _state_audit, _audit = build_memory_write_gate()
    # 合法操作 token 形状但非 allowlist 精确成员 → PermissionDeniedError。
    for spoof in (
        "system.status.evil",
        "notsystem.status",
        "system.statusx",
        "system.doctor.system.backup",
        "channel.publish",
    ):
        with pytest.raises(PermissionDeniedError):
            gate.require_write_allowed(_ADMIN_CLI, spoof)
    # 非法 token 形状（大小写/空白/悬挂分隔符）→ InvalidArgumentError（同样
    # fail-closed，拒绝先于任何状态读取之后的放行）。
    for malformed in ("System.Status", "system status", "system..status", "system.", "3system.status"):
        with pytest.raises(InvalidArgumentError):
            gate.require_write_allowed(_ADMIN_CLI, malformed)


def test_write_enabled_only_disarms_maintenance_it_never_grants_capabilities() -> None:
    """write_enabled 只解除维护门禁：能力授权仍由业务层负责（门禁不越权）。"""
    enabled = SystemRuntimeState(
        mode=SystemRuntimeMode.WRITE_ENABLED,
        updated_at=T0,
        updated_by=_ADMIN_CLI.actor,
        reason="acceptance: writes enabled for test",
    )
    gate, _state_repo, _state_audit, _audit = build_memory_write_gate(state=enabled)
    gate.require_write_allowed(_EDITOR, GALLERY_REGISTER_OPERATION)  # 门禁放行
    # 但 Editor 结构上仍无 admin 能力 —— 门禁 ≠ 授权。
    assert not _EDITOR.has_capability(Capability.ADMIN)
    assert not _EDITOR.has_capability(Capability.CHANNEL_PUBLISH)


# ---------------------------------------------------------------------------
# enable_writes / enter_maintenance：CLI Admin + 前置条件 + 审计
# ---------------------------------------------------------------------------


def test_enable_writes_requires_cli_admin_source() -> None:
    gate, state_repo, state_audit, audit = build_memory_write_gate()
    web_admin = make_context("dana.admin", Role.ADMIN, source=Source.WEB)
    with pytest.raises(PermissionDeniedError):
        gate.enable_writes(
            web_admin,
            reason="test",
            event_id="evt-1",
            occurred_at=T0,
            preconditions=_full_preconditions(),
        )
    assert state_repo.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert len(audit.events) == 1  # denied 审计已记录
    assert state_audit.events == []


def test_enable_writes_requires_admin_capability() -> None:
    gate, _state_repo, _state_audit, audit = build_memory_write_gate()
    cli_editor = make_context("bob.editor", Role.EDITOR, source=Source.CLI)
    with pytest.raises(PermissionDeniedError):
        gate.enable_writes(
            cli_editor,
            reason="test",
            event_id="evt-1",
            occurred_at=T0,
            preconditions=_full_preconditions(),
        )
    assert len(audit.events) == 1


def test_enable_writes_requires_all_preconditions() -> None:
    gate, state_repo, _state_audit, audit = build_memory_write_gate()
    failing = WriteEnablePreconditions(
        migration_complete=False,
        migration_report_sha256="ab" * 32,
        schema_current=True,
        data_root_verified=True,
        write_lock_verified=True,
    )
    with pytest.raises(InvalidStateError) as exc_info:
        gate.enable_writes(
            _ADMIN_CLI,
            reason="test",
            event_id="evt-1",
            occurred_at=T0,
            preconditions=failing,
        )
    assert exc_info.value.details["precondition"] == "migration_complete"
    assert state_repo.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert len(audit.events) == 1  # failure 审计


def test_enable_writes_succeeds_and_is_idempotent() -> None:
    gate, state_repo, state_audit, audit = build_memory_write_gate()
    first = gate.enable_writes(
        _ADMIN_CLI,
        reason="acceptance writes",
        event_id="evt-10",
        occurred_at=T0,
        preconditions=_full_preconditions(),
    )
    assert first.mode is SystemRuntimeMode.WRITE_ENABLED
    assert state_repo.get().mode is SystemRuntimeMode.WRITE_ENABLED
    assert len(state_audit.events) == 1  # 成功审计经原子写
    # 幂等重复：状态不变、无重复审计、无重复写。
    again = gate.enable_writes(
        _ADMIN_CLI,
        reason="acceptance writes",
        event_id="evt-11",
        occurred_at=T0,
        preconditions=_full_preconditions(),
    )
    assert again.mode is SystemRuntimeMode.WRITE_ENABLED
    assert len(state_audit.events) == 1
    # 维护只读后业务写被拒；Admin 可紧急 kill switch。
    gate.enter_maintenance(
        _ADMIN_CLI, reason="emergency", event_id="evt-12", occurred_at=T0
    )
    assert state_repo.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    with pytest.raises(PermissionDeniedError):
        gate.require_write_allowed(_EDITOR, GALLERY_REGISTER_OPERATION)


def test_enter_maintenance_denied_for_non_cli_admin() -> None:
    gate, _state_repo, _state_audit, audit = build_memory_write_gate()
    with pytest.raises(PermissionDeniedError):
        gate.enter_maintenance(
            make_context("dana.admin", Role.ADMIN, source=Source.WEB),
            reason="emergency",
            event_id="evt-1",
            occurred_at=T0,
        )
    assert len(audit.events) == 1


# ---------------------------------------------------------------------------
# 真实写服务次序验收：能力 → 维护门禁 → 业务 IO（用记录型假依赖）
# ---------------------------------------------------------------------------


class RecordingImageProbe(helpers.Recorder):
    """GalleryImageProbe 假实现：解码合成 bytes 为固定稳定事实。"""

    def __init__(self) -> None:
        super().__init__()
        self._facts = GalleryImageFacts(
            image_format="jpeg", width=1200, height=1200
        )

    def probe(self, content: bytes) -> GalleryImageFacts:
        self._record("probe", (content,))
        return self._facts


class RecordingExistence(helpers.Recorder):
    """ProductExistenceQuery 假实现：始终确认商品存在。"""

    def __init__(self, *, exists: bool = True) -> None:
        super().__init__()
        self._exists = exists

    def exists(self, product_key: str) -> bool:
        self._record("exists", (product_key,))
        return self._exists


class RecordingBlobRepository(helpers.Recorder):
    """MediaBlobRepository 假实现：内容寻址幂等落盘（同内容返回相同 SHA）。"""

    def __init__(self) -> None:
        super().__init__()
        self._blobs: dict[str, bytes] = {}

    def put(self, blob: bytes) -> str:
        self._record("put", (blob,))
        digest = hashlib.sha256(blob).hexdigest()
        self._blobs[digest] = blob
        return digest

    def get(self, sha256: str) -> bytes | None:
        self._record("get", (sha256,))
        return self._blobs.get(sha256)

    def contains(self, sha256: str) -> bool:
        self._record("contains", (sha256,))
        return sha256 in self._blobs


class RecordingSubmitter(helpers.Recorder):
    """GalleryMutationSubmitter 假实现：原子登记并返回安全结果。"""

    def __init__(self) -> None:
        super().__init__()

    def submit(self, request: Any) -> GalleryRegistrationResult:
        self._record("submit", (request,))
        return GalleryRegistrationResult(
            mutation_id=request.mutation_id,
            product_key=request.product_key,
            sha256=request.sha256,
            created_at=T0,
            replayed=False,
        )


def _build_upload_service(
    gate: Any,
) -> tuple[GalleryUploadService, RecordingExistence, RecordingImageProbe,
           RecordingBlobRepository, RecordingSubmitter]:
    existence = RecordingExistence()
    probe = RecordingImageProbe()
    blobs = RecordingBlobRepository()
    submitter = RecordingSubmitter()
    service = GalleryUploadService(
        image_probe=probe,
        existence=existence,
        media_blobs=blobs,
        submitter=submitter,
        maintenance_gate=gate,
    )
    return service, existence, probe, blobs, submitter


def _upload_command(context: ExecutionContext) -> GalleryUploadCommand:
    return GalleryUploadCommand(
        context=context,
        mutation_id="mutation-0001",
        product_key="product-demo-01",
        basename="foto-demo.jpg",
        content=b"\xff\xd8synthetic-image-bytes",
    )


def test_viewer_denied_before_any_business_io() -> None:
    gate, _state_repo, _state_audit, _audit = build_memory_write_gate()
    service, existence, probe, blobs, submitter = _build_upload_service(gate)
    with pytest.raises(PermissionDeniedError) as exc_info:
        service.upload(_upload_command(_VIEWER))
    assert exc_info.value.details["reason"] == "product_write_required"
    for recorder in (existence, probe, blobs, submitter):
        assert recorder.total == 0  # 零业务 IO


def test_maintenance_read_only_rejects_before_any_business_io() -> None:
    """Editor 在维护只读下被拒：能力通过但门禁先于任何 Product/Blob IO。"""
    gate, _state_repo, _state_audit, _audit = build_memory_write_gate()
    service, existence, probe, blobs, submitter = _build_upload_service(gate)
    with pytest.raises(PermissionDeniedError) as exc_info:
        service.upload(_upload_command(_EDITOR))
    assert exc_info.value.details["reason"] == "maintenance_read_only"
    for recorder in (existence, probe, blobs, submitter):
        assert recorder.total == 0  # 门禁在任何业务 IO 前拒绝


def test_editor_write_succeeds_only_after_admin_enables_writes() -> None:
    gate, _state_repo, _state_audit, _audit = build_memory_write_gate()
    service, existence, probe, blobs, submitter = _build_upload_service(gate)
    # 维护只读下仍被拒（与上一用例同断言，保证 enable 是唯一解锁路径）。
    with pytest.raises(PermissionDeniedError):
        service.upload(_upload_command(_EDITOR))
    # CLI Admin 显式 enable 后，Editor 写路径成功且每步依赖恰被调用一次。
    gate.enable_writes(
        _ADMIN_CLI,
        reason="acceptance unlock",
        event_id="evt-unlock-1",
        occurred_at=T0,
        preconditions=_full_preconditions(),
    )
    result = service.upload(_upload_command(_EDITOR))
    public = result.to_public()
    assert public["mutation_id"] == "mutation-0001"
    assert public["product_key"] == "product-demo-01"
    assert public["replayed"] is False
    assert existence.count("exists") == 1
    assert probe.count("probe") == 1
    assert blobs.count("put") == 1
    assert submitter.count("submit") == 1
    assert existence.total == probe.total == blobs.total == submitter.total == 1
