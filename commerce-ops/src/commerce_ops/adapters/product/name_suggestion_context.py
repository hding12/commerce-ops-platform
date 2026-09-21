"""将当前审核稿 / 商品图库的受控图片投影为命名建议输入。"""
from __future__ import annotations

import hashlib
import io
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, NotFoundError
from commerce_ops.application.product.name_suggestions import NameSuggestionRequest
from .name_suggestion_input import build_name_suggestion_media


def _invalid(field, reason):
    return InvalidArgumentError("invalid name suggestion input", details={"field":field,"reason":reason})


def _text(value):
    return getattr(value, "value", value) if value is not None else ""


def _thumbnail(content):
    from PIL import Image, ImageOps, UnidentifiedImageError
    if not isinstance(content, bytes) or not content or len(content) > 25 * 1024 * 1024:
        raise _invalid("media", "invalid_image")
    try:
        with Image.open(io.BytesIO(content)) as original:
            if original.format not in {"JPEG", "PNG", "WEBP"} or original.width * original.height > 40_000_000:
                raise _invalid("media", "invalid_image")
            image = ImageOps.exif_transpose(original)
            image.thumbnail((1024, 1024))
            image = image.convert("RGB")
            output = io.BytesIO(); image.save(output, format="JPEG", quality=85)
            data = output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise _invalid("media", "invalid_image") from exc
    return {"content":data,"mime_type":"image/jpeg","sha256":hashlib.sha256(data).hexdigest()}


class NameSuggestionContextAdapter:
    def __init__(self, *, sessions, session_media, products, metadata, gallery, blobs):
        self.sessions, self.session_media = sessions, session_media
        self.products, self.metadata = products, metadata
        self.gallery, self.blobs = gallery, blobs

    def _context(self, product, kind, style_id, *, intake):
        styles = product.styles
        target = next((style for style in styles if style.style_id == style_id), None)
        if kind == "variant" and target is None or style_id is not None and target is None:
            raise _invalid("style_id", "not_owned")
        if kind == "style":
            names = tuple(style.name_es if intake else _text(style.name) for style in styles)
        else:
            names = tuple(variant.review_name if intake else _text(getattr(variant,"name",None)) or " · ".join(filter(None,(variant.dimensions.color,variant.dimensions.size))) for variant in target.variants)
        return names, {"product_type":product.product_type_key,
            "product_name":product.name_es if intake else _text(product.name),
            "style_name":(target.name_es if intake else _text(target.name)) if target else "",
            "existing_names":list(names)}

    def load_intake(self, session_id, *, kind, style_id, media_ids, media_sha256, expected_version):
        if media_sha256 or not 1 <= len(media_ids) <= 4 or len(set(media_ids)) != len(media_ids):
            raise _invalid("media_ids", "invalid_count")
        session = self.sessions.get(session_id)
        if session is None:
            raise NotFoundError("intake session was not found", details={"reason":"not_found"})
        if session.version != expected_version:
            raise ConflictError("intake session changed", details={"reason":"version_conflict"})
        if session.proposal is None:
            raise _invalid("session", "not_reviewable")
        names, context = self._context(session.proposal,kind,style_id,intake=True)
        allowed = {item.media_id for item in self.session_media.list_assets(session_id=session_id)}
        if not set(media_ids) <= allowed:
            raise _invalid("media_ids", "not_owned")
        media = []
        for identity in media_ids:
            value = self.session_media.read(session_id=session_id, media_id=identity)
            if value is None:
                raise _invalid("media_ids", "not_found")
            media.append(_thumbnail(value.content))
        return NameSuggestionRequest(kind=kind,media=build_name_suggestion_media(media),existing_names=names,context=context)

    def load_product(self, product_key, *, kind, style_id, media_sha256, expected_revision_id):
        if not 1 <= len(media_sha256) <= 4 or len(set(media_sha256)) != len(media_sha256):
            raise _invalid("media_sha256", "invalid_count")
        latest = self.metadata.latest(product_key)
        if latest is None:
            raise NotFoundError("product was not found", details={"reason":"not_found"})
        if latest.revision_id != expected_revision_id:
            raise ConflictError("product changed", details={"reason":"revision_conflict"})
        product = self.products.get(product_key, latest.revision_id)
        if product is None:
            raise NotFoundError("product revision was not found", details={"reason":"not_found"})
        names, context = self._context(product,kind,style_id,intake=False)
        # 图库中尚未绑定到变体的新上传图片也可推荐，但不能跨商品读取 blob。
        if any(self.gallery.get(product_key, digest) is None for digest in media_sha256):
            raise _invalid("media_sha256", "not_owned")
        media = build_name_suggestion_media(_thumbnail(self.blobs.get(digest)) for digest in media_sha256)
        return NameSuggestionRequest(kind=kind,media=media,existing_names=names,context=context)
