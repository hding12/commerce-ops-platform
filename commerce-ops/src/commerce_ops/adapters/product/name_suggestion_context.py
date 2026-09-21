"""名称建议上下文适配器：服务端读取并校验目标归属，再构造受控缩略图输入。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from commerce_ops.adapters.product.name_suggestion_input import build_name_suggestion_media
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, NotFoundError
from commerce_ops.application.product.name_suggestions import NameSuggestionRequest


def _fail(field: str, reason: str, message: str):
    raise InvalidArgumentError(message, details={"field": field, "reason": reason})


class NameSuggestionContextAdapter:
    """将既有 session/product/media 公开 Port 组合成名称建议上下文。

    ``load_*`` 回调必须由组合根注入，且只返回已通过权限与数据根校验的领域对象。
    适配器自身仍复核目标归属、版本与媒体集合，拒绝客户端伪造已有名称。
    """

    def __init__(self, *, load_session: Callable[[str], object], load_product: Callable[[str, str], object],
                 load_media: Callable[[str], object], load_sha_media: Callable[[str, str], object]):
        self._load_session, self._load_product = load_session, load_product
        self._load_media, self._load_sha_media = load_media, load_sha_media

    def load_intake(self, session_id: str, *, kind: str, style_id: str | None,
                    media_ids: tuple[str, ...], media_sha256: tuple[str, ...], expected_version: int) -> NameSuggestionRequest:
        session = self._load_session(session_id)
        if session is None:
            raise NotFoundError("intake session was not found", details={"field": "session_id", "reason": "not_found"})
        if getattr(session, "version", None) != expected_version:
            raise ConflictError("intake session version changed", details={"reason": "version_mismatch"})
        proposal = getattr(session, "proposal", None)
        if proposal is None:
            _fail("session", "not_reviewable", "the intake session has no review proposal")
        request = self._from_proposal(proposal, kind=kind, style_id=style_id)
        allowed = {getattr(item, "media_id", None) for item in getattr(session, "media", ())}
        if media_sha256:
            _fail("media_sha256", "unsupported_for_intake", "intake suggestions require session media ids")
        if not media_ids or not set(media_ids).issubset(allowed):
            _fail("media_ids", "not_owned", "selected media does not belong to the intake session")
        media = build_name_suggestion_media(self._load_media(media_id) for media_id in media_ids)
        return NameSuggestionRequest(kind=kind, media=media, existing_names=request.existing_names, context=request.context)

    def load_product(self, product_key: str, *, kind: str, style_id: str | None,
                     media_sha256: tuple[str, ...], expected_revision_id: str) -> NameSuggestionRequest:
        product = self._load_product(product_key, expected_revision_id)
        if product is None:
            raise NotFoundError("product revision was not found", details={"field": "product_key", "reason": "not_found"})
        request = self._from_product(product, kind=kind, style_id=style_id)
        owned = {getattr(ref, "sha256", None) for style in getattr(product, "styles", ())
                  for variant in getattr(style, "variants", ()) for ref in getattr(variant, "detail_media_refs", ())}
        if not media_sha256 or not set(media_sha256).issubset(owned):
            _fail("media_sha256", "not_owned", "selected media does not belong to the product")
        media = build_name_suggestion_media(self._load_sha_media(product_key, sha) for sha in media_sha256)
        return NameSuggestionRequest(kind=kind, media=media, existing_names=request.existing_names, context=request.context)

    def _from_proposal(self, proposal: object, *, kind: str, style_id: str | None) -> NameSuggestionRequest:
        styles = tuple(getattr(proposal, "styles", ()))
        if style_id is not None and not any(getattr(style, "style_id", None) == style_id for style in styles):
            _fail("style_id", "not_owned", "style does not belong to the intake proposal")
        names = tuple(getattr(style, "name_es", "") for style in styles) if kind == "style" else tuple(
            getattr(variant, "review_name", "") for style in styles for variant in getattr(style, "variants", ()))
        return NameSuggestionRequest(kind=kind, media=(), existing_names=tuple(str(x) for x in names if x), context={"product_type": str(getattr(proposal, "product_type_key", ""))})

    def _from_product(self, product: object, *, kind: str, style_id: str | None) -> NameSuggestionRequest:
        styles = tuple(getattr(product, "styles", ()))
        if style_id is not None and not any(getattr(style, "style_id", None) == style_id for style in styles):
            _fail("style_id", "not_owned", "style does not belong to the product")
        names = tuple(getattr(style, "name", "") for style in styles) if kind == "style" else tuple(
            getattr(variant, "name", "") for style in styles for variant in getattr(style, "variants", ()))
        return NameSuggestionRequest(kind=kind, media=(), existing_names=tuple(str(x) for x in names if x), context={"product_type": str(getattr(product, "product_type_key", ""))})
