"""S7-01af 渠道 AI 可选属性建议 JSON API 测试（TestClient + 结构 conform fake 服务）。

覆盖（代表性正反例；只使用合成数据与假服务，无网络 / 无真实媒体 / 无正式运行态）：

- 成功：``POST /api/v1/channel/ai/optional-attributes`` 返回既有 ``{data: …}``
  包裹的 ``attributes`` / 实际 ``hero_version_id`` / ``source_revision_id``；
  Application 服务恰一次；本地只读账号解析恰一次；零写命令；正文不回显账号键 /
  凭证 / 价格库存字段。
- 授权先于任何读取：缺 READ / 缺 AI_INVOKE → 稳定 403 且服务与账号查询零调用；
  匿名 → 401；缺 CSRF → 稳定 ``csrf_missing``。
- 严格正文：缺字段 / 额外字段 / 非法 token / 超长 description → 400；可空 hero 与
  description 正确转发。
- 未配置组合：``optional_attributes=None`` 时仅本端点以稳定 ``configuration_error``
  安全拒绝（既有端点行为不变）。
- 服务稳定错误：Application 的 ``InvalidStateError``（缺图）/ 权限错误原样映射。
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.channel import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.optional_attributes import (
    OptionalAttributeSuggestion,
)
from commerce_ops.application.channel.optional_attribute_tasks import (
    OptionalAttributeTask,
    OptionalAttributeTaskStart,
    OptionalAttributeTaskStatus,
)
from commerce_ops.application.channel.listing_copy import ListingCopySuggestion
from commerce_ops.application.ai import AiCapability, AiRunResult, AiRunStatus, ProfileSnapshot, ProviderKind
from commerce_ops.application.channel.adapter import AttributeSchemaResult
from commerce_ops.application.channel.listing_copy import ChannelListingCopyService
from commerce_ops.application.channel.optional_attributes import OptionalAttributeInputSnapshot
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidStateError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)
from commerce_ops.web.api import channel as channel_api
from commerce_ops.web.api.channel import (
    AI_OPTIONAL_ATTRIBUTES_PATH,
    AI_OPTIONAL_ATTRIBUTE_TASKS_PATH,
    AI_OPTIONAL_ATTRIBUTE_TASK_PATH,
    AI_LISTING_COPY_PATH,
    API_PREFIX,
    create_channel_router,
)

SECRET = "s7-01af-optional-attributes-test-secret-0123456789"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "peter": Role.PUBLISHER,
    "dana": Role.ADMIN,
}

ACCOUNT = "ml-cuenta-01"
_T0 = dt.datetime(2026, 9, 13, 12, 0, 0, tzinfo=dt.timezone.utc)
_URL = f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTES_PATH}"
_COPY_URL = f"{API_PREFIX}{AI_LISTING_COPY_PATH}"


def _unused(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("unexpected channel api service call")


def _empty(*args: Any, **kwargs: Any) -> Sequence[Any]:
    return ()


def _account(channel: Channel = Channel.MERCADO_LIBRE) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=ACCOUNT,
        display_name="Cuenta Demo",
        credential_ref="cred-ml-primary",
        status=ChannelAccountStatus.ENABLED,
        config_profile={"listing_type_id": "gold_special"},
        created_at=_T0,
    )


class FakeQuery:
    """结构 conform ``ChannelQueryProtocol``（只实现 ``get_account``）。"""

    def __init__(self, channel: Channel = Channel.MERCADO_LIBRE) -> None:
        self.account_calls: list[str] = []
        self.channel = channel

    def get_account(self, context: object, channel_account_key: object) -> ChannelAccount:
        self.account_calls.append(str(channel_account_key))
        return _account(self.channel)

    list_accounts = _unused
    get_plan = _unused
    list_plans_for_account = _empty
    get_listing = _unused
    list_listings_for_account = _empty
    list_submissions_for_listing = _unused
    list_submissions_for_plan = _empty
    expected_listing_members_for_plan = _empty
    list_submissions_for_account = _empty
    get_submission = _unused
    list_jobs_for_submission = _unused
    list_jobs_for_account = _empty
    get_job = _unused
    list_prices_for_account = _empty


class FakeCommands:
    """结构 conform ``ChannelCommandProtocol``（本端点不应调用任何写命令）。"""

    write_calls: list[str] = []

    set_channel_price = _unused
    create_plan_draft = _unused
    update_plan_draft = _unused
    clone_plan = _unused
    confirm_plan = _unused
    cancel_plan = _unused
    cancel_submission = _unused
    requeue_submission = _unused
    resubmit_submission = _unused
    reconcile_submission = _unused


class FakeChecks:
    def check(self, account: object) -> Any:
        return _unused()


class FakeLive:
    def query(self, account: object, listing: object) -> Any:
        return _unused()


class FakeCatalog:
    def search_categories(self, account: object, search_term: str) -> Any:
        return _unused()

    def attribute_schema(self, account: object, category_id: str) -> Any:
        return _unused()


class FakePlanChecks:
    def run(self, plan: object) -> Any:
        return _unused()


class FakeComposer:
    def compose(self, plan: object) -> Any:
        return _unused()


class FakeAi:
    def suggest_category_search_terms(self, account: object, current: str) -> tuple[str, ...]:
        return _unused()


class FakeMedia:
    def inspect(self, plan: object) -> Any:
        return _unused()

    def prepare(self, plan: object) -> Any:
        return _unused()


class FakeOptionalAttributes:
    """结构 conform ``ChannelOptionalAttributeService``；记录调用或注入稳定错误。"""

    def __init__(self, error: Exception | None = None, copy_delegate: object | None = None) -> None:
        self.error = error
        self.copy_delegate = copy_delegate
        self.calls: list[dict[str, Any]] = []

    def suggest(
        self,
        account: object,
        context: ExecutionContext,
        *,
        product_key: str,
        source_revision_id: str,
        category_id: str,
        hero_version_id: str | None = None,
        description: str | None = None,
    ) -> OptionalAttributeSuggestion:
        self.calls.append({
            "account": account,
            "context": context,
            "product_key": product_key,
            "source_revision_id": source_revision_id,
            "category_id": category_id,
            "hero_version_id": hero_version_id,
            "description": description,
        })
        if self.error is not None:
            raise self.error
        return OptionalAttributeSuggestion(
            attributes=(("MLC-MATERIAL", "Algodón"),),
            hero_version_id=hero_version_id or "hv-ready-2",
            source_revision_id=source_revision_id,
        )

    def suggest_copy(self, account: object, context: ExecutionContext, **kwargs: Any) -> ListingCopySuggestion:
        self.calls.append({"copy": True, "account": account, **kwargs})
        if self.copy_delegate is not None:
            return self.copy_delegate.suggest(account, context, **kwargs)
        return ListingCopySuggestion("Organizador de microfibra", "Organizador textil de microfibra.",
                                     kwargs["source_revision_id"], kwargs["packaging_id"],
                                     kwargs["packaging_version"], ("Confirme medidas antes de publicar。",))


class FakeOptionalAttributeTasks:
    def __init__(self) -> None:
        self.task: OptionalAttributeTask | None = None
        self.calls: list[dict[str, Any]] = []

    def start(self, account: ChannelAccount, context: ExecutionContext, **kwargs: Any) -> OptionalAttributeTaskStart:
        self.calls.append({"account": account, "context": context, **kwargs})
        self.task = OptionalAttributeTask(
            task_id="task-1", actor=context.actor, account_key=account.channel_account_key,
            request_key=kwargs["request_key"], request_fingerprint="a" * 64,
            product_key=kwargs["product_key"], source_revision_id=kwargs["source_revision_id"],
            category_id=kwargs["category_id"], paris_category_id=kwargs.get("paris_category_id"),
            hero_version_id=kwargs.get("hero_version_id"), evidence_preview_id=kwargs.get("evidence_preview_id"),
            evidence_binding_sha256="b" * 64, status=OptionalAttributeTaskStatus.RUNNING,
            owner_id="owner-1", created_at=_T0, updated_at=_T0,
            deadline_at=_T0 + dt.timedelta(minutes=10), version=1,
        )
        return OptionalAttributeTaskStart(self.task, created=True)

    def get(self, task_id: object, account: ChannelAccount, context: ExecutionContext) -> OptionalAttributeTask:
        assert task_id == "task-1"
        assert self.task is not None
        return self.task


_NOT_CONFIGURED: Any = object()


class Harness:
    def __init__(self, *, optional: Any = _NOT_CONFIGURED,
                 channel: Channel = Channel.MERCADO_LIBRE,
                 tasks: Any = None) -> None:
        self.query = FakeQuery(channel)
        self.commands = FakeCommands()
        self.optional = FakeOptionalAttributes() if optional is _NOT_CONFIGURED else optional
        self.app = create_app(
            resolve_user_role=FixedUserAccessResolver(dict(USERS)),
            csrf_secret=SECRET,
            trusted_proxy_hosts={"testclient", "127.0.0.1"},
            allowed_hosts={"testserver"},
        )
        self.app.include_router(
            create_channel_router(
                query=self.query,
                commands=self.commands,
                account_checks=FakeChecks(),
                live_queries=FakeLive(),
                catalog=FakeCatalog(),
                plan_checks=FakePlanChecks(),
                payload_composer=FakeComposer(),
                ai=FakeAi(),
                media_preparation=FakeMedia(),
                optional_attributes=self.optional,
                optional_attribute_tasks=tasks,
            )
        )

    def client(self, user: str | None = None) -> TestClient:
        kwargs: dict[str, Any] = {"raise_server_exceptions": False}
        if user is not None:
            kwargs["headers"] = {X_AUTHENTICATED_USER: user}
        return TestClient(self.app, **kwargs)

    def headers(self, actor: str) -> dict[str, str]:
        return {
            X_CSRF_TOKEN: self.app.state.csrf.issue(actor=actor, host="testserver"),
            X_IDEMPOTENCY_KEY: f"opt-{actor}",
            "Origin": "http://testserver",
        }


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "channel_account_key": ACCOUNT,
        "product_key": "calzas-rojas",
        "source_revision_id": "rev-2",
        "category_id": "MLC1051",
    }
    body.update(overrides)
    return body


def _error(resp: Any, *, code: str, reason: str) -> None:
    payload = resp.json()["error"]
    assert payload["code"] == code
    assert payload["details"].get("reason") == reason


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


def test_success_shape_and_single_read_only_call() -> None:
    harness = Harness()
    with harness.client("bob") as client:
        resp = client.post(
            _URL,
            json=_body(hero_version_id="hv-ready-2", description="  Tela liviana  "),
            headers=harness.headers("bob"),
        )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data == {
        "attributes": {"MLC-MATERIAL": "Algodón"},
        "unfilled_attributes": {},
        "variant_attributes": {},
        "unfilled_variant_attributes": {},
        "hero_version_id": "hv-ready-2",
        "source_revision_id": "rev-2",
    }
    assert harness.query.account_calls == [ACCOUNT]
    assert len(harness.optional.calls) == 1
    call = harness.optional.calls[0]
    assert call["product_key"] == "calzas-rojas"
    assert call["category_id"] == "MLC1051"
    assert call["hero_version_id"] == "hv-ready-2"
    assert call["description"] == "  Tela liviana  "  # Application 负责清洗/校验
    # 成功正文不回显账号键 / 凭证 / 价格库存类字段。
    for leaked in (ACCOUNT, "cred-ml-primary", "credential_ref", "price", "stock"):
        assert leaked not in resp.text


def test_optional_body_fields_default_to_none() -> None:
    harness = Harness()
    with harness.client("bob") as client:
        resp = client.post(_URL, json=_body(), headers=harness.headers("bob"))
    assert resp.status_code == 200
    assert harness.optional.calls[0]["hero_version_id"] is None
    assert harness.optional.calls[0]["description"] is None
    assert resp.json()["data"]["hero_version_id"] == "hv-ready-2"


def test_optional_attribute_task_start_and_poll_contract() -> None:
    tasks = FakeOptionalAttributeTasks()
    harness = Harness(tasks=tasks)
    body = _body(request_key="req-opaque-01", description="small synthetic note",
                 approved_evidence_ids=["evidence-1"], evidence_preview_id="preview-1")
    with harness.client("bob") as client:
        started = client.post(
            f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTE_TASKS_PATH}",
            json=body, headers=harness.headers("bob"),
        )
        polled = client.get(
            f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTE_TASK_PATH.format(task_id='task-1')}",
            params={"channel_account_key": ACCOUNT}, headers=harness.headers("bob"),
        )
    assert started.status_code == 202
    assert started.headers["cache-control"] == "no-store"
    assert started.json()["data"]["task_id"] == "task-1"
    assert started.json()["data"]["status"] == "running"
    assert started.json()["data"]["deadline_at"].endswith("Z")
    assert len(tasks.calls) == 1
    assert tasks.calls[0]["request_key"] == "req-opaque-01"
    assert polled.status_code == 200
    assert polled.json()["data"]["source_revision_id"] == "rev-2"
    assert harness.query.account_calls == [ACCOUNT, ACCOUNT]


def test_optional_attribute_task_checks_authorization_before_account_read() -> None:
    tasks = FakeOptionalAttributeTasks()
    harness = Harness(tasks=tasks)
    with harness.client("alice") as client:
        response = client.post(
            f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTE_TASKS_PATH}",
            json=_body(request_key="req-opaque-02"), headers=harness.headers("alice"),
        )
    assert response.status_code == 403
    assert harness.query.account_calls == []
    assert tasks.calls == []


def test_listing_copy_contract_is_strict_and_revision_bound() -> None:
    harness = Harness()
    body = {"channel_account_key": ACCOUNT, "product_key": "p1", "source_revision_id": "rev-1",
            "category_id": "MLC1051", "packaging_id": "pack-1", "packaging_version": 2,
            "variant_keys": ["v1"]}
    with harness.client("bob") as client:
        response = client.post(_COPY_URL, json=body, headers=harness.headers("bob"))
        bad_pair = client.post(_COPY_URL, json={**body, "packaging_version": None}, headers=harness.headers("bob"))
        arbitrary_prompt = client.post(_COPY_URL, json={**body, "prompt": "send source_description"},
                                       headers=harness.headers("bob"))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["data"] == {
        "title": "Organizador de microfibra", "description": "Organizador textil de microfibra.",
        "source_revision_id": "rev-1", "packaging_id": "pack-1", "packaging_version": 2,
        "warnings": ["Confirme medidas antes de publicar。"],
    }
    assert bad_pair.status_code == 400
    assert arbitrary_prompt.status_code == 400
    assert harness.query.account_calls == [ACCOUNT]


def test_listing_copy_authorization_precedes_account_read() -> None:
    harness = Harness()
    body = {"channel_account_key": ACCOUNT, "product_key": "p1", "source_revision_id": "rev-1",
            "category_id": "MLC1051"}
    with harness.client("alice") as client:  # Viewer 缺 AI_INVOKE
        response = client.post(_COPY_URL, json=body, headers=harness.headers("alice"))
    assert response.status_code == 403
    assert harness.query.account_calls == []
    assert harness.optional.calls == []


def test_listing_copy_http_route_invokes_real_application_service() -> None:
    class Inputs:
        def load_text(self, context: object, *, product_key: str, source_revision_id: str,
                      hero_version_id: str | None = None) -> OptionalAttributeInputSnapshot:
            return OptionalAttributeInputSnapshot(source_revision_id, "unused", {
                "product": {"product_name": "Organizador", "facts": [
                    {"field": "material", "value": "Microfibra"},
                ]},
                "variants": [{"variant_key": "v1", "style_name": "hojas", "dimensions": {"color": "Rojo"}}],
            }, (), "SECRET_PRIVATE_SOURCE_DESCRIPTION")

    class Catalog:
        def attribute_schema(self, account: object, category_id: str) -> AttributeSchemaResult:
            return AttributeSchemaResult(category_id=category_id, attributes=())

    class AI:
        def run(self, request: Any, *, timeout_seconds: float) -> AiRunResult:
            return AiRunResult(run_id=request.run_id, profile=request.profile, status=AiRunStatus.SUCCESS,
                               proposal={"title": "Organizador de microfibra", "description": "Organizador textil.",
                                         "warnings": []}, started_at=_T0, finished_at=_T0)

    profile = ProfileSnapshot(
        profile_key="listing-copy-test", task_type="listing-copy",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://example.invalid/v1", model="test",
        prompt_version="listing-copy.es-cl.v1", schema_version="listing-copy.v1",
        capabilities=(AiCapability.TEXT,), parameters={}, credential_ref="test.invalid",
    )
    service = ChannelListingCopyService(ai=AI(), profile=profile, catalog=Catalog(), inputs=Inputs(),
                                        packaging=None, sku_assignments=None,
                                        run_id_factory=lambda now: "listing-copy-run-test", clock=lambda: _T0)
    harness = Harness(optional=FakeOptionalAttributes(copy_delegate=service))
    body = {"channel_account_key": ACCOUNT, "product_key": "p1", "source_revision_id": "rev-1",
            "category_id": "MLC1051"}
    with harness.client("bob") as client:
        response = client.post(_COPY_URL, json=body, headers=harness.headers("bob"))
    assert response.status_code == 200
    assert response.json()["data"]["title"] == "Organizador de microfibra"
    assert "SECRET_PRIVATE_SOURCE_DESCRIPTION" not in response.text
    assert harness.query.account_calls == [ACCOUNT]


# ---------------------------------------------------------------------------
# 授权 / CSRF
# ---------------------------------------------------------------------------


def test_capabilities_are_checked_before_any_read() -> None:
    harness = Harness()
    with harness.client("alice") as client:  # Viewer：有 READ、无 AI_INVOKE
        resp = client.post(_URL, json=_body(), headers=harness.headers("alice"))
    assert resp.status_code == 403
    _error(resp, code="forbidden", reason="ai_invoke_required")
    assert harness.optional.calls == []
    assert harness.query.account_calls == []

    with harness.client() as client:  # 匿名
        resp = client.post(_URL, json=_body(), headers={"Origin": "http://testserver"})
    assert resp.status_code == 401
    assert harness.optional.calls == []


def test_white_box_read_capability_precedes_body_and_account_read() -> None:
    harness = Harness()
    ctx = ExecutionContext(actor="x", source=Source.WEB, capabilities=frozenset())
    with pytest.raises(PermissionDeniedError):
        channel_api._execute_optional_attributes(
            harness.query, harness.optional,
            payload={"not-a-valid-body": True}, ctx=ctx,
        )
    assert harness.query.account_calls == []


def test_csrf_is_required_before_any_service_call() -> None:
    harness = Harness()
    with harness.client("bob") as client:
        resp = client.post(
            _URL, json=_body(), headers={X_IDEMPOTENCY_KEY: "opt-1", "Origin": "http://testserver"},
        )
    assert resp.status_code == 403
    _error(resp, code="forbidden", reason="csrf_missing")
    assert harness.optional.calls == []
    assert harness.query.account_calls == []


# ---------------------------------------------------------------------------
# 严格正文
# ---------------------------------------------------------------------------


def test_body_is_strictly_validated() -> None:
    harness = Harness()
    bad_bodies = (
        {**_body(), "junk": 1},
        {"channel_account_key": ACCOUNT, "product_key": "p", "source_revision_id": "rev-2"},
        _body(source_revision_id="bad revision"),
        _body(description="x" * 12001),
        _body(hero_version_id=5),
    )
    with harness.client("bob") as client:
        for index, body in enumerate(bad_bodies):
            resp = client.post(
                _URL,
                json=body,
                headers={**harness.headers("bob"), X_IDEMPOTENCY_KEY: f"bad-{index}"},
            )
            assert resp.status_code == 400, body
    assert harness.optional.calls == []
    assert harness.query.account_calls == []


# ---------------------------------------------------------------------------
# 未配置组合 / 服务稳定错误
# ---------------------------------------------------------------------------


def test_unconfigured_combination_refuses_only_this_endpoint() -> None:
    harness = Harness(optional=None)
    with harness.client("bob") as client:
        resp = client.post(_URL, json=_body(), headers=harness.headers("bob"))
        assert resp.status_code == 500
        _error(resp, code="configuration_error", reason="dependency_invalid")
        assert harness.query.account_calls == []
        # 既有渠道端点不受影响（账号详情只读本地数据）。
        other = client.get(f"{API_PREFIX}/accounts/{ACCOUNT}", headers=harness.headers("bob"))
        assert other.status_code == 200


@pytest.mark.parametrize(
    "error",
    [
        InvalidStateError(
            "a hero image for an active variant is unavailable",
            details={"field": "media", "reason": "media_missing"},
        ),
        PermissionDeniedError("actor lacks the read capability", details={"reason": "read_required"}),
    ],
)
def test_service_errors_map_to_stable_json(error: Exception) -> None:
    harness = Harness(optional=FakeOptionalAttributes(error=error))
    with harness.client("bob") as client:
        resp = client.post(_URL, json=_body(), headers=harness.headers("bob"))
    assert resp.status_code in (403, 409)
    assert resp.json()["error"]["details"]["reason"] in {"media_missing", "read_required"}
    assert "cred-ml-primary" not in resp.text


class FakeEvidenceAttributes(FakeOptionalAttributes):
    def preview_evidence(self, account, context, **kwargs):
        self.calls.append(kwargs)
        return {"mode": "text", "source_revision_id": kwargs["source_revision_id"],
                "evidence_preview_id": "preview-1", "claims": [], "excluded_count": 0}

    def suggest(self, account, context, **kwargs):
        self.calls.append(kwargs)
        return OptionalAttributeSuggestion(attributes=(), hero_version_id="", source_revision_id=kwargs["source_revision_id"])


def test_evidence_preview_is_read_only_and_requires_authorization():
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake)
    url = f"{API_PREFIX}/ai/attribute-evidence-preview"
    with harness.client("bob") as client:
        response = client.post(url, json=_body(hero_version_id="hero-bound"), headers=harness.headers("bob"))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["mode"] == "text"
    assert len(fake.calls) == 1
    assert fake.calls[0]["hero_version_id"] == "hero-bound"
    fake.calls.clear()
    with harness.client("alice") as client:
        response = client.post(url, json=_body(), headers=harness.headers("alice"))
    assert response.status_code == 403
    assert not fake.calls


def test_bound_vision_preview_forwards_selected_hero_and_safe_visual_summary():
    class BoundVision(FakeEvidenceAttributes):
        def preview_evidence(self, account, context, **kwargs):
            self.calls.append(kwargs)
            return {
                "mode": "bound_vision",
                "source_revision_id": kwargs["source_revision_id"],
                "evidence_preview_id": "preview-bound",
                "claims": [],
                "excluded_count": 0,
                "image_count": 2,
                "visual_status": "ready",
                "visual_reason": None,
                "hero_version_id": kwargs["hero_version_id"],
            }

    fake = BoundVision()
    harness = Harness(optional=fake)
    url = f"{API_PREFIX}/ai/attribute-evidence-preview"
    with harness.client("bob") as client:
        response = client.post(url, json=_body(hero_version_id="hero-bound"), headers=harness.headers("bob"))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert fake.calls[0]["hero_version_id"] == "hero-bound"
    assert data["mode"] == "bound_vision"
    assert data["image_count"] == 2
    assert data["visual_status"] == "ready"
    assert data["hero_version_id"] == "hero-bound"


def test_evidence_approval_passes_only_ids_and_locks():
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake)
    with harness.client("bob") as client:
        response = client.post(_URL, json=_body(evidence_preview_id="preview-1",
            approved_evidence_ids=["e-1"], locked_attributes=["GENDER"],
            locked_variant_attributes={"v-1": ["COLOR"]}), headers=harness.headers("bob"))
    assert response.status_code == 200, response.text
    assert fake.calls[0]["approved_evidence_ids"] == ["e-1"]
    assert fake.calls[0]["locked_variant_attributes"] == {"v-1": ["COLOR"]}


def test_paris_leaf_is_optional_compatible_and_forwarded_only_when_supplied():
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake, channel=Channel.PARIS)
    with harness.client("bob") as client:
        response = client.post(_URL, json=_body(paris_category_id="LEAF-1"),
                               headers=harness.headers("bob"))
        omitted = client.post(_URL, json=_body(), headers=harness.headers("bob"))
    assert response.status_code == 200, response.text
    assert fake.calls[0]["paris_category_id"] == "LEAF-1"
    assert omitted.status_code == 200, omitted.text
    assert "paris_category_id" not in fake.calls[1]


def test_paris_leaf_is_rejected_for_non_paris_account():
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake)
    with harness.client("bob") as client:
        response = client.post(_URL, json=_body(paris_category_id="LEAF-1"),
                               headers=harness.headers("bob"))
    assert response.status_code == 400, response.text
    _error(response, code="invalid_argument", reason="unsupported_channel")
    assert not fake.calls


@pytest.mark.parametrize("extra", [{"claims": [{"value": "secret"}]},
    {"approved_evidence_ids": ["e"] * 201}, {"locked_attributes": ["GENDER"] * 201}])
def test_evidence_rejects_raw_claims_and_unbounded_lists(extra):
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake)
    with harness.client("bob") as client:
        response = client.post(_URL, json=_body(**extra), headers=harness.headers("bob"))
    assert response.status_code == 400
    assert not fake.calls


@pytest.mark.parametrize("user,status", [(None, 401), ("bob", 403)])
def test_evidence_preview_auth_and_csrf_before_reads(user, status):
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake)
    with harness.client(user) as client:
        response = client.post(f"{API_PREFIX}/ai/attribute-evidence-preview", json=_body())
    assert response.status_code == status
    assert not fake.calls and not harness.query.account_calls


def test_evidence_preview_forbids_raw_text():
    fake = FakeEvidenceAttributes()
    harness = Harness(optional=fake)
    with harness.client("bob") as client:
        response = client.post(f"{API_PREFIX}/ai/attribute-evidence-preview",
            json=_body(source_description="raw"), headers=harness.headers("bob"))
    assert response.status_code == 400
    assert not fake.calls
