"""S4-02E2 ``web.api.media_detail`` 薄 FastAPI 动作 Router 定向测试。

范围与边界（覆盖 Codex 验收修正点）：

- **薄映射**：Router 工厂显式注入最小 ``execute(command)`` Protocol，构造期
  fail-closed；模块不导入 infrastructure / adapters / repository / pages，不注册
  到 ``create_app``（AST 导入审计 + 组合测试只 ``include_router``）。
- **四动作映射**：``set_ordered``（有序 sha256 数组，顺序/重复原样保留，空数组 =
  清空）、``replace_at``（单索引 + 单 sha，立即替换一次）、``move``（from/to，
  含同位/短移动）、``apply_source_to_all``（只收 source_variant_id，无任意媒体
  列表）。每个 SHA 构造成 ``core.v2 MediaRef`` 的唯一必要内容引用；source Revision
  身份/编号由请求显式提交，Router 不查询 latest。
- **确定性 ID**：``mutation_id`` / ``new_revision_id`` 由 (kind, actor, 非空
  Idempotency-Key) 单向 SHA-256 派生；域隔离（mutation/revision kind 互异）、
  同请求重试一致、``new_revision_id != source_revision_id``；原始 key/actor 不进
  错误与成功输出。
- **响应投影**：成功只回 ``{data: DetailMediaResult.to_public()}``；APPLIED /
  NEEDS_REVIEW / NO_CHANGE 及 Application conflict 原样安全投影/透传。
- **严格形状**：未知动作、动作互斥违约、额外字段（含客户端 mutation_id /
  new_revision_id / Revision 正文键）、缺失、类型、SHA / token / 越界，全部在
  服务前稳定拒绝且**零调用**，静态脱敏消息（不回显动态非法值 / repr / 媒体引用 /
  路径）。
- **安全中间件透传**：Viewer（无 product.write）由服务权威拒绝并原样透传；Host /
  Origin / CSRF / Idempotency-Key 门禁由全局中间件在服务前拦截（零调用）。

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

from core.v2 import MediaRef

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    PermissionDeniedError,
    Role,
)
from commerce_ops.application.media.detail_service import (
    DetailMediaAction,
    DetailMediaApplyStatus,
    DetailMediaCommand,
    DetailMediaResult,
)
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.api.media_detail import (
    API_PREFIX,
    DETAIL_MEDIA_ACTIONS_PATH,
    DetailMediaActionService,
    create_detail_media_router,
    derive_detail_token,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "web" / "api" / "media_detail.py"

_KEY = "buf-0001"
_SRC_REVISION = "rev-0100"
_SRC_NUMBER = 3
_VIEW_VARIANT = "v-11"
_VIEW_SOURCE_VARIANT = "v-11"

# 动作路径（product_key 来自 URL）。
_ACTIONS_URL = f"{API_PREFIX}/{_KEY}/detail-media/actions"

_USERS: dict[str, Role] = {"alice": Role.VIEWER, "bob": Role.EDITOR}
_SECRET = "s4-02e2-detail-media-api-test-secret-0123456789abcdef"
_TRUSTED = {"testclient", "127.0.0.1"}
_ALLOWED = {"testserver"}

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_MUTATION_PREFIX = "detail-mutation-"
_REVISION_PREFIX = "detail-revision-"


def sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


# ---------------------------------------------------------------------------
# recording fake service
# ---------------------------------------------------------------------------


class RecordingActionService:
    """记录每次 ``execute`` 的最小服务 fake（可注入结果构造器 / 错误）。

    默认按命令构造 APPLIED ``DetailMediaResult``（mutation/revision = 派生身份）；
    可开启 capability 强制（仿真实服务在无 product.write 时于任何 IO 前拒绝），
    或注入 fixed result / 抛错。
    """

    def __init__(
        self, *, enforce_product_write: bool = False,
        error: Exception | None = None, result_for: Any = None,
    ) -> None:
        self.calls: list[DetailMediaCommand] = []
        self.enforce_product_write = enforce_product_write
        self.error: Exception | None = error
        self.result_for: Any = result_for  # callable(command) -> DetailMediaResult
        self.last_result: DetailMediaResult | None = None

    def execute(self, command: DetailMediaCommand) -> DetailMediaResult:
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        if self.enforce_product_write \
                and not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        if self.result_for is not None:
            self.last_result = self.result_for(command)
            return self.last_result
        result = DetailMediaResult(
            status=DetailMediaApplyStatus.APPLIED,
            action=command.action,
            product_key=command.product_key,
            source_revision_id=command.source_revision_id,
            source_revision_number=command.source_revision_number,
            mutation_id=command.mutation_id,
            revision_id=command.new_revision_id,
            replayed=False,
            lock_wait_seconds=0.25,
        )
        self.last_result = result
        return result


def applied_result(command: DetailMediaCommand) -> DetailMediaResult:
    return DetailMediaResult(
        status=DetailMediaApplyStatus.APPLIED,
        action=command.action,
        product_key=command.product_key,
        source_revision_id=command.source_revision_id,
        source_revision_number=command.source_revision_number,
        mutation_id=command.mutation_id,
        revision_id=command.new_revision_id,
        replayed=True,
        lock_wait_seconds=0.5,
    )


def no_change_result(command: DetailMediaCommand) -> DetailMediaResult:
    return DetailMediaResult(
        status=DetailMediaApplyStatus.NO_CHANGE,
        action=command.action,
        product_key=command.product_key,
        source_revision_id=command.source_revision_id,
        source_revision_number=command.source_revision_number,
    )


def needs_review_result(command: DetailMediaCommand) -> DetailMediaResult:
    return DetailMediaResult(
        status=DetailMediaApplyStatus.NEEDS_REVIEW,
        action=command.action,
        product_key=command.product_key,
        source_revision_id=command.source_revision_id,
        source_revision_number=command.source_revision_number,
        mutation_id=command.mutation_id,
        revision_id=command.new_revision_id,
        replayed=False,
        lock_wait_seconds=0.0,
    )


def drifted_result(
    command: DetailMediaCommand, *,
    status: DetailMediaApplyStatus = DetailMediaApplyStatus.APPLIED,
    action: DetailMediaAction | None = None,
    product_key: str | None = None,
    source_revision_id: str | None = None,
    source_revision_number: int | None = None,
    mutation_id: str | None = None,
    revision_id: str | None = None,
) -> DetailMediaResult:
    """构造除指定单字段外与命令一致的结果（用于身份漂移核验测试）。"""
    return DetailMediaResult(
        status=status,
        action=action if action is not None else command.action,
        product_key=(product_key if product_key is not None
                     else command.product_key),
        source_revision_id=(source_revision_id if source_revision_id is not None
                            else command.source_revision_id),
        source_revision_number=(source_revision_number
                                if source_revision_number is not None
                                else command.source_revision_number),
        mutation_id=(mutation_id if mutation_id is not None
                     else command.mutation_id),
        revision_id=(revision_id if revision_id is not None
                     else command.new_revision_id),
        replayed=False,
        lock_wait_seconds=0.0,
    )


# ---------------------------------------------------------------------------
# Web 壳 / 请求辅助
# ---------------------------------------------------------------------------


def _build_app(service: RecordingActionService) -> Any:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(_USERS)),
        csrf_secret=_SECRET,
        trusted_proxy_hosts=set(_TRUSTED),
        allowed_hosts=set(_ALLOWED),
    )
    app.include_router(create_detail_media_router(service))
    return app


def _csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host="testserver")
    assert token is not None
    return token


def _headers(app: Any, actor: str, *, idem: str = "idem-0001") -> dict[str, str]:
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
# 公共有效载荷构造
# ---------------------------------------------------------------------------


def _common(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source_revision_id": _SRC_REVISION,
        "source_revision_number": _SRC_NUMBER,
    }
    payload.update(overrides)
    return payload


def set_payload(*shas: str, **overrides: Any) -> dict[str, Any]:
    payload = _common(variant_id=_VIEW_VARIANT, sha256s=list(shas))
    payload.update(overrides)
    payload.setdefault("action", "set_ordered")
    return payload


def replace_payload(index: int = 1, sha: str = "", **overrides: Any) -> dict[str, Any]:
    payload = _common(variant_id=_VIEW_VARIANT, index=index,
                      sha256=sha or sha_tag(9))
    payload.update(overrides)
    payload.setdefault("action", "replace_at")
    return payload


def move_payload(from_index: int = 0, to_index: int = 1, **overrides: Any) -> dict[str, Any]:
    payload = _common(variant_id=_VIEW_VARIANT, from_index=from_index,
                      to_index=to_index)
    payload.update(overrides)
    payload.setdefault("action", "move")
    return payload


def apply_all_payload(**overrides: Any) -> dict[str, Any]:
    payload = _common(source_variant_id=_VIEW_SOURCE_VARIANT)
    payload.update(overrides)
    payload.setdefault("action", "apply_source_to_all")
    return payload


# ---------------------------------------------------------------------------
# 模块纯度 / 公共面
# ---------------------------------------------------------------------------


def test_module_imports_only_stdlib_core_v2_contracts_and_fastapi_pydantic() -> None:
    """AST 导入审计：media_detail 只允许受限的绝对/相对导入根。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_roots = {
        *(m for m in sys.stdlib_module_names),  # type: ignore[operator]
        "fastapi",
        "pydantic",
        "core",
        "commerce_ops",
    }
    allowed_full = {
        "core.v2",
        "commerce_ops.application.contracts",
        "commerce_ops.application.media.detail_service",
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
                if node.module in ("core", "commerce_ops"):
                    assert node.module in allowed_full, f"exact root import: {node.module}"
                seen.append(node.module)
            else:
                # 相对导入：只允许同包内 ``..deps``（web 安全上下文依赖）。
                assert node.module in (None, "deps"), f"relative import: {node.module}"
                seen.append(f"relative:{node.module}")
    assert len(seen) >= 8
    banned = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.application.system",
        "commerce_ops.web.pages",
        "commerce_ops.web.templates",
        "commerce_ops.web.static",
        "product_ingest",
        "core.media",
        "runtime",
    )
    for name in seen:
        assert not name.startswith(banned), f"forbidden import: {name}"


