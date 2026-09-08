"""渠道上传共用的**不可变媒体**内容寻址 Blob Source（S7-01q；V2 10.1/12.3/13.x）。

把正式内容寻址 Blob 仓库（``MediaBlobRepository.get``，真实实现 =
``infrastructure.files.MediaBlobFileRepository``）中的不可变媒体字节恢复为
受控 MIME，并返回 Mercado / Paris 上传 Port 均可消费的结构对象：

- ``ContentAddressedMediaBlobSource.read`` 实现
  ``adapters.channel.mercado_media_upload.ImmutableMediaBlobSource`` /
  ``paris_media_upload.ImmutableMediaBlobSource`` 两个窄 Port 的**结构形状**
  （``read(*, media_id, sha256)``），组合根可把本 Source 作为 ``blob_source``
  直接注入两个 ``ChannelMediaUploader``；
- 返回的 ``ContentAddressedMediaBlob``（frozen）与两个上传模块各自声明的
  ``ImmutableMediaBlob`` 字段形状一致（``media_id``/``sha256``/``mime_type``/
  ``data``）；上传 Port 对 blob 只做鸭子读取与身份/哈希复核，故结构匹配即可
  消费，本模块不导入任何渠道上传模块（避免同名类型/模块耦合）。

**不可变媒体身份约定**：本 Source 只服务 ``media_id == sha256`` 的**内容寻址
媒体**（immutable media：媒体身份即内容哈希；Blob 以内容 SHA-256 单份寻址，
manifest 只引用哈希不复制内容，V2 10.1）。因此：

- ``read`` 只接受**严格 64 位小写 sha256**（与上传模块同一形状规则：不剥离
  空白、不归一大小写变体），且 ``media_id`` 必须与 ``sha256`` **完全相等**；
  任何违反在**任何 Blob IO 之前**以稳定 ``InvalidArgumentError`` 拒绝（不回显
  输入值）。
- 经注入的 ``repository.get(sha256)`` 读取字节：仓库不存在（返回 ``None``）→
  ``read`` 返回 ``None``；读取非空 bytes 后**重新计算内容 SHA-256** 并与请求
  地址比对（仓库实现已按内容哈希自洽校验，本层再复核以覆盖实现漂移/损坏）。
- 再用注入的**既有图片探测器**（``GalleryImageProbe.probe``，真实实现 =
  ``infrastructure.media.PillowGalleryImageProbe``）对 bytes **完整解码**；
  解码 ``image_format`` 只映射 ``jpeg/png/webp → image/jpeg, image/png,
  image/webp``（渠道上传受控图片白名单），未知格式 fail-closed。
- 成功返回 ``ContentAddressedMediaBlob``：``media_id``/``sha256`` = 请求身份、
  ``mime_type`` = 受控 MIME、``data`` = **原样 bytes**（不复制/不转换/不修改）。

**依赖注入与失败语义**（构造零 IO、零路径、零环境读取）：

- 构造只注入两个**窄读 Port**：``repository``（须提供可调用
  ``get(sha256) -> bytes | None``）与 ``probe``（须提供可调用
  ``probe(content)``，返回带 ``image_format`` 读面的事实对象）。实例 ``repr``
  恒为 ``ContentAddressedMediaBlobSource()``。
- ``repository.get`` / ``probe.probe`` 抛出的**既有 ``CommerceOpsError``
  原样透传**（含探测器的内容级 ``ValidationFailedError`` 与仓库的损坏/配置
  稳定错误）；**未知依赖异常** fail-closed 包装为稳定 ``CommerceOpsError``
  （``internal_error`` + 固定 ``dependency_failure``，经 ``from exc`` 保留内部
  因果链供受控日志，公开输出只含静态 message/details，**不回显正文/输入值**）。
- 读取结果违背仓库契约（非 ``bytes``）/内容寻址漂移（重新计算的哈希与请求
  地址不符）→ 稳定 ``CommerceOpsError``（``internal_error``，固定 reason）；
  解码结果不可映射到受控 MIME → 稳定 ``ValidationFailedError``。
- 本模块**无任何写路径**：只调用 ``get``/``probe``，不 put、不写文件、不读
  Revision / Gallery 数据 / 环境变量 / 凭证、不联网；顶层只用 Python 标准库 +
  ``application.contracts.errors``（不导入 Pillow / 渠道包 / 存储实现）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Final

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    InvalidArgumentError,
    ValidationFailedError,
)

#: 请求/内容地址形状：小写 64 位 hex（与媒体合同及上传模块同一规则）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 解码器格式码 → 渠道上传受控 MIME（与 Mercado/Paris ``ImmutableMediaBlob``
#: 白名单一一对应；精确匹配，未知格式一律 fail-closed）。
_FORMAT_TO_MIME: Final[dict[str, str]] = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}

#: 稳定 reason / 固定公开 message（静态文本，不回显正文与输入值）。
_REASON_NOT_A_STRING: Final[str] = "not_a_string"
_REASON_INVALID_SHA256: Final[str] = "invalid_sha256"
_REASON_IDENTITY_MISMATCH: Final[str] = "identity_mismatch"
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"
_REASON_INVALID_READ_RESULT: Final[str] = "invalid_read_result"
_REASON_CONTENT_HASH_MISMATCH: Final[str] = "content_hash_mismatch"
_REASON_INVALID_PROBE_RESULT: Final[str] = "invalid_probe_result"
_REASON_UNSUPPORTED_FORMAT: Final[str] = "unsupported_format"

_MSG_SHA256_TYPE: Final[str] = "sha256 must be a string"
_MSG_SHA256_SHAPE: Final[str] = "sha256 must be 64 lowercase hex characters"
_MSG_MEDIA_ID_TYPE: Final[str] = "media_id must be a string"
_MSG_IDENTITY: Final[str] = "media_id must equal the media sha256"
_MSG_REPOSITORY_DEPENDENCY: Final[str] = "the media blob repository dependency failed unexpectedly"
_MSG_PROBE_DEPENDENCY: Final[str] = "the image probe dependency failed unexpectedly"
_MSG_INVALID_READ_RESULT: Final[str] = "the media blob repository returned a non-bytes result"
_MSG_CONTENT_HASH_MISMATCH: Final[str] = "media blob content does not match its content address"
_MSG_INVALID_PROBE_RESULT: Final[str] = "the image probe returned a result without a usable image_format"
_MSG_UNSUPPORTED_FORMAT: Final[str] = "image format is not supported"


def _invalid(message: str, *, field: str, reason: str) -> InvalidArgumentError:
    """稳定 ``InvalidArgumentError``（details 只含 field+reason；不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _internal(reason: str, message: str) -> CommerceOpsError:
    """稳定内部错误（公开输出只含静态文本，不回显正文/输入值）。"""
    return CommerceOpsError(message, code=ErrorCode.INTERNAL_ERROR, details={"reason": reason})


