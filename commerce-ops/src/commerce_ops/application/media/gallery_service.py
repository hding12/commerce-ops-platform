"""``commerce_ops.application.media.gallery_service``：Product Gallery 上传/查询服务（S4-02C2）。

本模块把 V2 **正式 Product Gallery**（V2 10.1/10.2/10.4，基础素材合同
``application.media.assets``）接到内容寻址媒体与素材登记的上层确定性服务：

- ``GalleryUploadService.upload``：一次**上传登记**的固定写流程——先做
  Capability/维护门禁（任何 IO 之前），确认 Product 存在，调用注入
  ``GalleryImageProbe`` 解码出稳定事实，按 ``gallery_dimensions_issue`` 拒绝
  横图/最小边不足的素材，**由内容计算 SHA**，内容寻址幂等 ``MediaBlobRepository.put``
  并核对返回 SHA，最后**恰一次**调用 ``GalleryMutationSubmitter`` 原子登记。
- ``GalleryQueryService.list/read``：只读查询——先检查 READ 能力并确认 Product
  存在，再经 ``ProductGalleryRepository`` 读取；``read`` **必须先**经 Repository
  验证该 Product 确实关联素材，才允许探测/读取 Blob（缺关联不探测 Blob，缺 Blob
  fail-closed），媒体 bytes 只经内部 ``MediaContent`` 结果返回。

**不生成 Product Revision**：本服务不读取 latest Product Revision 正文、不构造
快照、不调用 ``MutationExecutor``/snapshot factory；登记提交只经注入
``GalleryMutationSubmitter``（真实实现为后续基础设施阶段，首次提交时生成并持久化
``created_at``，幂等重放返回原记录）。依赖纪律：

- 本模块**不导入** product_ingest / Pillow（解码规则在实现侧适配器）、
  infrastructure / adapters / web / cli / worker / mutation 执行器 / SQLite /
  Files / 锁 / 路径 / 环境变量；只用 Python 标准库 + ``application.contracts``
  + ``application.media.assets``（含其字段清洗私有助手，避免 basename/格式/尺寸/
  时间规则漂移）。
- 本服务不读时钟、不生成 ID / ``created_at`` / ``created_by``（由提交器按
  context.actor 与首次提交时间派生）；动态值永不进入 ``repr`` 或公开错误。
- 媒体 Blob 内容寻址单份存储（V2 10.1）：``put`` 在任何素材登记提交之前发生且
  幂等；提交失败允许留下无引用 Blob（后续 GC 可回收），**绝不删除**可能被其它
  Product/角色复用的 Blob（本层无 delete 语义）。

错误与脱敏（与 ``application.contracts`` 错误模型一致）：所有失败走既有
``CommerceOpsError`` 子类；依赖类型/返回身份违约、product/asset/blob 缺失、
Blob SHA 漂移、录入门槛失败均稳定且**不回显** product_key / mutation_id /
basename / sha / actor / 时间 / 路径 / 内容字节；DTO ``repr`` 恒为 ``<redacted>``；
媒体 bytes 只存在 ``MediaContent`` 内部结果中，不提供通用公开 JSON 序列化。
``GalleryAssetView`` / ``GalleryUploadResult`` / ``GalleryRegistrationResult``
只经 ``to_public()`` 暴露安全公开投影（不含 bytes、路径、actor、异常或临时 ID）。

本模块实现与导出属 S4-02C2；``application.media.__init__`` 的导出接线由 Codex
审核后在正式树完成（本任务不修改）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MediaBlobRepository,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
    to_iso8601,
)
from commerce_ops.application.contracts._tokens import clean_required_token
from commerce_ops.application.media.assets import (
    GALLERY_ENTRY_ISSUE_MIN_SIDE,
    GALLERY_ENTRY_ISSUE_ORIENTATION,
    ProductGalleryAsset,
    ProductGalleryRepository,
    gallery_dimensions_issue,
    _require_basename,
    _require_image_format,
    _require_positive_int,
    _require_sha256,
    _require_utc_created_at,
)

__all__ = [
    "GALLERY_REGISTER_OPERATION",
    "GalleryAssetView",
    "GalleryImageFacts",
    "GalleryImageProbe",
    "GalleryThumbnailRenderer",
    "GalleryMutationSubmitter",
    "GalleryQueryService",
    "GalleryRegistrationRequest",
    "GalleryRegistrationResult",
    "GalleryUploadCommand",
    "GalleryUploadResult",
    "GalleryUploadService",
    "GalleryWriteGate",
    "MediaContent",
    "ProductExistenceQuery",
]


# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: Gallery 素材登记的固定 operation token（journal/intent/门禁共用；
#: 与详情图 ``media.detail.update`` 同为 media.* 写操作族）。
GALLERY_REGISTER_OPERATION: Final[str] = "media.gallery.register"

#: 命令/请求类型非法或形状违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 幂等键缺失（任何 IO 前拒绝）。
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
#: 上传内容为空（0 bytes）。
_REASON_CONTENT_EMPTY: Final[str] = "empty"
#: operation token 不在本请求冻结集合内。
_REASON_UNSUPPORTED_OPERATION: Final[str] = "unsupported_operation"
#: 缺少 product.write 能力（与 executor 门禁同一 reason）。
_REASON_PRODUCT_WRITE_REQUIRED: Final[str] = "product_write_required"
#: 缺少 read 能力。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 注入依赖在构造期不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: Product 不存在。
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
#: ProductExistenceQuery 返回类型违约。
_REASON_PRODUCT_QUERY_INVALID: Final[str] = "product_query_invalid"
#: probe 返回类型/取值违约（fail-closed；解码失败由实现抛 ValidationFailedError）。
_REASON_PROBE_INVALID: Final[str] = "probe_invalid"
#: Blob.put 返回的 SHA 与内容计算 SHA 不一致（依赖返回身份违约）。
_REASON_BLOB_SHA_MISMATCH: Final[str] = "blob_sha_mismatch"
#: 素材登记提交器返回类型/身份违约。
_REASON_SUBMITTER_INVALID: Final[str] = "submitter_invalid"
#: Gallery 存储返回类型违约（依赖返回身份违约）。
_REASON_GALLERY_REPOSITORY_INVALID: Final[str] = "gallery_repository_invalid"
#: 该 Product 未关联所请求素材。
_REASON_ASSET_NOT_FOUND: Final[str] = "asset_not_found"
#: 关联素材对应的媒体 Blob 缺失。
_REASON_MEDIA_BLOB_MISSING: Final[str] = "media_blob_missing"
#: Blob 存储返回类型违约（read 读取到非 bytes）。
_REASON_MEDIA_BLOB_INVALID: Final[str] = "media_blob_invalid"

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_REQUEST_TYPE: Final[str] = "command must be a GalleryUploadCommand"
_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_IDEMPOTENCY_MISSING: Final[str] = \
    "an idempotency key is required for a gallery upload mutation"
_MSG_CONTENT_TYPE: Final[str] = "upload content must be bytes"
_MSG_CONTENT_EMPTY: Final[str] = "upload content must not be empty"
_MSG_CAPABILITY: Final[str] = "actor lacks the product.write capability"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_MISSING: Final[str] = \
    "the requested product does not exist"
_MSG_PRODUCT_QUERY_TYPE: Final[str] = \
    "the product existence query returned an invalid value"
_MSG_PROBE_TYPE: Final[str] = "the image probe returned an invalid value"
_MSG_ORIENTATION: Final[str] = \
    "gallery media must be square or portrait"
_MSG_MIN_SIDE: Final[str] = \
    "gallery media minimum side is below the required minimum"
_MSG_SHA_MISMATCH: Final[str] = \
    "the media blob store returned a hash that does not match the content"
_MSG_SUBMITTER_TYPE: Final[str] = \
    "the gallery mutation submitter returned an invalid value"
_MSG_SUBMITTER_IDENTITY: Final[str] = \
    "the gallery registration result identity does not match the request"
_MSG_GALLERY_LIST_TYPE: Final[str] = \
    "the gallery repository returned an invalid listing"
_MSG_GALLERY_GET_TYPE: Final[str] = \
    "the gallery repository returned an invalid asset value"
_MSG_GALLERY_PRODUCT_DRIFT: Final[str] = \
    "the gallery repository returned an asset bound to a different product"
_MSG_GALLERY_SHA_DRIFT: Final[str] = \
    "the gallery repository returned a different asset than requested"
_MSG_ASSET_MISSING: Final[str] = \
    "the requested product has no gallery asset with that identifier"
_MSG_BLOB_MISSING: Final[str] = \
    "the registered media blob is missing"
_MSG_REPLAYED_TYPE: Final[str] = "replayed must be a boolean"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(reason: str, message: str, *, field: str | None = None) -> InvalidStateError:
    """稳定 InvalidStateError（依赖违约/漂移；details 只含固定 field+reason）。"""
    details: dict[str, str] = {"reason": reason}
    if field is not None:
        details["field"] = field
    return InvalidStateError(message, details=details)


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"gallery service requires a {field} dependency")


def _require_operation(value: object) -> str:
    """operation：固定为 ``GALLERY_REGISTER_OPERATION``（冻结集合，fail-closed）。"""
    cleaned = clean_required_token(value, field="operation")
    if cleaned != GALLERY_REGISTER_OPERATION:
        raise _invalid("operation", _REASON_UNSUPPORTED_OPERATION,
                       "unsupported gallery registration operation")
    return cleaned


# ---------------------------------------------------------------------------
# GalleryImageProbe 事实（解码输出；S4-02C2 冻结）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class GalleryImageFacts:
    """图片解码的**稳定事实**（不可变；``GalleryImageProbe`` 的输出合同）。

    只含三项不解释内容的稳定事实：稳定小写 ``image_format``（代码形状
    ``^[a-z][a-z0-9_]{0,63}$``）与正整数 ``width``/``height``（解码器已应用自身
    的方向语义）。**不含** bytes、路径、EXIF、感知指纹、mode/mime/dhash 等任何
    解释层产物——解码失败/格式不支持由 ``GalleryImageProbe`` 实现抛稳定
    ``ValidationFailedError``，本 DTO 不存在失败形态。

    构造即校验（fail-closed）：格式代码形状 + 正整数尺寸，坏值稳定
    ``InvalidArgumentError``（details 只含 field/reason，不回显输入值）。
    ``repr`` 恒为 ``<redacted>``。
    """

    image_format: str
    width: int
    height: int

    def __init__(
        self,
        *,
        image_format: object,
        width: object,
        height: object,
    ) -> None:
        object.__setattr__(self, "image_format",
                           _require_image_format(image_format))
        object.__setattr__(self, "width",
                           _require_positive_int(width, field="width"))
        object.__setattr__(self, "height",
                           _require_positive_int(height, field="height"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class GalleryImageProbe(Protocol):
    """media bytes → ``GalleryImageFacts`` 的只读解码 Port。

    输入上传内容 bytes，返回只含 ``image_format``/``width``/``height`` 的不可变
    事实；**解码失败/格式不支持/内容为空**由实现抛稳定 ``ValidationFailedError``
    （不回显内容/文件名/格式细节）。Application 侧**不复制 Pillow / product-ingest
    解码规则**；真实实现为后续适配器（把解码结果映射为稳定小写格式代码与像素
    尺寸）。本 Port 不读文件、不写 Blob。
    """

    def probe(self, content: bytes) -> GalleryImageFacts:
        """解码给定 bytes；返回稳定事实或抛 ``ValidationFailedError``。"""


@runtime_checkable
class GalleryThumbnailRenderer(Protocol):
    """Infrastructure 的固定 Gallery 缩略图转换 Port。"""

    def render(self, content: bytes, *, sha256: str) -> bytes:
        """返回与源内容身份校验过的固定预设 WebP。"""


@runtime_checkable
class GalleryWriteGate(Protocol):
    """维护只读门禁的等价 Port（真实对象 ``MaintenanceWriteGate``）。

    Gallery 上传服务在**任何 Product/Blob IO 之前**实时调用
    ``require_write_allowed``；维护只读模式下非 allowlist 操作抛稳定
    ``PermissionDeniedError``。查询（list/read）不经此门禁。
    """

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""


@runtime_checkable
class ProductExistenceQuery(Protocol):
    """Product 存在性的**最小只读查询** Port。

    只回答「指定 product_key 的 Product 是否已存在」（组合根注入真实产品数据
    只读查询；本服务**不读取 latest Product Revision 正文、不生成 Revision**）。
    查询参数必须是已清洗 product_key；实现不存在返回 False。
    """

    def exists(self, product_key: str) -> bool:
        """确认指定 product_key 的 Product 存在；未知返回 False。"""


@runtime_checkable
class GalleryMutationSubmitter(Protocol):
    """Gallery 素材登记的**原子提交器** Port（真实实现属后续基础设施阶段）。

    服务在 Blob 已幂等落盘、全部门槛通过后**恰一次**调用 ``submit``。请求是
    ``GalleryRegistrationRequest``（**不含 created_at**）：实现必须在首次提交时
    生成并持久化 ``created_at``（按请求 context 的 actor 派生登记人），幂等重放
    返回原记录（不因重试时钟变化形成请求冲突）。返回安全
    ``GalleryRegistrationResult`` 供服务核对身份；提交器抛出的稳定错误原样透传。
    提交失败允许留下无引用 Blob（后续 GC 可回收）；实现**不得删除**可能被其它
    Product 复用的 Blob。
    """

    def submit(
        self, request: GalleryRegistrationRequest,
    ) -> GalleryRegistrationResult:
        """原子登记一次已校验的 Gallery 素材请求并返回安全结果。"""


# ---------------------------------------------------------------------------
# 上传命令 / 登记请求与结果 / 公开投影
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class GalleryUploadCommand:
    """一次 Gallery 上传命令（不可变；构造即校验，fail-closed）。

    公共身份/载荷：``context``（幂等键取自 ``context.idempotency_key`` 且必须
    非空）、``mutation_id``、``product_key``、脱敏 ``basename``（与素材合同同一
    规则）与原始上传 ``content`` bytes。

    **客户端禁止提供** sha/格式/尺寸/``created_at``/内部 asset_id/路径——这些
    全部由服务在流程内确定性派生（内容 SHA、probe 事实、提交器首次提交时间）；
    本命令不存在这些构造参数。空内容与非法 basename **在任何 IO 前**稳定拒绝。

    ``repr`` 恒为 ``<redacted>``（绝不回显 bytes 长度/内容、basename、
    product_key、mutation_id 或 actor）。
    """

    context: ExecutionContext
    mutation_id: str
    product_key: str
    basename: str
    content: bytes

    def __init__(
        self,
        *,
        context: object,
        mutation_id: object,
        product_key: object,
        basename: object,
        content: object,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING,
                           _MSG_IDEMPOTENCY_MISSING)
        if not isinstance(content, bytes):
            raise _invalid("content", _REASON_REQUEST_INVALID, _MSG_CONTENT_TYPE)
        if not content:
            raise _invalid("content", _REASON_CONTENT_EMPTY, _MSG_CONTENT_EMPTY)
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "mutation_id",
                           clean_required_token(mutation_id, field="mutation_id"))
        object.__setattr__(self, "product_key",
                           clean_required_token(product_key, field="product_key"))
        object.__setattr__(self, "basename", _require_basename(basename))
        object.__setattr__(self, "content", content)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class GalleryRegistrationRequest:
    """一次 Gallery 素材登记的**原子提交请求**（不可变；构造即校验）。

    载荷 = 提交器登记所需全部确定性事实：``mutation_id``/``operation``
    （固定 ``GALLERY_REGISTER_OPERATION``）/``context``（执行身份与幂等键）/
    ``product_key``/内容寻址 ``sha256``/脱敏 ``basename``/probe 稳定
    ``image_format``/``width``/``height``/``byte_size``。

    **不携带 created_at**：首次提交时间由 SQLite 提交器在首次提交时生成并持久化，
    幂等重放返回原记录（重试不因时钟变化形成请求冲突）。
    ``context.idempotency_key`` 必须非空（请求本身独立要求，不依赖命令层校验）：
    缺 key 直接构造在提交器之前稳定 ``InvalidArgumentError``
    （reason ``idempotency_key_missing``），保证提交器可依赖幂等键做重放判定。
    **不含** bytes/Path/Repository/角色/顺序。``repr`` 恒为 ``<redacted>``。
    """

    mutation_id: str
    operation: str
    context: ExecutionContext
    product_key: str
    sha256: str
    basename: str
    image_format: str
    width: int
    height: int
    byte_size: int

    def __init__(
        self,
        *,
        mutation_id: object,
        operation: object,
        context: object,
        product_key: object,
        sha256: object,
        basename: object,
        image_format: object,
        width: object,
        height: object,
        byte_size: object,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING,
                           _MSG_IDEMPOTENCY_MISSING)
        object.__setattr__(self, "mutation_id",
                           clean_required_token(mutation_id, field="mutation_id"))
        object.__setattr__(self, "operation", _require_operation(operation))
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "product_key",
                           clean_required_token(product_key, field="product_key"))
        object.__setattr__(self, "sha256", _require_sha256(sha256))
        object.__setattr__(self, "basename", _require_basename(basename))
        object.__setattr__(self, "image_format",
                           _require_image_format(image_format))
        object.__setattr__(self, "width",
                           _require_positive_int(width, field="width"))
        object.__setattr__(self, "height",
                           _require_positive_int(height, field="height"))
        object.__setattr__(self, "byte_size",
                           _require_positive_int(byte_size, field="byte_size"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class GalleryRegistrationResult:
    """素材登记提交器的**安全结果**（不可变；构造即校验）。

    身份：``mutation_id``/``product_key``/``sha256``（供上传服务核对与命令一致）；
    运行信息：``created_at``（提交器首次提交时持久化的 UTC 时间，重放返回原记录）
    与 ``replayed``（幂等重放标记，服务原样透传）。**不含** bytes/路径/Repository/
    actor/异常对象。``repr`` 恒为 ``<redacted>``。
    """

    mutation_id: str
    product_key: str
    sha256: str
    created_at: datetime
    replayed: bool

    def __init__(
        self,
        *,
        mutation_id: object,
        product_key: object,
        sha256: object,
        created_at: object,
        replayed: object,
    ) -> None:
        object.__setattr__(self, "mutation_id",
                           clean_required_token(mutation_id, field="mutation_id"))
        object.__setattr__(self, "product_key",
                           clean_required_token(product_key, field="product_key"))
        object.__setattr__(self, "sha256", _require_sha256(sha256))
        object.__setattr__(self, "created_at",
                           _require_utc_created_at(created_at))
        if not isinstance(replayed, bool):
            raise _invalid("replayed", _REASON_REQUEST_INVALID,
                           _MSG_REPLAYED_TYPE)
        object.__setattr__(self, "replayed", replayed)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。"""
        return {
            "mutation_id": self.mutation_id,
            "product_key": self.product_key,
            "sha256": self.sha256,
            "created_at": to_iso8601(self.created_at),
            "replayed": self.replayed,
        }