def test_module_public_surface() -> None:
    import importlib

    module = importlib.import_module(
        "commerce_ops.web.api.media_detail")
    for name in (
        "API_PREFIX",
        "DETAIL_MEDIA_ACTIONS_PATH",
        "create_detail_media_router",
        "DetailMediaActionService",
        "derive_detail_token",
    ):
        assert name in module.__all__
        assert getattr(module, name) is not None
    assert API_PREFIX == "/api/v1/products"
    assert DETAIL_MEDIA_ACTIONS_PATH == "/{product_key}/detail-media/actions"


def test_service_protocol_is_runtime_checkable() -> None:
    assert isinstance(DetailMediaActionService, type)
    assert getattr(DetailMediaActionService, "_is_protocol", False)
    assert getattr(DetailMediaActionService, "_is_runtime_protocol", False)
    # 真实服务与 fake 都结构 conform execute(command)（鸭子：仅方法存在性检查）。
    assert isinstance(RecordingActionService(), DetailMediaActionService)


def test_router_factory_rejects_invalid_service_fail_closed() -> None:
    for bad in (None, object(), "not-a-service"):
        with pytest.raises(InvalidArgumentError) as exc:
            create_detail_media_router(bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "service"
        assert exc.value.details["reason"] == "dependency_invalid"
    router = create_detail_media_router(RecordingActionService())
    assert router is not None


# ---------------------------------------------------------------------------
# 确定性派生
# ---------------------------------------------------------------------------


def test_derive_tokens_deterministic_domain_separated_and_opaque() -> None:
    first = derive_detail_token("detail-mutation", actor="bob", idempotency_key="idem-1")
    again = derive_detail_token("detail-mutation", actor="bob", idempotency_key="idem-1")
    other_key = derive_detail_token("detail-mutation", actor="bob", idempotency_key="idem-2")
    other_actor = derive_detail_token("detail-mutation", actor="alice@example.com", idempotency_key="idem-1")
    mutation = derive_detail_token("detail-mutation", actor="bob", idempotency_key="idem-1")
    revision = derive_detail_token("detail-revision", actor="bob", idempotency_key="idem-1")
    assert first == again
    assert first != other_key
    assert first != other_actor
    # 域隔离：不同 kind 派生结果不同（mutation_id 与 new_revision_id 互不碰撞）。
    assert mutation != revision
    for token in (first, mutation, revision):
        assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$", token) is not None
        assert len(token) <= 256
    assert mutation.startswith(_MUTATION_PREFIX)
    assert revision.startswith(_REVISION_PREFIX)
    assert re.fullmatch(rf"{_MUTATION_PREFIX}[0-9a-f]{{48}}", mutation) is not None
    assert re.fullmatch(rf"{_REVISION_PREFIX}[0-9a-f]{{48}}", revision) is not None
    # 原始 key 不回显进派生 token。
    assert "idem-1" not in mutation


def test_derive_token_rejects_missing_key_and_bad_shape() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        derive_detail_token("detail-mutation", actor="bob", idempotency_key=None)
    assert exc.value.details["field"] == "idempotency_key"
    assert exc.value.details["reason"] == "idempotency_key_missing"
    with pytest.raises(InvalidArgumentError):
        derive_detail_token("detail-mutation", actor="bob", idempotency_key="bad key")
    with pytest.raises(InvalidArgumentError):
        derive_detail_token("detail-mutation", actor="", idempotency_key="idem-1")
    with pytest.raises(InvalidArgumentError):
        derive_detail_token("not-an-ok-kind-with-a-huge-token-that-would-exceed", actor="bob", idempotency_key="idem-1")


# ---------------------------------------------------------------------------
# 四动作成功映射（恰一次；SHA → MediaRef；顺序/重复/清空）
# ---------------------------------------------------------------------------


def test_set_ordered_maps_sha_list_to_media_refs_once() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    idem = "idem-set-0001"
    with _client(app, "bob") as client:
        resp = _post(client, set_payload(sha_tag(1), sha_tag(3), sha_tag(1), sha_tag(5)),
                     _headers(app, "bob", idem=idem))
    data = _ok_data(resp)
    assert data["status"] == "applied"
    assert data["action"] == "set_ordered"
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is DetailMediaAction.SET_ORDERED
    assert command.product_key == _KEY
    # 每个 SHA → MediaRef 的唯一必要内容引用；顺序与重复逐字保留。
    assert command.media_refs == tuple(
        MediaRef(sha256=sha_tag(i)) for i in (1, 3, 1, 5))
    assert [ref.sha256 for ref in command.media_refs] == \
        [sha_tag(i) for i in (1, 3, 1, 5)]
    assert command.variant_id == _VIEW_VARIANT
    assert command.source_variant_id is None
    assert command.media_ref is None
    assert command.index is None and command.from_index is None \
        and command.to_index is None


def test_set_ordered_empty_list_allowed_as_clear() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, set_payload(), _headers(app, "bob"))
    _ok_data(resp)
    assert len(service.calls) == 1
    assert service.calls[0].media_refs == ()
    assert service.calls[0].action is DetailMediaAction.SET_ORDERED