def _clean_media_identity(*, media_id: object, sha256: object) -> str:
    """read 身份参数清洗：sha256 严格 64 位小写 hex，且 ``media_id == sha256``。

    全部检查在**任何 Blob IO 之前**完成：sha256 非 str → ``not_a_string``；
    非严格小写 64 位 hex（含大写/长短/空白/非 hex 字符）→ ``invalid_sha256``；
    media_id 非 str → ``not_a_string``；``media_id != sha256``（含非 hex / 大小
    写变体 / 任意其它媒体身份）→ ``identity_mismatch``。成功返回 sha256。
    """
    if not isinstance(sha256, str):
        raise _invalid(_MSG_SHA256_TYPE, field="sha256", reason=_REASON_NOT_A_STRING)
    if _SHA256_RE.fullmatch(sha256) is None:
        raise _invalid(_MSG_SHA256_SHAPE, field="sha256", reason=_REASON_INVALID_SHA256)
    if not isinstance(media_id, str):
        raise _invalid(_MSG_MEDIA_ID_TYPE, field="media_id", reason=_REASON_NOT_A_STRING)
    if media_id != sha256:
        raise _invalid(_MSG_IDENTITY, field="media_id", reason=_REASON_IDENTITY_MISMATCH)
    return sha256


@dataclass(frozen=True, slots=True)
class ContentAddressedMediaBlob:
    """一次内容寻址不可变媒体读取的结果（不可变；只承载安全元数据 + 原样 bytes）。

    与 Mercado/Paris 上传模块各自声明的 ``ImmutableMediaBlob`` **字段形状一致**
    （``media_id``/``sha256`` = 该媒体的元数据身份，且 == 内容地址；
    ``mime_type`` 为受控 MIME；``data`` 为仓库返回的**原样** bytes）：上传 Port
    按鸭子读面消费并复核身份/哈希，结构匹配即可。不承载路径/凭证；frozen +
    slots 使实例不可变。
    """

    media_id: str
    sha256: str
    mime_type: str
    data: bytes


