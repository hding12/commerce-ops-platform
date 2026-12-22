"""在已认证的 MCP ClientSession 内传输图片，不管理登录凭证。"""
import base64
from hashlib import sha256
from pathlib import Path


async def _call(session, tool, **args):
    result = await session.call_tool(tool, args)
    if result.isError or not isinstance(result.structuredContent, dict):
        raise RuntimeError(f"{tool} 未成功，请检查授权、文件及服务器限制")
    return result.structuredContent


async def stage(session, path):
    """返回 gallery_upload 或 intake_create 的一项 images 参数。"""
    path = Path(path)
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
            ".png": "image/png"}[path.suffix.lower()]
    with path.open("rb") as stream:
        raw = stream.read(20 * 1024**2 + 1)
    if not 0 < len(raw) <= 20 * 1024**2:
        raise ValueError("单图须非空且不超过 20 MiB")
    digest = sha256(raw).hexdigest()
    offset = 0
    while offset < len(raw):
        block = raw[offset:offset+18432]
        data = await _call(session, "image_stage", digest=digest, total=len(raw), offset=offset,
                           data=base64.b64encode(block).decode("ascii"))
        if not offset + len(block) <= data["next_offset"] <= len(raw):
            raise ValueError("分块进度异常")
        offset = data["next_offset"]
    if not data["complete"]:
        raise ValueError("文件未完整接收")
    return dict(sha256=digest, mime=mime)


async def download(session, destination, *, product_key=None, digest=None, session_id=None, media_id=None):
    """完整校验后新建目标文件，拒绝覆盖。商品和入库素材二选一。"""
    if product_key and digest and not (session_id or media_id):
        tool, args = "image_original", dict(product_key=product_key, digest=digest)
    elif session_id and media_id and not (product_key or digest):
        tool, args = "intake_image", dict(session_id=session_id, media_id=media_id)
    else:
        raise ValueError("指定商品和摘要，或入库会话和素材 ID")
    raw = bytearray()
    while True:
        part = await _call(session, tool, **args, offset=len(raw))
        digest = digest or part["sha256"]
        if part["sha256"] != digest or part["offset"] != len(raw):
            raise ValueError("文件已变化")
        chunk = base64.b64decode(part["data"], validate=True)
        if not chunk or len(raw)+len(chunk) > 20 * 1024**2:
            raise ValueError("文件长度异常")
        raw.extend(chunk)
        if part["next_offset"] is None:
            break
        if part["next_offset"] != len(raw):
            raise ValueError("分块进度异常")
    if len(raw) != part["total"] or sha256(raw).hexdigest() != digest:
        raise ValueError("原图校验失败")
    with Path(destination).open("xb") as stream:
        stream.write(raw)
    return digest
