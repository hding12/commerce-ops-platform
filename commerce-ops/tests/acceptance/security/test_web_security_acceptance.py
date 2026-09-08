"""S7-03A Web 安全跨模块验收：可信回环代理身份 / 用户解析 / CSRF 绑定。

范围与定位：

- 在**真实 ``create_app`` 整树**（安全中间件 + ExecutionContext 依赖 + 统一错误
  JSON）上挂探针路由（沿用 ``test_web_foundation`` 的既有探针约定），验证跨模块
  不变量：只信回环代理覆盖身份、未知/禁用用户 fail-closed、伪造身份头不可授权、
  CSRF 与 actor+host+过期绑定、错误响应不回显输入。
- 用户解析使用**真实 SQLite ``SQLiteUserRepository``**（migration 14 用户表），
  把「存储中 enabled 用户 → Web 角色 → capabilities」整链打通。
- 真实 Caddy 部署层对 ``X-Authenticated-User`` 的覆盖属**后续部署验收**，本文件
  只验收应用层在「代理信任边界」内外的判定，不伪造 Caddy 已部署的证据。
- 只使用合成 token / tmp SQLite；无网络、无正式运行态访问。
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys as _sys
from typing import Any

import pytest

from fastapi import Depends, Request  # noqa: E402 - 与 _load_web 同源，探针依赖链使用

from commerce_ops.application.contracts import Capability, Role

_HELPERS_FILE = pathlib.Path(__file__).resolve().parent / "_helpers.py"
_SPEC = importlib.util.spec_from_file_location("security_acceptance_helpers", _HELPERS_FILE)
assert _SPEC is not None and _SPEC.loader is not None
helpers = importlib.util.module_from_spec(_SPEC)
_sys.modules["security_acceptance_helpers"] = helpers
assert _SPEC.loader is not None
_SPEC.loader.exec_module(helpers)

utc_after = helpers.utc_after
SYNTHETIC_CSRF_SECRET = helpers.SYNTHETIC_CSRF_SECRET
FixedClock = helpers.FixedClock

HOST = "testserver"
PEER = "testclient"  # TestClient 的固定 peer（模拟回环代理侧）

USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "carol": Role.PUBLISHER,
    "dana": Role.ADMIN,
}

# 泄漏标记（合成值；用于断言公开错误不回显输入）。
LEAK_ACTOR = "mallory.evil"
LEAK_PATH = "/var/lib/commerce-ops/secrets/creds.db"
LEAK_TOKEN = "sk-s7-03a-synthetic-secret-0000"


def _load_web() -> Any:
    """惰性装载 web/FastAPI 符号（避免收集期加载 FastAPI 侧信道）。"""
    from commerce_ops.web import (  # noqa: F401
        X_AUTHENTICATED_USER,
        FixedUserAccessResolver,
        create_app,
        require_capability,
    )

    return locals()


_WEB = _load_web()


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def _fixed_resolver() -> Any:
    from commerce_ops.web import FixedUserAccessResolver

    return FixedUserAccessResolver(dict(USERS))


def _mount_probes(app: Any) -> None:
    """探针路由：复用正式中间件/依赖链；返回边界可见的 actor/role/capabilities。"""

    def payload(request: Request, ctx: Any, label: str) -> dict[str, Any]:
        return {
            "data": {
                "probe": label,
                "actor": ctx.actor,
                "role": request.state.role.value,
                "capabilities": sorted(cap.value for cap in ctx.capabilities),
            }
        }

    @app.get("/probe/read")
    @app.post("/probe/read")
    def probe_read(request: Request, ctx=Depends(_WEB["require_capability"](Capability.READ))):
        return payload(request, ctx, "read")

    @app.get("/probe/write")
    @app.post("/probe/write")
    def probe_write(request: Request, ctx=Depends(_WEB["require_capability"](Capability.PRODUCT_WRITE))):
        return payload(request, ctx, "write")

    @app.get("/probe/publish")
    @app.post("/probe/publish")
    def probe_publish(request: Request, ctx=Depends(_WEB["require_capability"](Capability.CHANNEL_PUBLISH))):
        return payload(request, ctx, "publish")

    @app.get("/probe/admin")
    @app.post("/probe/admin")
    def probe_admin(request: Request, ctx=Depends(_WEB["require_capability"](Capability.ADMIN))):
        return payload(request, ctx, "admin")

    @app.get("/probe/boom")
    def probe_boom() -> None:
        raise RuntimeError(f"{LEAK_TOKEN} {LEAK_PATH}")


def build_app(
    *,
    resolver: Any = None,
    csrf_secret: Any = SYNTHETIC_CSRF_SECRET,
    clock: Any = None,
    trusted_proxy_hosts: tuple[str, ...] = (PEER,),
    allowed_hosts: tuple[str, ...] = (HOST,),
    csrf_max_age_seconds: int = 30,
) -> Any:
    app = _WEB["create_app"](
        resolve_user_role=resolver if resolver is not None else _fixed_resolver(),
        csrf_secret=csrf_secret,
        trusted_proxy_hosts=trusted_proxy_hosts,
        allowed_hosts=allowed_hosts,
        csrf_max_age_seconds=csrf_max_age_seconds,
        clock=clock,
    )
    _mount_probes(app)
    return app


def _client(app: Any, actor: str | None) -> Any:
    from fastapi.testclient import TestClient

    headers = {} if actor is None else {_WEB["X_AUTHENTICATED_USER"]: actor}
    return TestClient(app, headers=headers)


def _issue(app: Any, actor: str, host: str = HOST) -> str:
    token = app.state.csrf.issue(actor=actor, host=host)
    assert token is not None
    return token


def _write_kwargs(
    app: Any,
    actor: str,
    *,
    token: str | None = None,
    idempotency: str = "req-0001",
    origin: str = f"http://{HOST}",
    csrf_header: str | None = None,
) -> dict[str, Any]:
    from commerce_ops.web import X_CSRF_TOKEN, X_IDEMPOTENCY_KEY, ORIGIN_HEADER

    kwargs: dict[str, Any] = {"headers": {}}
    headers = kwargs["headers"]
    headers[X_IDEMPOTENCY_KEY] = idempotency
    headers[ORIGIN_HEADER] = origin
    if csrf_header is not None:
        headers[X_CSRF_TOKEN] = csrf_header
    elif token is not None:
        headers[X_CSRF_TOKEN] = token
    return kwargs


def _envelope(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    return err


# ---------------------------------------------------------------------------
# 可信回环代理边界（纯 ASGI scope 判定，SecurityGate 唯一放行点）
# ---------------------------------------------------------------------------


def test_gate_only_trusts_loopback_proxy_peers() -> None:
    """身份头只在来源 peer 属于可信回环代理时才被接受（scope 级反例）。"""
    from commerce_ops.web.security.gate import SecurityGate

    from commerce_ops.web import FixedUserAccessResolver

    gate = SecurityGate(
        trusted_proxy_hosts={"127.0.0.1", "::1"},
        allowed_hosts={HOST},
        resolver=FixedUserAccessResolver(dict(USERS)),
    )

    def scope_for(client: Any) -> dict[str, Any]:
        return {
            "type": "http",
            "method": "GET",
            "path": "/probe/read",
            "headers": [
                (b"host", HOST.encode()),
                (_WEB["X_AUTHENTICATED_USER"].encode(), b"dana"),
            ],
            "client": client,
        }

    for untrusted in (
        ("203.0.113.9", 54321),   # 公网地址
        ("10.0.0.5", 8080),       # 内网地址（非回环）
        ("127.0.0.1.evil", 80),   # 字符串前缀伪装不是回环
    ):
        _state, err = gate.inspect(scope_for(untrusted))
        assert _state is None
        assert err is not None and err.reason == "untrusted_source"
    for loopback in (("127.0.0.1", 51234), ("::1", 51234)):
        state, err = gate.inspect(scope_for(loopback))
        assert err is None and state is not None
        assert state.role is Role.ADMIN


def test_gate_rejects_missing_or_duplicate_identity_header() -> None:
    from commerce_ops.web.security.gate import SecurityGate

    from commerce_ops.web import FixedUserAccessResolver

    gate = SecurityGate(
        trusted_proxy_hosts={"127.0.0.1"},
        allowed_hosts={HOST},
        resolver=FixedUserAccessResolver(dict(USERS)),
    )

    def inspect(headers: list[tuple[bytes, bytes]]) -> Any:
        return gate.inspect(
            {
                "type": "http",
                "method": "GET",
                "path": "/probe/read",
                "headers": [(b"host", HOST.encode()), *headers],
                "client": ("127.0.0.1", 51234),
            }
        )

    _state, err = inspect([])
    assert err is not None and err.reason == "missing_header"
    duplicate = [
        (_WEB["X_AUTHENTICATED_USER"].encode(), b"dana"),
        (_WEB["X_AUTHENTICATED_USER"].encode(), b"bob"),
    ]
    _state, err = inspect(duplicate)
    assert err is not None and err.reason == "invalid_header"


# ---------------------------------------------------------------------------
# 身份必需 / 未知与禁用用户 fail-closed / 伪造头不可授权
# ---------------------------------------------------------------------------


def test_every_route_requires_identity_except_healthz() -> None:
    app = build_app()
    anonymous = _client(app, None)
    assert anonymous.get("/").status_code == 401
    assert anonymous.get("/probe/read").status_code == 401
    assert anonymous.get("/healthz").status_code == 200  # 探针豁免
    identified = _client(app, "alice")
    assert identified.get("/").status_code == 200


def test_unknown_user_fail_closed_without_echoing_actor() -> None:
    app = build_app()
    client = _client(app, LEAK_ACTOR)
    resp = client.get("/probe/read")
    assert resp.status_code == 401
    err = _envelope(resp)
    assert err["code"] == "unauthorized"
    assert err["details"]["reason"] == "unknown_user"
    assert LEAK_ACTOR not in json.dumps(resp.json())  # 不回显伪造身份


def _user_repo_and_app(tmp_path: Any) -> tuple[Any, Any, Any]:
    """真实 SQLite 用户存储 + 以其 resolve 为解析器的 app。"""
    from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteUserRepository
    from commerce_ops.application.system.users import UserAccount

    db = SQLiteDatabase(str(tmp_path / "users.db"))
    db.migrate()
    repo = SQLiteUserRepository(db)
    repo.add(
        UserAccount(
            username="alice",
            role=Role.VIEWER,
            enabled=True,
            created_at=utc_after(0),
            created_by="bootstrap",
            updated_at=utc_after(0),
            updated_by="bootstrap",
        )
    )
    repo.add(
        UserAccount(
            username="bob",
            role=Role.EDITOR,
            enabled=True,
            created_at=utc_after(0),
            created_by="bootstrap",
            updated_at=utc_after(0),
            updated_by="bootstrap",
        )
    )
    app = build_app(resolver=repo)  # repo 提供 .resolve(actor)（UserAccessResolver 语义）
    return app, repo, db


def test_disabled_user_fail_closed_across_real_user_repository(tmp_path: Any) -> None:
    app, repo, _db = _user_repo_and_app(tmp_path)
    enabled = _client(app, "bob")
    body = enabled.get("/probe/read").json()["data"]
    assert body["actor"] == "bob"
    assert body["role"] == "editor"
    assert "product.write" in body["capabilities"]  # 存储角色 → 能力链
    repo.disable("bob", updated_at=utc_after(1), updated_by="dana.admin")
    resp = _client(app, "bob").get("/probe/read")
    assert resp.status_code == 401
    assert _envelope(resp)["details"]["reason"] == "unknown_user"


def test_forged_identity_header_cannot_authorize_from_untrusted_peer() -> None:
    """去掉回环信任 → 带合法 header+CSRF 的请求仍被拒（伪造头不可授权）。"""
    from commerce_ops.web import X_AUTHENTICATED_USER

    app = build_app(trusted_proxy_hosts=())  # 生产默认只信回环；这里无回环 peer
    client = _client(app, "dana")
    token = _issue(app, "dana")
    resp = client.post("/probe/admin", **_write_kwargs(app, "dana", token=token))
    assert resp.status_code == 401
    assert _envelope(resp)["details"]["reason"] == "untrusted_source"
    # 错误体不得回显伪造身份。
    assert X_AUTHENTICATED_USER not in json.dumps(resp.json())
    assert "dana" not in json.dumps(resp.json())


def test_forged_admin_header_for_unknown_user_is_rejected() -> None:
    app = build_app()
    client = _client(app, "mallory")
    token = _issue(app, "mallory")  # 攻击者为自己签不了服务端 token；仅作形态样例
    resp = client.post("/probe/admin", **_write_kwargs(app, "mallory", token=token))
    assert resp.status_code == 401
    assert _envelope(resp)["details"]["reason"] == "unknown_user"


# ---------------------------------------------------------------------------
# CSRF：actor + host + 过期绑定；未配置 fail-closed；Origin/幂等键门禁
# ---------------------------------------------------------------------------


def test_csrf_is_bound_to_actor_and_host() -> None:
    app = build_app()
    client = _client(app, "bob")  # header 恒为 bob（合法 editor）

    # actor 绑定：bob 的 token 换成 alice 的 → 拒绝。
    alice_token = _issue(app, "alice")
    resp = client.post("/probe/write", **_write_kwargs(app, "bob", token=alice_token))
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "csrf_invalid"

    # host 绑定：token 为其它 host 签发 → 拒绝。
    other_host_token = _issue(app, "bob", host="evil.example")
    resp = client.post("/probe/write", **_write_kwargs(app, "bob", token=other_host_token))
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "csrf_invalid"

    # 篡改签名 → 拒绝。
    tampered = _issue(app, "bob")[:-2] + "aa"
    resp = client.post("/probe/write", **_write_kwargs(app, "bob", token=tampered))
    assert resp.status_code == 403

    # 正确绑定 → 放行到能力判定（bob=editor 具备 product.write → 200）。
    ok_token = _issue(app, "bob")
    resp = client.post("/probe/write", **_write_kwargs(app, "bob", token=ok_token))
    assert resp.status_code == 200


def test_csrf_expiry_and_missing_token() -> None:
    # 过期：签发在 t=1000（exp=1030），请求校验在 t=2900 → csrf_expired。
    expired_clock = FixedClock(values=(1000.0, 2900.0))
    app = build_app(clock=expired_clock.now, csrf_max_age_seconds=30)
    client = _client(app, "bob")
    token = _issue(app, "bob")
    resp = client.post("/probe/write", **_write_kwargs(app, "bob", token=token))
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "csrf_expired"

    # 缺失 token → csrf_missing。
    app2 = build_app()
    resp = _client(app2, "bob").post("/probe/write", **_write_kwargs(app2, "bob", token=None))
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "csrf_missing"


def test_write_requests_require_idempotency_key() -> None:
    app = build_app()
    client = _client(app, "bob")
    token = _issue(app, "bob")
    kwargs = _write_kwargs(app, "bob", token=token)
    kwargs["headers"].pop("idempotency-key", None)
    resp = client.post("/probe/write", **kwargs)
    assert resp.status_code == 400
    assert _envelope(resp)["details"]["reason"] == "missing_idempotency_key"


def test_cross_site_origin_is_rejected() -> None:
    app = build_app()
    client = _client(app, "bob")
    token = _issue(app, "bob")
    resp = client.post(
        "/probe/write", **_write_kwargs(app, "bob", token=token, origin="http://evil.example")
    )
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "origin_mismatch"


def test_csrf_unconfigured_fails_closed_on_write() -> None:
    """CSRF secret 未配置 → 写请求一律拒绝（csrf_unavailable），不静默放行。"""
    app = build_app(csrf_secret=None)
    client = _client(app, "dana")
    resp = client.post(
        "/probe/admin",
        **_write_kwargs(app, "dana", csrf_header="bogus.0123456789abcdef"),
    )
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "csrf_unavailable"


# ---------------------------------------------------------------------------
# 角色边界端到端（HTTP 边界上的能力 = 权威角色映射）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("actor", "role"),
    [("alice", Role.VIEWER), ("bob", Role.EDITOR),
     ("carol", Role.PUBLISHER), ("dana", Role.ADMIN)],
)
def test_web_boundary_capabilities_equal_authoritative_mapping(actor: str, role: Role) -> None:
    from commerce_ops.application.contracts.capabilities import capabilities_for_role

    app = build_app()
    body = _client(app, actor).get("/probe/read").json()["data"]
    assert body["actor"] == actor
    assert body["role"] == role.value
    expected = sorted(cap.value for cap in capabilities_for_role(role))
    assert body["capabilities"] == expected


def test_viewer_editor_publisher_admin_write_boundaries_end_to_end() -> None:
    app = build_app()
    # GET 安全方法不要求 CSRF，能力依赖仍在路由内生效。
    assert _client(app, "alice").get("/probe/write").status_code == 403
    assert _client(app, "bob").get("/probe/publish").status_code == 403
    assert _client(app, "carol").get("/probe/publish").status_code == 200
    assert _client(app, "carol").get("/probe/admin").status_code == 403
    assert _client(app, "dana").get("/probe/admin").status_code == 200
    # POST（带 CSRF）同边界：viewer 即使 token 合法也到不了服务（403 capability）。
    viewer_token = _issue(app, "alice")
    resp = _client(app, "alice").post(
        "/probe/write", **_write_kwargs(app, "alice", token=viewer_token)
    )
    assert resp.status_code == 403
    assert _envelope(resp)["details"]["reason"] == "insufficient_capability"
    # publisher POST publish 通过。
    carol_token = _issue(app, "carol")
    resp = _client(app, "carol").post(
        "/probe/publish", **_write_kwargs(app, "carol", token=carol_token)
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["probe"] == "publish"


# ---------------------------------------------------------------------------
# 公开 API 错误不泄漏（500 / 校验错误不回显输入）
# ---------------------------------------------------------------------------


def test_unhandled_api_error_never_leaks_path_or_token() -> None:
    from fastapi.testclient import TestClient

    app = build_app()
    # raise_server_exceptions=False：与既有 web foundation 约定一致，验证 500
    # 走统一 internal_error 安全面而不是把异常/细节抛给客户端。
    with TestClient(
        app, headers={_WEB["X_AUTHENTICATED_USER"]: "alice"}, raise_server_exceptions=False
    ) as client:
        resp = client.get("/probe/boom")
        assert resp.status_code == 500
        err = _envelope(resp)
        assert err["code"] == "internal_error"
        text = json.dumps(resp.json())
        assert LEAK_TOKEN not in text
        assert LEAK_PATH not in text
        assert "RuntimeError" not in text


def test_invalid_host_header_is_not_echoed() -> None:
    from commerce_ops.web import FixedUserAccessResolver
    from commerce_ops.web.security.gate import SecurityGate

    gate = SecurityGate(
        trusted_proxy_hosts={PEER},
        allowed_hosts={HOST},
        resolver=FixedUserAccessResolver(dict(USERS)),
    )
    _state, err = gate.inspect(
        {
            "type": "http",
            "method": "GET",
            "path": "/probe/read",
            "headers": [
                (b"host", b"evil.example:8080"),
                (_WEB["X_AUTHENTICATED_USER"].encode(), b"dana"),
            ],
            "client": (PEER, 51234),
        }
    )
    assert _state is None and err is not None
    assert err.reason == "invalid_host"
    assert err.status == 400
    envelope = json.dumps(err.to_envelope())
    assert "evil.example" not in envelope
    assert "dana" not in envelope
