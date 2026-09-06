"""``commerce_ops.infrastructure.media.image_probe``：Pillow 图片事实探测适配器（S4-02D1）。

实现 ``application.media.gallery_service.GalleryImageProbe``：把上传 **bytes**
确定性地解码为 ``GalleryImageFacts(image_format, width, height)``，供
``GalleryUploadService`` 注入使用。只读取内存 bytes，**不保存文件、不读取/写入
路径、不返回 MIME/EXIF/像素/帧内容、不修改输入**；只依赖 Pillow 与 Application
合同，不导入 product_ingest / SQLite / files / Web / 组合根等其它实现。

白名单与拒绝面（首版冻结；**不因本机 Pillow 插件集合不同而扩大可接受面**）：

- 接受：JPEG / PNG / WEBP 单帧；Pillow 识别值规范映射为 ``jpeg`` / ``png`` /
  ``webp``。
- 拒绝：GIF / BMP / TIFF / ICO / AVIF / 未知插件格式 → ``unsupported_format``
  （GIF 无论单帧或动画都因不在白名单被稳定拒绝）；动画/多帧（以解码事实
  ``n_frames``/``is_animated`` 判定，不只凭格式字符串）→ ``animated``；其余
  损坏/截断/不可识别 → ``undecodable``。

资源与安全边界：

- **完整解码前先读受信头部元数据**：``Image.open`` 只解析头部，随后在解码前完成
  格式白名单、帧数与固定像素预算（宽×高 ≤ ``max_pixels``）判定。
- 对**接受**的格式先 ``verify()``，再**重新打开并 ``load()``** 完整解码——损坏或
  截断内容在此稳定拒绝（PNG 截断在 verify/load 抛错、JPEG 头部以下截断在 load
  抛错、WEBP/JPEG 头部截断在 open 即失败）。
- Pillow 的 ``DecompressionBombWarning`` 在本模块内**升级为异常**，与
  ``DecompressionBombError`` 一并按 ``too_large`` 拒绝；构造器 ``max_pixels``
  提供独立于 Pillow 版本/配置的固定上限（默认 ``DEFAULT_MAX_PIXELS``，低于
  Pillow 默认炸弹阈值，保证由本模块固定值先行判定）。两处都先于完整解码生效，
  防止解压炸弹。
- EXIF orientation **不改变物理宽高**：本模块不读取/应用 EXIF，只报告存储的像素
  尺寸；方向门槛由 Application 依据探测物理尺寸自行判定。
- 导入时显式设置 ``ImageFile.LOAD_TRUNCATED_IMAGES = False``（与 product-ingest
  同一保守方向；本模块不依赖任何其它包先导入 PIL，避免截断内容被宽容接受）。

错误脱敏：解码/校验失败一律抛稳定 ``ValidationFailedError``（构造参数坏值抛
稳定 ``InvalidArgumentError``）；message 为静态文本、details 只含固定
``field``/``reason``，**不回显**异常 repr、底层库消息、内容 bytes、尺寸或格式值；
失败以 ``from None`` 终止，不保留 ``__cause__``（调用方可自行记录受控内部日志）。
实例 ``repr`` 恒为 ``PillowGalleryImageProbe(<redacted>)``。本模块不读时钟、不生成
ID、不做任何 IO、不访问环境变量或数据根。
"""

from __future__ import annotations

import warnings
from io import BytesIO
from typing import Final

from PIL import Image, ImageFile

from commerce_ops.application.contracts import (
    InvalidArgumentError,
    ValidationFailedError,
)
from commerce_ops.application.media.gallery_service import (
    GalleryImageFacts,
    GalleryImageProbe,
)

# 截断图片必须按失败处理：显式关闭“宽容截断”。Pillow 当前默认即 False，
# 此处显式固定以防未来默认值变化扩大接受面（与 product-ingest 同一保守方向）。
ImageFile.LOAD_TRUNCATED_IMAGES = False

__all__ = [
    "DEFAULT_MAX_PIXELS",
    "PillowGalleryImageProbe",
]

