"""Intake AI 输入 Adapter（S3-04C3；product-ingest v1 manifest 适配）。

实现 ``application.intake.workflow_generation.IntakeAiInputPort``：把一个持久
``IntakeSession`` 的待入库内容（自然语言 + 已暂存媒体）派生为一次生成 Job 的
受控 ``IntakeAiInput``（JSON-safe context + ``AiRunMedia`` bytes-only），供
``StartGenerationService`` 恰一次调用（plans/2026-09-06-v2-s3-04-web-intake.md §4
``infrastructure.intake``；S3-04B4 固定顺序第 3 步）。

依赖显式注入两个**既有冻结 Port**，本模块不做任何文件系统 / 目录访问：

- ``IntakeSessionRepository``（``application.intake.contracts``）：按
  ``session_id`` 只读取该 Session（缺失稳定 ``NotFoundError``）。
- ``IntakeTemporaryStorage``（``application.intake.apply``）：``read_media`` 读取
  一条已暂存媒体 bytes（不存在返回 None；实现负责跨 Session 路径边界）。

媒体来源边界：

- 本模块**绝不**读取任意路径：manifest 里的 ``original_path`` /
  ``staging_relative_path`` 只是按 v1 合同校验的相对元数据，从不用于定位或读取
  文件；媒体 bytes 只经 ``storage.read_media(session_id, media_id)`` 受控取得
  （``media_id`` 为唯一读取键，且已是严格 v1 校验过的不透明 token）。
- 不遍历目录、不缓存/猜测文件内容；manifest 声明的媒体**全部**加载（逐条
  ``read_media`` 恰一次，缺一即 fail-closed），不静默跳过任何条目。
- 纯文本 Session（manifest 无媒体）不读取媒体：零 ``read_media`` 调用。

manifest 严格解析（``session.input_manifest_json``，UTF-8 bytes → strict JSON
object）：拒绝任意层级重复键、binary float（含 ``1e999`` 溢出形态）与
NaN/Infinity/-Infinity；顶层键集合 / ``manifest_kind`` / ``schema_version`` /
``media[]`` 条目字段集合必须与 product-ingest intake v1 权威合同**精确**一致
（缺失/多余/漂移一律拒绝）；拒绝重复 ``media_id``、非法 hash / MIME / 尺寸 /
路径字段。解析失败统一稳定 ``InvalidStateError``（reason
``intake_manifest_corrupt``），不回显文档内容。

媒体读取 fail-closed：``read_media`` 返回 None（缺失）/ 非 bytes / 空 bytes /
实际内容 SHA-256 与 manifest ``normalized_sha256`` 不符 → 稳定
``InvalidStateError``（reason 分别为 ``intake_media_missing`` /
``intake_media_invalid`` / ``intake_media_hash_mismatch``）；``read_media`` 抛
未知异常 → 包装为稳定 ``CommerceOpsError``（code ``internal_error``，reason
``storage_failure``），不透传 repr / 正文 / 路径；已冻结的 ``CommerceOpsError``
原样透传。

``IntakeAiInput.context`` 只含 ``input_text``（Session 原始自然语言，存在时）与
按 manifest 顺序的脱敏媒体元数据列表 ``media``（每项恰含 ``media_id`` /
``mime_type`` / ``sha256`` / ``width`` / ``height`` 五键，宽度/高度为整数）。不含
manifest 原文、``original_path`` / ``staging_relative_path``、``raw_sha256``、
``index``、去重/warning 记录、原始文件 bytes 或任何 secret；``repr`` 与所有错误
恒脱敏（不回显正文 / bytes / 路径 / media_id / session_id）。本模块只使用 Python
标准库 + 已冻结 ``application.intake`` / ``application.ai`` public API +
``product_ingest.contracts`` 常量，不实现 AI、SQLite 或组合根。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from product_ingest.contracts import (
    ALLOWED_MIMES,
    MANIFEST_KIND,
    MANIFEST_SCHEMA_VERSION,
)

from commerce_ops.application.ai.contracts import AiRunMedia, MAX_MEDIA_COUNT, ProviderTransportError
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.intake.apply import IntakeTemporaryStorage
from commerce_ops.application.intake.contracts import IntakeSession, IntakeSessionRepository
from commerce_ops.application.intake.workflow_generation import IntakeAiInput
from commerce_ops.infrastructure.ai.openai_compatible import prepare_vision_media

__all__ = ["IntakeAiInputAdapter"]

# 稳定 reason（本模块冻结；追加须 Codex 审核；错误不回显输入/路径/正文）。
#: Session 缺失（与 workflow_generation 同一 reason 值）。
REASON_SESSION_NOT_FOUND = "session_not_found"
#: 注入依赖不满足 Port 合同。
REASON_DEPENDENCY_INVALID = "dependency_invalid"
#: load 入参 session_id 类型非法。
REASON_SESSION_ID_INVALID = "session_id_invalid"
#: manifest 违反 strict JSON / product-ingest v1 合同。
REASON_MANIFEST_CORRUPT = "intake_manifest_corrupt"
#: manifest 引用的媒体在临时存储缺失（read_media 返回 None）。
REASON_MEDIA_MISSING = "intake_media_missing"
#: read_media 返回非 bytes / 空 bytes。
REASON_MEDIA_INVALID = "intake_media_invalid"
#: 读回内容与 manifest normalized_sha256 不符。
REASON_MEDIA_HASH_MISMATCH = "intake_media_hash_mismatch"
#: read_media 抛未知异常（不透传）。
REASON_STORAGE_FAILURE = "storage_failure"
#: 超限媒体无法安全压缩为 AI 输入副本。
REASON_MEDIA_COMPRESSION_FAILURE = "intake_media_compression_failed"

#: product-ingest intake v1 canonical manifest 顶层精确键集合。
_MANIFEST_TOP_KEYS = frozenset({
    "schema_version",
    "manifest_kind",
    "media",
    "exact_duplicates",
    "near_duplicates",
})
#: ``ControlledMediaEntry`` v1 精确字段集合（按权威字段集整体校验防漂移；本模块
#: 只消费 media_id / detected_mime / normalized_sha256 / width / height）。
_MEDIA_ENTRY_KEYS = frozenset({
    "index",
    "media_id",
    "original_path",
    "staging_relative_path",
    "detected_mime",
    "width",
    "height",
    "raw_sha256",
    "normalized_sha256",
})
#: 不透明 token（与 ``application.ai.contracts`` 同形；长度上限另行检查）。
_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
#: ``media_id`` 长度上限（application.ai MAX_MEDIA_ID_CHARS）。
_MEDIA_ID_MAX_CHARS = 128
#: 64 位小写十六进制哈希。
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
#: staging 媒体文件所在目录（product-ingest 权威布局）。
_MEDIA_DIR = "media"
#: 拒绝 Windows 盘符绝对形路径（同 product-ingest 客户端路径门禁）。
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class _StrictJsonError(Exception):
    """strict JSON 违约内部哨兵（统一映射 intake_manifest_corrupt）。"""


def _reject_constant_literal(constant: str) -> Any:
    """NaN / Infinity / -Infinity 一律拒绝。"""
    raise _StrictJsonError()


def _reject_binary_float(token: str) -> Any:
    """任何 binary float 字面量（含 1e999 溢出形态）一律拒绝。"""
    raise _StrictJsonError()


def _unique_object_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """任意层级重复键拒绝（JSONDecoder object_pairs_hook）。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError()
        result[key] = value
    return result


