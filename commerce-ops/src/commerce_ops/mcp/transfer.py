"""有界的私有分块传输。只暂存客户端上传，原图读取始终经对应业务入口。"""
import base64
from hashlib import sha256
from threading import Lock, Timer
from time import monotonic
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from pydantic import Field

from .edit import Strict

Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
MAX_FILE = 20 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
TTL = 900


class File(Strict):
    sha256: Digest
    mime: Literal["image/jpeg", "image/png", "image/webp"]

    @property
    def name(self):
        return self.sha256[:20] + "." + self.mime.split("/")[1]


class Transfers:
    def __init__(self):
        self.entries = {}
        self.lock = Lock()

    def _expire(self):
        with self.lock:
            now = monotonic()
            self.entries = {k: v for k, v in self.entries.items() if v[1] > now}
            self.timer = None
            if self.entries:
                self._schedule()

    def _schedule(self):
        if getattr(self, "timer", None) is None:
            delay = max(0, min(v[1] for v in self.entries.values()) - monotonic())
            self.timer = Timer(delay, self._expire)
            self.timer.daemon = True
            self.timer.start()

    def put(self, actor, digest, offset, data, total):
        try:
            chunk = base64.b64decode(data, validate=True)
        except ValueError:
            raise ToolError("分块 Base64 无效") from None
        if not chunk or offset + len(chunk) > total or total > MAX_FILE:
            raise ToolError("分块长度无效")
        key = actor, digest
        with self.lock:
            entry = self.entries.get(key)
            now = monotonic()
            if entry and entry[1] <= now:
                del self.entries[key]
                entry = None
            if not entry:
                if offset or len(self.entries) >= 128 or sum(v[2] for v in self.entries.values()) + total > MAX_TOTAL:
                    raise ToolError("请从偏移 0 开始，或等待暂存空间释放")
                buf = bytearray()
            else:
                buf, _, size = entry
                if total != size:
                    raise ToolError("文件长度不一致")
            if offset == len(buf):
                buf.extend(chunk)
            elif buf[offset:offset+len(chunk)] != chunk:
                raise ToolError("分块顺序或内容不一致")
            done = len(buf) == total
            if done and sha256(buf).hexdigest() != digest:
                self.entries.pop(key, None)
                raise ToolError("文件摘要不符，请重新上传")
            self.entries[key] = buf, now + TTL, total
            self._schedule()
            return dict(next_offset=len(buf), complete=done, expires_in_seconds=TTL)

    def get(self, actor, digest):
        with self.lock:
            entry = self.entries.get((actor, digest))
            if not entry or entry[1] <= monotonic() or len(entry[0]) != entry[2]:
                raise ToolError("文件不完整或已过期，请重新分块上传")
            return bytes(entry[0])


def download(raw, offset, mime, digest=None):
    actual = sha256(raw).hexdigest()
    if (digest and actual != digest) or offset >= len(raw):
        raise ToolError("原图摘要或偏移无效")
    end = min(offset + 192 * 1024, len(raw))
    return dict(sha256=actual, mime=mime, total=len(raw), offset=offset,
                next_offset=end if end < len(raw) else None,
                data=base64.b64encode(raw[offset:end]).decode("ascii"))
