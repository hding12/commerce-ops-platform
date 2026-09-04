"""product_v1 非破坏迁移：源复核与安全媒体读取（S2-04C1）。

``read_product_payload`` 对调用方显式提供的旧 products 源根 + 指定 READY
``SourceProductSnapshot`` 做**只读**、fd 锚定的内存 payload 读取：

- **目标无关**：签名只有源根（没有 target 参数）；完全不 stat/open/list/read
  任何目标数据根或其祖先/后代。
- **读取前/后复核**：读取前先在固定商品目录 fd 上重新盘点并与 expected snapshot
  精确比较（product.json 原字节 + 每个媒体的相对路径/大小/SHA-256）；随后逐文件
  从文件系统根 fd 逐级 openat（源根 → 商品目录 → media 子目录，O_NOFOLLOW +
  open 后 fstat，绝不按绝对路径重开）读取并核对 exact size+sha256；读取后再次
  盘点并精确比较。任何漂移（product.json/媒体内容变化、条目新增/删除/重命名、
  目录/普通文件/symlink/特殊文件类型变化、竞态替换）都以稳定安全错误
  fail-closed——公开 details 只含受控 field/reason，**绝不携带源路径、文件名、
  正文、哈希对应内容或异常 repr**。
- 媒体正文只保存在**内存**的不可变 payload（``SourceProductPayload`` /
  ``MediaFilePayload``），不进入 repr / 公开 JSON / 错误 / 日志；content 哈希与
  大小一律由字节计算，不接受调用方覆盖；调用方可变容器无法反向修改 DTO。
- 零写入、零环境变量、零 SQLite/网络/shell/渠道调用。
- 本模块不在 product_v1 子包 ``__init__`` 导出；调用方经子模块路径导入。
  媒体 Blob 写入（content-addressed）与 Product Apply 属于后续任务。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import ClassVar, Final

from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError

from . import source_inventory
from .contracts import (
    SCHEMA_VERSION,
    ProductMigrationStatus,
    SourceMediaEntry,
    SourceProductSnapshot,
    REASON_INVALID_TYPE,
    canonical_json_bytes,
    is_safe_legacy_key,
    parse_product_json_document,
)

_READ_CHUNK: Final[int] = 1 << 16

#: 源复核/读取漂移的稳定 reason token（冻结；新增须 Codex 审核）。
REASON_PRODUCT_MISSING: Final[str] = "product_missing"
REASON_PRODUCT_NOT_READY: Final[str] = "product_not_ready"
REASON_PRODUCT_JSON_CHANGED: Final[str] = "product_json_changed"
REASON_PRODUCT_JSON_UNREADABLE: Final[str] = "product_json_unreadable"
REASON_MEDIA_ADDED: Final[str] = "media_entry_added"
REASON_MEDIA_REMOVED: Final[str] = "media_entry_removed"
REASON_MEDIA_CHANGED: Final[str] = "media_entry_changed"
REASON_MEDIA_UNREADABLE: Final[str] = "media_unreadable"


def _raise_drift(*, field: str, reason: str) -> None:
    """读取复核漂移的稳定 fail-closed 错误（公开结构只含受控 field/reason）。"""
    raise InvalidStateError(
        "source product no longer matches recorded snapshot",
        details={"field": field, "reason": reason},
    )


# ── 不可变内存 payload DTO ─────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MediaFilePayload:
    """单个媒体文件的不可变内存负载（S2-04C1）。

    - ``relative_path``：product 目录相对 POSIX 路径（严格位于 ``media/`` 内；
      复用 ``SourceMediaEntry`` 词法规则校验）。
    - ``content``：媒体原始字节（bytes；bytearray/memoryview 等可变视图拒绝）。
    - ``sha256`` / ``size``：由 ``content`` 确定性计算的只读属性（不接受调用方
      覆盖，杜绝「声明哈希与实际内容不一致」）。
    """

    relative_path: str
    content: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes):
            raise TypeError("content must be bytes")
        # 复用 SourceMediaEntry 的相对路径/哈希/大小形态校验（值由 content 计算）。
        SourceMediaEntry(
            relative_path=self.relative_path,
            sha256=hashlib.sha256(self.content).hexdigest(),
            size=len(self.content),
        )

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    @property
    def size(self) -> int:
        return len(self.content)

    def __repr__(self) -> str:
        # 公开 repr 绝不携带媒体正文。
        return (
            f"MediaFilePayload(relative_path={self.relative_path!r}, "
            f"sha256={self.sha256!r}, size={self.size})"
        )

    def to_jsonable(self) -> dict[str, object]:
        return {"relative_path": self.relative_path, "sha256": self.sha256, "size": self.size}


@dataclass(frozen=True, slots=True)
class SourceProductPayload:
    """单个 READY 商品的只读内存 payload（S2-04C1 冻结；不可变）。

    - ``product_key``：safe legacy key（与源商品目录名一致）。
    - ``product_json``：product.json **原样原始字节**（严格 JSON object；读取
      与磁盘逐位核对后返回）。
    - ``media``：按 ``relative_path`` 严格升序且无重复的 ``MediaFilePayload``。
    - ``product_json_sha256`` / ``source_sha256``：由字节确定性计算的只读属性；
      ``source_sha256`` 与 ``SourceProductSnapshot.source_sha256`` 行格式一致
      （源树未漂移时两者相等）。
    - 公开序列化与 ``SourceProductSnapshot`` 同构：只含哈希/相对路径/大小，
      **绝不嵌入 product.json 或媒体正文**；``repr``/``str`` 也排除正文。
    """

    schema_version: ClassVar[int] = SCHEMA_VERSION
    product_key: str
    product_json: bytes
    media: tuple[MediaFilePayload, ...]

    def __post_init__(self) -> None:
        if not is_safe_legacy_key(self.product_key):
            raise InvalidArgumentError(
                "product_key must be a safe legacy key",
                details={"field": "product_key", "reason": "unsafe_legacy_key"},
            )
        if not isinstance(self.product_json, bytes):
            raise TypeError("product_json must be bytes")
        parsed, code = parse_product_json_document(self.product_json)
        if parsed is None or code is not None:
            reason = code.value if code is not None else REASON_INVALID_TYPE
            raise InvalidArgumentError(
                "product_json must be a strict JSON object document",
                details={"field": "product_json", "reason": reason},
            )
        if not isinstance(self.media, tuple):
            object.__setattr__(self, "media", tuple(self.media))
        if not all(isinstance(entry, MediaFilePayload) for entry in self.media):
            raise TypeError("media must contain MediaFilePayload instances")
        previous: str | None = None
        for entry in self.media:
            if previous is not None and entry.relative_path <= previous:
                raise InvalidArgumentError(
                    "media must be strictly sorted by relative_path without duplicates",
                    details={"field": "media", "reason": "not_sorted_unique"},
                )
            previous = entry.relative_path

    @property
    def product_json_sha256(self) -> str:
        return hashlib.sha256(self.product_json).hexdigest()

    @property
    def source_sha256(self) -> str:
        """稳定源指纹：product.json 行 + 按 relative_path 升序的媒体行（与
        ``SourceProductSnapshot.source_sha256`` 行格式一致）。"""
        rows: list[tuple[str, int, str]] = [
            ("product.json", len(self.product_json), self.product_json_sha256)
        ]
        rows.extend(
            (entry.relative_path, entry.size, entry.sha256) for entry in self.media
        )
        lines = [f"{rel}\t{size}\t{sha}" for rel, size, sha in rows]
        canonical = ("\n".join(lines) + "\n").encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def __repr__(self) -> str:
        # 公开 repr 绝不携带 product.json / 媒体正文。
        return (
            f"SourceProductPayload(product_key={self.product_key!r}, "
            f"product_json_sha256={self.product_json_sha256!r}, "
            f"media_entries={len(self.media)})"
        )

    def to_jsonable(self) -> dict[str, object]:
        """公开结构：只含哈希/路径/大小，**不嵌入任何正文**。"""
        return {
            "schema_version": self.schema_version,
            "product_key": self.product_key,
            "product_json_sha256": self.product_json_sha256,
            "source_sha256": self.source_sha256,
            "media": [entry.to_jsonable() for entry in self.media],
        }

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())


# ── 复核与逐文件读取（全部经 source_inventory 的 fd 锚定原语） ─────────


def _verify_current_matches_expected(
    product_fd: int, expected: SourceProductSnapshot
) -> None:
    """重新盘点当前商品并与 expected 精确比较；任何漂移 fail-closed。

    当前盘点不是 READY（缺 product.json/坏 JSON/media symlink/特殊文件/读取失败等
    全部表现为 blocked）→ ``product_not_ready``；随后按确定性顺序比较
    product.json 原字节与按 relative_path 升序的媒体集合（新增/删除/内容或大小
    变化逐类以稳定 reason 拒绝）。
    """
    report = source_inventory._inventory_product(product_fd, expected.product_key)
    if report is None or report.status is not ProductMigrationStatus.READY:
        _raise_drift(field="product", reason=REASON_PRODUCT_NOT_READY)
    current = report.snapshot
    if current is None or current.product_key != expected.product_key:
        _raise_drift(field="product", reason=REASON_PRODUCT_NOT_READY)
    if current.product_json != expected.product_json:
        _raise_drift(field="product_json", reason=REASON_PRODUCT_JSON_CHANGED)
    expected_media = expected.media_entries
    current_media = current.media_entries
    i = 0
    j = 0
    while i < len(expected_media) and j < len(current_media):
        exp = expected_media[i]
        cur = current_media[j]
        if exp.relative_path == cur.relative_path:
            if exp.sha256 != cur.sha256 or exp.size != cur.size:
                _raise_drift(field="media", reason=REASON_MEDIA_CHANGED)
            i += 1
            j += 1
        elif exp.relative_path < cur.relative_path:
            _raise_drift(field="media", reason=REASON_MEDIA_REMOVED)
        else:
            _raise_drift(field="media", reason=REASON_MEDIA_ADDED)
    if i < len(expected_media):
        _raise_drift(field="media", reason=REASON_MEDIA_REMOVED)
    if j < len(current_media):
        _raise_drift(field="media", reason=REASON_MEDIA_ADDED)


def _open_media_components(
    product_fd: int, components: list[str]
) -> tuple[str, int | None]:
    """从固定商品目录 fd 逐级 openat 下降到最终文件名（O_NOFOLLOW + fstat）。

    ``components`` 为媒体相对路径 ``media/...`` 的分段（首段固定 ``media``）。
    中间目录必须为真实目录；最终条目按 file flavor 打开。所有中间目录 fd 在
    返回/异常时全部恰好关闭一次；成功时返回的最终 fd 所有权交调用方。返回
    ``(kind, fd)``，kind 复用 ``source_inventory._RES_KIND_*`` 词表；fd 为 None
    时调用方无需关闭任何 fd。
    """
    parent: int = product_fd
    opened: list[int] = []
    try:
        for index, name in enumerate(components):
            kind, fd = source_inventory._resolve_child(parent, name)
            is_last = index == len(components) - 1
            if fd is None:
                return kind, None
            if is_last:
                return kind, fd
            if kind != source_inventory._RES_KIND_DIR:
                os.close(fd)
                return kind, None
            opened.append(fd)
            parent = fd
    finally:
        for fd in opened:
            os.close(fd)
    raise AssertionError("unreachable: media relative path has at least two components")


def _read_product_json_verified(
    product_fd: int, expected: SourceProductSnapshot
) -> bytes:
    """重新以 file flavor 打开 product.json 并逐位核对 expected 原字节。"""
    kind, fd = source_inventory._resolve_child(product_fd, "product.json")
    if kind != source_inventory._RES_KIND_FILE or fd is None:
        if fd is not None:  # 竞态：最终条目已被换为目录（带已打开 dir fd）→ 恰好关闭
            os.close(fd)
        # 缺失/被换为 symlink/目录/特殊文件等 → 统一 product_json_changed。
        _raise_drift(field="product_json", reason=REASON_PRODUCT_JSON_CHANGED)
    try:
        try:
            content = source_inventory._read_fd_fully(fd)
        except OSError:
            _raise_drift(field="product_json", reason=REASON_PRODUCT_JSON_UNREADABLE)
    finally:
        os.close(fd)
    if content != expected.product_json:
        _raise_drift(field="product_json", reason=REASON_PRODUCT_JSON_CHANGED)
    return content


def _read_media_file_verified(product_fd: int, entry: SourceMediaEntry) -> bytes:
    """按 relative_path 分段锚定打开媒体文件并核对 exact size+sha256。"""
    components = entry.relative_path.split("/")
    kind, fd = _open_media_components(product_fd, components)
    if kind != source_inventory._RES_KIND_FILE or fd is None:
        if fd is not None:  # 竞态：最终条目已被换为目录（带已打开 dir fd）→ 恰好关闭
            os.close(fd)
        if kind == source_inventory._RES_KIND_MISSING:
            _raise_drift(field="media", reason=REASON_MEDIA_REMOVED)
        if kind in (
            source_inventory._RES_KIND_ERROR,
            source_inventory._RES_KIND_DIR_ERROR,
        ):
            _raise_drift(field="media", reason=REASON_MEDIA_UNREADABLE)
        # symlink/特殊文件/目录替换 → 条目内容或类型已变化。
        _raise_drift(field="media", reason=REASON_MEDIA_CHANGED)
    try:
        try:
            content = source_inventory._read_fd_fully(fd)
        except OSError:
            _raise_drift(field="media", reason=REASON_MEDIA_UNREADABLE)
    finally:
        os.close(fd)
    if len(content) != entry.size or hashlib.sha256(content).hexdigest() != entry.sha256:
        _raise_drift(field="media", reason=REASON_MEDIA_CHANGED)
    return content


def _read_payload_from_product_fd(
    product_fd: int, expected: SourceProductSnapshot
) -> SourceProductPayload:
    """在已锚定的商品目录 fd 上执行读取前复核 → 逐文件读取 → 读取后复核。"""
    _verify_current_matches_expected(product_fd, expected)
    product_json = _read_product_json_verified(product_fd, expected)
    media = [
        MediaFilePayload(
            relative_path=entry.relative_path,
            content=_read_media_file_verified(product_fd, entry),
        )
        for entry in expected.media_entries
    ]
    _verify_current_matches_expected(product_fd, expected)
    return SourceProductPayload(
        product_key=expected.product_key,
        product_json=product_json,
        media=tuple(media),
    )


def read_product_payload(
    source_products_root: object, expected: SourceProductSnapshot
) -> SourceProductPayload:
    """读取指定 READY 快照的 product.json 与媒体字节为不可变内存 payload。

    - 只接受显式源根词法路径与 ``SourceProductSnapshot``（READY 报告产出）；
      完全不访问任何目标数据根。
    - 从文件系统根 fd 逐级 openat 锚定源根与商品目录（祖先/根/商品/media
      symlink 一律 fail-closed，O_NOFOLLOW + open 后 fstat，绝不按绝对路径
      重开）。
    - 读取前重扫商品并精确比较 expected；逐文件核对 exact size+sha256；读取后
      再次重扫比较。任何漂移以 ``InvalidStateError`` + 稳定 field/reason
      拒绝；根级问题沿用 S2-04A ``source_*`` reason 词表
      （``InvalidArgumentError``）。
    """
    if not isinstance(expected, SourceProductSnapshot):
        raise InvalidArgumentError(
            "expected must be a SourceProductSnapshot",
            details={"field": "expected", "reason": REASON_INVALID_TYPE},
        )
    source_inventory._require_platform_capabilities()
    cleaned = source_inventory._clean_source_root(source_products_root)
    status, root_fd = source_inventory._walk_open_root(cleaned)
    source_inventory._reject_unless_ok("source_products_root", status, root_fd)
    try:
        kind, product_fd = source_inventory._resolve_child(root_fd, expected.product_key)
        if kind != source_inventory._RES_KIND_DIR or product_fd is None:
            if product_fd is not None:
                os.close(product_fd)
            reason = (
                REASON_PRODUCT_MISSING
                if kind == source_inventory._RES_KIND_MISSING
                else REASON_PRODUCT_NOT_READY
            )
            _raise_drift(field="product", reason=reason)
        try:
            return _read_payload_from_product_fd(product_fd, expected)
        finally:
            os.close(product_fd)
    finally:
        os.close(root_fd)


__all__ = [
    "MediaFilePayload",
    "SourceProductPayload",
    "read_product_payload",
    "REASON_PRODUCT_MISSING",
    "REASON_PRODUCT_NOT_READY",
    "REASON_PRODUCT_JSON_CHANGED",
    "REASON_PRODUCT_JSON_UNREADABLE",
    "REASON_MEDIA_ADDED",
    "REASON_MEDIA_REMOVED",
    "REASON_MEDIA_CHANGED",
    "REASON_MEDIA_UNREADABLE",
]
