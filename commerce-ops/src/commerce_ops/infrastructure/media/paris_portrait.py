"""Deterministic Paris portrait JPEG rendition from in-memory image bytes."""
from __future__ import annotations

import warnings
from io import BytesIO
from typing import Final

from PIL import Image, ImageCms, ImageFile, ImageOps

from commerce_ops.application.contracts import ValidationFailedError

__all__ = [
    "CANVAS_SIZE", "JPEG_QUALITY", "MAX_INPUT_BYTES", "MAX_INPUT_PIXELS",
    "MAX_OUTPUT_BYTES", "MIN_SOURCE_SHORT_EDGE", "OUTPUT_DPI",
    "PillowParisPortraitRenderer",
]

CANVAS_SIZE: Final[tuple[int, int]] = (1000, 1400)
JPEG_QUALITY: Final[int] = 92
OUTPUT_DPI: Final[tuple[int, int]] = (72, 72)
MIN_SOURCE_SHORT_EDGE: Final[int] = 1000
MAX_INPUT_BYTES: Final[int] = 20 * 1024 * 1024
MAX_INPUT_PIXELS: Final[int] = 24_000_000
MAX_OUTPUT_BYTES: Final[int] = 2 * 1024 * 1024
_FORMATS: Final[frozenset[str]] = frozenset({"JPEG", "PNG", "WEBP"})


def _invalid(reason: str) -> ValidationFailedError:
    return ValidationFailedError(
        "image cannot be rendered as a Paris portrait",
        details={"field": "content", "reason": reason},
    )


class PillowParisPortraitRenderer:
    """Render an upright, contain-fit image on a fixed white JPEG canvas."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "PillowParisPortraitRenderer(<redacted>)"

    def render(self, content: bytes) -> bytes:
        if not isinstance(content, bytes) or not content:
            raise _invalid("invalid_content")
        if len(content) > MAX_INPUT_BYTES:
            raise _invalid("input_too_large")
        if ImageFile.LOAD_TRUNCATED_IMAGES:
            raise _invalid("decoder_configuration_invalid")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(content)) as source:
                    self._check(source)
                    source.verify()
                with Image.open(BytesIO(content)) as source:
                    self._check(source)
                    source.load()
                    image = ImageOps.exif_transpose(source)
                    width, height = image.size
                    if min(width, height) < MIN_SOURCE_SHORT_EDGE:
                        raise _invalid("source_too_small")
                    image = self._to_srgb(image)
                    image.thumbnail(CANVAS_SIZE, Image.Resampling.LANCZOS)
                    canvas = Image.new("RGB", CANVAS_SIZE, (255, 255, 255))
                    if image.mode == "RGBA":
                        canvas.paste(image, ((CANVAS_SIZE[0] - image.width) // 2,
                                             (CANVAS_SIZE[1] - image.height) // 2), image)
                    else:
                        canvas.paste(image, ((CANVAS_SIZE[0] - image.width) // 2,
                                             (CANVAS_SIZE[1] - image.height) // 2))
                    output = BytesIO()
                    canvas.save(output, format="JPEG", quality=JPEG_QUALITY,
                                dpi=OUTPUT_DPI, optimize=False, progressive=False,
                                subsampling=0)
                    result = output.getvalue()
                    if len(result) > MAX_OUTPUT_BYTES:
                        raise _invalid("output_too_large")
                    return result
        except ValidationFailedError:
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise _invalid("input_too_large") from None
        except Exception:
            raise _invalid("undecodable") from None

    @staticmethod
    def _check(image: Image.Image) -> None:
        if image.format not in _FORMATS:
            raise _invalid("unsupported_format")
        width, height = image.size
        if width < 1 or height < 1 or width * height > MAX_INPUT_PIXELS:
            raise _invalid("dimensions_invalid")
        if getattr(image, "n_frames", 1) != 1 or getattr(image, "is_animated", False):
            raise _invalid("animated")

    @staticmethod
    def _to_srgb(image: Image.Image) -> Image.Image:
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        rgba = image.convert("RGBA") if has_alpha else None
        alpha = rgba.getchannel("A") if rgba is not None else None
        icc = image.info.get("icc_profile")
        if icc is not None:
            if not isinstance(icc, bytes) or not icc:
                raise _invalid("invalid_color_profile")
            try:
                input_profile = ImageCms.ImageCmsProfile(BytesIO(icc))
                srgb_profile = ImageCms.createProfile("sRGB")
                rgb = ImageCms.profileToProfile(
                    image.convert("RGB"), input_profile, srgb_profile,
                    outputMode="RGB", renderingIntent=ImageCms.Intent.PERCEPTUAL,
                )
            except Exception:
                raise _invalid("invalid_color_profile") from None
        else:
            rgb = image.convert("RGB")
        if alpha is not None:
            rgb.putalpha(alpha)
            bg = Image.new("RGBA", rgb.size, (255, 255, 255, 255))
            return Image.alpha_composite(bg, rgb).convert("RGB")
        return rgb
