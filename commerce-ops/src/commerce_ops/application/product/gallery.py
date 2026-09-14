"""Product Apply 可恢复持久化所需的脱敏 Gallery 媒体事实。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..contracts import InvalidArgumentError

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FORMAT = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_BASENAME_MAX = 255


@dataclass(frozen=True, slots=True, repr=False)
class GalleryAssetFact:
    sha256: str
    basename: str
    image_format: str
    width: int
    height: int
    byte_size: int

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or _SHA256.fullmatch(self.sha256) is None:
            raise InvalidArgumentError("gallery asset sha256 is invalid", details={"field": "sha256", "reason": "invalid_sha256"})
        if not isinstance(self.basename, str):
            raise InvalidArgumentError("gallery asset basename is invalid", details={"field": "basename", "reason": "invalid_value"})
        basename = self.basename.strip()
        if (not basename or len(basename) > _BASENAME_MAX
                or "/" in basename or "\\" in basename
                or _CONTROL.search(basename) is not None):
            raise InvalidArgumentError("gallery asset basename is invalid", details={"field": "basename", "reason": "invalid_value"})
        object.__setattr__(self, "basename", basename)
        if not isinstance(self.image_format, str) or _FORMAT.fullmatch(self.image_format) is None:
            raise InvalidArgumentError("gallery asset image format is invalid", details={"field": "image_format", "reason": "invalid_format"})
        for field in ("width", "height", "byte_size"):
            value = getattr(self, field)
            if type(value) is not int or value < 1:
                raise InvalidArgumentError("gallery asset dimensions are invalid", details={"field": field, "reason": "not_positive"})

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"


__all__ = ["GalleryAssetFact"]