def test_replace_at_maps_single_index_and_sha_once() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    target = sha_tag(9)
    with _client(app, "bob") as client:
        resp = _post(client, replace_payload(index=2, sha=target),
                     _headers(app, "bob"))
    _ok_data(resp)
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is DetailMediaAction.REPLACE_AT
    assert command.variant_id == _VIEW_VARIANT
    assert command.index == 2
    assert command.media_ref == MediaRef(sha256=target)
    assert command.media_refs == ()
    assert command.from_index is None and command.to_index is None
    assert command.source_variant_id is None


def test_move_maps_indexes_short_and_same_index() -> None:
    for (frm, to) in ((0, 2), (1, 1), (2, 0)):
        service = RecordingActionService()
        app = _build_app(service)
        with _client(app, "bob") as client:
            resp = _post(client, move_payload(from_index=frm, to_index=to),
                         _headers(app, "bob"))
        _ok_data(resp)
        assert len(service.calls) == 1, (frm, to)
        command = service.calls[0]
        assert command.action is DetailMediaAction.MOVE
        assert command.variant_id == _VIEW_VARIANT
        assert command.from_index == frm and command.to_index == to
        assert command.media_refs == () and command.media_ref is None


def test_apply_source_to_all_maps_only_source_variant_once() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, apply_all_payload(), _headers(app, "bob"))
    _ok_data(resp)
    assert len(service.calls) == 1
    command = service.calls[0]
    assert command.action is DetailMediaAction.APPLY_SOURCE_TO_ALL
    assert command.source_variant_id == _VIEW_SOURCE_VARIANT
    assert command.variant_id is None
    # 浏览器不提交任意媒体列表（服务端从 source Revision 读取）。
    assert command.media_refs == () and command.media_ref is None
    assert command.index is None and command.from_index is None \
        and command.to_index is None


