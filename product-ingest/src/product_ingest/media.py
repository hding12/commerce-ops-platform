"""V2 S3-01 确定性媒体处理：解码、EXIF 方向、元数据剥离、dHash。

只处理内存 bytes / Pillow Image；不访问文件系统、不联网、不写任何正式
运行态。所有失败都以稳定 ProblemCode 抛出 MediaProcessingError。
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageFile, ImageOps

from product_ingest.contracts import (
    FORMAT_TO_MIME,
    MIN_SIDE_PIXELS,
    PROBLEM_DETAILS,
    ProblemCode,
)

# 截断图片必须抛错（完整解码门禁），显式关闭“宽容截断”以兼容任意 Pillow 版本。
ImageFile.LOAD_TRUNCATED_IMAGES = False

_ALLOWED_FORMATS = frozenset(FORMAT_TO_MIME)

_SAVE_PARAMS: dict[str, dict] = {
    "JPEG": {"format": "JPEG", "quality": 95, "progressive": False, "optimize": False},
    "PNG": {"format": "PNG", "compress_level": 6, "optimize": False},
    "WEBP": {"format": "WEBP", "lossless": True, "quality": 100, "method": 6},
}

_RGBA_MODES = frozenset({"RGBA", "LA", "PA"})


class MediaProcessingError(RuntimeError):
    """媒体解码/编码失败，携带稳定 ProblemCode。"""

    def __init__(self, code: ProblemCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DecodedImage:
    """解码结果：已应用 EXIF 方向、已转换为 RGB/RGBA、无任何元数据。"""

    format: str  # JPEG / PNG / WEBP
    mime: str
    ext: str  # .jpg / .png / .webp
    mode: str  # RGB / RGBA
    width: int
    height: int
    dhash: int
    image: Image.Image  # 干净的像素载体（无 info 元数据）


def decode_image(content: bytes) -> DecodedImage:
    """完整解码并归一为干净 RGB/RGBA 像素（应用 EXIF 方向、剥离元数据）。

    Raises MediaProcessingError: TYPE_EMPTY / TYPE_UNSUPPORTED /
    TYPE_UNDECODABLE。
    """
    if not content:
        raise MediaProcessingError(
            ProblemCode.TYPE_EMPTY, PROBLEM_DETAILS[ProblemCode.TYPE_EMPTY]
        )
    try:
        img = Image.open(BytesIO(content))
    except Exception as exc:  # 无法识别/头部损坏/格式炸弹
        raise MediaProcessingError(
            ProblemCode.TYPE_UNDECODABLE,
            PROBLEM_DETAILS[ProblemCode.TYPE_UNDECODABLE],
        ) from exc

    fmt = (img.format or "").upper()
    if fmt not in _ALLOWED_FORMATS:
        raise MediaProcessingError(
            ProblemCode.TYPE_UNSUPPORTED,
            PROBLEM_DETAILS[ProblemCode.TYPE_UNSUPPORTED],
        )
    try:
        if getattr(img, "n_frames", 1) > 1:
            # 动图/多帧：无法按单张确定性解码
            raise MediaProcessingError(
                ProblemCode.TYPE_UNSUPPORTED,
                PROBLEM_DETAILS[ProblemCode.TYPE_UNSUPPORTED],
            )
    except MediaProcessingError:
        raise
    except Exception as exc:  # pragma: no cover - 防御性
        raise MediaProcessingError(
            ProblemCode.TYPE_UNDECODABLE,
            PROBLEM_DETAILS[ProblemCode.TYPE_UNDECODABLE],
        ) from exc

    try:
        img.load()  # 完整解码：截断/损坏在此抛出
    except Exception as exc:
        raise MediaProcessingError(
            ProblemCode.TYPE_UNDECODABLE,
            PROBLEM_DETAILS[ProblemCode.TYPE_UNDECODABLE],
        ) from exc

    target_mode = _target_mode(img)
    if img.mode != target_mode:
        try:
            img = img.convert(target_mode)
        except Exception as exc:  # pragma: no cover - 防御性
            raise MediaProcessingError(
                ProblemCode.TYPE_UNDECODABLE,
                PROBLEM_DETAILS[ProblemCode.TYPE_UNDECODABLE],
            ) from exc
    try:
        img = ImageOps.exif_transpose(img)  # 应用 EXIF Orientation
        img = _fresh_copy(img)  # 彻底清除 info/exif/icc 等残留元数据
    except Exception as exc:
        raise MediaProcessingError(
            ProblemCode.TYPE_UNDECODABLE,
            PROBLEM_DETAILS[ProblemCode.TYPE_UNDECODABLE],
        ) from exc

    width, height = img.size
    return DecodedImage(
        format=fmt,
        mime=FORMAT_TO_MIME[fmt],
        ext={".jpg": ".jpg", ".jpeg": ".jpg", ".png": ".png", ".webp": ".webp"}[
            "." + fmt.lower()
        ],
        mode=img.mode,
        width=width,
        height=height,
        dhash=_dhash(img),
        image=img,
    )


def render_normalized(decoded: DecodedImage) -> bytes:
    """把已归一像素确定性地编码回原格式 bytes（无任何元数据）。

    Raises MediaProcessingError: MEDIA_ENCODE_FAILED。
    """
    params = _SAVE_PARAMS[decoded.format]
    buf = BytesIO()
    try:
        decoded.image.save(buf, **params)
    except Exception as exc:
        raise MediaProcessingError(
            ProblemCode.MEDIA_ENCODE_FAILED,
            PROBLEM_DETAILS[ProblemCode.MEDIA_ENCODE_FAILED],
        ) from exc
    return buf.getvalue()


def _target_mode(img: Image.Image) -> str:
    mode = img.mode
    if mode == "RGBA":
        return "RGBA"
    if mode == "RGB":
        return "RGB"
    if mode in _RGBA_MODES:
        return "RGBA"
    if mode == "P" and "transparency" in img.info:
        return "RGBA"
    return "RGB"


def _fresh_copy(img: Image.Image) -> Image.Image:
    """重建一个只含模式与像素的新 Image，杜绝任何 info 元数据残留。"""
    fresh = Image.new(img.mode, img.size)
    fresh.paste(img, (0, 0))
    return fresh


def _dhash(img: Image.Image) -> int:
    """64-bit dHash：先灰度化再缩到 9x8，比较相邻像素亮度。"""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = small.tobytes()  # 灰度 1 字节/像素，无 Pillow 弃用告警
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[base + col] < pixels[base + col + 1] else 0)
    return bits


def hamming_distance(left: int, right: int) -> int:
    return (left ^ right).bit_count()


def check_geometry(width: int, height: int) -> ProblemCode | None:
    """几何门禁：宽 <= 高且最短边 >= MIN_SIDE_PIXELS；通过返回 None。"""
    if width > height:
        return ProblemCode.GEOMETRY_LANDSCAPE
    if min(width, height) < MIN_SIDE_PIXELS:
        return ProblemCode.GEOMETRY_MIN_SIDE
    return None
