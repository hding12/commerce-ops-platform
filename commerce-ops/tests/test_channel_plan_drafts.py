from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import ConflictError, ExecutionContext, InvalidStateError, NotFoundError, Role, Source
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.channel.plan_drafts import ChannelPlanDraftService
from commerce_ops.infrastructure.sqlite.channel_plan_drafts import SQLiteChannelPlanDraftStore
from fixtures.channel.browser_fixture import ACCOUNT_ML, PRODUCT_ROJAS, REVISION_ROJAS, build_fixture_app, build_fixture_composition


def _context(key: str, actor: str = "peter", role: Role = Role.PUBLISHER) -> ExecutionContext:
    return ExecutionContext(actor=actor, source=Source.WEB, capabilities=capabilities_for_role(role),
                            idempotency_key=key)


def _snapshot(step: int = 1, title: str = "") -> dict[str, object]:
    return {"version": 1, "accountKey": ACCOUNT_ML, "productKey": PRODUCT_ROJAS,
            "revisionId": "rev-rojas", "step": step, "title": title,
            "aiTaskIds": {}}


@pytest.fixture
def composition():
    value = build_fixture_composition()
    try:
        yield value
    finally:
        value.close()


def _service(composition) -> ChannelPlanDraftService:
    return ChannelPlanDraftService(SQLiteChannelPlanDraftStore(composition.database),
                                   composition.gate, query=composition.query,
                                   current_revision=lambda product_key: REVISION_ROJAS,
                                   clock=composition.clock)


def test_create_replay_returns_fixed_id_and_server_state_survives_reopen(composition):
    service = _service(composition)
    first = service.create(_context("create-work-1"), account_key=ACCOUNT_ML,
                           product_key=PRODUCT_ROJAS, snapshot=_snapshot())
    replay = service.create(_context("create-work-1"), account_key=ACCOUNT_ML,
                            product_key=PRODUCT_ROJAS, snapshot=_snapshot())
    assert replay["draft_id"] == first["draft_id"]
    saved = service.save(_context("save-work-1"), first["draft_id"], expected_version=0,
                         snapshot=_snapshot(step=3, title="Camiseta roja"))
    assert saved["version"] == 1
    reopened = _service(composition).get(_context("read-work"), first["draft_id"])
    assert reopened["snapshot"]["title"] == "Camiseta roja"
    assert reopened["snapshot"]["step"] == 3


def test_cas_rejects_different_cross_tab_edit_and_owner_isolation(composition):
    service = _service(composition)
    created = service.create(_context("create-work-2"), account_key=ACCOUNT_ML,
                             product_key=PRODUCT_ROJAS, snapshot=_snapshot())
    service.save(_context("tab-a"), created["draft_id"], expected_version=0,
                 snapshot=_snapshot(step=2, title="A"))
    with pytest.raises(ConflictError):
        service.save(_context("tab-b"), created["draft_id"], expected_version=0,
                     snapshot=_snapshot(step=3, title="B"))
    with pytest.raises(NotFoundError):
        service.get(_context("read-other", actor="alice", role=Role.VIEWER), created["draft_id"])
    admin = service.get(_context("admin-read", actor="dana", role=Role.ADMIN), created["draft_id"])
    assert admin["owner"] == "peter"
    with pytest.raises(NotFoundError):
        service.save(_context("admin-write", actor="dana", role=Role.ADMIN), created["draft_id"],
                     expected_version=1, snapshot=_snapshot(step=4))


def test_linking_is_idempotent_and_keeps_draft_editable_until_plan_confirmation(composition):
    service = _service(composition)
    created = service.create(_context("create-work-3", actor="bob"), account_key=ACCOUNT_ML,
                             product_key=PRODUCT_ROJAS, snapshot=_snapshot())
    linked = service.link_plan(_context("link-work-3", actor="bob"), created["draft_id"],
                               expected_version=0, plan_id="pln-ml-draft")
    replay = service.link_plan(_context("link-work-3", actor="bob"), created["draft_id"],
                               expected_version=0, plan_id="pln-ml-draft")
    assert linked["status"] == replay["status"] == "linked"
    assert linked["plan_id"] == replay["plan_id"] == "pln-ml-draft"
    edited = service.save(_context("save-after-link", actor="bob"), created["draft_id"], expected_version=1,
                          snapshot=_snapshot(step=2, title="未完成编辑"))
    assert edited["status"] == "linked" and edited["version"] == 2


def test_api_create_and_get_use_real_service_and_owner_projection(composition):
    app = build_fixture_app(composition)
    client = TestClient(app)
    headers = {
        "X-Authenticated-User": "peter", "Origin": "http://testserver",
        "X-CSRF-Token": app.state.csrf.issue(actor="peter", host="testserver"),
        "Idempotency-Key": "api-workdraft-create-1",
    }
    response = client.post("/api/v1/channel/plan-drafts", headers=headers, json={
        "account_key": ACCOUNT_ML, "product_key": PRODUCT_ROJAS,
        "snapshot": _snapshot(),
    })
    assert response.status_code == 201
    draft = response.json()["data"]["draft"]
    assert draft["editable"] is True and draft["snapshot"]["step"] == 1
    read = client.get(f"/api/v1/channel/plan-drafts/{draft['draft_id']}", headers=headers)
    assert read.status_code == 200
    assert read.json()["data"]["draft"]["draft_id"] == draft["draft_id"]