def test_common_identity_and_context_are_passed_through() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    idem = "idem-ctx-88"
    change_reason = "Ordenar detalles de la variante"
    with _client(app, "bob") as client:
        resp = _post(
            client,
            set_payload(sha_tag(1), change_reason=change_reason,
                        source_revision_id="rev-0200", source_revision_number=7),
            _headers(app, "bob", idem=idem),
        )
    _ok_data(resp)
    assert len(service.calls) == 1
    command = service.calls[0]
    # 浏览器显式提交的 source 身份/编号原样传入（Router 不查询 latest）。
    assert command.source_revision_id == "rev-0200"
    assert command.source_revision_number == 7
    assert command.change_reason == change_reason
    assert command.context.actor == "bob"
    assert command.context.idempotency_key == idem
    assert command.context.source.value == "web"
    assert isinstance(command.context.request_id, str) and command.context.request_id
    assert command.context.has_capability(Capability.PRODUCT_WRITE)
    assert command.mutation_id == derive_detail_token(
        "detail-mutation", actor="bob", idempotency_key=idem)
    assert command.new_revision_id == derive_detail_token(
        "detail-revision", actor="bob", idempotency_key=idem)
    # new_revision_id 与 source 不同；原始 key 不出现在成功响应。
    assert command.new_revision_id != "rev-0200"
    assert idem not in resp.text


