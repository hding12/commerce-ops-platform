"""S4-02E4 ``web.api.media_hero_actions`` 薄 FastAPI 动作 Router 定向测试。

范围与边界（覆盖任务验收标准）：

- **薄映射**：Router 工厂显式注入最小 ``execute(command)`` Protocol，构造期
  runtime_checkable fail-closed；模块不导入 infrastructure / adapters /
  repository / ``application.system`` / pages，不注册到 ``create_app``
  （AST 导入审计 + 组合测试只 ``include_router``）。
- **八动作映射**：``create_draft``（只收 version_name）、``clone_draft``
  （source_version_id + version_name）、``rename_draft``（hero_version_id +
  version_name）、``set_binding``（hero_version_id + variant_id + sha256 →
  ``HeroVersionBinding``）、``remove_binding``（hero_version_id + variant_id）、
  ``promote`` / ``archive`` / ``delete_draft``（只收 hero_version_id）。每动作
  恰一次 ``execute``，载荷互斥、客户端不可提交任意版本身份/正文。
- **确定性身份**：``mutation_id`` 由固定 mutation 域（``hero-mutation``）+ actor
  + 非空 Idempotency-Key 单向 SHA-256 派生（八动作共用）；CREATE_DRAFT /
  CLONE_DRAFT 的**新 hero_version_id** 由另一固定域（``hero-version``，域隔离）
  派生且不接受客户端覆盖；其余动作使用请求已清洗目标版本身份。同请求重试一致、
  CLONE 新 id != source；原始 key/actor 不进错误与成功输出。
- **响应投影**：成功只回 ``{data: HeroMutationResult.to_public()}``；APPLIED /
  NEEDS_REVIEW / NO_CHANGE（无 mutation_id、replayed=false）与 Application
  稳定错误原样安全投影/透传；结果身份漂移（action / product_key /
  hero_version_id / mutation_id）在投影前 fail-closed
  （``invalid_state`` / ``service_result_invalid``），不回显动态身份。
- **严格形状**：未知动作、动作互斥违约、额外字段（含客户端 mutation_id /
  create 的 hero_version_id / 版本正文键）、缺失、类型、SHA / token 形状错误，
  全部在服务前稳定拒绝且**零调用**，静态脱敏消息（不回显动态非法值 / repr /
  版本名 / 路径）。
- **安全中间件透传**：Viewer（无 product.write）与维护只读门禁由服务权威拒绝
  并原样透传；Host / 身份 / Origin / CSRF / Idempotency-Key 门禁由全局中间件
  在服务前拦截（零调用）。Router 只注册**一个 POST** 端点。

只使用 TestClient（ASGI 进程内）+ recording fake service + 合成对象；不访问
网络、不读取或写入正式数据根 / workspace / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
    Role,
)
from commerce_ops.application.media.hero_service import (
    HeroMutationAction,
    HeroMutationApplyStatus,
    HeroMutationCommand,
    HeroMutationResult,
)
from commerce_ops.application.product.hero import HeroVersionBinding

from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.api.media_hero_actions import (
    API_PREFIX,
    HERO_MUTATION_ACTIONS_PATH,
    HeroMutationActionService,
    create_hero_actions_router,
    derive_hero_token,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "web" / "api" / "media_hero_actions.py"

_KEY = "buf-0001"
_TARGET_VERSION = "hero-0001"
_SRC_VERSION = "hero-0002"
_VARIANT = "v-11"
_OTHER_VARIANT = "v-22"
_NAME = "首版主图"
_NEW_NAME = "Borrador nuevo"
_COPY_NAME = "首版主图 - 2"

# 动作 URL（product_key 来自 URL 路径；单 POST 写端点）。
_ACTIONS_URL = f"{API_PREFIX}/{_KEY}/hero-versions/actions"

_USERS: dict[str, Role] = {"alice": Role.VIEWER, "bob": Role.EDITOR}
_SECRET = "s4-02e4-hero-mutation-api-test-secret-0123456789abcdef"
_TRUSTED = {"testclient", "127.0.0.1"}
_ALLOWED = {"testserver"}

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_MUTATION_PREFIX = "hero-mutation-"
_VERSION_PREFIX = "hero-version-"


def sha_tag(seed: int) -> str:
    """唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


# ---------------------------------------------------------------------------
# recording fake service
# ---------------------------------------------------------------------------


