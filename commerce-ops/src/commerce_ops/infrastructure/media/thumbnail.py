"""固定 Gallery thumbnail WebP rendition，使用有界的进程内 LRU。"""
from __future__ import annotations

import hashlib
import warnings
from collections import OrderedDict
from collections.abc import Callable
from io import BytesIO
from threading import RLock

from PIL import Image, ImageFile, ImageOps

from commerce_ops.application.contracts import ValidationFailedError
from commerce_ops.infrastructure.media.image_probe import DEFAULT_MAX_PIXELS

ImageFile.LOAD_TRUNCATED_IMAGES = False

PRESET = "gallery-thumbnail-480-webp-q70-m4-v1"
MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_CACHE_ENTRIES = 256
MAX_EDGE = 480


class PillowGalleryThumbnailRenderer:
    """解码并生成 480px contain WebP；支持复用经过源文件身份校验的派生图。"""

    __slots__ = ("_cache", "_cache_bytes", "_lock", "_disk", "_stripes")

    def __init__(self, *, disk=None) -> None:
        self._disk = disk
        self._stripes = tuple(RLock() for _ in range(32))
        self._cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._cache_bytes = 0
        self._lock = RLock()

    def read_cached(self, digest: str, load: Callable[[], bytes]) -> bytes:
        def generate() -> bytes:
            return self.render(load(), sha256=digest)

        if self._disk is None:
            return generate()
        with self._stripes[hash(digest) % len(self._stripes)]:
            return self._disk.read_or_render(digest, PRESET, generate)

    def render(self, content: bytes, *, sha256: str) -> bytes:
        if (not isinstance(content, bytes) or not content
                or len(content) > MAX_SOURCE_BYTES):
            raise self._invalid()
        actual_sha = hashlib.sha256(content).hexdigest()
        if not isinstance(sha256, str) or actual_sha != sha256:
            raise self._invalid()
        key = (actual_sha, PRESET)
        with self._stripes[hash(sha256) % len(self._stripes)]:
            with self._lock:
                cached = self._cache.get(key)
                if cached is not None:
                    self._cache.move_to_end(key)
                    return cached
            try:
                with self._lock, warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(BytesIO(content)) as source:
                        if source.format not in {"JPEG", "PNG", "WEBP"}:
                            raise self._invalid()
                        if getattr(source, "n_frames", 1) != 1 or getattr(source, "is_animated", False):
                            raise self._invalid()
                        width, height = source.size
                        if (width < 1 or height < 1 or width * height > DEFAULT_MAX_PIXELS):
                            raise self._invalid()
                        source.verify()
                with Image.open(BytesIO(content)) as reopened:
                    if (getattr(reopened, "n_frames", 1) != 1
                            or getattr(reopened, "is_animated", False)):
                        raise self._invalid()
                    reopened.load()
                    image = ImageOps.exif_transpose(reopened)
                    if image.width > MAX_EDGE or image.height > MAX_EDGE:
                        image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
                    if image.mode not in {"RGB", "RGBA"}:
                        has_alpha = ("A" in image.getbands()
                                     or "transparency" in image.info)
                        image = image.convert("RGBA" if has_alpha else "RGB")
                    output = BytesIO()
                    image.save(output, format="WEBP", quality=70, method=4)
                    result = output.getvalue()
            except ValidationFailedError:
                raise
            except Exception:
                raise self._invalid() from None
            with self._lock:
                if len(result) <= MAX_CACHE_BYTES:
                    while self._cache and (
                        len(self._cache) >= MAX_CACHE_ENTRIES
                        or self._cache_bytes + len(result) > MAX_CACHE_BYTES
                    ):
                        _, evicted = self._cache.popitem(last=False)
                        self._cache_bytes -= len(evicted)
                    self._cache[key] = result
                    self._cache_bytes += len(result)
            return result

    @staticmethod
    def _invalid() -> ValidationFailedError:
        return ValidationFailedError(
            "gallery image cannot be converted to a thumbnail",
            details={"field": "content", "reason": "thumbnail_invalid"},
        )