def test_retry_same_request_yields_identical_derived_identity() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    idem = "idem-retry-0001"
    with _client(app, "bob") as client:
        first = _post(client, move_payload(from_index=0, to_index=2),
                      _headers(app, "bob", idem=idem))
        second = _post(client, move_payload(from_index=0, to_index=2),
                       _headers(app, "bob", idem=idem))
    assert first.status_code == 200 and second.status_code == 200
    first_data = first.json()["data"]
    second_data = second.json()["data"]
    assert first_data["mutation_id"] == second_data["mutation_id"]
    assert first_data["revision_id"] == second_data["revision_id"]
    assert len(service.calls) == 2
    left, right = service.calls
    assert left.mutation_id == right.mutation_id
    assert left.new_revision_id == right.new_revision_id
    assert left.new_revision_id != left.source_revision_id


def test_success_data_never_leaks_idempotency_key_or_actor_text() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    idem = "secret-key-no-echo-1"
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob", idem=idem))
    text = resp.text
    assert idem not in text
    assert "secret" not in text


# ---------------------------------------------------------------------------
# 响应投影：APPLIED / NEEDS_REVIEW / NO_CHANGE / conflict 透传
# ---------------------------------------------------------------------------


def _public_keys() -> frozenset[str]:
    return frozenset({
        "status", "action", "product_key", "source_revision_id",
        "source_revision_number", "mutation_id", "revision_id",
        "replayed", "lock_wait_seconds",
    })


def test_applied_result_projected_once() -> None:
    service = RecordingActionService(result_for=applied_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert set(data) == _public_keys()
    assert data["status"] == "applied"
    assert data["action"] == "move"
    assert data["product_key"] == _KEY
    assert data["source_revision_id"] == _SRC_REVISION
    assert data["source_revision_number"] == _SRC_NUMBER
    assert data["mutation_id"] and data["revision_id"]
    assert data["replayed"] is True
    assert data["lock_wait_seconds"] == 0.5
    assert len(service.calls) == 1


def test_needs_review_result_projected_once() -> None:
    service = RecordingActionService(result_for=needs_review_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, apply_all_payload(), _headers(app, "bob"))
    data = _ok_data(resp)
    assert data["status"] == "needs_review"
    assert data["mutation_id"] and data["revision_id"]
    assert len(service.calls) == 1


def test_no_change_result_projected_without_revision_identity() -> None:
    service = RecordingActionService(result_for=no_change_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(from_index=1, to_index=1),
                     _headers(app, "bob"))
    data = _ok_data(resp)
    assert data["status"] == "no_change"
    assert data["mutation_id"] is None
    assert data["revision_id"] is None
    assert data["replayed"] is False
    assert data["lock_wait_seconds"] == 0.0
    assert len(service.calls) == 1
    assert service.calls[0].action is DetailMediaAction.MOVE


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
        ({"action": DetailMediaAction.SET_ORDERED}, "action_drift"),
        ({"product_key": "otro-producto"}, "product_key_drift"),
        ({"source_revision_id": "rev-9999"}, "source_revision_id_drift"),
        ({"source_revision_number": 99}, "source_revision_number_drift"),
        ({"mutation_id": "forged-mutation-0001"},
         "mutation_id_drift_applied"),
        ({"revision_id": "detail-revision-forged-0001"},
         "revision_id_drift_applied"),
    ],
)
def test_result_identity_drift_is_rejected_before_projection(
        override: dict[str, Any], label: str) -> None:
    """APPLIED 结果任一处身份与命令不一致 → 409 invalid_state，不投影 data。"""
    service = RecordingActionService()

    def drift(command: DetailMediaCommand) -> DetailMediaResult:
        return drifted_result(command, **override)

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(service.calls) == 1, label
    # 不回显漂移后的动态身份（含伪造 mutation/revision / 其它 product）。
    for token in ("otro-producto", "rev-9999", "forged-mutation-0001",
                  "detail-revision-forged-0001"):
        assert token not in resp.text