class RecordingMutationService:
    """记录每次 ``execute`` 的最小服务 fake（可注入结果构造器 / 错误）。

    默认按命令构造 APPLIED ``HeroMutationResult``（mutation / 版本身份 =
    命令身份）；可开启 capability / 维护门禁强制（仿真实服务在无 product.write
    或维护只读时于任何 IO 前拒绝），或注入 fixed result / 抛错。
    """

    def __init__(
        self, *, enforce_product_write: bool = False,
        enforce_maintenance_gate: bool = False,
        error: Exception | None = None, result_for: Any = None,
    ) -> None:
        self.calls: list[HeroMutationCommand] = []
        self.enforce_product_write = enforce_product_write
        self.enforce_maintenance_gate = enforce_maintenance_gate
        self.error: Exception | None = error
        self.result_for: Any = result_for  # callable(command) -> HeroMutationResult
        self.last_result: HeroMutationResult | None = None

    def execute(self, command: HeroMutationCommand) -> HeroMutationResult:
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        if self.enforce_product_write \
                and not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        if self.enforce_maintenance_gate:
            raise PermissionDeniedError(
                "the platform is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )
        if self.result_for is not None:
            self.last_result = self.result_for(command)
            return self.last_result
        result = HeroMutationResult(
            status=HeroMutationApplyStatus.APPLIED,
            action=command.action,
            product_key=command.product_key,
            hero_version_id=command.hero_version_id,
            mutation_id=command.mutation_id,
            replayed=False,
        )
        self.last_result = result
        return result


def applied_result(command: HeroMutationCommand) -> HeroMutationResult:
    return HeroMutationResult(
        status=HeroMutationApplyStatus.APPLIED,
        action=command.action,
        product_key=command.product_key,
        hero_version_id=command.hero_version_id,
        mutation_id=command.mutation_id,
        replayed=True,
    )


def no_change_result(command: HeroMutationCommand) -> HeroMutationResult:
    return HeroMutationResult(
        status=HeroMutationApplyStatus.NO_CHANGE,
        action=command.action,
        product_key=command.product_key,
        hero_version_id=command.hero_version_id,
    )


def needs_review_result(command: HeroMutationCommand) -> HeroMutationResult:
    return HeroMutationResult(
        status=HeroMutationApplyStatus.NEEDS_REVIEW,
        action=command.action,
        product_key=command.product_key,
        hero_version_id=command.hero_version_id,
        mutation_id=command.mutation_id,
        replayed=False,
    )


def drifted_result(
    command: HeroMutationCommand, *,
    status: HeroMutationApplyStatus = HeroMutationApplyStatus.APPLIED,
    action: HeroMutationAction | None = None,
    product_key: str | None = None,
    hero_version_id: str | None = None,
    mutation_id: str | None = None,
) -> HeroMutationResult:
    """构造除指定单字段外与命令一致的结果（用于身份漂移核验测试）。"""
    return HeroMutationResult(
        status=status,
        action=action if action is not None else command.action,
        product_key=(product_key if product_key is not None
                     else command.product_key),
        hero_version_id=(hero_version_id if hero_version_id is not None
                         else command.hero_version_id),
        mutation_id=(mutation_id if mutation_id is not None
                     else command.mutation_id),
        replayed=False,
    )


# ---------------------------------------------------------------------------
# Web 壳 / 请求辅助
# ---------------------------------------------------------------------------


def _build_app(service: RecordingMutationService) -> Any:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(_USERS)),
        csrf_secret=_SECRET,
        trusted_proxy_hosts=set(_TRUSTED),
        allowed_hosts=set(_ALLOWED),
    )
    app.include_router(create_hero_actions_router(service))
    return app


def _csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host="testserver")
    assert token is not None
    return token


def _headers(app: Any, actor: str, *, idem: str = "idem-hero-0001") -> dict[str, str]:
    return {
        X_CSRF_TOKEN: _csrf(app, actor),
        X_IDEMPOTENCY_KEY: idem,
        "Origin": "http://testserver",
    }


def _client(app: Any, actor: str) -> TestClient:
    return TestClient(app, headers={X_AUTHENTICATED_USER: actor})


def _post(
    client: TestClient,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> Any:
    return client.post(_ACTIONS_URL, json=payload, headers=headers)


def _ok_data(resp: Any) -> dict[str, Any]:
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"data"}
    return body["data"]


def _error(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    return err


def _expect_invalid(
    resp: Any, *, field: str, reason: str,
) -> dict[str, Any]:
    """断言一次 400 invalid_argument 且 details 只含 field+reason。"""
    assert resp.status_code == 400
    err = _error(resp)
    assert err["code"] == "invalid_argument"
    assert err["details"] == {"field": field, "reason": reason}
    return err


# ---------------------------------------------------------------------------
# 八动作公共有效载荷构造
# ---------------------------------------------------------------------------


def create_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"action": "create_draft", "version_name": _NAME}
    payload.update(overrides)
    return payload


def clone_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "clone_draft",
        "source_version_id": _SRC_VERSION,
        "version_name": _COPY_NAME,
    }
    payload.update(overrides)
    return payload


def rename_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "rename_draft",
        "hero_version_id": _TARGET_VERSION,
        "version_name": _NEW_NAME,
    }
    payload.update(overrides)
    return payload


def set_binding_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "set_binding",
        "hero_version_id": _TARGET_VERSION,
        "variant_id": _VARIANT,
        "sha256": sha_tag(3),
    }
    payload.update(overrides)
    return payload


def remove_binding_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "remove_binding",
        "hero_version_id": _TARGET_VERSION,
        "variant_id": _VARIANT,
    }
    payload.update(overrides)
    return payload


def _single_id_payload(action: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "hero_version_id": _TARGET_VERSION,
    }
    payload.update(overrides)
    return payload


def promote_payload(**overrides: Any) -> dict[str, Any]:
    return _single_id_payload("promote", **overrides)


def archive_payload(**overrides: Any) -> dict[str, Any]:
    return _single_id_payload("archive", **overrides)


def delete_draft_payload(**overrides: Any) -> dict[str, Any]:
    return _single_id_payload("delete_draft", **overrides)


# ---------------------------------------------------------------------------
# 模块纯度 / 公共面
# ---------------------------------------------------------------------------


