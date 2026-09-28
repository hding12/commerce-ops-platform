"""Intake 失败 Apply 返审 API 的薄集成测试。

Recovery Service 使用最小 fake，测试只验证 Web 的授权、严格版本/context 传递、
安全错误与标准 Session 投影；真实 SQLite/files 组合由生产 composition 测试覆盖。
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from commerce_ops.application.contracts.errors import (
    InvalidStateError,
)
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.intake import IntakeSessionStatus
from commerce_ops.web import (
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.api import IntakeApiServices, create_intake_router

from test_intake_api import (
    SECRET,
    SID,
    USERS,
    Services,
    _client,
    _review_session,
    _session_assets,
    _write_headers,
)


def _app(services: Services, recovery: object | None) -> Any:
    bundle = IntakeApiServices(
        query=services.query,
        create=services.create,
        generation_start=services.generation_start,
        generation_complete=services.generation_complete,
        review=services.review,
        validation=services.validation,
        submission=services.submission,
        media=services.media,
        product_types=services.product_types,
        recovery_review=recovery,
    )
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_intake_router(bundle))
    return app


def _applying_source() -> Any:
    return replace(
        _review_session(),
        status=IntakeSessionStatus.APPLYING,
        version=7,
        product_key="calza-deportiva",
        revision_id="rev-0007",
        hero_version_id="hero-0007",
        apply_plan_sha256="a" * 64,
        mutation_id="mut-0007",
        apply_idempotency_key="idem-0007",
    )


class _RecoveryFake:
    def __init__(self, source: Any, *, created: bool = True) -> None:
        self.source = source
        self.created = created
        self.calls: list[tuple[str, int, ExecutionContext]] = []

    def create_review(
        self,
        *,
        source_session_id: str,
        context: ExecutionContext,
        expected_source_version: int,
    ) -> Any:
        self.calls.append((source_session_id, expected_source_version, context))
        child = replace(
            self.source,
            session_id="recovery-child-0001",
            created_by=context.actor,
            status=IntakeSessionStatus.REVIEW,
            version=0,
            product_key=None,
            revision_id=None,
            hero_version_id=None,
            apply_plan_sha256=None,
            mutation_id=None,
            apply_idempotency_key=None,
            recovery_of_session_id=self.source.session_id,
            recovery_of_mutation_id=self.source.mutation_id,
            recovery_of_apply_plan_sha256=self.source.apply_plan_sha256,
        )
        return SimpleNamespace(child_session=child, created=self.created)


def test_recovery_review_returns_child_projection_and_passes_context() -> None:
    services = Services()
    source = _applying_source()
    services.repo.create(source)
    services.media.register(SID, _session_assets())
    recovery = _RecoveryFake(source)
    app = _app(services, recovery)

    with _client(app, "bob") as client:
        response = client.post(
            f"/api/v1/intake/sessions/{SID}/recover-review",
            json={"expected_version": 7},
            headers=_write_headers(app, "bob", idem="recover-req-1"),
        )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["session_id"] == "recovery-child-0001"
    assert data["status"] == "review"
    assert data["version"] == 0
    assert data["created"] is True
    assert data["recovery"] == {"source_session_id": SID}
    assert len(recovery.calls) == 1
    source_id, version, context = recovery.calls[0]
    assert source_id == SID and version == 7
    assert context.actor == "bob"
    assert context.idempotency_key == "recover-req-1"
    # Web 只创建返审子会话，不改变旧 APPLYING 记录。
    assert services.repo.get(SID) == source


def test_recovery_review_repeat_returns_created_false_without_source_change() -> None:
    services = Services()
    source = _applying_source()
    services.repo.create(source)
    services.media.register(SID, _session_assets())
    recovery = _RecoveryFake(source, created=False)
    app = _app(services, recovery)

    with _client(app, "bob") as client:
        response = client.post(
            f"/api/v1/intake/sessions/{SID}/recover-review",
            json={"expected_version": 7},
            headers=_write_headers(app, "bob", idem="recover-req-repeat"),
        )

    assert response.status_code == 200
    assert response.json()["data"]["created"] is False
    assert services.repo.get(SID) == source


def test_recovery_review_viewer_is_rejected_before_service_call() -> None:
    services = Services()
    source = _applying_source()
    services.repo.create(source)
    services.media.register(SID, _session_assets())
    recovery = _RecoveryFake(source)
    app = _app(services, recovery)

    with _client(app, "alice") as client:
        response = client.post(
            f"/api/v1/intake/sessions/{SID}/recover-review",
            json={"expected_version": 7},
            headers=_write_headers(app, "alice", idem="recover-viewer"),
        )

    assert response.status_code == 403
    assert response.json()["error"]["details"]["reason"] == "product_write_required"
    assert recovery.calls == []


def test_recovery_review_expected_version_is_strict() -> None:
    services = Services()
    source = _applying_source()
    services.repo.create(source)
    services.media.register(SID, _session_assets())
    recovery = _RecoveryFake(source)
    app = _app(services, recovery)

    with _client(app, "bob") as client:
        response = client.post(
            f"/api/v1/intake/sessions/{SID}/recover-review",
            json={"expected_version": "7"},
            headers=_write_headers(app, "bob", idem="recover-bad-version"),
        )

    assert response.status_code == 400
    assert recovery.calls == []


def test_recovery_review_missing_service_is_controlled_error() -> None:
    services = Services()
    source = _applying_source()
    services.repo.create(source)
    services.media.register(SID, _session_assets())
    app = _app(services, None)

    with _client(app, "bob") as client:
        response = client.post(
            f"/api/v1/intake/sessions/{SID}/recover-review",
            json={"expected_version": 7},
            headers=_write_headers(app, "bob", idem="recover-missing"),
        )

    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "configuration_error"
    assert error["details"] == {"field": "recovery_review", "reason": "dependency_invalid"}


def test_recovery_review_service_state_error_stays_safe() -> None:
    services = Services()
    source = _applying_source()
    services.repo.create(source)
    services.media.register(SID, _session_assets())

    class _FailingRecovery:
        def create_review(self, **_: object) -> Any:
            raise InvalidStateError(
                "source is not ready",
                details={"reason": "formal_apply_side_effect_detected"},
            )

    app = _app(services, _FailingRecovery())
    with _client(app, "bob") as client:
        response = client.post(
            f"/api/v1/intake/sessions/{SID}/recover-review",
            json={"expected_version": 7},
            headers=_write_headers(app, "bob", idem="recover-state"),
        )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["details"] == {"reason": "formal_apply_side_effect_detected"}
