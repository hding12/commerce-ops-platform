"""把组合根提供的受控缩略图转换为统一 AI 输入。"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

from commerce_ops.application.ai import AiRunMedia
from commerce_ops.application.contracts.errors import InvalidArgumentError

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
MAX_IMAGES = 4


def build_name_suggestion_media(items: Iterable[object]) -> tuple[AiRunMedia, ...]:
    """仅接受组合层已经读取的 bytes 缩略图；不接受路径、URL 或客户端文件名。"""
    values = tuple(items)
    if not values or len(values) > MAX_IMAGES:
        raise InvalidArgumentError("one to four controlled thumbnails are required", details={"field": "media", "reason": "invalid_count"})
    result: list[AiRunMedia] = []
    for index, item in enumerate(values):
        if not isinstance(item, dict):
            raise InvalidArgumentError("thumbnail input is invalid", details={"field": "media", "reason": "invalid_type"})
        content = item.get("content")
        mime_type = item.get("mime_type")
        sha256 = item.get("sha256")
        if not isinstance(content, bytes) or not isinstance(mime_type, str) or not isinstance(sha256, str):
            raise InvalidArgumentError("thumbnail input is invalid", details={"field": "media", "reason": "invalid_type"})
        digest = hashlib.sha256(content).hexdigest()
        if _SHA256.fullmatch(sha256) is None or sha256 != digest:
            raise InvalidArgumentError("thumbnail hash is invalid", details={"field": "media", "reason": "hash_mismatch"})
        result.append(AiRunMedia(media_id=f"selected-{index + 1}", mime_type=mime_type, sha256=sha256, content=content))
    return tuple(result)
