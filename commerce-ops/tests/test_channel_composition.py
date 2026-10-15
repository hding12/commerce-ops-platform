"""S7-01af 渠道组合装配测试（真实 Runtime + 真实 ``build_channel_api_services``）。

覆盖（只使用临时数据根 / 合成 Profile / 记录型 resolver / fake transport；零网络、
零真实凭证、零真实媒体内容）：

- 真实组合装配把官方可选属性 VLM 建议服务接入 ``ChannelApiServices``：返回对象
  同时满足 Application 具体类与 ``web.api.channel`` 注入 Protocol；
- 构造零 IO / 零凭证解析 / 零网络（记录 resolver 与 fake transport 零调用）；
- 老 fixture 兼容：``optional_attributes=None`` 的 bundle 仍可 ``create_app``，
  仅新端点安全拒绝；
- 真实装配 + 真实 Router 的 API 响应：空数据根下账号存在、商品 Revision 不存在
  → 稳定 404 ``product_missing``，且仍然零凭证 / 零远端调用、正文不回显路径。
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
from typing import Any

from fastapi.testclient import TestClient

from commerce_ops.application.ai import (
    AiCapability,
    ProfileSnapshot,
    ProviderKind,
)
from commerce_ops.application.channel import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.contracts import Capability, Role
from commerce_ops.cli.channel_composition import build_channel_api_services
from commerce_ops.config import RuntimeConfig
from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)
from commerce_ops.web.api import ChannelApiServices
from commerce_ops.web.api.channel import (
    AI_OPTIONAL_ATTRIBUTES_PATH,
    API_PREFIX,
)

from commerce_ops.application.channel.optional_attributes import (
    ChannelOptionalAttributeService as ApplicationOptionalAttributeService,
)
from commerce_ops.web.api.channel import (
    ChannelOptionalAttributeService as WebOptionalAttributeService,
)

_SECRET = "s7-01af-composition-test-secret-0123456789"
_ACCOUNT_KEY = "ml-cuenta-compose-01"
_T0 = _dt.datetime(2026, 9, 13, tzinfo=_dt.timezone.utc)


def _config(tmp_path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "channel-data"),
        secrets_root=str(tmp_path / "channel-secrets"),
    )


def _open_root(tmp_path):
    from commerce_ops.cli import bootstrap

    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    return bootstrap.open_runtime(config)


def _profile(**overrides: object) -> ProfileSnapshot:
    values: dict[str, object] = {
        "profile_key": "channel_category_assistance_v1",
        "task_type": "channel_category_assistance",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "channel-vlm-model",
        "prompt_version": "2026-09-13",
        "schema_version": "2026-09-13",
        "capabilities": frozenset({AiCapability.TEXT, AiCapability.VISION}),
        "parameters": {"temperature": 0.1},
        "credential_ref": "ai-channel-ref-0001",
    }
    values.update(overrides)
    return ProfileSnapshot(**values)  # type: ignore[arg-type]


class _RecordingResolver:
    """统一 resolver 形状（三个窄只读面）；本测试断言零调用。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def token_for(self, account: object) -> Any:
        self.calls.append("token_for")
        raise AssertionError("credential resolution is not expected during assembly")

    def paris_credentials_for(self, account: object) -> Any:
        self.calls.append("paris_credentials_for")
        raise AssertionError("credential resolution is not expected during assembly")

    def resolve(self, credential_ref: object) -> Any:
        self.calls.append("resolve")
        raise AssertionError("credential resolution is not expected during assembly")