#: 默认固定像素预算（宽×高上限）。40 MP 覆盖常见相机/手机输出（约 ≤ 8000×6000），
#: 同时把单张 ``load()`` 峰值内存控制在约 160 MB（RGBA 4 字节）以内；该值低于
#: Pillow 自带炸弹警告阈值（约 89.5 MP），保证先由**本模块固定值**判定、行为不随
#: Pillow 版本/配置漂移。属策略常量，调整须 Codex 审核。
DEFAULT_MAX_PIXELS: Final[int] = 40_000_000

#: 首版明确白名单：Pillow 识别名 → 稳定小写格式码（拒绝面见模块 docstring）。
_ALLOWED_FORMATS: Final[dict[str, str]] = {
    "JPEG": "jpeg",
    "PNG": "png",
    "WEBP": "webp",
}

#: 稳定 reason（有限集合；错误不回显输入正文，追加须 Codex 审核）。
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_EMPTY: Final[str] = "empty"
_REASON_UNSUPPORTED_FORMAT: Final[str] = "unsupported_format"
_REASON_ANIMATED: Final[str] = "animated"
_REASON_DIMENSIONS_INVALID: Final[str] = "dimensions_invalid"
_REASON_TOO_LARGE: Final[str] = "too_large"
_REASON_UNDECODABLE: Final[str] = "undecodable"
_REASON_NOT_POSITIVE: Final[str] = "not_positive"

#: 固定公开 message（静态文本，不回显任何输入值或底层库消息）。
_MSG_CONTENT_TYPE: Final[str] = "image content must be bytes"
_MSG_CONTENT_EMPTY: Final[str] = "image content must not be empty"
_MSG_UNSUPPORTED: Final[str] = "image format is not supported"
_MSG_ANIMATED: Final[str] = "animated and multi-frame images are not supported"
_MSG_DIMENSIONS: Final[str] = "image dimensions are invalid"
_MSG_TOO_LARGE: Final[str] = "image pixel count exceeds the allowed limit"
_MSG_UNDECODABLE: Final[str] = "image content could not be decoded"
_MSG_MAX_PIXELS: Final[str] = "max_pixels must be a positive integer"


def _content_error(reason: str, message: str) -> ValidationFailedError:
    """稳定 ``ValidationFailedError``（details 只含固定 field/reason，不回显输入）。"""
    return ValidationFailedError(message, details={"field": "content", "reason": reason})


def _argument_error(reason: str) -> InvalidArgumentError:
    """``max_pixels`` 构造参数坏值的稳定 ``InvalidArgumentError``。"""
    return InvalidArgumentError(
        _MSG_MAX_PIXELS,
        details={"field": "max_pixels", "reason": reason},
    )