@dataclass(frozen=True, slots=True, init=False, repr=False)
class GalleryAssetView:
    """素材的安全**公开投影**（不可变；构造即校验）。

    Gallery 展示所需字段：受控 ``sha256`` 标识、脱敏 ``basename``、稳定
    ``image_format``、正整数 ``width``/``height``/``byte_size`` 与 UTC
    ``created_at``。**不含** bytes、路径、``product_key``（list/read 调用已按
    Product 绑定）、``created_by``/actor、角色、顺序、Repository 或临时 ID。
    ``repr`` 恒为 ``<redacted>``；公开投影走 ``to_public()``。
    """

    sha256: str
    basename: str
    image_format: str
    width: int
    height: int
    byte_size: int
    created_at: datetime

    def __init__(
        self,
        *,
        sha256: object,
        basename: object,
        image_format: object,
        width: object,
        height: object,
        byte_size: object,
        created_at: object,
    ) -> None:
        object.__setattr__(self, "sha256", _require_sha256(sha256))
        object.__setattr__(self, "basename", _require_basename(basename))
        object.__setattr__(self, "image_format",
                           _require_image_format(image_format))
        object.__setattr__(self, "width",
                           _require_positive_int(width, field="width"))
        object.__setattr__(self, "height",
                           _require_positive_int(height, field="height"))
        object.__setattr__(self, "byte_size",
                           _require_positive_int(byte_size, field="byte_size"))
        object.__setattr__(self, "created_at",
                           _require_utc_created_at(created_at))

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。"""
        return {
            "sha256": self.sha256,
            "basename": self.basename,
            "image_format": self.image_format,
            "width": self.width,
            "height": self.height,
            "byte_size": self.byte_size,
            "created_at": to_iso8601(self.created_at),
        }

    @classmethod
    def from_asset(cls, asset: ProductGalleryAsset) -> "GalleryAssetView":
        """从已校验素材构造公开投影（字段一一复制，剔除 actor/产品绑定）。"""
        return cls(
            sha256=asset.sha256,
            basename=asset.basename,
            image_format=asset.image_format,
            width=asset.width,
            height=asset.height,
            byte_size=asset.byte_size,
            created_at=asset.created_at,
        )


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaContent:
    """``read`` 的内部媒体内容结果（不可变；构造即校验）。

    只在 ``GalleryQueryService.read`` 内部返回媒体 **bytes**（``content``），并携带
    受控 ``sha256`` 与稳定 ``image_format``（供入口派生 Content-Type）。**本结果无
    通用公开 JSON 序列化**（不含 ``to_public``；``as_public`` 会因 bytes 拒绝），
    ``repr`` 恒为 ``<redacted>``，媒体内容只按引用交给已授权读取方。
    """

    sha256: str
    image_format: str
    content: bytes

    def __init__(
        self,
        *,
        sha256: object,
        image_format: object,
        content: object,
    ) -> None:
        object.__setattr__(self, "sha256", _require_sha256(sha256))
        object.__setattr__(self, "image_format",
                           _require_image_format(image_format))
        if not isinstance(content, bytes):
            raise _invalid("content", _REASON_REQUEST_INVALID,
                           "media content must be bytes")
        object.__setattr__(self, "content", content)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class GalleryUploadResult:
    """一次 ``GalleryUploadService.upload`` 的**终态**结果（不可变；构造即校验）。

    携带提交身份（``mutation_id``/``product_key``）、登记后的 Gallery 展示事实
    （``sha256``/``basename``/``image_format``/``width``/``height``/``byte_size``/
    ``created_at``）与 ``replayed`` 幂等重放标记（原样透传提交器）。
    **不含** bytes、路径、actor、Repository、异常或临时 ID。``repr`` 恒为
    ``<redacted>``；公开投影走 ``to_public()``。
    """

    mutation_id: str
    product_key: str
    sha256: str
    basename: str
    image_format: str
    width: int
    height: int
    byte_size: int
    created_at: datetime
    replayed: bool

    def __init__(
        self,
        *,
        mutation_id: object,
        product_key: object,
        sha256: object,
        basename: object,
        image_format: object,
        width: object,
        height: object,
        byte_size: object,
        created_at: object,
        replayed: object,
    ) -> None:
        object.__setattr__(self, "mutation_id",
                           clean_required_token(mutation_id, field="mutation_id"))
        object.__setattr__(self, "product_key",
                           clean_required_token(product_key, field="product_key"))
        object.__setattr__(self, "sha256", _require_sha256(sha256))
        object.__setattr__(self, "basename", _require_basename(basename))
        object.__setattr__(self, "image_format",
                           _require_image_format(image_format))
        object.__setattr__(self, "width",
                           _require_positive_int(width, field="width"))
        object.__setattr__(self, "height",
                           _require_positive_int(height, field="height"))
        object.__setattr__(self, "byte_size",
                           _require_positive_int(byte_size, field="byte_size"))
        object.__setattr__(self, "created_at",
                           _require_utc_created_at(created_at))
        if not isinstance(replayed, bool):
            raise _invalid("replayed", _REASON_REQUEST_INVALID,
                           _MSG_REPLAYED_TYPE)
        object.__setattr__(self, "replayed", replayed)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。"""
        return {
            "mutation_id": self.mutation_id,
            "product_key": self.product_key,
            "sha256": self.sha256,
            "basename": self.basename,
            "image_format": self.image_format,
            "width": self.width,
            "height": self.height,
            "byte_size": self.byte_size,
            "created_at": to_iso8601(self.created_at),
            "replayed": self.replayed,
        }