class _FakeTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def post_json(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(url)
        raise AssertionError("no remote call is expected")


def _seed_account(runtime: object) -> None:
    from commerce_ops.infrastructure.sqlite.channel_repository import (
        SQLiteChannelAccountRepository,
    )

    SQLiteChannelAccountRepository(runtime.database).create(  # type: ignore[attr-defined]
        ChannelAccount(
            channel=Channel.MERCADO_LIBRE,
            channel_account_key=_ACCOUNT_KEY,
            display_name="Cuenta Demo",
            credential_ref="cred-ml-compose-01",
            status=ChannelAccountStatus.ENABLED,
            config_profile={"listing_type_id": "gold_special"},
            created_at=_T0,
        )
    )


def _bundle(runtime: object, resolver: object, transport: object) -> Any:
    return build_channel_api_services(
        runtime,  # type: ignore[arg-type]
        ai_profile=_profile(),
        credential_resolver=resolver,
        ai_transport=transport,
    )


def test_real_assembly_wires_optional_attributes_with_zero_side_effects(tmp_path) -> None:
    runtime = _open_root(tmp_path)
    resolver = _RecordingResolver()
    transport = _FakeTransport()

    bundle = _bundle(runtime, resolver, transport)

    assert isinstance(bundle, ChannelApiServices)
    assert isinstance(bundle.optional_attributes, WebOptionalAttributeService)
    assert isinstance(bundle.optional_attributes, ApplicationOptionalAttributeService)
    from commerce_ops.application.channel.size_grid_guidance import ChannelSizeGridGuidanceService
    from commerce_ops.web.api.size_grid_guidance import SizeGridGuidanceApiService
    assert isinstance(bundle.size_grid_guidance, ChannelSizeGridGuidanceService)
    assert isinstance(bundle.size_grid_guidance, SizeGridGuidanceApiService)
    # 构造零凭证解析 / 零网络调用。
    assert resolver.calls == []
    assert transport.calls == []

    # create_app 接受真实 bundle，并注册新的可选属性端点。
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"bob": Role.EDITOR}),
        csrf_secret=_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        channel_services=bundle,
    )
    paths = set(app.openapi()["paths"])
    assert f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTES_PATH}" in paths
    assert "/api/v1/channel/size-grid-guidance/suggest" in paths


def test_bundle_without_optional_attributes_keeps_old_fixture_compatible(tmp_path) -> None:
    runtime = _open_root(tmp_path)
    bundle = _bundle(runtime, _RecordingResolver(), _FakeTransport())

    legacy = dataclasses.replace(bundle, optional_attributes=None)
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"bob": Role.EDITOR}),
        csrf_secret=_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        channel_services=legacy,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTES_PATH}",
            json={
                "channel_account_key": _ACCOUNT_KEY,
                "product_key": "calzas-rojas",
                "source_revision_id": "rev-1",
                "category_id": "MLC1051",
            },
            headers={
                X_AUTHENTICATED_USER: "bob",
                X_CSRF_TOKEN: app.state.csrf.issue(actor="bob", host="testserver"),
                X_IDEMPOTENCY_KEY: "opt-legacy-1",
                "Origin": "http://testserver",
            },
        )
    assert resp.status_code == 500
    assert resp.json()["error"]["details"]["reason"] == "dependency_invalid"


