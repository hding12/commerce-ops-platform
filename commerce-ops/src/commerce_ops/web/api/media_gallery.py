"""``commerce_ops.web.api.media_gallery``：Product Gallery 薄 FastAPI API（S4-02E1）。

本模块把 V2 正式 Product Gallery（V2 10.1/10.2，服务合同
``application.media.gallery_service``）的浏览器操作映射为 3 个端点（全部位于
``/api/v1/products/{product_key}/gallery`` 前缀下）：

- ``GET  ''``：列出该 Product 的全部正式 Gallery 素材（安全公开投影数组）。
- ``POST ''``：multipart **单文件**上传（字段名 ``file``），登记一次 Gallery 素材。
- ``GET /{sha256}``：按 ``(product_key, sha256)`` **受控读取**该 Product 关联素材
  的媒体 bytes（MIME 白名单 + 基于受控 sha 的强 ETag）。

设计边界（薄映射；与既有 Intake API 约定一致）：

- **薄映射**：router 由 ``create_gallery_router`` 工厂创建，显式注入两个最小
  Application-facing Protocol（``GalleryUploadService`` / ``GalleryQueryService``，
  与 ``application.media.gallery_service`` 真实服务签名一致）并在构造期
  fail-closed 校验。本模块**不直接访问** Repository、DataPaths、文件、SQLite 或
  MediaBlob 存储，不导入 Infrastructure/Repository；媒体 bytes 只经 Application
  受控结果（``MediaContent``）取得，路径 / manifest 原文 / credential 不进公开输出。
- **能力由 Application 权威判定**：GET 只读；POST 的 Capability 与维护写门禁由
  Application 服务判定（本层不复制、不绕过业务规则）。身份 / Host / Origin /
  CSRF / Idempotency-Key 继续由全局 SecurityMiddleware 处理；本层只消费
  ``web_execution_context`` 提供的已解析 ``ExecutionContext``。
- **POST 不接受客户端事实**：只接收一个名为 ``file`` 的文件 part；mutation_id 由
  固定域 + actor + 非空 Idempotency-Key **单向确定性** SHA-256 派生（重试得到同一
  mutation_id，原始 key 不回显）；sha / 格式 / 尺寸 / 路径 / created_at / product
  事实全部由 Application 从内容确定性派生——客户端提交任何多余 multipart 字段
  （含 mutation_id、sha、格式、尺寸等文本字段或多文件 part）一律稳定拒绝。
- **上传纪律**：分块读取、单文件硬上限 ``MAX_UPLOAD_BYTES``（20 MiB）；缺文件 /
  空文件 / 超限 / 缺安全 basename 在调用 Application 前稳定拒绝；内容只在内存传给
  ``GalleryUploadCommand``，本层不落盘。选择文件后是否立即发起由后续前端负责，
  本 API 不增加二次确认语义。
- **错误卫生**：成功 JSON 用 ``{data: ...}``；错误一律交给既有 ``CommerceOpsError``
  处理器生成稳定 ``{error:...}``；本层不输出异常 repr / 请求 bytes / basename
  正文 / product_key・sha 的非法原值 / 路径 / 底层对象。

本模块**不注册到 ``web.app``**；组合装配阶段由 Codex 显式
``app.include_router(create_gallery_router(...))``。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any, Final, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request, Response
import asyncio
from time import monotonic
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.gallery_service import (
    GalleryAssetView,
    GalleryUploadCommand,
    GalleryUploadResult,
    MediaContent,
)

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 冻结常量（改动须 Codex 审核；与 S4-02E1 上传合同一致）
# ---------------------------------------------------------------------------

#: API 路由前缀（contract：Product Gallery 的固定前缀）。
API_PREFIX: Final[str] = "/api/v1/products/{product_key}/gallery"
#: multipart 文件 part 字段名（浏览器端固定使用）。
FILE_FIELD: Final[str] = "file"
#: 单文件最大读取字节（20 MiB；硬上限，与 Intake 逐文件上限一致）。
MAX_UPLOAD_BYTES: Final[int] = 20 * 1024 * 1024
#: 分块读取大小（1 MiB）。
_READ_CHUNK_BYTES: Final[int] = 1024 * 1024

#: mutation_id 确定性派生的固定域（域隔离：与 Intake/Detail 派生互不碰撞）。
_GALLERY_UPLOAD_DOMAIN: Final[str] = "gallery-upload"

#: ``MediaContent.image_format`` → ``Content-Type`` 白名单（浏览器可直接展示的
#: 三种格式；白名单外格式 fail-closed，不输出 bytes）。
_CONTENT_TYPE_BY_FORMAT: Final[dict[str, str]] = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}

#: product_key 路径段安全形状：可见、无首尾空白、无路径分隔符/控制字符、限长。
_PRODUCT_KEY_MAX: Final[int] = 200
#: sha256 路径段：严格小写 64 位十六进制（与 Application 同一规则）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: 任意 C0 + DEL 控制字符（basename / 路径分隔符防护用）。
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
#: basename 最大长度（与素材合同 ``_BASENAME_MAX`` 一致：255）。
_BASENAME_MAX: Final[int] = 255

#: 稳定 reason token（只进 details，不回显输入值）。
_REASON_MISSING_FILE: Final[str] = "missing_file"
_REASON_TOO_MANY_FILES: Final[str] = "too_many_files"
_REASON_UNKNOWN_FIELD: Final[str] = "unknown_field"
_REASON_MISSING_BASENAME: Final[str] = "missing_basename"
_REASON_INVALID_BASENAME: Final[str] = "invalid_basename"
_REASON_EMPTY: Final[str] = "empty"
_REASON_TOO_LARGE: Final[str] = "too_large"
_REASON_INVALID_TOKEN: Final[str] = "invalid_token"
_REASON_MISSING_IDEMPOTENCY: Final[str] = "missing_idempotency_key"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_UNSUPPORTED_FORMAT: Final[str] = "unsupported_media_format"
#: 路径标识与 Application 同一 reason（资源缺失语义；不回显非法原值）。
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
_REASON_ASSET_NOT_FOUND: Final[str] = "asset_not_found"

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_UPLOAD_ONE_FILE: Final[str] = \
    "a gallery upload requires exactly one file part"
_MSG_UNKNOWN_FIELD: Final[str] = \
    "a gallery upload accepts no additional multipart fields"
_MSG_FILENAME_REQUIRED: Final[str] = \
    "the uploaded file must carry a plain basename"
_MSG_FILENAME_INVALID: Final[str] = \
    "the uploaded filename must be a plain basename without separators " \
    "or control characters"
_MSG_EMPTY: Final[str] = "the uploaded file must not be empty"
_MSG_TOO_LARGE: Final[str] = "an uploaded file exceeds the size limit"
_MSG_PRODUCT_MISSING: Final[str] = "the requested product does not exist"
_MSG_ASSET_MISSING: Final[str] = \
    "the requested product has no gallery asset with that identifier"
_MSG_DEPENDENCY: Final[str] = \
    "a gallery router requires upload and query service dependencies"
_MSG_ACTOR_INVALID: Final[str] = "actor must be a non-empty string"
_MSG_KEY_REQUIRED: Final[str] = \
    "an idempotency-key is required for a gallery upload mutation"
_MSG_KEY_INVALID: Final[str] = "idempotency key must be a plain token"
_MSG_FORMAT_UNSUPPORTED: Final[str] = \
    "gallery media format is not supported for delivery"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr（与 Application 层纪律一致）。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _not_found_product() -> NotFoundError:
    """非法/缺失 product_key 的稳定 404（与 Application 的 product_missing 同面）。"""
    return NotFoundError(
        _MSG_PRODUCT_MISSING,
        details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
    )


def _not_found_asset() -> NotFoundError:
    """非法/未关联 sha256 的稳定 404（与 Application 的 asset_not_found 同面）。"""
    return NotFoundError(
        _MSG_ASSET_MISSING,
        details={"field": "sha256", "reason": _REASON_ASSET_NOT_FOUND},
    )


# ---------------------------------------------------------------------------
# 确定性派生（mutation_id：固定域 + actor + 非空 Idempotency-Key）
# ---------------------------------------------------------------------------


def derive_gallery_mutation_id(*, actor: object, idempotency_key: object) -> str:
    """从 (固定域, actor, Idempotency-Key) **单向确定性**派生 Gallery mutation_id。

    - 相同 (actor, key) → 相同 mutation_id（重试 / 刷新映射到同一 ID）；
    - 不可逆（SHA-256），**不回显原始 Idempotency-Key**；
    - 固定域 ``gallery-upload`` 与 Intake / Detail 等其它派生域隔离，互不碰撞；
    - ``actor`` 为已验证非空 str（可为 email）即参与哈希，不做字符集限制；
    - 输出为 ``gal-<48 hex>``，满足不透明 token 形状（``^[A-Za-z0-9.-]{1,..}$``）。

    输入形状非法时抛稳定 ``InvalidArgumentError``（不回显 key / actor 内容）。
    """
    if not isinstance(actor, str) or not actor.strip():
        raise _invalid("actor", _REASON_INVALID_TOKEN, _MSG_ACTOR_INVALID)
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _invalid("idempotency_key", _REASON_MISSING_IDEMPOTENCY,
                       _MSG_KEY_REQUIRED)
    raw = idempotency_key.strip()
    if _CONTROL_RE.search(raw) is not None:
        raise _invalid("idempotency_key", _REASON_INVALID_TOKEN,
                       _MSG_KEY_INVALID)
    digest = hashlib.sha256(
        f"{_GALLERY_UPLOAD_DOMAIN}\x00{actor.strip()}\x00{raw}".encode("utf-8")
    ).hexdigest()
    return f"gal-{digest[:48]}"


# ---------------------------------------------------------------------------
# Application-facing Protocol（最小消费面；组合根注入真实 Application 服务）
# ---------------------------------------------------------------------------


@runtime_checkable
class GalleryUploadService(Protocol):
    """Gallery 上传登记服务的**最小消费面**（真实签名见 gallery_service）。"""

    def upload(self, command: GalleryUploadCommand) -> GalleryUploadResult:
        """执行一次 Gallery 上传登记；capability/维护门禁由服务判定。"""
        ...


@runtime_checkable
class GalleryQueryService(Protocol):
    """Gallery 只读查询服务的**最小消费面**（真实签名见 gallery_service）。"""

    def list(
        self, product_key: object, context: object,
    ) -> Sequence[GalleryAssetView]:
        """列出指定 Product 的全部正式素材（安全公开投影）。"""
        ...

    def read(
        self, product_key: object, sha256: object, context: object,
    ) -> MediaContent:
        """按 ``(product_key, sha256)`` 受控读取该 Product 关联素材的媒体 bytes。"""
        ...


# ---------------------------------------------------------------------------
# 路径 / 上传形状校验（fail-closed；调用 Application 之前）
# ---------------------------------------------------------------------------


def _require_product_key(value: object) -> str:
    """product_key 路径段安全形状；非法 → 404（与未知 Product 同语义）。

    只拒绝空 / **任何空白** / 控制字符 / 路径分隔符 / 超长等 URL 标识不可能合法
    的形状（URL 路径段内的空白/分隔符按不合法处理）；不引入 Application 不存在的
    额外**非空白**字符集约束（旧商品 key 原样保留）。错误不回显原值。
    """
    if not isinstance(value, str):
        raise _not_found_product()
    if not value or len(value) > _PRODUCT_KEY_MAX:
        raise _not_found_product()
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f \
                or ch in ("/", "\\"):
            raise _not_found_product()
    return value


def _require_sha256(value: object) -> str:
    """sha256 路径段：严格 64 位小写十六进制；非法 → 404（未知资源语义）。"""
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _not_found_asset()
    return value


def _clean_basename(value: object) -> str:
    """脱敏 basename：与素材合同同一规则（缺/非法在调用 Application 前拒绝）。

    非空、去首尾空白、禁止路径分隔符/控制字符、限制 255；校验通过返回剥离值。
    错误 message/details 不回显 basename 正文。
    """
    if not isinstance(value, str) or not value.strip():
        raise _invalid(FILE_FIELD, _REASON_MISSING_BASENAME,
                       _MSG_FILENAME_REQUIRED)
    stripped = value.strip()
    if not stripped or "/" in stripped or "\\" in stripped \
            or _CONTROL_RE.search(stripped) is not None:
        raise _invalid(FILE_FIELD, _REASON_INVALID_BASENAME,
                       _MSG_FILENAME_INVALID)
    if len(stripped) > _BASENAME_MAX:
        raise _invalid(FILE_FIELD, _REASON_INVALID_BASENAME,
                       _MSG_FILENAME_INVALID)
    return stripped


def _is_file_part(value: object) -> bool:
    """multipart part 是否为文件 part 的**属性级**判定（跨 Starlette 版本）。

    不依赖具体 ``UploadFile`` 类（不同 Starlette 版本/form 解析路径返回的类
    可能不同）：文本 part 一定是 ``str``；文件 part 具备 ``read``/``close``
    （及 ``filename``）。其余未知对象按文本处理（fail-closed → 未知字段拒绝）。
    """
    if isinstance(value, str):
        return False
    return (
        callable(getattr(value, "read", None))
        and callable(getattr(value, "close", None))
        and hasattr(value, "filename")
    )


async def _close_upload(upload: Any) -> None:
    """尽力关闭上传临时对象（sync 与 async ``close`` 均兼容；失败忽略）。"""
    close = getattr(upload, "close", None)
    if close is None:
        return
    try:
        result = close()
        if hasattr(result, "__await__"):
            await result
    except Exception:  # noqa: BLE001 - 清理失败不影响已判定的业务结果
        pass


async def _require_single_file(request: Request) -> Any:
    """解析 multipart 并强制「恰一个名为 file 的文件 part」形状（fail-closed）。

    - 任何非文件 part（文本字段：mutation_id / sha / 格式 / 尺寸等客户端事实）→
      ``unknown_field`` 拒绝；
    - 任何文件名非 ``file`` 的文件 part → ``unknown_field`` 拒绝；
    - 零个 ``file`` part → ``missing_file``；多于一个 → ``too_many_files``。

    非 multipart 正文由 Starlette 抛出的 HTTPException 交给既有错误处理器稳定
    转换，不在此捕获。
    """
    form = await request.form()
    file_parts: list[Any] = []
    for name, value in form.multi_items():
        if not _is_file_part(value):
            raise _invalid(FILE_FIELD, _REASON_UNKNOWN_FIELD, _MSG_UNKNOWN_FIELD)
        if name != FILE_FIELD:
            raise _invalid(FILE_FIELD, _REASON_UNKNOWN_FIELD, _MSG_UNKNOWN_FIELD)
        file_parts.append(value)
    if not file_parts:
        raise _invalid(FILE_FIELD, _REASON_MISSING_FILE, _MSG_UPLOAD_ONE_FILE)
    if len(file_parts) > 1:
        raise _invalid(FILE_FIELD, _REASON_TOO_MANY_FILES, _MSG_UPLOAD_ONE_FILE)
    return file_parts[0]


async def _read_upload(upload: Any) -> bytes:
    """分块读取上传内容并强制硬上限（20 MiB；空文件在调用 Application 前拒绝）。

    违反上限抛稳定 ``InvalidArgumentError``（details 只含 field + reason，不回显
    文件名 / 内容）。内容只在内存组装，本层不落盘。
    """
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await upload.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        size += len(chunk)
        if size > MAX_UPLOAD_BYTES:
            raise _invalid(FILE_FIELD, _REASON_TOO_LARGE, _MSG_TOO_LARGE)
        chunks.append(chunk)
    if size == 0:
        raise _invalid(FILE_FIELD, _REASON_EMPTY, _MSG_EMPTY)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# 服务结果 → 公开 JSON（结果类型违约稳定 fail-closed，不回显底层对象）
# ---------------------------------------------------------------------------


def _project_upload_result(value: object) -> dict[str, Any]:
    """``GalleryUploadResult`` → 公开投影；类型违约稳定 ``InvalidStateError``。"""
    if not isinstance(value, GalleryUploadResult):
        raise InvalidStateError(
            _MSG_DEPENDENCY,
            details={"field": "upload",
                     "reason": _REASON_SERVICE_RESULT_INVALID},
        )
    return value.to_public()


def _project_listing(value: object) -> list[dict[str, Any]]:
    """``Sequence[GalleryAssetView]`` → ``to_public`` 数组；违约稳定 fail-closed。"""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise InvalidStateError(
            _MSG_DEPENDENCY,
            details={"field": "query",
                     "reason": _REASON_SERVICE_RESULT_INVALID},
        )
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, GalleryAssetView):
            raise InvalidStateError(
                _MSG_DEPENDENCY,
                details={"field": "query",
                         "reason": _REASON_SERVICE_RESULT_INVALID},
            )
        items.append(item.to_public())
    return items


def _require_media_content(value: object) -> MediaContent:
    """``MediaContent`` 结果类型校验（缺失/违约 fail-closed，不访问 bytes 之外）。"""
    if not isinstance(value, MediaContent):
        raise InvalidStateError(
            _MSG_DEPENDENCY,
            details={"field": "query",
                     "reason": _REASON_SERVICE_RESULT_INVALID},
        )
    return value


def _json_data(data: Any) -> Response:
    return Response(
        content=json.dumps({"data": data}, ensure_ascii=False),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_gallery_router(
    *,
    upload: object,
    query: object,
) -> APIRouter:
    """构造 Product Gallery API router（显式注入；构造期 fail-closed 校验）。

    ``upload`` / ``query`` 必须分别结构 conform ``GalleryUploadService`` /
    ``GalleryQueryService`` 最小 Protocol（真实对象为 ``application.media
    .gallery_service`` 的 ``GalleryUploadService`` / ``GalleryQueryService``）；
    类型不合抛稳定 ``InvalidArgumentError``（dependency_invalid）。工厂不读取
    环境 / 数据根 / 文件，不注册到任何 app。
    """
    if not isinstance(upload, GalleryUploadService):
        raise InvalidArgumentError(
            _MSG_DEPENDENCY,
            details={"field": "upload", "reason": _REASON_DEPENDENCY_INVALID},
        )
    if not isinstance(query, GalleryQueryService):
        raise InvalidArgumentError(
            _MSG_DEPENDENCY,
            details={"field": "query", "reason": _REASON_DEPENDENCY_INVALID},
        )
    upload_service: GalleryUploadService = upload
    query_service: GalleryQueryService = query

    router = APIRouter(prefix=API_PREFIX)

    # -- GET 列表（只读；READ 能力由 Application 判定） ----------------------

    @router.get("", name="gallery:list")
    def list_gallery_media(
        product_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        key = _require_product_key(product_key)
        listing = query_service.list(key, ctx)
        return _json_data(_project_listing(listing))

    # -- POST multipart 单文件上传（能力/维护门禁由 Application 权威判定） ----

    @router.post("", name="gallery:upload")
    async def upload_gallery_media(
        product_key: str,
        request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        key = _require_product_key(product_key)
        upload_file = await _require_single_file(request)
        try:
            basename = _clean_basename(getattr(upload_file, "filename", None))
            content = await _read_upload(upload_file)
        finally:
            await _close_upload(upload_file)
        mutation_id = derive_gallery_mutation_id(
            actor=ctx.actor, idempotency_key=ctx.idempotency_key)
        command = GalleryUploadCommand(
            context=ctx,
            mutation_id=mutation_id,
            product_key=key,
            basename=basename,
            content=content,
        )
        result = await run_in_threadpool(upload_service.upload, command)
        return _json_data(_project_upload_result(result))

    # -- GET 受控媒体读取（先过 READ/关联门禁；未知格式 fail-closed） ---------

    # Queue thumbnails before acquiring a worker. Inventory and auth keep their own pool.
    thumbnail_slots = asyncio.Semaphore(2)

    @router.get("/{sha256}", name="gallery:read")
    async def read_gallery_media(
        product_key: str, sha256: str, request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        if request.query_params.get("rendition") == "thumbnail":
            queued = monotonic()
            async with thumbnail_slots:
                started = monotonic()
                response = await asyncio.to_thread(render_gallery_media, product_key, sha256, request, ctx)
                request.scope["thumbnail_timing"] = {
                    "thumbnail_queue": started - queued, "thumbnail_work": monotonic() - started,
                }
                return response
        return await run_in_threadpool(render_gallery_media, product_key, sha256, request, ctx)

    def render_gallery_media(
        product_key: str,
        sha256: str,
        request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        # Browser presentation option only. The machine alias keeps its existing
        # empty query allowlist; MachineSecurityGate rejects rendition there.
        rendition = request.query_params.get("rendition", "original")
        key = _require_product_key(product_key)
        asset_sha = _require_sha256(sha256)
        if rendition == "original":
            content = _require_media_content(query_service.read(key, asset_sha, ctx))
        elif rendition == "thumbnail":
            thumbnail_reader = getattr(query_service, "read_thumbnail", None)
            if not callable(thumbnail_reader):
                raise InvalidStateError(
                    "gallery thumbnail rendition is unavailable",
                    details={"field": "rendition", "reason": "unavailable"},
                )
            content = _require_media_content(
                thumbnail_reader(key, asset_sha, ctx)
            )
        else:
            raise InvalidArgumentError(
                "gallery rendition is invalid",
                details={"field": "rendition", "reason": "unsupported"},
            )
        # 身份 fail-closed：内容寻址结果必须与请求中已清洗 sha 完全一致；漂移时
        # 在任何 bytes 访问/返回之前拒绝（不回显错误 SHA 或内容）。
        if rendition == "original" and content.sha256 != asset_sha:
            raise InvalidStateError(
                _MSG_DEPENDENCY,
                details={"field": "sha256",
                         "reason": _REASON_SERVICE_RESULT_INVALID},
            )
        if rendition == "thumbnail" and (
            content.image_format != "webp"
            or content.sha256 != hashlib.sha256(content.content).hexdigest()
        ):
            raise InvalidStateError(
                _MSG_DEPENDENCY,
                details={"field": "thumbnail",
                         "reason": _REASON_SERVICE_RESULT_INVALID},
            )
        content_type = _CONTENT_TYPE_BY_FORMAT.get(content.image_format)
        if content_type is None:
            # 白名单外格式：fail-closed，不输出 bytes / 格式正文到 JSON。
            raise InvalidStateError(
                _MSG_FORMAT_UNSUPPORTED,
                details={"field": "image_format",
                         "reason": _REASON_UNSUPPORTED_FORMAT},
            )
        etag = f'"{content.sha256}"'
        return Response(
            content=content.content,
            media_type=content_type,
            headers={"ETag": etag, **({"Cache-Control": "private, no-store"}
                                      if rendition == "thumbnail" else {})},
        )

    return router


__all__ = [
    # 常量
    "API_PREFIX",
    "FILE_FIELD",
    "MAX_UPLOAD_BYTES",
    # 工厂与注入
    "create_gallery_router",
    "GalleryUploadService",
    "GalleryQueryService",
    # 派生
    "derive_gallery_mutation_id",
]