def test_module_imports_only_stdlib_fastapi_pydantic_and_frozen_application() -> None:
    """AST 导入审计：media_hero_actions 只允许受限的绝对/相对导入根。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_roots = {
        *(m for m in sys.stdlib_module_names),  # type: ignore[operator]
        "fastapi",
        "pydantic",
        "commerce_ops",
    }
    allowed_full = {
        "commerce_ops.application.contracts",
        "commerce_ops.application.media.hero_service",
        "commerce_ops.application.product.hero",
        "commerce_ops.web.deps",
    }
    seen: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"import outside allowlist: {alias.name}"
                seen.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                assert node.module is not None
                root = node.module.split(".")[0]
                assert root in allowed_roots, f"import outside allowlist: {node.module}"
                if node.module in ("commerce_ops",):
                    assert node.module in allowed_full, \
                        f"exact root import: {node.module}"
                seen.append(node.module)
            else:
                # 相对导入：只允许同包内 ``..deps``（web 安全上下文依赖）。
                assert node.module in (None, "deps"), f"relative import: {node.module}"
                seen.append(f"relative:{node.module}")
    assert len(seen) >= 9
    banned = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.application.system",
        "commerce_ops.application.mutation",
        "commerce_ops.web.pages",
        "commerce_ops.web.templates",
        "commerce_ops.web.static",
        "product_ingest",
        "core",
        "runtime",
    )
    for name in seen:
        assert not name.startswith(banned), f"forbidden import: {name}"


def test_module_public_surface() -> None:
    import importlib

    module = importlib.import_module(
        "commerce_ops.web.api.media_hero_actions")
    for name in (
        "API_PREFIX",
        "HERO_MUTATION_ACTIONS_PATH",
        "create_hero_actions_router",
        "HeroMutationActionService",
        "derive_hero_token",
    ):
        assert name in module.__all__
        assert getattr(module, name) is not None
    assert API_PREFIX == "/api/v1/products"
    assert HERO_MUTATION_ACTIONS_PATH == "/{product_key}/hero-versions/actions"


def test_service_protocol_is_runtime_checkable() -> None:
    assert isinstance(HeroMutationActionService, type)
    assert getattr(HeroMutationActionService, "_is_protocol", False)
    assert getattr(HeroMutationActionService, "_is_runtime_protocol", False)
    # 真实服务与 fake 都结构 conform execute(command)（鸭子：仅方法存在性检查）。
    assert isinstance(RecordingMutationService(), HeroMutationActionService)


def test_router_factory_rejects_invalid_service_fail_closed() -> None:
    for bad in (None, object(), "not-a-service"):
        with pytest.raises(InvalidArgumentError) as exc:
            create_hero_actions_router(bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "service"
        assert exc.value.details["reason"] == "dependency_invalid"
    router = create_hero_actions_router(RecordingMutationService())
    assert router is not None


def test_router_exposes_only_the_single_post_actions_endpoint() -> None:
    """写边界：router 只注册一个 POST 动作端点，无其它方法/路径。"""
    router = create_hero_actions_router(RecordingMutationService())
    assert len(router.routes) == 1
    route = router.routes[0]
    assert getattr(route, "methods", None) == {"POST"}
    assert getattr(route, "path", "") == API_PREFIX + HERO_MUTATION_ACTIONS_PATH


def test_non_post_methods_on_actions_path_are_405_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        get_resp = client.get(
            _ACTIONS_URL, headers=_headers(app, "bob"))
        put_resp = client.put(
            _ACTIONS_URL, json=create_payload(), headers=_headers(app, "bob"))
    for resp in (get_resp, put_resp):
        assert resp.status_code == 405
        err = _error(resp)
        assert err["code"] == "invalid_argument"
    assert len(service.calls) == 0


# ---------------------------------------------------------------------------
# 确定性派生
# ---------------------------------------------------------------------------


def test_derive_tokens_deterministic_domain_separated_and_opaque() -> None:
    first = derive_hero_token("hero-mutation", actor="bob",
                              idempotency_key="idem-1")
    again = derive_hero_token("hero-mutation", actor="bob",
                              idempotency_key="idem-1")
    other_key = derive_hero_token("hero-mutation", actor="bob",
                                  idempotency_key="idem-2")
    other_actor = derive_hero_token("hero-mutation",
                                    actor="alice@example.com",
                                    idempotency_key="idem-1")
    mutation = derive_hero_token("hero-mutation", actor="bob",
                                 idempotency_key="idem-1")
    version = derive_hero_token("hero-version", actor="bob",
                                idempotency_key="idem-1")
    assert first == again
    assert first != other_key
    assert first != other_actor
    # 域隔离：不同 kind 派生结果不同（mutation_id 与新版本身份互不碰撞）。
    assert mutation != version
    for token in (first, mutation, version):
        assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$",
                            token) is not None
        assert len(token) <= 256
    assert mutation.startswith(_MUTATION_PREFIX)
    assert version.startswith(_VERSION_PREFIX)
    assert re.fullmatch(rf"{_MUTATION_PREFIX}[0-9a-f]{{48}}",
                        mutation) is not None
    assert re.fullmatch(rf"{_VERSION_PREFIX}[0-9a-f]{{48}}",
                        version) is not None
    # 原始 key 不回显进派生 token。
    assert "idem-1" not in mutation
    assert "idem-1" not in version


def test_derive_token_rejects_missing_key_and_bad_shape() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        derive_hero_token("hero-mutation", actor="bob", idempotency_key=None)
    assert exc.value.details["field"] == "idempotency_key"
    assert exc.value.details["reason"] == "idempotency_key_missing"
    with pytest.raises(InvalidArgumentError):
        derive_hero_token("hero-mutation", actor="bob",
                          idempotency_key="bad key")
    with pytest.raises(InvalidArgumentError):
        derive_hero_token("hero-mutation", actor="", idempotency_key="idem-1")
    with pytest.raises(InvalidArgumentError):
        derive_hero_token(
            "not-an-ok-kind-with-a-huge-token-that-would-exceed",
            actor="bob", idempotency_key="idem-1")


# ---------------------------------------------------------------------------
# 八动作成功映射（恰一次；CREATE/CLONE 确定性身份；SET_BINDING → Binding）
# ---------------------------------------------------------------------------


def _expect_common(command: HeroMutationCommand, *, idem: str,
                    actor: str = "bob") -> None:
    assert command.product_key == _KEY
    assert command.context.actor == actor
    assert command.context.idempotency_key == idem
    assert command.context.source.value == "web"
    assert isinstance(command.context.request_id, str) \
        and command.context.request_id
    assert command.context.has_capability(Capability.PRODUCT_WRITE)
    assert command.mutation_id == derive_hero_token(
        "hero-mutation", actor=actor, idempotency_key=idem)
    assert command.mutation_id.startswith(_MUTATION_PREFIX)


def test_create_draft_maps_once_with_derived_version_identity() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    idem = "idem-create-0001"
    with _client(app, "bob") as client:
        resp = _post(client, create_payload(), _headers(app, "bob", idem=idem))
    data = _ok_data(resp)
    assert data["status"] == "applied"
    assert data["action"] == "create_draft"
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is HeroMutationAction.CREATE_DRAFT
    _expect_common(command, idem=idem)
    # 新 hero_version_id 由另一固定域派生，客户端不可覆盖。
    assert command.hero_version_id == derive_hero_token(
        "hero-version", actor="bob", idempotency_key=idem)
    assert command.hero_version_id.startswith(_VERSION_PREFIX)
    assert command.hero_version_id != command.mutation_id
    assert command.version_name == _NAME
    # 无其它载荷字段。
    assert command.source_version_id is None
    assert command.variant_id is None
    assert command.binding is None
    assert data["hero_version_id"] == command.hero_version_id
    assert data["mutation_id"] == command.mutation_id
    assert data["replayed"] is False
    assert idem not in resp.text


def test_clone_draft_maps_once_with_derived_new_identity_distinct_from_source() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    idem = "idem-clone-0001"
    with _client(app, "bob") as client:
        resp = _post(client, clone_payload(), _headers(app, "bob", idem=idem))
    data = _ok_data(resp)
    assert data["action"] == "clone_draft"
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is HeroMutationAction.CLONE_DRAFT
    _expect_common(command, idem=idem)
    assert command.hero_version_id == derive_hero_token(
        "hero-version", actor="bob", idempotency_key=idem)
    # 新版本与来源身份不同；source 原样透传（浏览器显式提交来源）。
    assert command.hero_version_id != command.source_version_id
    assert command.source_version_id == _SRC_VERSION
    assert command.version_name == _COPY_NAME
    assert command.variant_id is None and command.binding is None
    assert data["hero_version_id"] == command.hero_version_id


def test_rename_draft_maps_target_version_and_name_once() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, rename_payload(), _headers(app, "bob"))
    _ok_data(resp)
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is HeroMutationAction.RENAME_DRAFT
    # 目标版本身份来自请求（不派生）。
    assert command.hero_version_id == _TARGET_VERSION
    assert command.version_name == _NEW_NAME
    assert command.source_version_id is None
    assert command.variant_id is None and command.binding is None


def test_set_binding_maps_variant_and_sha_into_binding_once() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    target_sha = sha_tag(7)
    with _client(app, "bob") as client:
        resp = _post(client, set_binding_payload(sha256=target_sha),
                     _headers(app, "bob"))
    _ok_data(resp)
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is HeroMutationAction.SET_BINDING
    assert command.hero_version_id == _TARGET_VERSION
    # variant_id + sha256 → 已校验 HeroVersionBinding（内容寻址引用）。
    assert command.binding == HeroVersionBinding(
        variant_id=_VARIANT, sha256=target_sha)
    assert isinstance(command.binding, HeroVersionBinding)
    assert command.binding.variant_id == _VARIANT
    assert command.binding.sha256 == target_sha
    assert _SHA_RE.fullmatch(command.binding.sha256) is not None
    assert command.variant_id is None
    assert command.version_name is None and command.source_version_id is None


def test_remove_binding_maps_target_and_variant_once() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, remove_binding_payload(),
                     _headers(app, "bob"))
    _ok_data(resp)
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is HeroMutationAction.REMOVE_BINDING
    assert command.hero_version_id == _TARGET_VERSION
    assert command.variant_id == _VARIANT
    assert command.binding is None
    assert command.version_name is None and command.source_version_id is None


@pytest.mark.parametrize(
    ("action", "payload_builder", "expected"),
    [
        ("promote", promote_payload, HeroMutationAction.PROMOTE),
        ("archive", archive_payload, HeroMutationAction.ARCHIVE),
        ("delete_draft", delete_draft_payload,
         HeroMutationAction.DELETE_DRAFT),
    ],
)
def test_single_id_actions_map_target_once(
        action: str, payload_builder: Any, expected: HeroMutationAction) -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, payload_builder(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert data["action"] == action
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is expected
    assert command.hero_version_id == _TARGET_VERSION
    # 无载荷动作：其它载荷字段一律为空。
    assert command.version_name is None
    assert command.source_version_id is None
    assert command.variant_id is None
    assert command.binding is None


def test_all_eight_actions_hit_service_exactly_once_each() -> None:
    """八动作全集：每个动作一次请求 → 恰一次 execute，命令 action 一一对应。"""
    service = RecordingMutationService()
    app = _build_app(service)
    builders = (create_payload, clone_payload, rename_payload,
                set_binding_payload, remove_binding_payload, promote_payload,
                archive_payload, delete_draft_payload)
    expected = (
        HeroMutationAction.CREATE_DRAFT,
        HeroMutationAction.CLONE_DRAFT,
        HeroMutationAction.RENAME_DRAFT,
        HeroMutationAction.SET_BINDING,
        HeroMutationAction.REMOVE_BINDING,
        HeroMutationAction.PROMOTE,
        HeroMutationAction.ARCHIVE,
        HeroMutationAction.DELETE_DRAFT,
    )
    with _client(app, "bob") as client:
        for builder in builders:
            resp = _post(client, builder(), _headers(app, "bob"))
            _ok_data(resp)
    assert len(service.calls) == 8
    assert [c.action for c in service.calls] == list(expected)


def test_retry_create_yields_identical_derived_identity() -> None:
    """同一 CREATE 请求重试：派生 mutation_id 与 hero_version_id 完全一致。"""
    service = RecordingMutationService()
    app = _build_app(service)
    idem = "idem-create-retry"
    with _client(app, "bob") as client:
        first = _post(client, create_payload(), _headers(app, "bob", idem=idem))
        second = _post(client, create_payload(), _headers(app, "bob", idem=idem))
    assert first.status_code == 200 and second.status_code == 200
    first_data = first.json()["data"]
    second_data = second.json()["data"]
    assert first_data["mutation_id"] == second_data["mutation_id"]
    assert first_data["hero_version_id"] == second_data["hero_version_id"]
    assert len(service.calls) == 2
    left, right = service.calls
    assert left.mutation_id == right.mutation_id
    assert left.hero_version_id == right.hero_version_id
    assert left.hero_version_id == derive_hero_token(
        "hero-version", actor="bob", idempotency_key=idem)
    assert left.hero_version_id.startswith(_VERSION_PREFIX)


def test_retry_clone_yields_identical_identity_distinct_from_source() -> None:
    """同一 CLONE 请求重试：身份一致且新版本 != 来源版本。"""
    service = RecordingMutationService()
    app = _build_app(service)
    idem = "idem-clone-retry"
    with _client(app, "bob") as client:
        first = _post(client, clone_payload(), _headers(app, "bob", idem=idem))
        second = _post(client, clone_payload(), _headers(app, "bob", idem=idem))
    assert first.status_code == 200 and second.status_code == 200
    left_data = first.json()["data"]
    right_data = second.json()["data"]
    assert left_data["mutation_id"] == right_data["mutation_id"]
    assert left_data["hero_version_id"] == right_data["hero_version_id"]
    assert left_data["hero_version_id"] != _SRC_VERSION
    assert len(service.calls) == 2
    left, right = service.calls
    assert left.hero_version_id == right.hero_version_id
    assert left.source_version_id == right.source_version_id == _SRC_VERSION
    assert left.hero_version_id != left.source_version_id


def test_target_actions_retry_keeps_client_target_identity() -> None:
    """目标动作（rename 等）不派生版本身份：重试身份仍来自请求。"""
    service = RecordingMutationService()
    app = _build_app(service)
    idem = "idem-target-retry"
    with _client(app, "bob") as client:
        first = _post(client, rename_payload(), _headers(app, "bob", idem=idem))
        second = _post(client, rename_payload(), _headers(app, "bob", idem=idem))
    assert first.status_code == 200 and second.status_code == 200
    left, right = service.calls
    assert left.hero_version_id == right.hero_version_id == _TARGET_VERSION
    # mutation_id 仍确定性派生且重试一致。
    assert left.mutation_id == right.mutation_id == derive_hero_token(
        "hero-mutation", actor="bob", idempotency_key=idem)


def test_success_data_never_leaks_idempotency_key_or_actor_text() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    idem = "secret-key-no-echo-1"
    with _client(app, "bob") as client:
        resp = _post(client, create_payload(version_name="vista secreta"),
                     _headers(app, "bob", idem=idem))
    text = resp.text
    assert idem not in text
    # 版本名属业务内容，成功投影不含；actor 文本不回显。
    assert "vista secreta" not in text
    assert "secret" not in text


# ---------------------------------------------------------------------------
# 响应投影：APPLIED / NEEDS_REVIEW / NO_CHANGE / conflict 透传
# ---------------------------------------------------------------------------


def _public_keys() -> frozenset[str]:
    return frozenset({
        "status", "action", "product_key", "hero_version_id",
        "mutation_id", "replayed",
    })


def test_applied_result_projected_once() -> None:
    service = RecordingMutationService(result_for=applied_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert set(data) == _public_keys()
    assert data["status"] == "applied"
    assert data["action"] == "promote"
    assert data["product_key"] == _KEY
    assert data["hero_version_id"] == _TARGET_VERSION
    assert data["mutation_id"] and data["replayed"] is True
    assert len(service.calls) == 1


def test_needs_review_result_projected_once() -> None:
    service = RecordingMutationService(result_for=needs_review_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, clone_payload(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert set(data) == _public_keys()
    assert data["status"] == "needs_review"
    assert data["action"] == "clone_draft"
    assert data["hero_version_id"] == derive_hero_token(
        "hero-version", actor="bob", idempotency_key="idem-hero-0001")
    assert data["mutation_id"]
    assert data["replayed"] is False
    assert len(service.calls) == 1


def test_no_change_result_projected_without_mutation_identity() -> None:
    service = RecordingMutationService(result_for=no_change_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, remove_binding_payload(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert data["status"] == "no_change"
    assert data["mutation_id"] is None
    assert data["replayed"] is False
    assert data["hero_version_id"] == _TARGET_VERSION
    assert len(service.calls) == 1
    assert service.calls[0].action is HeroMutationAction.REMOVE_BINDING


# ---------------------------------------------------------------------------
# 结果身份核验：公开投影前 fail-closed（invalid_state / service_result_invalid）
# ---------------------------------------------------------------------------


def _expect_service_result_invalid(resp: Any) -> None:
    """断言一次稳定 invalid_state（reason service_result_invalid），不投影 data。"""
    assert resp.status_code == 409
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert err["code"] == "invalid_state"
    assert err["details"] == {"reason": "service_result_invalid"}


@pytest.mark.parametrize(
    ("override", "label"),
    [
        ({"action": HeroMutationAction.ARCHIVE}, "action_drift"),
        ({"product_key": "otro-producto"}, "product_key_drift"),
        ({"hero_version_id": "hero-9999"}, "hero_version_id_drift"),
        ({"mutation_id": "forged-mutation-0001"},
         "mutation_id_drift_applied"),
    ],
)
def test_result_identity_drift_is_rejected_before_projection(
        override: dict[str, Any], label: str) -> None:
    """APPLIED 结果任一处身份与命令不一致 → 409 invalid_state，不投影 data。"""
    service = RecordingMutationService()

    def drift(command: HeroMutationCommand) -> HeroMutationResult:
        return drifted_result(command, **override)

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(service.calls) == 1, label
    # 不回显漂移后的动态身份（含伪造 mutation / 其它 product / 版本）。
    for token in ("otro-producto", "hero-9999", "forged-mutation-0001"):
        assert token not in resp.text


def test_create_drift_on_derived_version_identity_is_rejected() -> None:
    """CREATE 返回非派生版本身份（服务侧漂移）→ fail-closed。"""
    service = RecordingMutationService()

    def drift(command: HeroMutationCommand) -> HeroMutationResult:
        return drifted_result(command, hero_version_id="hero-no-derivada")

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, create_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(service.calls) == 1
    assert "hero-no-derivada" not in resp.text


def test_result_mutation_drift_is_rejected_for_needs_review() -> None:
    """NEEDS_REVIEW 同样核验派生 mutation 身份。"""
    service = RecordingMutationService()

    def drift(command: HeroMutationCommand) -> HeroMutationResult:
        return drifted_result(
            command, status=HeroMutationApplyStatus.NEEDS_REVIEW,
            mutation_id="forged-mutation-needsreview")

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, clone_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(service.calls) == 1
    assert "forged-mutation-needsreview" not in resp.text


def test_no_change_drift_free_result_still_projected() -> None:
    """NO_CHANGE 空身份由 DTO 保证；匹配的 NO_CHANGE 结果原样投影。"""
    service = RecordingMutationService(result_for=no_change_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, remove_binding_payload(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert data["status"] == "no_change"
    assert data["mutation_id"] is None and data["replayed"] is False
    assert len(service.calls) == 1


def test_non_result_service_return_is_fail_closed() -> None:
    """服务返回非 HeroMutationResult → 稳定 invalid_state（非 dependency_invalid）。"""
    class GarbageService:
        def __init__(self) -> None:
            self.calls: list[HeroMutationCommand] = []

        def execute(self, command: HeroMutationCommand) -> object:
            self.calls.append(command)
            return object()

    garbage = GarbageService()
    app = _build_app(garbage)  # type: ignore[arg-type]
    with _client(app, "bob") as client:
        resp = _post(client, archive_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(garbage.calls) == 1


def test_drift_never_uses_dependency_invalid_reason() -> None:
    """身份漂移 reason 固定为 service_result_invalid（不用 dependency_invalid）。"""
    service = RecordingMutationService()

    def drift(command: HeroMutationCommand) -> HeroMutationResult:
        return drifted_result(command, hero_version_id="hero-7777")

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, rename_payload(), _headers(app, "bob"))
    assert resp.json()["error"]["details"]["reason"] == "service_result_invalid"
    assert "dependency_invalid" not in resp.text
    assert len(service.calls) == 1


def test_application_conflict_is_passed_through() -> None:
    service = RecordingMutationService()
    service.error = ConflictError(
        "the mutation conflicts with a concurrent change",
        details={"reason": "concurrent_change"},
    )
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), _headers(app, "bob"))
    assert resp.status_code == 409
    err = _error(resp)
    assert err["code"] == "conflict"
    assert err["details"] == {"reason": "concurrent_change"}
    assert len(service.calls) == 1


def test_application_not_found_is_passed_through() -> None:
    service = RecordingMutationService()
    service.error = NotFoundError(
        "the hero version was not found for the requested product",
        details={"field": "hero_version_id", "reason": "version_missing"},
    )
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, rename_payload(), _headers(app, "bob"))
    assert resp.status_code == 404
    err = _error(resp)
    assert err["code"] == "not_found"
    assert err["details"] == {"field": "hero_version_id",
                              "reason": "version_missing"}
    assert len(service.calls) == 1


def test_viewer_denial_is_passed_through_from_service() -> None:
    """Viewer（无 product.write）由服务权威拒绝；Router 不预判能力。"""
    service = RecordingMutationService(enforce_product_write=True)
    app = _build_app(service)
    with _client(app, "alice") as client:
        resp = _post(client, promote_payload(), _headers(app, "alice"))
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"] == {"reason": "product_write_required"}
    assert len(service.calls) == 1
    # 同一服务 editor 可写。
    with _client(app, "bob") as client:
        resp2 = _post(client, promote_payload(), _headers(app, "bob"))
    assert resp2.status_code == 200
    assert len(service.calls) == 2


def test_maintenance_gate_denial_is_passed_through_from_service() -> None:
    """维护只读门禁（MAINTENANCE_READ_ONLY）由服务权威拒绝并原样透传。"""
    service = RecordingMutationService(enforce_maintenance_gate=True)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, create_payload(), _headers(app, "bob"))
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"] == {"reason": "maintenance_read_only"}
    assert len(service.calls) == 1
    # 内容 no-op 同样先过门禁（服务判定），Router 只透传。
    assert resp.text and "idem" not in resp.text


# ---------------------------------------------------------------------------
# 严格形状：未知动作 / 互斥 / 额外字段 / 缺失 / 类型 / SHA / token
# ---------------------------------------------------------------------------


def test_unknown_action_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    cases = [
        {"action": "activate", "hero_version_id": _TARGET_VERSION},
        {"action": "set_default", "hero_version_id": _TARGET_VERSION},
        {"action": 7, "hero_version_id": _TARGET_VERSION},
        {"version_name": _NAME},  # 缺 action 判别键
    ]
    for payload in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        assert resp.status_code == 400
        err = _error(resp)
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] in (
            "unknown_action", "request_invalid")
    assert len(service.calls) == 0


def test_client_submitted_mutation_and_version_ids_are_rejected() -> None:
    """客户端不可提交 mutation_id；create/clone 不可提交 hero_version_id。"""
    service = RecordingMutationService()
    app = _build_app(service)
    # mutation_id：任何动作都拒绝（router 确定性派生）。
    with _client(app, "bob") as client:
        resp = _post(client, dict(promote_payload(),
                                  mutation_id="client-forged-mut"),
                     _headers(app, "bob"))
    _expect_invalid(resp, field="mutation_id", reason="extra_field")
    # create/clone：hero_version_id 由 router 派生，不接受客户端覆盖。
    for payload in (dict(create_payload(), hero_version_id="hero-forzada"),
                    dict(clone_payload(), hero_version_id="hero-forzada")):
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field="hero_version_id", reason="extra_field")
    assert len(service.calls) == 0
    assert "client-forged-mut" not in resp.text
    assert "hero-forzada" not in resp.text


def test_version_body_and_client_control_fields_are_rejected() -> None:
    """版本正文/控制字段（created_at / current / platform / bindings 正文）拒绝。"""
    service = RecordingMutationService()
    app = _build_app(service)
    cases = [
        ("created_at", "2026-09-05T08:00:00Z"),
        ("current", True),
        ("platform", "ml"),
        ("bindings", [{"variant_id": _VARIANT,
                       "sha256": sha_tag(1)}]),
        ("sha256", sha_tag(1)),  # 与动作无关的 sha 键（rename 不许 sha）
        ("replayed", True),
    ]
    for key, value in cases:
        with _client(app, "bob") as client:
            resp = _post(client, dict(rename_payload(), **{key: value}),
                         _headers(app, "bob"))
        _expect_invalid(resp, field=key, reason="extra_field")
        assert "secret" not in resp.text
    assert len(service.calls) == 0


def test_cross_action_payload_fields_are_mutually_exclusive() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    cases = [
        (create_payload(source_version_id=_SRC_VERSION),
         "source_version_id"),
        (create_payload(variant_id=_VARIANT), "variant_id"),
        (clone_payload(variant_id=_VARIANT), "variant_id"),
        (rename_payload(sha256=sha_tag(1)), "sha256"),
        (rename_payload(variant_id=_VARIANT), "variant_id"),
        (set_binding_payload(version_name=_NAME), "version_name"),
        (set_binding_payload(source_version_id=_SRC_VERSION),
         "source_version_id"),
        (remove_binding_payload(sha256=sha_tag(1)), "sha256"),
        (promote_payload(version_name=_NAME), "version_name"),
        (archive_payload(variant_id=_VARIANT), "variant_id"),
        (delete_draft_payload(source_version_id=_SRC_VERSION),
         "source_version_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="extra_field")
    assert len(service.calls) == 0


def test_missing_required_fields_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    cases = [
        ({"action": "create_draft"}, "version_name"),
        ({"action": "clone_draft", "version_name": _COPY_NAME},
         "source_version_id"),
        ({"action": "clone_draft",
          "source_version_id": _SRC_VERSION}, "version_name"),
        ({"action": "rename_draft",
          "version_name": _NEW_NAME}, "hero_version_id"),
        ({"action": "rename_draft",
          "hero_version_id": _TARGET_VERSION}, "version_name"),
        ({"action": "set_binding",
          "hero_version_id": _TARGET_VERSION,
          "sha256": sha_tag(1)}, "variant_id"),
        ({"action": "set_binding",
          "hero_version_id": _TARGET_VERSION,
          "variant_id": _VARIANT}, "sha256"),
        ({"action": "set_binding",
          "variant_id": _VARIANT, "sha256": sha_tag(1)},
         "hero_version_id"),
        ({"action": "remove_binding",
          "hero_version_id": _TARGET_VERSION}, "variant_id"),
        ({"action": "promote"}, "hero_version_id"),
        ({"action": "archive"}, "hero_version_id"),
        ({"action": "delete_draft"}, "hero_version_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="missing_field")
    assert len(service.calls) == 0


def test_strict_types_reject_wrong_kinds() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    cases = [
        (create_payload(version_name=7), "version_name"),
        (create_payload(version_name=True), "version_name"),
        (create_payload(version_name=None), "version_name"),
        (clone_payload(source_version_id=5), "source_version_id"),
        (clone_payload(version_name=["Copia"]), "version_name"),
        (rename_payload(hero_version_id=1.5), "hero_version_id"),
        (rename_payload(version_name={"x": 1}), "version_name"),
        (set_binding_payload(variant_id=False), "variant_id"),
        (set_binding_payload(sha256=123), "sha256"),
        (set_binding_payload(sha256=None), "sha256"),
        (remove_binding_payload(variant_id=["v-11"]), "variant_id"),
        (promote_payload(hero_version_id=0), "hero_version_id"),
        (archive_payload(hero_version_id=None), "hero_version_id"),
        (delete_draft_payload(hero_version_id=["hero-0001"]),
         "hero_version_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="invalid_type")
    assert len(service.calls) == 0


def test_sha_validation_is_strict_and_does_not_echo() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    secrets = [
        "UPPERCASE-IS-NOT-ALLOWED-" + "0" * 40,
        "0" * 63,  # 长度不足
        sha_tag(1) + "0",  # 长度超
        "zz" + "0" * 62,
        "https://cdn.example.invalid/path",
    ]
    for bad in secrets:
        with _client(app, "bob") as client:
            resp = _post(client, set_binding_payload(sha256=bad),
                         _headers(app, "bob"))
        _expect_invalid(resp, field="sha256", reason="invalid_sha256")
        assert bad not in resp.text
    assert len(service.calls) == 0


def test_identity_token_format_is_validated() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    cases = [
        (rename_payload(hero_version_id="hero 0001"), "hero_version_id"),
        (clone_payload(source_version_id="hero/0002"), "source_version_id"),
        (set_binding_payload(variant_id="v id"), "variant_id"),
        (promote_payload(hero_version_id="../hero-0001"),
         "hero_version_id"),
        (archive_payload(hero_version_id="héroe-0001"),
         "hero_version_id"),
        (delete_draft_payload(hero_version_id=""),
         "hero_version_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="invalid_token")
    assert len(service.calls) == 0


def test_path_product_key_token_is_required() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = client.post(
            f"{API_PREFIX}/bad key/hero-versions/actions",
            json=promote_payload(),
            headers=_headers(app, "bob"),
        )
    assert resp.status_code == 404
    err = _error(resp)
    assert err["code"] == "not_found"
    assert err["details"] == {"field": "product_key",
                              "reason": "product_not_found"}
    assert len(service.calls) == 0


def test_all_strict_errors_stay_sanitized() -> None:
    """多种非法输入：动态值永不进入响应；details 只含静态 field/reason。"""
    service = RecordingMutationService()
    app = _build_app(service)
    secret_tokens = [
        "C:\\fakepath\\secret-metrica.png",
        "https://cdn.example.invalid/secret-media",
        sha_tag(200),
        "s3cret-idempotency-key-value",
        "nombre-muy-secreto",
    ]
    # 非法 sha 不回显。
    with _client(app, "bob") as client:
        bad_sha = _post(client, set_binding_payload(
            sha256="C:\\fakepath\\secret-metrica.png"),
            _headers(app, "bob"))
    err = _expect_invalid(bad_sha, field="sha256", reason="invalid_sha256")
    assert "fakepath" not in (bad_sha.text + str(err))
    assert "secret-metrica.png" not in (bad_sha.text + str(err))
    # 同请求带多个额外/非法字段：无论命中哪条稳定错误，动态值都不泄漏。
    payload = dict(create_payload(version_name="nombre-muy-secreto"))
    payload["sha256s"] = [sha_tag(200)]
    payload["media_url"] = secret_tokens[1]
    payload["extra"] = secret_tokens[0]
    with _client(app, "bob") as client:
        resp = _post(client, payload, _headers(app, "bob"))
    assert resp.status_code == 400
    err2 = _error(resp)
    assert err2["code"] == "invalid_argument"
    text = resp.text + str(err2)
    for token in secret_tokens:
        assert token not in text
    assert len(service.calls) == 0


def test_non_object_body_and_malformed_json_are_rejected() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    headers = _headers(app, "bob")
    with _client(app, "bob") as client:
        array_resp = client.post(_ACTIONS_URL, content="[1,2,3]",
                                 headers={**headers,
                                          "Content-Type": "application/json"})
        bad_resp = client.post(_ACTIONS_URL, content='{"action": ',
                               headers={**headers,
                                        "Content-Type": "application/json"})
    for resp in (array_resp, bad_resp):
        assert resp.status_code == 400
        err = _error(resp)
        assert err["code"] == "invalid_argument"
    assert len(service.calls) == 0


# ---------------------------------------------------------------------------
# 安全中间件门禁（在服务前拦截，零调用）
# ---------------------------------------------------------------------------


def _write_headers_without(app: Any, actor: str, *, drop: str) -> dict[str, str]:
    headers = _headers(app, actor)
    headers.pop(drop, None)
    return headers


def test_missing_csrf_is_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(),
                     _write_headers_without(app, "bob", drop=X_CSRF_TOKEN))
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"].get("reason") == "csrf_missing"
    assert len(service.calls) == 0


def test_missing_idempotency_key_is_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(),
                     _write_headers_without(app, "bob",
                                            drop=X_IDEMPOTENCY_KEY))
    assert resp.status_code == 400
    err = _error(resp)
    assert err["code"] == "invalid_argument"
    assert err["details"].get("reason") == "missing_idempotency_key"
    assert len(service.calls) == 0


def test_invalid_idempotency_key_shape_is_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    headers = _headers(app, "bob")
    headers[X_IDEMPOTENCY_KEY] = "no spaces allowed"
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), headers)
    assert resp.status_code == 400
    err = _error(resp)
    assert err["code"] == "invalid_argument"
    assert err["details"].get("reason") == "invalid_idempotency_key"
    assert "no spaces allowed" not in resp.text
    assert len(service.calls) == 0


def test_origin_mismatch_is_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    headers = _headers(app, "bob")
    headers["Origin"] = "http://evil.example.invalid"
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), headers)
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"].get("reason") == "origin_mismatch"
    assert len(service.calls) == 0


def test_unauthenticated_write_is_rejected() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    headers = _headers(app, "bob")
    with TestClient(app) as client:
        resp = client.post(_ACTIONS_URL, json=promote_payload(),
                           headers=headers)
    assert resp.status_code == 401
    err = _error(resp)
    assert err["code"] == "unauthorized"
    assert len(service.calls) == 0


def test_disallowed_host_is_rejected_before_service() -> None:
    service = RecordingMutationService()
    app = _build_app(service)
    csrf = app.state.csrf.issue(actor="bob", host="testserver")
    assert csrf is not None
    headers = {
        X_CSRF_TOKEN: csrf,
        X_IDEMPOTENCY_KEY: "idem-host-1",
    }
    with TestClient(app, base_url="http://evil.example",
                    headers={X_AUTHENTICATED_USER: "bob"}) as client:
        resp = client.post(_ACTIONS_URL, json=promote_payload(),
                           headers=headers)
    assert resp.status_code == 400
    err = _error(resp)
    assert err["code"] == "invalid_argument"
    assert err["details"].get("reason") == "invalid_host"
    assert len(service.calls) == 0


def test_untrusted_peer_write_is_rejected_before_service() -> None:
    """不可信 peer 伪造 X-Authenticated-User 一律拒绝（不信任 Header）。"""
    query_service = RecordingMutationService()
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(_USERS)),
        csrf_secret=_SECRET,
        trusted_proxy_hosts={"127.0.0.1", "::1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_hero_actions_router(query_service))
    headers = _headers(app, "bob")
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), headers)
    assert resp.status_code == 401
    err = _error(resp)
    assert err["code"] == "unauthorized"
    assert err["details"].get("reason") == "untrusted_source"
    assert len(query_service.calls) == 0


def test_valid_editor_write_is_not_rejected_by_middleware() -> None:
    """editor + 合法 CSRF/Origin/Idempotency-Key → 到达服务（无中间件误拦截）。"""
    service = RecordingMutationService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, promote_payload(), _headers(app, "bob"))
    assert resp.status_code == 200
    assert len(service.calls) == 1


@pytest.mark.parametrize("action", ["set_group_binding", "remove_group_binding"])
def test_shared_hero_maps_one_group_and_one_command(action):
    service = RecordingMutationService(); app = _build_app(service)
    group = "mg-" + "a" * 64
    payload = {"action": action, "hero_version_id": _TARGET_VERSION, "media_group_id": group}
    if action == "set_group_binding": payload["sha256"] = sha_tag(7)
    with _client(app, "bob") as client:
        resp = _post(client, payload, _headers(app, "bob"))
    assert _ok_data(resp)["action"] == action
    assert len(service.calls) == 1
    assert service.calls[0].media_group_id == group
    assert service.calls[0].variant_id is None