def test_real_assembly_api_reports_missing_revision_without_credentials_or_network(
    tmp_path,
) -> None:
    runtime = _open_root(tmp_path)
    _seed_account(runtime)
    resolver = _RecordingResolver()
    transport = _FakeTransport()
    bundle = _bundle(runtime, resolver, transport)

    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"bob": Role.EDITOR}),
        csrf_secret=_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        channel_services=bundle,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            f"{API_PREFIX}{AI_OPTIONAL_ATTRIBUTES_PATH}",
            json={
                "channel_account_key": _ACCOUNT_KEY,
                "product_key": "calzas-rojas",
                "source_revision_id": "rev-1",
                "category_id": "MLC1051",
            },
            headers={
                X_AUTHENTICATED_USER: "bob",
                X_CSRF_TOKEN: app.state.csrf.issue(actor="bob", host="testserver"),
                X_IDEMPOTENCY_KEY: "opt-real-1",
                "Origin": "http://testserver",
            },
        )
        guidance = client.post(
            "/api/v1/channel/size-grid-guidance/suggest",
            json={"channel_account_key": _ACCOUNT_KEY, "product_key": "missing-product",
                  "expected_revision_id": "rev-missing", "category_id": "MLC1051",
                  "template_attributes": {"GENDER": "female"}, "selected_skus": ["SKU-1"]},
            headers={
                X_AUTHENTICATED_USER: "bob",
                X_CSRF_TOKEN: app.state.csrf.issue(actor="bob", host="testserver"),
                X_IDEMPOTENCY_KEY: "size-grid-guidance-compose-1",
                "Origin": "http://testserver",
            },
        )

    # 真实 Application 链路在权威商品 Revision 缺失时稳定 404，不做任何远端/凭证调用。
    assert resp.status_code == 404
    assert guidance.status_code == 409
    assert guidance.json()["error"]["details"]["reason"] == "revision_conflict"
    error = resp.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["reason"] == "product_missing"
    assert resolver.calls == []
    assert transport.calls == []
    assert str(tmp_path) not in resp.text


def test_size_grid_guidance_api_validates_body_and_requires_ai_capability(tmp_path) -> None:
    runtime = _open_root(tmp_path)
    bundle = _bundle(runtime, _RecordingResolver(), _FakeTransport())

    class _GuidanceStub:
        def __init__(self) -> None:
            self.calls: list[tuple[object, dict[str, object]]] = []

        def suggest(self, context: object, **kwargs: object) -> dict[str, object]:
            self.calls.append((context, kwargs))
            return {"candidate_fields": [], "missing": [], "sources": []}

    guidance_stub = _GuidanceStub()
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(
            {"editor": Role.EDITOR, "viewer": Role.VIEWER}
        ),
        csrf_secret=_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        channel_services=dataclasses.replace(bundle, size_grid_guidance=guidance_stub),
    )
    url = "/api/v1/channel/size-grid-guidance/suggest"
    body = {
        "channel_account_key": _ACCOUNT_KEY,
        "product_key": "synthetic-product",
        "expected_revision_id": "rev-synthetic-1",
        "category_id": "MLC1051",
        "template_attributes": {"GENDER": "female"},
        "selected_skus": ["SKU-1"],
        "confirmed_measure_type": "BODY_MEASURE",
    }

    def _headers(actor: str, key: str) -> dict[str, str]:
        return {
            X_AUTHENTICATED_USER: actor,
            X_CSRF_TOKEN: app.state.csrf.issue(actor=actor, host="testserver"),
            X_IDEMPOTENCY_KEY: key,
            "Origin": "http://testserver",
        }

    with TestClient(app, raise_server_exceptions=False) as client:
        valid = client.post(url, json=body, headers=_headers("editor", "size-valid-1"))
        # Client-authored facts/schema are prohibited; callers may only select bounded IDs.
        injected = client.post(
            url,
            json={**body, "facts": [{"value": "fabricated"}], "schema": {"fields": []}},
            headers=_headers("editor", "size-injected-1"),
        )
        unauthorized = client.post(
            url, json=body, headers=_headers("viewer", "size-viewer-1")
        )

    assert valid.status_code == 200
    assert valid.json()["data"]["candidate_fields"] == []
    assert len(guidance_stub.calls) == 1
    context, kwargs = guidance_stub.calls[0]
    assert context.has_capability(Capability.READ)
    assert context.has_capability(Capability.AI_INVOKE)
    assert kwargs["selected_skus"] == ["SKU-1"]
    assert kwargs["confirmed_measure_type"] == "BODY_MEASURE"
    assert injected.status_code == 400
    assert injected.json()["error"]["details"]["reason"] == "request_invalid"
    assert unauthorized.status_code == 403
    assert unauthorized.json()["error"]["details"]["reason"] == "ai_invoke_required"
    assert len(guidance_stub.calls) == 1