def _corrupt_manifest() -> InvalidStateError:
    """稳定脱敏 manifest 违约错误（统一 reason；不回显文档内容）。"""
    return InvalidStateError(
        "the intake session manifest violates the strict product-ingest intake manifest contract",
        details={"reason": REASON_MANIFEST_CORRUPT},
    )


def _decode_strict_object(raw: bytes) -> dict[str, Any]:
    """严格解码 manifest bytes → 顶层 object。

    拒绝：非 UTF-8、空、非法 JSON、顶层非 object、任意层级重复键、binary float
    （含 ``1e999`` 溢出）、NaN/Infinity/-Infinity。全部统一
    ``intake_manifest_corrupt``，错误不回显文档内容。
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _corrupt_manifest() from None
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_object_hook,
            parse_constant=_reject_constant_literal,
            parse_float=_reject_binary_float,
        )
    except (_StrictJsonError, json.JSONDecodeError, RecursionError, ValueError):
        raise _corrupt_manifest() from None
    if not isinstance(parsed, dict):
        raise _corrupt_manifest()
    return parsed


@dataclass(frozen=True, slots=True)
class _ManifestMedia:
    """按 manifest 顺序单条受控媒体的受控字段（不含任何路径语义）。"""

    media_id: str
    mime_type: str
    sha256: str
    width: int
    height: int


def _is_safe_single_component(value: str) -> bool:
    """单段安全相对名：非空、无路径分隔符/控制字符/点段/盘符前缀。"""
    if not value or value in (".", ".."):
        return False
    if "/" in value or "\\" in value or "\x00" in value:
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return False
    return _WINDOWS_DRIVE_RE.match(value) is None


def _validate_media_entry(entry: object, seen: set[str]) -> _ManifestMedia:
    """按 product-ingest v1 权威合同校验一条 media entry（详见模块 docstring）。"""
    if not isinstance(entry, dict) or set(entry.keys()) != _MEDIA_ENTRY_KEYS:
        raise _corrupt_manifest()
    index = entry["index"]
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise _corrupt_manifest()
    media_id = entry["media_id"]
    if not isinstance(media_id, str) or len(media_id) > _MEDIA_ID_MAX_CHARS \
            or _OPAQUE_TOKEN_RE.fullmatch(media_id) is None:
        raise _corrupt_manifest()
    if media_id in seen:
        raise _corrupt_manifest()
    seen.add(media_id)
    original = entry["original_path"]
    if not isinstance(original, str) or not _is_safe_single_component(original):
        raise _corrupt_manifest()
    detected_mime = entry["detected_mime"]
    if not isinstance(detected_mime, str) or detected_mime not in ALLOWED_MIMES:
        raise _corrupt_manifest()
    for key in ("width", "height"):
        value = entry[key]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise _corrupt_manifest()
    for key in ("raw_sha256", "normalized_sha256"):
        sha = entry[key]
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise _corrupt_manifest()
    rel = entry["staging_relative_path"]
    if not isinstance(rel, str):
        raise _corrupt_manifest()
    parts = rel.split("/")
    basename = parts[1] if len(parts) == 2 else ""
    if parts[0] != _MEDIA_DIR or not _is_safe_single_component(basename):
        raise _corrupt_manifest()
    return _ManifestMedia(
        media_id=media_id,
        mime_type=detected_mime,
        sha256=entry["normalized_sha256"],
        width=entry["width"],
        height=entry["height"],
    )


def _extract_controlled_media(document: dict[str, Any]) -> tuple[_ManifestMedia, ...]:
    """校验 product-ingest v1 顶层合同并返回按 manifest 顺序的受控媒体。

    顶层：键集合精确 5 个、``manifest_kind == MANIFEST_KIND``、
    ``schema_version`` 为与 ``MANIFEST_SCHEMA_VERSION`` 相等的整数（拒绝 bool /
    字符串 / float——float 已在 strict 解码层拒绝）、``media`` /
    ``exact_duplicates`` / ``near_duplicates`` 均为 list。任何违约统一
    ``intake_manifest_corrupt``；不做重序列化/改写 manifest bytes。
    """
    if set(document.keys()) != _MANIFEST_TOP_KEYS:
        raise _corrupt_manifest()
    if document.get("manifest_kind") != MANIFEST_KIND:
        raise _corrupt_manifest()
    schema_version = document.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) \
            or schema_version != MANIFEST_SCHEMA_VERSION:
        raise _corrupt_manifest()
    for field in ("media", "exact_duplicates", "near_duplicates"):
        if not isinstance(document.get(field), list):
            raise _corrupt_manifest()
    seen: set[str] = set()
    return tuple(
        _validate_media_entry(entry, seen) for entry in document["media"]
    )


@dataclass(frozen=True, slots=True)
class _LoadedMedia:
    """一条受控媒体的完整加载结果：AiRunMedia + 脱敏元数据（顺序一致）。"""

    media: AiRunMedia
    metadata: dict[str, object]


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


class IntakeAiInputAdapter:
    """``IntakeAiInputPort`` 的基础设施实现（S3-04C3）。

    构造期显式注入 ``IntakeSessionRepository``（读 Session）与
    ``IntakeTemporaryStorage``（读受控媒体 bytes）；两者都以既有冻结 Protocol 做
    运行时校验。``load(session_id)`` 只读取该 Session 与其 manifest 声明的媒体，
    绝不遍历目录、绝不接受或解析浏览器路径。``repr`` 恒 ``<redacted>``。
    """

    __slots__ = ("_sessions", "_storage")

    def __init__(
        self,
        *,
        sessions: object,
        storage: object,
    ) -> None:
        if not isinstance(sessions, IntakeSessionRepository):
            raise InvalidArgumentError(
                "the adapter requires a sessions repository dependency",
                details={"field": "sessions", "reason": REASON_DEPENDENCY_INVALID},
            )
        if not isinstance(storage, IntakeTemporaryStorage):
            raise InvalidArgumentError(
                "the adapter requires a temporary storage dependency",
                details={"field": "storage", "reason": REASON_DEPENDENCY_INVALID},
            )
        self._sessions = sessions
        self._storage = storage

    # ------------------------------------------------------------ Port

    def load(self, *, session_id: str) -> IntakeAiInput:
        """按 ``session_id`` 派生受控输入（非法内容 fail-closed）。

        1. 只读该 Session（缺失稳定 ``NotFoundError``；不遍历任何目录）。
        2. strict 解析 ``session.input_manifest_json`` 并校验 product-ingest v1
           合同 → 按 manifest 顺序的受控媒体清单。
        3. 逐条经 ``storage.read_media(session_id, media_id)`` **恰一次**读取，
           缺失/非 bytes/实际 SHA 不符 fail-closed。
        4. 构造 ``IntakeAiInput``：context 只含 ``input_text``（存在时）与按顺序
           的脱敏媒体元数据；媒体全部加载、不静默跳过。
        """
        if not isinstance(session_id, str) or not session_id:
            raise InvalidArgumentError(
                "load requires a non-empty session_id",
                details={"field": "session_id", "reason": REASON_SESSION_ID_INVALID},
            )
        session = self._sessions.get(session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": REASON_SESSION_NOT_FOUND},
            )
        # Repository 合同保证返回 IntakeSession（或 None）；本模块只消费
        # session_id / input_manifest_json / input_text 三个字段，不触碰其余内容。
        document = _decode_strict_object(session.input_manifest_json)
        descriptors = _extract_controlled_media(document)
        media_items, metadata = self._load_all(session, descriptors)
        context: dict[str, object] = {}
        if session.input_text is not None:
            context["input_text"] = session.input_text
        if media_items:
            context["media"] = metadata
        return IntakeAiInput(context=context, media=media_items)

    # ------------------------------------------------------------ 内部

    def _load_all(
        self,
        session: IntakeSession,
        descriptors: tuple[_ManifestMedia, ...],
    ) -> tuple[tuple[AiRunMedia, ...], tuple[dict[str, object], ...]]:
        """按 manifest 顺序逐条加载（一条失败即整体 fail-closed，无部分结果）。

        每条媒体只调用 ``storage.read_media`` 一次；metadata 与 media 顺序一致。
        """
        media_items: list[AiRunMedia] = []
        metadata: list[dict[str, object]] = []
        if len(descriptors) > MAX_MEDIA_COUNT:
            raise InvalidArgumentError(
                "too many media items",
                details={"field": "media", "reason": "too_many"},
            )
        for descriptor in descriptors:
            loaded = self._load_one(session, descriptor)
            media_items.append(loaded.media)
            metadata.append(loaded.metadata)
        return tuple(media_items), tuple(metadata)

    def _load_one(self, session: IntakeSession, descriptor: _ManifestMedia) -> _LoadedMedia:
        """读取并校验一条受控媒体（fail-closed，稳定脱敏错误）。"""
        try:
            content = self._storage.read_media(session.session_id, descriptor.media_id)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise CommerceOpsError(
                "intake media storage operation failed",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": REASON_STORAGE_FAILURE},
            ) from exc
        if content is None:
            raise InvalidStateError(
                "a media referenced by the intake session manifest is missing",
                details={"reason": REASON_MEDIA_MISSING},
            )
        if not isinstance(content, bytes) or not content:
            raise InvalidStateError(
                "the intake media storage returned invalid media content",
                details={"reason": REASON_MEDIA_INVALID},
            )
        computed = hashlib.sha256(content).hexdigest()
        if computed != descriptor.sha256:
            raise InvalidStateError(
                "staged media content does not match its manifest sha256",
                details={"reason": REASON_MEDIA_HASH_MISMATCH},
            )
        media = AiRunMedia(
            media_id=descriptor.media_id,
            mime_type=descriptor.mime_type,
            sha256=descriptor.sha256,
            content=content,
        )
        try:
            media = prepare_vision_media(media)
        except ProviderTransportError as exc:
            raise InvalidStateError(
                "图片无法安全压缩，请重新导出或更换该图片后重试",
                details={"reason": REASON_MEDIA_COMPRESSION_FAILURE},
            ) from exc
        return _LoadedMedia(
            media=media,
            metadata={
                "media_id": descriptor.media_id,
                "mime_type": descriptor.mime_type,
                "sha256": descriptor.sha256,
                "width": descriptor.width,
                "height": descriptor.height,
            },
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)
