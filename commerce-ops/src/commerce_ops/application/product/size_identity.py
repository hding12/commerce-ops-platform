"""共享尺码身份归一规则。

``product-core`` 负责维度 token 的形状校验；本应用层规则只补充均码的
跨语言/跨界面别名身份。历史 Product/Variant 的存储值不会被此模块改写。
"""
from __future__ import annotations

import unicodedata

from core.v2 import VariantDims


_ONE_SIZE_ALIASES = frozenset({
    "one_size",
    "onesize",
    "one size",
    "unica",
    "única",
    "talla unica",
    "talla única",
})


def canonical_size_identity(value: object) -> str | None:
    """Return the comparison identity for a size while preserving ``None``.

    NFKC, Unicode whitespace folding and casefold happen before the explicit
    alias mapping. Other valid dimension values keep their core-normalized
    token, so ordinary sizes are unchanged and unknown values never become
    ``one_size`` by accident.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        # Let the core model provide its stable validation error.
        return VariantDims(size=value).size  # type: ignore[arg-type]
    # Validate the original token first. In particular, control characters
    # must remain rejected instead of being hidden by whitespace folding.
    core_value = VariantDims(size=value).size
    if core_value is None:
        return None
    normalized = unicodedata.normalize("NFKC", core_value)
    normalized = " ".join(normalized.split()).casefold()
    if normalized in _ONE_SIZE_ALIASES:
        return "one_size"
    return core_value


__all__ = ["canonical_size_identity"]