# ---------------------------------------------------------------------------
# GalleryUploadService（上传登记固定流程）
# ---------------------------------------------------------------------------


class GalleryUploadService:
    """Product Gallery 上传登记服务（固定流程见模块 docstring）。

    依赖全部为最小注入 Port：

    - ``image_probe``：``GalleryImageProbe``（bytes → 稳定解码事实；失败抛稳定
      ``ValidationFailedError``）。
    - ``existence``：``ProductExistenceQuery``（Product 存在性只读查询）。
    - ``media_blobs``：``MediaBlobRepository``（内容寻址幂等落盘）。
    - ``submitter``：``GalleryMutationSubmitter``（原子素材登记提交）。
    - ``maintenance_gate``：``GalleryWriteGate``（维护只读门禁等价 Port）。

    本服务不导入任何基础设施实现，不读取环境变量/路径/时钟，不获取全局锁，
    不生成 ID / ``created_at``；服务自身**不删除** Blob。
    """

    __slots__ = (
        "_image_probe",
        "_existence",
        "_media_blobs",
        "_submitter",
        "_maintenance_gate",
    )

    def __init__(
        self,
        *,
        image_probe: GalleryImageProbe,
        existence: ProductExistenceQuery,
        media_blobs: MediaBlobRepository,
        submitter: GalleryMutationSubmitter,
        maintenance_gate: GalleryWriteGate,
    ) -> None:
        _require_dependency(image_probe, GalleryImageProbe, "image_probe")
        _require_dependency(existence, ProductExistenceQuery, "existence")
        _require_dependency(media_blobs, MediaBlobRepository, "media_blobs")
        _require_dependency(submitter, GalleryMutationSubmitter, "submitter")
        _require_dependency(maintenance_gate, GalleryWriteGate,
                            "maintenance_gate")
        self._image_probe = image_probe
        self._existence = existence
        self._media_blobs = media_blobs
        self._submitter = submitter
        self._maintenance_gate = maintenance_gate

    # ------------------------------------------------------------ upload

    def upload(self, command: GalleryUploadCommand) -> GalleryUploadResult:
        """执行一次 Gallery 上传登记（固定顺序见模块 docstring）。

        Capability/维护写门禁在任何 IO 之前判定；随后确认 Product 存在、probe
        解码、尺寸门槛、由内容计算 SHA、内容寻址 ``put`` 并核对返回 SHA，最后
        **恰一次**调用素材登记提交器并核对结果身份。
        """
        if not isinstance(command, GalleryUploadCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID, _MSG_REQUEST_TYPE)
        self._require_product_write(command.context)
        self._maintenance_gate.require_write_allowed(
            command.context, GALLERY_REGISTER_OPERATION)
        self._require_product_exists(command.product_key)
        facts = self._probe_content(command.content)
        self._require_dimensions_ok(facts)
        content_sha = _content_sha256(command.content)
        self._put_blob(command.content, content_sha)
        request = self._build_request(command, facts, content_sha)
        submitted = self._submitter.submit(request)
        return self._project_result(request, submitted)

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """固定要求 Capability.PRODUCT_WRITE（V2 5.2 后端授权唯一判定基础）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                _MSG_CAPABILITY,
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    def _require_product_exists(self, product_key: str) -> None:
        """经注入 ProductExistenceQuery 确认 product 存在（缺失 fail-closed）。"""
        found = self._existence.exists(product_key)
        if not isinstance(found, bool):
            raise _state(_REASON_PRODUCT_QUERY_INVALID, _MSG_PRODUCT_QUERY_TYPE,
                         field="existence")
        if not found:
            raise NotFoundError(
                _MSG_PRODUCT_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_MISSING},
            )

    def _probe_content(self, content: bytes) -> GalleryImageFacts:
        """调用注入 probe 解码；返回类型违约稳定 fail-closed（异常原样透传）。"""
        facts = self._image_probe.probe(content)
        if not isinstance(facts, GalleryImageFacts):
            raise _state(_REASON_PROBE_INVALID, _MSG_PROBE_TYPE,
                         field="image_probe")
        return facts

    @staticmethod
    def _require_dimensions_ok(facts: GalleryImageFacts) -> None:
        """据 probe 事实调用尺寸纯派生；横图/最小边不足稳定阻断（零写入）。"""
        issue = gallery_dimensions_issue(facts.width, facts.height)
        if issue == GALLERY_ENTRY_ISSUE_ORIENTATION:
            raise ValidationFailedError(
                _MSG_ORIENTATION,
                details={"field": "dimensions",
                         "reason": GALLERY_ENTRY_ISSUE_ORIENTATION},
            )
        if issue == GALLERY_ENTRY_ISSUE_MIN_SIDE:
            raise ValidationFailedError(
                _MSG_MIN_SIDE,
                details={"field": "dimensions",
                         "reason": GALLERY_ENTRY_ISSUE_MIN_SIDE},
            )

    def _put_blob(self, content: bytes, content_sha: str) -> None:
        """内容寻址幂等落盘；核对返回 SHA 与内容计算 SHA 一致（违约 fail-closed）。"""
        stored_sha = self._media_blobs.put(content)
        if not isinstance(stored_sha, str) or stored_sha != content_sha:
            raise _state(_REASON_BLOB_SHA_MISMATCH, _MSG_SHA_MISMATCH,
                         field="media_blobs")

    def _build_request(
        self, command: GalleryUploadCommand, facts: GalleryImageFacts,
        content_sha: str,
    ) -> GalleryRegistrationRequest:
        """构造登记请求（不含 created_at；byte_size = 内容字节数）。"""
        return GalleryRegistrationRequest(
            mutation_id=command.mutation_id,
            operation=GALLERY_REGISTER_OPERATION,
            context=command.context,
            product_key=command.product_key,
            sha256=content_sha,
            basename=command.basename,
            image_format=facts.image_format,
            width=facts.width,
            height=facts.height,
            byte_size=len(command.content),
        )

    def _project_result(
        self, request: GalleryRegistrationRequest,
        submitted: object,
    ) -> GalleryUploadResult:
        """提交器安全结果 → ``GalleryUploadResult``（身份核对 fail-closed）。"""
        if not isinstance(submitted, GalleryRegistrationResult):
            raise _state(_REASON_SUBMITTER_INVALID, _MSG_SUBMITTER_TYPE,
                         field="submitter")
        if submitted.mutation_id != request.mutation_id \
                or submitted.product_key != request.product_key \
                or submitted.sha256 != request.sha256:
            raise _state(_REASON_SUBMITTER_INVALID, _MSG_SUBMITTER_IDENTITY,
                         field="submitter")
        return GalleryUploadResult(
            mutation_id=request.mutation_id,
            product_key=request.product_key,
            sha256=request.sha256,
            basename=request.basename,
            image_format=request.image_format,
            width=request.width,
            height=request.height,
            byte_size=request.byte_size,
            created_at=submitted.created_at,
            replayed=submitted.replayed,
        )


# ---------------------------------------------------------------------------
# GalleryQueryService（list / read 只读查询）
# ---------------------------------------------------------------------------


class GalleryQueryService:
    """Product Gallery 只读查询服务。

    依赖全部为最小注入 Port：

    - ``gallery``：``ProductGalleryRepository``（按 Product 的素材元数据存储）。
    - ``media_blobs``：``MediaBlobRepository``（内容寻址媒体；``read`` 经关联校验
      后读取）。
    - ``existence``：``ProductExistenceQuery``（Product 存在性只读查询）。

    ``list``/``read`` 都先检查 ``Capability.READ`` 并确认 Product 存在，再访问
    Gallery 存储；存储返回的素材**逐项核对归属**：``list`` 要求每个元素
    ``product_key`` 与请求一致，``read`` 要求 ``asset.product_key`` 与
    ``asset.sha256`` 都与请求一致，任一漂移抛固定 ``InvalidStateError``
    （reason ``gallery_repository_invalid``）；``read`` **先**经 Repository
    验证该 Product 确实关联素材且身份不漂移，才允许探测 Blob（缺关联/漂移不
    探测 Blob，缺 Blob fail-closed），防止跨商品内容泄露。查询不调用维护写门禁、
    不写任何存储。
    """

    __slots__ = ("_gallery", "_media_blobs", "_existence", "_thumbnail_renderer")

    def __init__(
        self,
        *,
        gallery: ProductGalleryRepository,
        media_blobs: MediaBlobRepository,
        existence: ProductExistenceQuery,
        thumbnail_renderer: GalleryThumbnailRenderer | None = None,
    ) -> None:
        _require_dependency(gallery, ProductGalleryRepository, "gallery")
        _require_dependency(media_blobs, MediaBlobRepository, "media_blobs")
        _require_dependency(existence, ProductExistenceQuery, "existence")
        if (thumbnail_renderer is not None
                and not isinstance(thumbnail_renderer, GalleryThumbnailRenderer)):
            raise _invalid("thumbnail_renderer", _REASON_REQUEST_INVALID,
                           "thumbnail renderer dependency is invalid")
        self._gallery = gallery
        self._media_blobs = media_blobs
        self._existence = existence
        self._thumbnail_renderer = thumbnail_renderer

    # ------------------------------------------------------------ list

    def list(
        self, product_key: object, context: object,
    ) -> tuple[GalleryAssetView, ...]:
        """列出指定 Product 的全部正式素材（安全公开投影，顺序透传存储）。

        先检查 READ 能力并确认 Product 存在，再经 ``ProductGalleryRepository.list``
        读取；每个元素必须归属该 Product（``product_key`` 漂移 → 固定
        ``InvalidStateError``/``gallery_repository_invalid``）。返回按存储排序
        （``created_at``、``sha256`` 升序）逐项投影的不可变 tuple（空 tuple =
        尚无素材）。"""
        key = clean_required_token(product_key, field="product_key")
        self._require_read(context)
        self._require_product_exists(key)
        items = self._list_assets(key)
        return tuple(GalleryAssetView.from_asset(item) for item in items)

    # ------------------------------------------------------------ read

    def read(
        self, product_key: object, sha256: object, context: object,
    ) -> MediaContent:
        """按 ``(product_key, sha256)`` 受控读取该 Product 关联素材的媒体 bytes。

        先检查 READ 能力并确认 Product 存在；随后**先用** Repository 验证该
        Product 确实关联素材且身份不漂移（缺失关联 → ``NotFoundError``；
        ``product_key``/``sha256`` 任一漂移 → ``InvalidStateError``/
        ``gallery_repository_invalid``；漂移时**不探测 Blob**，防止跨商品内容
        泄露）；关联与身份都成立才调用 ``MediaBlobRepository.get``，缺 Blob
        fail-closed。媒体内容只经内部 ``MediaContent`` 返回（无通用公开 JSON
        序列化）。
        """
        key = clean_required_token(product_key, field="product_key")
        asset_sha = _require_sha256(sha256)
        self._require_read(context)
        self._require_product_exists(key)
        asset = self._get_asset(key, asset_sha)
        content = self._get_blob(asset_sha)
        return MediaContent(
            sha256=asset_sha,
            image_format=asset.image_format,
            content=content,
        )

    def read_thumbnail(
        self, product_key: object, sha256: object, context: object,
    ) -> MediaContent:
        """每次重新授权并核验素材归属后读取固定的 480px WebP 衍生图。"""
        if self._thumbnail_renderer is None:
            raise InvalidStateError(
                "gallery thumbnail rendition is unavailable",
                details={"field": "rendition", "reason": "unavailable"},
            )
        key = clean_required_token(product_key, field="product_key")
        asset_sha = _require_sha256(sha256)
        self._require_read(context)
        self._require_product_exists(key)
        self._get_asset(key, asset_sha)
        cached_read = getattr(self._thumbnail_renderer, "read_cached", None)
        if callable(cached_read):
            rendered = cached_read(asset_sha, lambda: self._get_blob(asset_sha))
        else:
            rendered = self._thumbnail_renderer.render(self._get_blob(asset_sha), sha256=asset_sha)
        if not isinstance(rendered, bytes) or not rendered:
            raise InvalidStateError(
                "gallery thumbnail renderer returned invalid content",
                details={"field": "thumbnail", "reason": "renderer_invalid"},
            )
        return MediaContent(sha256=hashlib.sha256(rendered).hexdigest(),
                            image_format="webp", content=rendered)

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_read(context: object) -> ExecutionContext:
        """固定要求 Capability.READ（查询的唯一授权基础）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY,
                details={"reason": _REASON_READ_REQUIRED},
            )
        return context

    def _require_product_exists(self, product_key: str) -> None:
        """经注入 ProductExistenceQuery 确认 product 存在（缺失 fail-closed）。"""
        found = self._existence.exists(product_key)
        if not isinstance(found, bool):
            raise _state(_REASON_PRODUCT_QUERY_INVALID, _MSG_PRODUCT_QUERY_TYPE,
                         field="existence")
        if not found:
            raise NotFoundError(
                _MSG_PRODUCT_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_MISSING},
            )

    def _list_assets(self, product_key: str) -> tuple[ProductGalleryAsset, ...]:
        """调用 Gallery 存储 list；序列/元素类型/归属违约稳定 fail-closed。

        每个元素必须是 ``ProductGalleryAsset`` 且 ``product_key`` 与请求一致
        （任一漂移抛固定 ``InvalidStateError``/``gallery_repository_invalid``），
        防止跨商品列表内容泄露。"""
        listing = self._gallery.list(product_key)
        if isinstance(listing, (str, bytes)) \
                or not isinstance(listing, Sequence):
            raise _state(_REASON_GALLERY_REPOSITORY_INVALID,
                         _MSG_GALLERY_LIST_TYPE, field="gallery")
        items = tuple(listing)
        for item in items:
            if not isinstance(item, ProductGalleryAsset):
                raise _state(_REASON_GALLERY_REPOSITORY_INVALID,
                             _MSG_GALLERY_LIST_TYPE, field="gallery")
            if item.product_key != product_key:
                raise _state(_REASON_GALLERY_REPOSITORY_INVALID,
                             _MSG_GALLERY_PRODUCT_DRIFT, field="gallery")
        return items

    def _get_asset(self, product_key: str, sha256: str) -> ProductGalleryAsset:
        """调用 Gallery 存储 get 验证关联；缺失/类型/身份漂移 fail-closed。

        返回的 ``ProductGalleryAsset`` 必须同时满足 ``product_key`` 与
        ``sha256`` 与请求一致（任一漂移抛固定 ``InvalidStateError``/
        ``gallery_repository_invalid`` 且**不探测 Blob**），防止跨商品内容泄露。"""
        asset = self._gallery.get(product_key, sha256)
        if asset is None:
            raise NotFoundError(
                _MSG_ASSET_MISSING,
                details={"field": "sha256",
                         "reason": _REASON_ASSET_NOT_FOUND},
            )
        if not isinstance(asset, ProductGalleryAsset):
            raise _state(_REASON_GALLERY_REPOSITORY_INVALID,
                         _MSG_GALLERY_GET_TYPE, field="gallery")
        if asset.product_key != product_key:
            raise _state(_REASON_GALLERY_REPOSITORY_INVALID,
                         _MSG_GALLERY_PRODUCT_DRIFT, field="gallery")
        if asset.sha256 != sha256:
            raise _state(_REASON_GALLERY_REPOSITORY_INVALID,
                         _MSG_GALLERY_SHA_DRIFT, field="gallery")
        return asset

    def _get_blob(self, sha256: str) -> bytes:
        """经关联校验后才读取 Blob；缺失/类型违约 fail-closed（零写入）。"""
        content = self._media_blobs.get(sha256)
        if content is None:
            raise NotFoundError(
                _MSG_BLOB_MISSING,
                details={"reason": _REASON_MEDIA_BLOB_MISSING},
            )
        if not isinstance(content, bytes):
            raise _state(_REASON_MEDIA_BLOB_INVALID,
                         "the media blob store returned an invalid value")
        return content


# ---------------------------------------------------------------------------
# 纯内存助手（无 IO）
# ---------------------------------------------------------------------------


def _content_sha256(content: bytes) -> str:
    """对给定字节内容计算小写 SHA-256（确定性内容寻址）。"""
    return hashlib.sha256(content).hexdigest()