def test_result_mutation_drift_is_rejected_for_needs_review() -> None:
    """NEEDS_REVIEW 同样核验派生 mutation/revision 身份。"""
    service = RecordingActionService()

    def drift(command: DetailMediaCommand) -> DetailMediaResult:
        return drifted_result(
            command, status=DetailMediaApplyStatus.NEEDS_REVIEW,
            mutation_id="forged-mutation-needsreview")

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(service.calls) == 1
    assert "forged-mutation-needsreview" not in resp.text


def test_no_change_drift_free_result_still_projected() -> None:
    """NO_CHANGE 空身份由 DTO 保证；匹配的 NO_CHANGE 结果原样投影。"""
    service = RecordingActionService(result_for=no_change_result)
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(from_index=1, to_index=1),
                     _headers(app, "bob"))
    data = _ok_data(resp)
    assert data["status"] == "no_change"
    assert len(service.calls) == 1


def test_non_result_service_return_is_fail_closed() -> None:
    """服务返回非 DetailMediaResult → 稳定 invalid_state（非 dependency_invalid）。"""
    class GarbageService:
        def __init__(self) -> None:
            self.calls: list[DetailMediaCommand] = []

        def execute(self, command: DetailMediaCommand) -> object:
            self.calls.append(command)
            return object()

    garbage = GarbageService()
    app = _build_app(garbage)  # type: ignore[arg-type]
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    _expect_service_result_invalid(resp)
    assert len(garbage.calls) == 1


def test_drift_never_uses_dependency_invalid_reason() -> None:
    """身份漂移 reason 固定为 service_result_invalid（不用 dependency_invalid）。"""
    service = RecordingActionService()

    def drift(command: DetailMediaCommand) -> DetailMediaResult:
        return drifted_result(command, source_revision_id="rev-7777")

    service.result_for = drift
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    assert resp.json()["error"]["details"]["reason"] == "service_result_invalid"
    assert "dependency_invalid" not in resp.text
    assert len(service.calls) == 1


def test_application_conflict_is_passed_through() -> None:
    service = RecordingActionService()
    service.error = ConflictError(
        "the mutation conflicts with a concurrent change",
        details={"reason": "concurrent_change"},
    )
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    assert resp.status_code == 409
    err = _error(resp)
    assert err["code"] == "conflict"
    assert err["details"] == {"reason": "concurrent_change"}
    assert len(service.calls) == 1


def test_viewer_denial_is_passed_through_from_service() -> None:
    """Viewer（无 product.write）由服务权威拒绝；Router 不预判能力。"""
    service = RecordingActionService(enforce_product_write=True)
    app = _build_app(service)
    with _client(app, "alice") as client:
        resp = _post(client, move_payload(), _headers(app, "alice"))
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"] == {"reason": "product_write_required"}
    assert len(service.calls) == 1
    # 同一服务 editor 可写。
    with _client(app, "bob") as client:
        resp2 = _post(client, move_payload(), _headers(app, "bob"))
    assert resp2.status_code == 200
    assert len(service.calls) == 2


# ---------------------------------------------------------------------------
# 严格形状：未知动作 / 互斥 / 额外字段 / 缺失 / 类型 / SHA / token / 越界
# ---------------------------------------------------------------------------