class PillowGalleryImageProbe:
    """Pillow 实现的 ``GalleryImageProbe``（确定性图片事实探测，见模块 docstring）。

    - 构造参数 ``max_pixels``：显式正整数固定像素预算（默认
      ``DEFAULT_MAX_PIXELS``，便于测试用小图 + 显式小上限验证门槛）；bool、非整数、
      零或负值在**任何解码前**稳定 ``InvalidArgumentError``（不回显输入值）。
    - ``probe(content)`` 只读内存 bytes：返回 ``GalleryImageFacts``（只含
      image_format/width/height）或抛稳定 ``ValidationFailedError``；不写文件、
      不改输入、不返回路径/MIME/EXIF/像素/帧内容。
    - 实例 ``repr`` 恒为 ``PillowGalleryImageProbe(<redacted>)``：不含动态配置值或
      输入事实。
    """

    __slots__ = ("_max_pixels",)

    def __init__(self, *, max_pixels: object = DEFAULT_MAX_PIXELS) -> None:
        if isinstance(max_pixels, bool) or not isinstance(max_pixels, int):
            raise _argument_error(_REASON_INVALID_TYPE)
        if max_pixels <= 0:
            raise _argument_error(_REASON_NOT_POSITIVE)
        self._max_pixels = max_pixels

    def __repr__(self) -> str:
        return "PillowGalleryImageProbe(<redacted>)"

    # ------------------------------------------------------------------ probe

    def probe(self, content: bytes) -> GalleryImageFacts:
        """解码给定 bytes 并返回稳定事实；任何失败抛稳定 ``ValidationFailedError``。"""
        if not isinstance(content, bytes):
            raise _content_error(_REASON_INVALID_TYPE, _MSG_CONTENT_TYPE)
        if not content:
            raise _content_error(_REASON_EMPTY, _MSG_CONTENT_EMPTY)
        image_format, width, height = self._inspect_header(content)
        self._load_full(content)
        return GalleryImageFacts(
            image_format=image_format,
            width=width,
            height=height,
        )

    # ------------------------------------------------------------ 内部步骤

    def _open_image(self, content: bytes) -> Image.Image:
        """``Image.open``（只解析头部）并把解压炸弹警告升级为异常。

        失败统一翻译：``DecompressionBombError``/升级的警告 → ``too_large``；
        其余（不可识别/头部损坏/截断等）→ ``undecodable``。不保留 ``__cause__``。
        """
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                return Image.open(BytesIO(content))
        except Image.DecompressionBombError:
            raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE) from None
        except Image.DecompressionBombWarning:
            raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE) from None
        except Exception:
            raise _content_error(_REASON_UNDECODABLE, _MSG_UNDECODABLE) from None

    def _inspect_header(self, content: bytes) -> tuple[str, int, int]:
        """读取受信头部事实（完整解码前）并做全部元数据级检查。

        打开后：尺寸非法 → ``dimensions_invalid``；非白名单/未知格式 →
        ``unsupported_format``；像素数超预算 → ``too_large``；多帧/动画 →
        ``animated``；随后对接受格式 ``verify()``（损坏/截断在此拒绝）。任何
        Pillow 炸弹或意外解码异常统一翻译为稳定错误（不回显底层消息）。
        """
        image = self._open_image(content)
        try:
            facts = self._header_facts(image)
        except ValidationFailedError:
            raise
        except Image.DecompressionBombError:
            raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE) from None
        except Image.DecompressionBombWarning:
            raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE) from None
        except Exception:
            raise _content_error(_REASON_UNDECODABLE, _MSG_UNDECODABLE) from None
        finally:
            image.close()
        return facts

    def _header_facts(self, image: Image.Image) -> tuple[str, int, int]:
        """从已打开图像取格式/尺寸/帧事实并执行元数据级门槛（只读、无解码）。"""
        raw_format = image.format
        width, height = image.size
        if (isinstance(width, bool) or not isinstance(width, int)
                or isinstance(height, bool) or not isinstance(height, int)
                or width <= 0 or height <= 0):
            raise _content_error(_REASON_DIMENSIONS_INVALID, _MSG_DIMENSIONS)
        canonical = _ALLOWED_FORMATS.get(raw_format)
        if canonical is None:
            raise _content_error(_REASON_UNSUPPORTED_FORMAT, _MSG_UNSUPPORTED)
        if width * height > self._max_pixels:
            raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE)
        # 动画/多帧判定：用解码器报告的实际帧事实（不只看格式字符串/扩展名）。
        frame_count = getattr(image, "n_frames", 1)
        animated = getattr(image, "is_animated", False)
        if (isinstance(frame_count, bool) or not isinstance(frame_count, int)
                or frame_count < 1 or not isinstance(animated, bool)):
            raise _content_error(_REASON_UNDECODABLE, _MSG_UNDECODABLE)
        if frame_count > 1 or animated:
            raise _content_error(_REASON_ANIMATED, _MSG_ANIMATED)
        image.verify()
        return canonical, width, height

    def _load_full(self, content: bytes) -> None:
        """``verify`` 之后重新打开并完整 ``load``（截断/损坏在此稳定拒绝）。"""
        reopened = self._open_image(content)
        try:
            try:
                reopened.load()
            except Image.DecompressionBombError:
                raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE) from None
            except Image.DecompressionBombWarning:
                raise _content_error(_REASON_TOO_LARGE, _MSG_TOO_LARGE) from None
            except Exception:
                raise _content_error(_REASON_UNDECODABLE, _MSG_UNDECODABLE) from None
        finally:
            reopened.close()
