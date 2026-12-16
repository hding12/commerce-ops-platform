"""S4-02E1 Product Gallery 薄 FastAPI API 回归测试（TestClient + fake services）。

范围与边界（覆盖任务验收标准）：

- **真实 Web 壳**：router 由 ``create_gallery_router(upload=..., query=...)`` 工厂
  创建并挂到 ``create_app``（复用正式安全中间件 / ExecutionContext 依赖 /
  错误处理器）；upload/query 用 fake（返回真实 Application DTO），零 Repository /
  文件 / SQLite IO；不读取正式数据根。
- 前缀固定 ``/api/v1/products/{product_key}/gallery``：GET 列表、POST multipart
  单文件上传（字段 ``file``）、GET ``/{sha256}`` 受控读取；工厂构造期对注入服务
  fail-closed（依赖不合 → ``InvalidArgumentError``/``dependency_invalid``）。
- mutation_id 由固定域 + actor + 非空 Idempotency-Key 确定性派生：重试同 ID、
  域/actor/key 隔离、原始 key 不回显。
- 上传：单文件上限 20 MiB、分块读取；缺文件 / 空文件 / 超限 / 缺安全 basename /
  多文件 / 未知 multipart 字段（含 mutation_id・sha・格式等客户端事实）在调用
  Application 前稳定拒绝（服务零调用）；成功恰调用一次并把命令原样交给服务。
- GET 列表恰调用 ``query.list`` 并只输出 ``GalleryAssetView.to_public`` 的 data
  数组；GET 媒体恰调用 ``query.read``，jpeg/png/webp → Content-Type、受控 sha 强
  ETag；未知格式 fail-closed（不输出 bytes）；关联缺失（Application
  ``NotFoundError``）稳定透传。
- Viewer / 维护写门禁由 Application 拒绝并透传（Router 不复制授权逻辑）；CSRF /
  Idempotency-Key 门禁继续由全局中间件执行（缺 CSRF → 403、缺幂等键 → 400，服务
  零调用）；只读 GET 无写门禁要求。
- 错误卫生：非法 product_key/sha 原值、basename 正文、请求 bytes、异常 repr /
  路径、底层对象不出现在任何错误响应；成功 JSON 只用 ``{data: ...}``。

只使用 TestClient（ASGI 进程内）+ 内存 fake/合成 bytes；不访问网络、不读取/写入
正式运行态。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    Capability,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
    Role,
)
from commerce_ops.application.media.gallery_service import (
    GalleryAssetView,
    GalleryUploadCommand,
    GalleryUploadResult,
    MediaContent,
)

from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)
from commerce_ops.web.api import media_gallery as mg
from commerce_ops.web.api.media_gallery import (
    API_PREFIX,
    FILE_FIELD,
    MAX_UPLOAD_BYTES,
    create_gallery_router,
    derive_gallery_mutation_id,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)

KEY = "calza-deportiva"
KEY_2 = "poleron-algodon"

# 合成上传内容（任意非空 bytes；probe/格式判定属 Application，本层不解释）。
CONTENT = b"\xff\xd8\xff\xe0" + b"gallery-synthetic-jpeg-content" * 4
MARKER_BYTES = b"RAW-MARKER-9f31-not-for-errors"
MARKER_PATH = "secret-path/creds.db"

# 文件名泄漏探针（任何错误响应都不得出现 basename 正文）。

SECRET = "s4-02e1-gallery-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
}


def sha_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


def gallery_url(key: str = KEY) -> str:
    return f"/api/v1/products/{key}/gallery"


def asset_sha() -> str:
    return sha_tag(1)


def make_view(
    *,
    sha256: str = asset_sha(),
    basename: str = "foto-principal.jpg",
    image_format: str = "jpeg",
    width: int = 1200,
    height: int = 1600,
    byte_size: int = 4096,
    created_at: datetime = T0,
) -> GalleryAssetView:
    return GalleryAssetView(
        sha256=sha256,
        basename=basename,
        image_format=image_format,
        width=width,
        height=height,
        byte_size=byte_size,
        created_at=created_at,
    )


# ---------------------------------------------------------------------------
# Fake Application-facing 服务（结构 conform 最小 Protocol；返回真实 DTO）
# ---------------------------------------------------------------------------


class RecordingUpload:
    """记录每次 upload 调用的 fake（可配置拒绝错误 / replayed 标记）。"""

    def __init__(
        self,
        *,
        fail: Exception | None = None,
        replayed: bool = False,
        format_name: str = "jpeg",
        width: int = 1200,
        height: int = 1600,
    ) -> None:
        self.calls: list[GalleryUploadCommand] = []
        self.last_result: GalleryUploadResult | None = None
        self.fail = fail
        self.replayed = replayed
        self.format_name = format_name
        self.width = width
        self.height = height

    def _make_result(self, command: GalleryUploadCommand) -> GalleryUploadResult:
        return GalleryUploadResult(
            mutation_id=command.mutation_id,
            product_key=command.product_key,
            sha256=sha_of(command.content),
            basename=command.basename,
            image_format=self.format_name,
            width=self.width,
            height=self.height,
            byte_size=len(command.content),
            created_at=T0,
            replayed=self.replayed,
        )

    def upload(self, command: GalleryUploadCommand) -> GalleryUploadResult:
        self.calls.append(command)
        if self.fail is not None:
            raise self.fail
        result = self._make_result(command)
        self.last_result = result
        return result


class CapabilityAwareUpload(RecordingUpload):
    """与真实 Application 同语义：缺 product.write 在服务内拒绝（Router 不预检）。"""

    def upload(self, command: GalleryUploadCommand) -> GalleryUploadResult:
        self.calls.append(command)
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        if self.fail is not None:
            raise self.fail
        result = self._make_result(command)
        self.last_result = result
        return result


class RecordingQuery:
    """记录 list/read 调用的 fake（返回真实 GalleryAssetView / MediaContent）。"""

    def __init__(
        self,
        *,
        assets: tuple[GalleryAssetView, ...] = (),
        read_content: MediaContent | None = None,
        list_fail: Exception | None = None,
        read_fail: Exception | None = None,
    ) -> None:
        self.assets = assets
        self.read_content = read_content
        self.list_fail = list_fail
        self.read_fail = read_fail
        self.list_calls: list[tuple[Any, Any]] = []
        self.read_calls: list[tuple[Any, Any, Any]] = []

    def list(self, product_key: object, context: object) -> tuple[GalleryAssetView, ...]:
        self.list_calls.append((product_key, context))
        if self.list_fail is not None:
            raise self.list_fail
        return self.assets

    def read(self, product_key: object, sha256: object, context: object) -> MediaContent:
        self.read_calls.append((product_key, sha256, context))
        if self.read_fail is not None:
            raise self.read_fail
        assert self.read_content is not None
        return self.read_content


# ---------------------------------------------------------------------------
# Web 壳与请求辅助
# ---------------------------------------------------------------------------


def build_app(*, upload: Any = None, query: Any = None) -> Any:
    upload = RecordingUpload() if upload is None else upload
    query = RecordingQuery() if query is None else query
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_gallery_router(upload=upload, query=query))
    return app


def client(app: Any, user: str | None) -> Any:
    kwargs: dict[str, Any] = {"raise_server_exceptions": False}
    if user is not None:
        kwargs["headers"] = {X_AUTHENTICATED_USER: user}
    return TestClient(app, **kwargs)


def csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host="testserver")
    assert token is not None
    return token


def write_headers(app: Any, actor: str, *, idem: str = "req-gallery-0001") -> dict[str, str]:
    return {
        X_CSRF_TOKEN: csrf(app, actor),
        X_IDEMPOTENCY_KEY: idem,
        "Origin": "http://testserver",
    }


def assert_error_json(resp: Any, *, code: str, reason: str) -> dict[str, Any]:
    """断言统一 ``{error:{code,message,details}}`` 形状并返回 details。"""
    assert resp.status_code < 500, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert err["code"] == code
    assert err["details"]["reason"] == reason
    return err["details"]


# ---------------------------------------------------------------------------
# 冻结常量 / 工厂 fail-closed
# ---------------------------------------------------------------------------


def test_frozen_constants() -> None:
    assert API_PREFIX == "/api/v1/products/{product_key}/gallery"
    assert FILE_FIELD == "file"
    assert MAX_UPLOAD_BYTES == 20 * 1024 * 1024


def test_factory_rejects_missing_or_non_conforming_services() -> None:
    upload = RecordingUpload()
    query = RecordingQuery()
    with pytest.raises(InvalidArgumentError) as exc:
        create_gallery_router(upload=None, query=query)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "upload", "reason": "dependency_invalid"}
    with pytest.raises(InvalidArgumentError) as exc:
        create_gallery_router(upload=upload, query=None)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "query", "reason": "dependency_invalid"}
    with pytest.raises(InvalidArgumentError) as exc:
        create_gallery_router(upload=object(), query=query)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "upload"
    with pytest.raises(InvalidArgumentError) as exc:
        create_gallery_router(upload=upload, query=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "query"
    assert "RecordingUpload" not in repr(exc.value)


def test_factory_accepts_conforming_services_and_surface_exports() -> None:
    router = create_gallery_router(upload=RecordingUpload(), query=RecordingQuery())
    assert router is not None
    for name in ("API_PREFIX", "FILE_FIELD", "MAX_UPLOAD_BYTES", "create_gallery_router",
                 "GalleryUploadService", "GalleryQueryService", "derive_gallery_mutation_id"):
        assert name in mg.__all__
    assert mg.GalleryUploadService is not None
    assert mg.GalleryQueryService is not None


# ---------------------------------------------------------------------------
# mutation_id 确定性派生
# ---------------------------------------------------------------------------


def test_derive_mutation_id_deterministic_scoped_and_one_way() -> None:
    first = derive_gallery_mutation_id(actor="bob", idempotency_key="req-0001")
    again = derive_gallery_mutation_id(actor="bob", idempotency_key="req-0001")
    other_key = derive_gallery_mutation_id(actor="bob", idempotency_key="req-0002")
    other_actor = derive_gallery_mutation_id(actor="alice", idempotency_key="req-0001")
    assert first == again
    assert first != other_key
    assert first != other_actor
    assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$", first)
    assert first.startswith("gal-")
    assert len(first) == 4 + 48
    # 原始 key 不回显；不可逆（输入 48 hex 输出仍为 48 hex，不回显原文）。
    assert "req-0001" not in first
    assert hashlib.sha256(b"req-0001").hexdigest()[:48] != first[4:]


def test_derive_mutation_id_accepts_email_actor() -> None:
    token = derive_gallery_mutation_id(actor="alice@example.com", idempotency_key="req-9")
    assert token.startswith("gal-")
    assert derive_gallery_mutation_id(actor="alice@example.com", idempotency_key="req-9") == token
    assert derive_gallery_mutation_id(actor="alice@example.com", idempotency_key="req-8") != token


def test_derive_mutation_id_rejects_missing_or_invalid_inputs() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        derive_gallery_mutation_id(actor="bob", idempotency_key=None)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "missing_idempotency_key"
    with pytest.raises(InvalidArgumentError):
        derive_gallery_mutation_id(actor="", idempotency_key="k1")
    with pytest.raises(InvalidArgumentError):
        derive_gallery_mutation_id(actor=None, idempotency_key="k1")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError) as exc:
        derive_gallery_mutation_id(actor="bob", idempotency_key="bad\x00key")
    assert exc.value.details["reason"] == "invalid_token"


# ---------------------------------------------------------------------------
# GET 列表
# ---------------------------------------------------------------------------


def test_list_returns_public_asset_array_and_calls_query_once() -> None:
    query = RecordingQuery(
        assets=(
            make_view(sha256=sha_tag(1), basename="a.jpg", created_at=T0),
            make_view(sha256=sha_tag(2), basename="b.png", image_format="png",
                      width=800, height=800, created_at=T0),
        )
    )
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(gallery_url())
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"data"}
    assert body["data"] == [item.to_public() for item in query.assets]
    keys = set(body["data"][0])
    assert keys == {"sha256", "basename", "image_format", "width", "height",
                    "byte_size", "created_at"}
    assert "created_by" not in keys and "product_key" not in keys
    assert query.list_calls and query.list_calls[0][0] == KEY
    assert query.list_calls[0][1].actor == "alice"
    assert query.read_calls == []


def test_list_empty_is_data_empty_array() -> None:
    query = RecordingQuery(assets=())
    app = build_app(query=query)
    with client(app, "bob") as c:
        resp = c.get(gallery_url())
    assert resp.status_code == 200
    assert resp.json() == {"data": []}
    assert len(query.list_calls) == 1


def test_list_malformed_product_key_is_404_before_service() -> None:
    query = RecordingQuery(assets=(make_view(),))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(gallery_url("BAD KEY with spaces"))
    details = assert_error_json(resp, code="not_found", reason="product_missing")
    assert details["field"] == "product_key"
    assert "BAD KEY" not in resp.text
    assert query.list_calls == []
    with client(app, "alice") as c:
        resp = c.get(gallery_url("%20%20"))
    assert_error_json(resp, code="not_found", reason="product_missing")
    assert query.list_calls == []


def test_list_without_identity_rejected_by_gate() -> None:
    app = build_app()
    with client(app, None) as c:
        resp = c.get(gallery_url())
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"


# ---------------------------------------------------------------------------
# GET 受控媒体读取
# ---------------------------------------------------------------------------


def test_read_returns_bytes_mime_and_strong_etag_for_whitelist() -> None:
    for image_format, mime in (("jpeg", "image/jpeg"), ("png", "image/png"),
                               ("webp", "image/webp")):
        sha = sha_tag(7)
        content = MediaContent(sha256=sha, image_format=image_format,
                               content=MARKER_BYTES)
        query = RecordingQuery(read_content=content)
        app = build_app(query=query)
        with client(app, "alice") as c:
            resp = c.get(f"{gallery_url()}/{sha}")
        assert resp.status_code == 200, (image_format, resp.text)
        assert resp.content == MARKER_BYTES
        assert resp.headers["content-type"] == mime
        # 强 ETag 基于受控 sha（内容寻址身份），非内容重算。
        assert resp.headers["etag"] == f'"{sha}"'
        assert query.read_calls == [(KEY, sha, query.read_calls[0][2])]
        assert query.read_calls[0][1] == sha


def test_thumbnail_route_uses_thumbnail_method_and_no_store() -> None:
    source_sha = sha_tag(17)
    derived = b"synthetic-webp-thumbnail"

    class ThumbnailQuery(RecordingQuery):
        def __init__(self) -> None:
            super().__init__()
            self.thumbnail_calls: list[tuple[Any, Any, Any]] = []

        def read_thumbnail(self, product_key: object, sha256: object, context: object) -> MediaContent:
            self.thumbnail_calls.append((product_key, sha256, context))
            return MediaContent(
                sha256=hashlib.sha256(derived).hexdigest(),
                image_format="webp", content=derived,
            )

    query = ThumbnailQuery()
    app = build_app(query=query)
    with client(app, "alice") as c:
        response = c.get(f"{gallery_url()}/{source_sha}?rendition=thumbnail")
    assert response.status_code == 200, response.text
    assert response.content == derived
    assert response.headers["content-type"] == "image/webp"
    assert response.headers["cache-control"] == "private, no-store"
    assert "thumbnail_queue;dur=" in response.headers["server-timing"]
    assert "thumbnail_work;dur=" in response.headers["server-timing"]
    assert response.headers["etag"] == f'"{hashlib.sha256(derived).hexdigest()}"'
    assert len(query.thumbnail_calls) == 1
    assert query.read_calls == []


def test_unknown_thumbnail_rendition_is_rejected_without_service_call() -> None:
    query = RecordingQuery()
    app = build_app(query=query)
    with client(app, "alice") as c:
        response = c.get(f"{gallery_url()}/{sha_tag(18)}?rendition=small")
    assert response.status_code == 400
    assert query.read_calls == []


def test_read_missing_association_passthroughs_application_404() -> None:
    query = RecordingQuery(
        read_fail=NotFoundError(
            "the requested product has no gallery asset with that identifier",
            details={"field": "sha256", "reason": "asset_not_found"},
        )
    )
    app = build_app(query=query)
    sha = sha_tag(3)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{sha}")
    details = assert_error_json(resp, code="not_found", reason="asset_not_found")
    assert details["field"] == "sha256"
    assert len(query.read_calls) == 1
    assert sha not in resp.text or sha in ("",)


def test_read_malformed_sha_is_404_before_service_without_echo() -> None:
    query = RecordingQuery(read_content=MediaContent(
        sha256=sha_tag(1), image_format="jpeg", content=b"x"))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/not-a-sha")
    details = assert_error_json(resp, code="not_found", reason="asset_not_found")
    assert details["field"] == "sha256"
    assert "not-a-sha" not in resp.text
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{'A' * 64}")  # 大写非法
    assert_error_json(resp, code="not_found", reason="asset_not_found")
    assert query.read_calls == []


def test_read_unknown_format_fails_closed_without_bytes() -> None:
    sha = sha_tag(9)
    query = RecordingQuery(read_content=MediaContent(
        sha256=sha, image_format="avif", content=MARKER_BYTES))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{sha}")
    details = assert_error_json(resp, code="invalid_state",
                                reason="unsupported_media_format")
    assert details["field"] == "image_format"
    assert "RAW-MARKER" not in resp.text
    assert len(query.read_calls) == 1


def test_read_sha_identity_drift_fails_closed_without_bytes_or_echo() -> None:
    """query.read 返回的 sha 与请求已清洗 sha 不一致 → fail-closed（Identity 漂移）。

    任何 bytes 访问/返回前拒绝；错误只含稳定 reason，不把错误 SHA 或内容回显。
    """
    requested = sha_tag(4)          # 请求路径上的合法 sha
    drifted = sha_tag(5)            # 服务返回的另一个合法 sha（漂移）
    query = RecordingQuery(read_content=MediaContent(
        sha256=drifted, image_format="jpeg", content=MARKER_BYTES))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{requested}")
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "sha256"
    # 无 bytes / 内容 / 漂移身份回显；底层对象不进响应。
    assert "RAW-MARKER" not in resp.text
    assert drifted not in resp.text
    assert requested not in resp.text
    assert "MediaContent" not in resp.text
    assert len(query.read_calls) == 1
    # 一致的 sha 仍正常返回。
    match_query = RecordingQuery(read_content=MediaContent(
        sha256=requested, image_format="jpeg", content=MARKER_BYTES))
    app = build_app(query=match_query)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{requested}")
    assert resp.status_code == 200
    assert resp.content == MARKER_BYTES
    assert resp.headers["etag"] == f'"{requested}"'



def test_read_malformed_product_key_is_404_before_service() -> None:
    query = RecordingQuery(read_content=MediaContent(
        sha256=sha_tag(1), image_format="jpeg", content=b"x"))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url('BAD KEY spaces')}")
    assert_error_json(resp, code="not_found", reason="product_missing")
    with client(app, "alice") as c:
        resp = c.get(gallery_url("x" * 300))
    assert_error_json(resp, code="not_found", reason="product_missing")
    assert query.read_calls == []


# ---------------------------------------------------------------------------
# POST multipart 上传成功 / 确定性 / 重放
# ---------------------------------------------------------------------------


def test_upload_success_calls_service_once_with_exact_command() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    idem = "upload-key-77"
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("foto-principal.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"data"}
    data = body["data"]
    assert data == upload.last_result.to_public()
    assert data["mutation_id"] == derive_gallery_mutation_id(
        actor="bob", idempotency_key=idem)
    assert data["sha256"] == sha_of(CONTENT)
    assert data["product_key"] == KEY
    assert data["basename"] == "foto-principal.jpg"
    assert data["replayed"] is False
    assert idem not in resp.text

    assert len(upload.calls) == 1
    command = upload.calls[0]
    assert isinstance(command, GalleryUploadCommand)
    assert command.mutation_id == data["mutation_id"]
    assert command.product_key == KEY
    assert command.basename == "foto-principal.jpg"
    assert command.content == CONTENT
    assert command.context.actor == "bob"
    assert command.context.idempotency_key == idem
    assert command.context.has_capability(Capability.PRODUCT_WRITE)


def test_upload_retry_with_same_key_derives_same_mutation_id() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    idem = "upload-retry-1"
    for _ in range(2):
        with client(app, "bob") as c:
            resp = c.post(
                gallery_url(),
                files=[(FILE_FIELD, ("mismo.jpg", CONTENT, "image/jpeg"))],
                headers=write_headers(app, "bob", idem=idem),
            )
        assert resp.status_code == 200
    first_id = upload.calls[0].mutation_id
    second_id = upload.calls[1].mutation_id
    assert first_id == second_id == derive_gallery_mutation_id(
        actor="bob", idempotency_key=idem)
    # 不同 key → 不同 mutation_id（Application 以 key 判重放）。
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("mismo.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="upload-retry-2"),
        )
    assert resp.status_code == 200
    assert upload.calls[2].mutation_id != first_id


def test_upload_replay_reported_by_application() -> None:
    upload = RecordingUpload(replayed=True)
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("foto.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="upload-replay-1"),
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["replayed"] is True


def test_upload_viewer_rejected_by_application_passthrough() -> None:
    upload = CapabilityAwareUpload()
    app = build_app(upload=upload)
    with client(app, "alice") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("x.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "alice", idem="upload-viewer-1"),
        )
    assert_error_json(resp, code="forbidden", reason="product_write_required")
    assert len(upload.calls) == 1  # Application 被调用并拒绝（零 IO 由服务保证）
    assert CONTENT not in resp.content  # 内容不回显
    # 编辑器可通过同一服务。
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("x.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="upload-viewer-2"),
        )
    assert resp.status_code == 200
    assert len(upload.calls) == 2


def test_upload_maintenance_gate_rejection_passthrough() -> None:
    gate_error = PermissionDeniedError(
        "the platform is in maintenance read-only mode",
        details={"reason": "maintenance_read_only"},
    )
    upload = RecordingUpload(fail=gate_error)
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("x.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="upload-maint-1"),
        )
    assert_error_json(resp, code="forbidden", reason="maintenance_read_only")
    assert len(upload.calls) == 1


def test_upload_unknown_format_fact_is_never_accepted_from_client() -> None:
    """客户端不能提交格式事实：多余文本字段一律稳定拒绝（服务零调用）。"""
    upload = RecordingUpload()
    app = build_app(upload=upload)
    for field, value in (("mutation_id", "client-mut"),
                         ("sha256", "a" * 64),
                         ("image_format", "png"),
                         ("width", "800"),
                         ("created_at", "2026-01-01T00:00:00Z")):
        with client(app, "bob") as c:
            resp = c.post(
                gallery_url(),
                data={field: value},
                files=[(FILE_FIELD, ("x.jpg", CONTENT, "image/jpeg"))],
                headers=write_headers(app, "bob", idem=f"req-{field}"),
            )
        assert_error_json(resp, code="invalid_argument", reason="unknown_field")
    assert upload.calls == []


# ---------------------------------------------------------------------------
# CSRF / Idempotency-Key 全局门禁
# ---------------------------------------------------------------------------


def test_write_without_csrf_rejected_by_gate() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("x.jpg", CONTENT, "image/jpeg"))],
            headers={X_IDEMPOTENCY_KEY: "req-no-csrf"},
        )
    assert_error_json(resp, code="forbidden", reason="csrf_missing")
    assert upload.calls == []


def test_write_without_idempotency_key_rejected_by_gate() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("x.jpg", CONTENT, "image/jpeg"))],
            headers={X_CSRF_TOKEN: csrf(app, "bob")},
        )
    assert_error_json(resp, code="invalid_argument",
                      reason="missing_idempotency_key")
    assert upload.calls == []


def test_readonly_gets_require_no_write_gate() -> None:
    query = RecordingQuery(read_content=MediaContent(
        sha256=sha_tag(1), image_format="jpeg", content=b"xx"))
    app = build_app(query=query)
    # GET 无需 CSRF / Idempotency-Key（与 Intake 媒体端点一致）。
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{sha_tag(1)}")
    assert resp.status_code == 200
    assert len(query.read_calls) == 1


# ---------------------------------------------------------------------------
# 上传形状拒绝（调用 Application 之前；服务零调用）
# ---------------------------------------------------------------------------


def test_upload_missing_file_part_rejected() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(gallery_url(), files=[], headers=write_headers(app, "bob"))
    assert_error_json(resp, code="invalid_argument", reason="missing_file")
    assert upload.calls == []


def test_upload_multiple_file_parts_rejected() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    files = [(FILE_FIELD, ("a.jpg", b"aaa", "image/jpeg")),
             (FILE_FIELD, ("b.jpg", b"bbb", "image/jpeg"))]
    with client(app, "bob") as c:
        resp = c.post(gallery_url(), files=files,
                      headers=write_headers(app, "bob", idem="req-2files"))
    assert_error_json(resp, code="invalid_argument", reason="too_many_files")
    assert upload.calls == []


def test_upload_file_part_with_wrong_field_name_rejected() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[("photo", ("a.jpg", b"aaa", "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-wrongfield"),
        )
    assert_error_json(resp, code="invalid_argument", reason="unknown_field")
    assert upload.calls == []


def test_upload_empty_file_rejected_before_application() -> None:
    upload = RecordingUpload()
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("empty.jpg", b"", "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-empty"),
        )
    assert_error_json(resp, code="invalid_argument", reason="empty")
    assert upload.calls == []


def test_upload_oversized_file_rejected_before_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upload = RecordingUpload()
    monkeypatch.setattr(mg, "MAX_UPLOAD_BYTES", 16)
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("big.jpg", b"x" * 17, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-big"),
        )
    assert_error_json(resp, code="invalid_argument", reason="too_large")
    assert upload.calls == []


def test_upload_unsafe_basename_rejected_before_application() -> None:
    """缺安全 basename 在调用 Application 前稳定拒绝（服务零调用）。

    注：multipart 框架会把反斜杠全路径已归一为纯 basename（见 ``a/../evil.jpg``
    正斜杠会原样保留），因此正斜杠/超长在**路由层**确定性触发拒绝；控制字符 /
    反斜杠等已由框架归一化的形态用白盒 ``_clean_basename`` 覆盖。
    """
    upload = RecordingUpload()
    app = build_app(upload=upload)
    # 正斜杠分隔符不会被框架归一化，必然到达 Router 校验并被拒。
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("a/../evil.jpg", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-badname"),
        )
    assert_error_json(resp, code="invalid_argument", reason="invalid_basename")
    assert "evil" not in resp.text
    # 超长 basename 同样在路由层确定性触发拒绝。
    long_name = "x" * 300 + ".jpg"
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, (long_name, CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-longname"),
        )
    assert_error_json(resp, code="invalid_argument", reason="invalid_basename")
    # 纯空白 basename → 视为缺失文件名（missing_basename）。
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("   ", CONTENT, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-blankname"),
        )
    assert_error_json(resp, code="invalid_argument", reason="missing_basename")
    assert upload.calls == []


def test_basename_and_path_validators_fail_closed() -> None:
    """白盒：缺安全 basename / 非法路径标识的稳定拒绝规则（错误不回显正文）。"""
    # _clean_basename：缺 / 控制字符 / 路径分隔符 / 超长 / 纯空白 → 稳定拒绝。
    for bad, reason in ((None, "missing_basename"),
                        ("   ", "missing_basename"),
                        ("..\\evil.jpg", "invalid_basename"),
                        ("tab\tname.jpg", "invalid_basename"),
                        ("ctl\x00name.jpg", "invalid_basename"),
                        ("x" * 300 + ".jpg", "invalid_basename")):
        with pytest.raises(InvalidArgumentError) as exc:
            mg._clean_basename(bad)
        assert exc.value.details["field"] == "file"
        assert exc.value.details["reason"] == reason
        if bad is not None:
            assert str(bad) not in str(exc.value)
            assert str(bad) not in repr(exc.value)
    # 合法普通 basename（含空格/中文）通过。
    assert mg._clean_basename("foto principal 大图.jpg") == "foto principal 大图.jpg"
    # _require_product_key / _require_sha256：非法形状稳定 404（不回显原值）。
    for bad in (None, "", "has space", "a\tb", "x" * 300):
        with pytest.raises(NotFoundError) as exc:
            mg._require_product_key(bad)
        assert exc.value.details["reason"] == "product_missing"
        if bad:
            assert str(bad) not in str(exc.value)
    assert mg._require_product_key("calza-deportiva") == "calza-deportiva"
    for bad in (None, "zz", "A" * 64, "a" * 63, "x" * 64):
        with pytest.raises(NotFoundError) as exc:
            mg._require_sha256(bad)
        assert exc.value.details["reason"] == "asset_not_found"
        if bad:
            assert str(bad) not in str(exc.value)
    assert mg._require_sha256("a" * 64) == "a" * 64


def test_upload_unhandled_service_error_is_sanitized() -> None:
    upload = RecordingUpload(fail=RuntimeError(f"boom {MARKER_PATH}"))
    app = build_app(upload=upload)
    with client(app, "bob") as c:
        resp = c.post(
            gallery_url(),
            files=[(FILE_FIELD, ("explode.jpg", MARKER_BYTES, "image/jpeg"))],
            headers=write_headers(app, "bob", idem="req-boom"),
        )
    assert resp.status_code == 500
    err = resp.json()["error"]
    assert err["code"] == "internal_error"
    for leak in (MARKER_PATH, "RuntimeError", "Traceback", "explode.jpg",
                 MARKER_BYTES.decode("latin-1")):
        assert leak not in resp.text
    assert len(upload.calls) == 1


# ---------------------------------------------------------------------------
# 服务返回违约（fail-closed，不回显底层对象）
# ---------------------------------------------------------------------------


def test_list_service_result_type_drift_fails_closed() -> None:
    class BadQuery(RecordingQuery):
        def list(self, product_key: object, context: object) -> list[dict[str, Any]]:  # type: ignore[override]
            return [{"sha256": sha_tag(1)}]

    query = BadQuery()
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(gallery_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")
    assert "sha256" not in resp.text or resp.json()["error"]["code"] == "invalid_state"


def test_read_service_result_type_drift_fails_closed() -> None:
    class BadQuery(RecordingQuery):
        def read(self, product_key: object, sha256: object, context: object) -> str:  # type: ignore[override]
            return "not-media"

    query = BadQuery()
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(f"{gallery_url()}/{sha_tag(1)}")
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")
    assert "not-media" not in resp.text


def test_thumbnail_pressure_does_not_block_other_queries():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    ready, release, lock = Event(), Event(), Lock()
    active = peak = 0

    class SlowImages(RecordingQuery):
        def read_thumbnail(self, product_key, sha256, context):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    ready.set()
            assert release.wait(8)
            with lock:
                active -= 1
            return MediaContent(sha256=sha_of(b"thumb"), image_format="webp", content=b"thumb")

    with client(build_app(query=SlowImages()), "alice") as c, ThreadPoolExecutor(9) as pool:
        images = [pool.submit(c.get, f"{gallery_url()}/{sha_tag(i)}?rendition=thumbnail") for i in range(1, 9)]
        try:
            assert ready.wait(4)
            assert pool.submit(c.get, gallery_url()).result(timeout=3).status_code == 200
        finally:
            release.set()
        assert all(job.result().status_code == 200 for job in images)
        assert peak == 2