def test_unknown_action_rejected_before_service() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, {"action": "reorder", **_common()},
                     _headers(app, "bob"))
    _expect_invalid(resp, field="action", reason="unknown_action")
    assert len(service.calls) == 0


def test_client_submitted_mutation_and_revision_ids_are_rejected() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    payload = set_payload(sha_tag(1))
    for forbidden in ("mutation_id", "new_revision_id"):
        attempt = dict(payload)
        attempt[forbidden] = "client-forged-id"
        with _client(app, "bob") as client:
            resp = _post(client, attempt, _headers(app, "bob"))
        _expect_invalid(resp, field=forbidden, reason="extra_field")
    assert len(service.calls) == 0


def test_revision_body_and_client_control_fields_are_rejected() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    # Revision 正文式键（name_es / styles / media_manifest）不是动作载荷字段。
    for key, value in (("name_es", "secreto nombre"),
                       ("styles", [{"secret": "x"}]),
                       ("media_url", "https://cdn.example.invalid/secret.png")):
        payload = dict(set_payload(sha_tag(1)))
        payload[key] = value
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=key, reason="extra_field")
        assert "secret" not in resp.text
        assert "cdn.example" not in resp.text
    assert len(service.calls) == 0


def test_cross_action_payload_fields_are_mutually_exclusive() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    cases = [
        (set_payload(sha_tag(1), index=3), "index"),
        (replace_payload(sha=sha_tag(1), sha256s=[sha_tag(2)]), "sha256s"),
        (move_payload(index=2), "index"),
        (move_payload(sha256=sha_tag(1)), "sha256"),
        (apply_all_payload(variant_id="v-99"), "variant_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="extra_field")
    assert len(service.calls) == 0


def test_missing_required_fields_rejected_before_service() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    cases = [
        ({"action": "set_ordered", **_common(variant_id=_VIEW_VARIANT)}, "sha256s"),
        ({"action": "replace_at", **_common(variant_id=_VIEW_VARIANT,
                                            sha256=sha_tag(1))}, "index"),
        ({"action": "move", **_common(variant_id=_VIEW_VARIANT,
                                      from_index=0)}, "to_index"),
        ({"action": "move", **_common(variant_id=_VIEW_VARIANT,
                                      to_index=1)}, "from_index"),
        ({"action": "apply_source_to_all", **_common()}, "source_variant_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="missing_field")
    assert len(service.calls) == 0


def test_strict_types_reject_wrong_kinds() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    cases = [
        (move_payload(to_index=1, source_revision_number="3"), "source_revision_number"),
        (move_payload(to_index=1, variant_id=5), "variant_id"),
        (move_payload(from_index=0, to_index=True), "to_index"),
        (move_payload(from_index=1.0, to_index=2), "from_index"),
        (set_payload(1), "sha256s"),  # list 元素为 int
        (set_payload(change_reason=7), "change_reason"),
        (replace_payload(sha=123), "sha256"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="invalid_type")
    assert len(service.calls) == 0


def test_sha_validation_is_strict_and_does_not_echo() -> None:
    service = RecordingActionService()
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
            resp = _post(client, set_payload(bad), _headers(app, "bob"))
        _expect_invalid(resp, field="sha256s", reason="invalid_sha256")
        assert bad not in resp.text
    # replace 单 sha 同样严格。
    with _client(app, "bob") as client:
        resp = _post(client, replace_payload(sha="bad-sha"), _headers(app, "bob"))
    _expect_invalid(resp, field="sha256", reason="invalid_sha256")
    assert len(service.calls) == 0


def test_index_and_revision_number_out_of_range() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    cases = [
        (move_payload(from_index=-1, to_index=1), "from_index"),
        (move_payload(from_index=0, to_index=-3), "to_index"),
        (replace_payload(index=-1), "index"),
        (move_payload(from_index=0, to_index=1, source_revision_number=0),
         "source_revision_number"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="out_of_range")
    assert len(service.calls) == 0


def test_identity_token_format_is_validated() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    cases = [
        (move_payload(source_revision_id="rev 01"), "source_revision_id"),
        (set_payload(sha_tag(1), variant_id="v id"), "variant_id"),
        (apply_all_payload(source_variant_id="v/11"), "source_variant_id"),
    ]
    for payload, field in cases:
        with _client(app, "bob") as client:
            resp = _post(client, payload, _headers(app, "bob"))
        _expect_invalid(resp, field=field, reason="invalid_token")
    assert len(service.calls) == 0


def test_change_reason_content_is_cleaned_by_command_before_service() -> None:
    """超长/含控制字符的 change_reason 在服务前被命令构造稳定拒绝。"""
    service = RecordingActionService()
    app = _build_app(service)
    too_long = "x" * 3000
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(change_reason=too_long),
                     _headers(app, "bob"))
    _expect_invalid(resp, field="change_reason", reason="too_long")
    assert too_long[:8] not in resp.text
    control = "a\x00b"
    with _client(app, "bob") as client:
        resp2 = _post(client, move_payload(change_reason=control),
                      _headers(app, "bob"))
    assert resp2.status_code == 400
    assert resp2.json()["error"]["code"] == "invalid_argument"
    assert len(service.calls) == 0


def test_path_product_key_token_is_required() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = client.post(
            f"{API_PREFIX}/bad key/detail-media/actions",
            json=move_payload(),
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
    service = RecordingActionService()
    app = _build_app(service)
    secret_tokens = [
        "C:\\fakepath\\secret-metrica.png",
        "https://cdn.example.invalid/secret-media",
        sha_tag(200),
        "s3cret-idempotency-key-value",
    ]
    # 非法 sha（长度/字符错误）也不回显。
    with _client(app, "bob") as client:
        bad_sha = _post(client, set_payload("C:\\fakepath\\secret-metrica.png"),
                        _headers(app, "bob"))
    err = _expect_invalid(bad_sha, field="sha256s", reason="invalid_sha256")
    assert "fakepath" not in (bad_sha.text + str(err))
    assert "secret-metrica.png" not in (bad_sha.text + str(err))
    # 同请求带多个额外/非法字段：无论命中哪条稳定错误，动态值都不泄漏。
    payload = dict(set_payload(sha_tag(1)))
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
    service = RecordingActionService()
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
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(),
                     _write_headers_without(app, "bob", drop=X_CSRF_TOKEN))
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"].get("reason") == "csrf_missing"
    assert len(service.calls) == 0


def test_missing_idempotency_key_is_rejected_before_service() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(),
                     _write_headers_without(app, "bob", drop=X_IDEMPOTENCY_KEY))
    assert resp.status_code == 400
    err = _error(resp)
    assert err["code"] == "invalid_argument"
    assert err["details"].get("reason") == "missing_idempotency_key"
    assert len(service.calls) == 0


def test_origin_mismatch_is_rejected_before_service() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    headers = _headers(app, "bob")
    headers["Origin"] = "http://evil.example.invalid"
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), headers)
    assert resp.status_code == 403
    err = _error(resp)
    assert err["code"] == "forbidden"
    assert err["details"].get("reason") == "origin_mismatch"
    assert len(service.calls) == 0


def test_unauthenticated_write_is_rejected() -> None:
    service = RecordingActionService()
    app = _build_app(service)
    headers = _headers(app, "bob")
    with TestClient(app) as client:
        resp = client.post(_ACTIONS_URL, json=move_payload(), headers=headers)
    assert resp.status_code == 401
    err = _error(resp)
    assert err["code"] == "unauthorized"
    assert len(service.calls) == 0


def test_valid_editor_write_is_not_rejected_by_middleware() -> None:
    """editor + 合法 CSRF/Origin/Idempotency-Key → 到达服务（无中间件误拦截）。"""
    service = RecordingActionService()
    app = _build_app(service)
    with _client(app, "bob") as client:
        resp = _post(client, move_payload(), _headers(app, "bob"))
    assert resp.status_code == 200
    assert len(service.calls) == 1


def test_shared_order_maps_one_group_and_one_command():
    service = RecordingActionService(); app = _build_app(service)
    group = "mg-" + "a" * 64
    payload = _common(action="set_shared_ordered", media_group_id=group, sha256s=[sha_tag(1), sha_tag(2)])
    with _client(app, "bob") as client:
        resp = _post(client, payload, _headers(app, "bob", idem="shared-detail"))
    assert _ok_data(resp)["action"] == "set_shared_ordered"
    assert len(service.calls) == 1
    assert service.calls[0].media_group_id == group
    assert service.calls[0].variant_id is None
