"""Admin authorization and fingerprint contract for forbidden listing replacement."""

from __future__ import annotations

import pytest

from commerce_ops.application.channel.replacements import ChannelReplacementService
from commerce_ops.application.contracts import (
    ConflictError,
    ExecutionContext,
    PermissionDeniedError,
    Role,
    Source,
    capabilities_for_role,
)


class _Gate:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls = []

    def require_write_allowed(self, context, operation):
        self.calls.append((context.actor, operation))
        if not self.allowed:
            raise PermissionDeniedError("maintenance read only")


class _Audit:
    def append(self, event):
        raise AssertionError("audit persistence belongs to the atomic store transaction")


class _Store:
    def __init__(self):
        self.state = {
            "sku_quantities": {"sku-a": 10},
            "authorized_targets": [("ml-a", "MLC-100")],
            "source_fingerprint": "source-a",
        }
        self.prepared = None

    def preview_replacement_state(self, plan_id, listing_keys):
        return dict(self.state)

    def get_replacement_replay(self, **kwargs):
        return None

    def prepare_replacement(self, **kwargs):
        self.prepared = kwargs
        return {"plan_id": kwargs["plan_id"], "submissions": [], "jobs": []}


def _context(*, role: Role = Role.ADMIN, source: Source = Source.CLI) -> ExecutionContext:
    return ExecutionContext(
        actor="admin:test",
        source=source,
        capabilities=capabilities_for_role(role),
    )


def _service(store: _Store | None = None, *, targets=(("ml-a", "MLC-100"),)):
    actual_store = store or _Store()
    gate = _Gate()
    service = ChannelReplacementService(
        store=actual_store,
        write_gate=gate,
        audit_repository=_Audit(),
        authorized_targets=targets,
    )
    return actual_store, gate, service


def test_preview_and_prepare_require_admin_cli_and_exact_targets() -> None:
    store, gate, service = _service()
    with pytest.raises(PermissionDeniedError):
        service.preview_replacement(_context(source=Source.WEB), plan_id="plan-new",
                                    previous_listing_keys=("lst-old",))
    with pytest.raises(PermissionDeniedError):
        service.preview_replacement(_context(role=Role.PUBLISHER), plan_id="plan-new",
                                    previous_listing_keys=("lst-old",))

    preview = service.preview_replacement(
        _context(), plan_id="plan-new", previous_listing_keys=("lst-old",)
    )
    result = service.prepare_replacement(
        _context(), plan_id="plan-new", previous_listing_keys=("lst-old",),
        expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
    )
    assert result["plan_id"] == "plan-new"
    assert store.prepared is not None
    assert gate.calls == [("admin:test", "channel.write")]

    _state, _gate, wrong_target_service = _service(targets=(("ml-a", "MLC-OTHER"),))
    with pytest.raises(PermissionDeniedError):
        wrong_target_service.prepare_replacement(
            _context(), plan_id="plan-new", previous_listing_keys=("lst-old",),
            expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
        )


def test_prepare_rejects_changed_preview_and_does_not_create_jobs() -> None:
    store, _gate, service = _service()
    preview = service.preview_replacement(
        _context(), plan_id="plan-new", previous_listing_keys=("lst-old",)
    )
    store.state["sku_quantities"] = {"sku-a": 11}
    with pytest.raises(ConflictError):
        service.prepare_replacement(
            _context(), plan_id="plan-new", previous_listing_keys=("lst-old",),
            expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
        )
    assert store.prepared is None


def test_empty_authorized_target_allowlist_is_fail_closed() -> None:
    store, _gate, service = _service(targets=())
    preview = service.preview_replacement(
        _context(), plan_id="plan-new", previous_listing_keys=("lst-old",)
    )
    with pytest.raises(PermissionDeniedError):
        service.prepare_replacement(
            _context(), plan_id="plan-new", previous_listing_keys=("lst-old",),
            expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
        )
    assert store.prepared is None


def test_duplicate_platform_targets_cannot_collapse_into_one_authorized_target() -> None:
    store = _Store()
    store.state["authorized_targets"] = [("ml-a", "MLC-100"), ("ml-a", "MLC-100")]
    _store, _gate, service = _service(store, targets=(("ml-a", "MLC-100"),))
    preview = service.preview_replacement(
        _context(), plan_id="plan-new", previous_listing_keys=("lst-a", "lst-b")
    )
    with pytest.raises(PermissionDeniedError):
        service.prepare_replacement(
            _context(), plan_id="plan-new", previous_listing_keys=("lst-a", "lst-b"),
            expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
        )
    assert store.prepared is None


def test_prepare_obeys_maintenance_write_gate() -> None:
    store = _Store()
    gate = _Gate(allowed=False)
    service = ChannelReplacementService(
        store=store, write_gate=gate, audit_repository=_Audit(),
        authorized_targets=(("ml-a", "MLC-100"),),
    )
    preview = service.preview_replacement(
        _context(), plan_id="plan-new", previous_listing_keys=("lst-old",)
    )
    with pytest.raises(PermissionDeniedError):
        service.prepare_replacement(
            _context(), plan_id="plan-new", previous_listing_keys=("lst-old",),
            expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
        )
    assert store.prepared is None
    assert len(gate.calls) == 1