class ContentAddressedMediaBlobSource:
    """内容寻址不可变媒体读 Source（``media_id == sha256``；见模块 docstring）。

    构造只注入两个**窄读 Port**（``repository.get`` 与 ``probe.probe``），
    构造与 ``repr`` 零 IO、零路径、零环境读取；``read`` 无写路径。
    """

    __slots__ = ("_repository", "_probe")

    def __init__(self, *, repository: object, probe: object) -> None:
        if not callable(getattr(repository, "get", None)):
            raise TypeError("repository must provide get(...)")
        if not callable(getattr(probe, "probe", None)):
            raise TypeError("probe must provide probe(...)")
        self._repository = repository
        self._probe = probe

    def __repr__(self) -> str:
        return "ContentAddressedMediaBlobSource()"

    # ------------------------------------------------------------ Port：read

    def read(self, *, media_id: str, sha256: str) -> ContentAddressedMediaBlob | None:
        """按 ``media_id == sha256`` 读取不可变媒体；仓库不存在返回 ``None``。

        步骤与失败语义见模块 docstring：身份参数校验（任何 Blob IO 前稳定
        拒绝）→ ``repository.get``（缺失 → None）→ 读后重新计算内容哈希并比对
        地址 → ``probe.probe`` 完整解码 → 格式码映射受控 MIME。仓库/探测器
        既有 ``CommerceOpsError`` 原样透传；未知依赖异常与结果契约违背
        fail-closed（不回显正文）。
        """
        digest = _clean_media_identity(media_id=media_id, sha256=sha256)
        data = self._repository_get(digest)
        if data is None:
            return None
        recomputed = hashlib.sha256(data).hexdigest()
        if recomputed != digest:
            # 内容寻址漂移：实际 bytes 的哈希与请求地址不符（仓库契约已保证
            # 自洽；此处为对实现漂移/损坏的 fail-closed 复核）。
            raise _internal(_REASON_CONTENT_HASH_MISMATCH, _MSG_CONTENT_HASH_MISMATCH)
        image_format = self._probe_image_format(data)
        mime_type = _FORMAT_TO_MIME.get(image_format)
        if mime_type is None:
            raise ValidationFailedError(
                _MSG_UNSUPPORTED_FORMAT,
                details={"field": "image_format", "reason": _REASON_UNSUPPORTED_FORMAT},
            )
        return ContentAddressedMediaBlob(
            media_id=digest,
            sha256=digest,
            mime_type=mime_type,
            data=data,
        )

    # ------------------------------------------------------------ 依赖调用

    def _repository_get(self, sha256: str) -> bytes | None:
        """经窄 Port 读取 blob；缺失（None）→ None；既有错误透传/未知失败包装。"""
        reader = getattr(self._repository, "get")
        try:
            result = reader(sha256)
        except CommerceOpsError:
            raise
        except Exception as exc:  # noqa: BLE001 — 未知依赖异常 fail-closed 包装
            raise _internal(_REASON_DEPENDENCY_FAILURE, _MSG_REPOSITORY_DEPENDENCY) from exc
        if result is None:
            return None
        if not isinstance(result, bytes):
            # 仓库返回值违背契约（非 bytes|None）：依赖异常 → 稳定内部错误。
            raise _internal(_REASON_INVALID_READ_RESULT, _MSG_INVALID_READ_RESULT)
        return result

    def _probe_image_format(self, content: bytes) -> str:
        """经窄 Port 完整解码并返回 ``image_format``；既有错误透传/未知失败包装。

        探测器返回结果不具备 ``image_format`` 读面或值非 ``str``（契约违背）
        → 稳定内部错误；该 str 是否可映射受控 MIME 由调用方判定。
        """
        caller = getattr(self._probe, "probe")
        try:
            facts = caller(content)
        except CommerceOpsError:
            raise
        except Exception as exc:  # noqa: BLE001 — 未知依赖异常 fail-closed 包装
            raise _internal(_REASON_DEPENDENCY_FAILURE, _MSG_PROBE_DEPENDENCY) from exc
        image_format = getattr(facts, "image_format", None)
        if not isinstance(image_format, str) or not image_format:
            raise _internal(_REASON_INVALID_PROBE_RESULT, _MSG_INVALID_PROBE_RESULT)
        return image_format


__all__ = [
    "ContentAddressedMediaBlob",
    "ContentAddressedMediaBlobSource",
]
