"""S3-04C3 Intake AI 输入 Adapter 测试（infrastructure/intake/ai_input.py）。

覆盖（任务合同 2026-09-06-v2-s3-04c3 验收标准；纯内存 fake，无 IO / 无数据根）：

- 纯文本 Session 零媒体读取，context 只含 ``input_text``（无文本时为空 context）；
- 图文 / 多图：按 manifest 顺序加载全部媒体，每条 ``read_media`` 恰一次，媒体
  bytes 与内容哈希、脱敏元数据（media_id/mime_type/sha256/width/height）自洽；
  直接消费 product-ingest ``ManifestDocument.to_json_bytes()`` 权威输出；
- manifest 严格解析负例：非 UTF-8 / 顶层非 object / 重复键 / binary float /
  NaN / Infinity / -Infinity / ``1e999`` 溢出 / 错误 manifest_kind / schema_version
  / 顶层键缺失·多余 / media 非 list / 条目字段缺·多 / media_id 重复·非法·超长 /
  非法 hash / 非法 MIME / 非法尺寸 / 非法路径字段；Session 存储层宽松（有限
  float 可入 IntakeSession）但 Adapter 仍从严拒绝的跨层用例；
- Session 缺失 → 稳定 ``NotFoundError``；只查询请求的 Session；
- 媒体缺失 / 非 bytes / 空 bytes / 实际 SHA 漂移 → fail-closed；未知存储异常脱敏
  为稳定 internal_error（不透传 repr / 正文）；已冻结 ``CommerceOpsError`` 原样
  透传；manifest 违约零存储读取；
- 构造期依赖注入校验；``repr`` / context / 错误不泄漏 manifest 原文、路径字段、
  原始文本、bytes 或 secret。

只使用 tmp / 内存替身，不触碰任何数据根 / 敏感路径。
"""

from __future__ import annotations

import hashlib
import io
import json
import random
from datetime import datetime, timezone

import pytest
from PIL import Image

from product_ingest.contracts import (
    MANIFEST_KIND,
    MANIFEST_SCHEMA_VERSION,
    ControlledMediaEntry,
)
from product_ingest.manifest import ManifestDocument

from commerce_ops.application.ai.contracts import (
    AiCapability,
    AiRunMedia,
    AiRunRequest,
    ProfileSnapshot,
    ProviderKind,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.workflow_generation import IntakeAiInput

from commerce_ops.infrastructure.intake.ai_input import (
    IntakeAiInputAdapter,
    REASON_MANIFEST_CORRUPT,
    REASON_MEDIA_HASH_MISMATCH,
    REASON_MEDIA_INVALID,
    REASON_MEDIA_MISSING,
    REASON_MEDIA_COMPRESSION_FAILURE,
    REASON_SESSION_NOT_FOUND,
    REASON_STORAGE_FAILURE,
)

UTC = timezone.utc
SID = "isn_1"
SID_OTHER = "isn_other"
T0 = datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def compact(value: object) -> str:
    """紧凑 JSON（保持字段书写顺序；仅用于构造/改造 v1 文档文本）。"""
    return json.dumps(value, sort_keys=False, separators=(",", ":"), ensure_ascii=False)


def media_bytes(tag: str = "x") -> bytes:
    return b"\x89PNG\r\n\x1a\n" + tag.encode("ascii") + b"\x00\x01body"


def entry(media_id: str = "m_a", blob: bytes | None = None, *,
          index: int = 0, mime: str = "image/png", width: int = 1200,
          height: int = 1600) -> dict[str, object]:
    content = blob if blob is not None else media_bytes("a")
    digest = sha256_hex(content)
    return {
        "index": index,
        "media_id": media_id,
        "original_path": f"0000-{media_id}.png",
        "staging_relative_path": f"media/{media_id}.png",
        "detected_mime": mime,
        "width": width,
        "height": height,
        "raw_sha256": digest,
        "normalized_sha256": digest,
    }


def media_doc(media: object = (), *, manifest_kind: object = MANIFEST_KIND,
              schema_version: object = MANIFEST_SCHEMA_VERSION,
              exact_duplicates: object = (),
              near_duplicates: object = ()) -> dict[str, object]:
    return {
        "schema_version": schema_version,
        "manifest_kind": manifest_kind,
        "media": media,
        "exact_duplicates": exact_duplicates,
        "near_duplicates": near_duplicates,
    }


def manifest_bytes(*, media: object = (), **overrides: object) -> bytes:
    return compact(media_doc(media, **overrides)).encode("utf-8")


# 手工 v1 文档 / 条目的确定性文本（紧凑、无排序），供严格负例做精确改写。
_DIGEST_A = sha256_hex(media_bytes("a"))
_ENTRY_TEXT = (
    '{"index":0,"media_id":"m_a","original_path":"0000-m_a.png",'
    '"staging_relative_path":"media/m_a.png","detected_mime":"image/png",'
    '"width":1200,"height":1600,"raw_sha256":"' + _DIGEST_A + '",'
    '"normalized_sha256":"' + _DIGEST_A + '"}'
)
_EMPTY_DOC = (
    '{"schema_version":1,"manifest_kind":"product_ingest.intake.v1",'
    '"media":[],"exact_duplicates":[],"near_duplicates":[]}'
)
_DOC_WITH_ENTRY = (
    '{"schema_version":1,"manifest_kind":"product_ingest.intake.v1",'
    '"media":[' + _ENTRY_TEXT + '],"exact_duplicates":[],"near_duplicates":[]}'
)


def _replace(text: str, old: str, new: str, *, count: int = 1) -> str:
    assert old in text, f"surgery target not found: {old!r}"
    return text.replace(old, new, count)


def _entry_doc(entry_text: str) -> bytes:
    """把一条（可能被改造的）media entry 文本包进合法 v1 文档。

    这样 entry 字段级的负例真正经过 ``media[]`` 条目校验路径（而不是因为顶层
    键集合不符而被拒），保证每条覆盖精确命中对应的字段校验。
    """
    return (
        '{"schema_version":1,"manifest_kind":"product_ingest.intake.v1",'
        '"media":[' + entry_text + '],"exact_duplicates":[],"near_duplicates":[]}'
    ).encode("utf-8")


def _doc_with_surgery(surgery: str) -> bytes:
    """顶层文档层面的文本改写（直接以合法 v1 文档为基底）。"""
    return surgery.encode("utf-8")


# ---------------------------------------------------------------------------
# fakes（内存替身，满足 runtime_checkable Protocol 的全部方法）
# ---------------------------------------------------------------------------


class _FakeStorage:
    """IntakeTemporaryStorage fake：内存映射 ``(session_id, media_id) -> bytes``。

    ``raise_on``：callable(media_id) → 是否抛 ``exc``（未知异常 / 稳定错误场景）。
    记录每次 ``read_media`` 调用的 (session_id, media_id)。
    """

    def __init__(self, items: dict[tuple[str, str], object] | None = None,
                 *, exc: Exception | None = None,
                 raise_on=None) -> None:
        self.items: dict[tuple[str, str], object] = dict(items or {})
        self.exc = exc
        self.raise_on = raise_on
        self.calls: list[tuple[str, str]] = []
        self.cleanup_calls: list[str] = []

    def read_media(self, session_id: str, media_id: str) -> bytes | None:
        self.calls.append((session_id, media_id))
        if self.raise_on is not None and self.raise_on(media_id):
            assert self.exc is not None
            raise self.exc
        value = self.items.get((session_id, media_id))
        if value is None:
            return None
        return value

    def cleanup_session(self, session_id: str) -> None:
        self.cleanup_calls.append(session_id)


class _FakeRepo:
    """IntakeSessionRepository fake：单 Session 内存存储；不存在返回 None。"""

    def __init__(self, session: object | None = None) -> None:
        self.session = session
        self.get_calls: list[str] = []

    def create(self, session: object) -> None:
        self.session = session

    def get(self, session_id: str) -> object | None:
        self.get_calls.append(session_id)
        if self.session is not None and self.session.session_id == session_id:
            return self.session
        return None

    def save(self, session: object, expected_version: int) -> None:
        raise AssertionError("save must not be used by the adapter")

    def get_by_mutation_id(self, mutation_id: str) -> object | None:
        return None


class _RawSession:
    """构造期绕开 IntakeSession 严格 JSON 校验的最小 Session 替身。

    只用于喂入连 ``IntakeSession`` 都无法持有的破坏性 manifest（重复键 / NaN /
    非 UTF-8 / 顶层非 object 等），验证 Adapter 自身 fail-closed；Adapter 只消费
    session_id / input_manifest_json / input_text 三个字段。
    """

    def __init__(self, session_id: str, manifest: bytes,
                 *, input_text: str | None = None) -> None:
        self.session_id = session_id
        self.input_manifest_json = manifest
        self.input_text = input_text


def make_session(manifest: bytes, *, session_id: str = SID,
                 input_text: str | None = None):
    """真实 IntakeSession（DRAFT；验证与 Application 值对象真实集成）。"""
    return review_mod.create_intake_session(
        session_id=session_id,
        created_by="editor-42",
        input_manifest_json=manifest,
        input_text=input_text,
        at=T0,
    )


def make_adapter(repo: _FakeRepo | None = None,
                 storage: _FakeStorage | None = None) -> IntakeAiInputAdapter:
    return IntakeAiInputAdapter(
        sessions=repo if repo is not None else _FakeRepo(),
        storage=storage if storage is not None else _FakeStorage(),
    )


# ---------------------------------------------------------------------------
# 构造期校验与 Session 缺失
# ---------------------------------------------------------------------------


def test_adapter_constructor_validates_dependencies() -> None:
    with pytest.raises(InvalidArgumentError) as info:
        IntakeAiInputAdapter(sessions=object(), storage=_FakeStorage())
    assert info.value.details == {"field": "sessions", "reason": "dependency_invalid"}
    with pytest.raises(InvalidArgumentError) as info:
        IntakeAiInputAdapter(sessions=_FakeRepo(), storage=object())
    assert info.value.details == {"field": "storage", "reason": "dependency_invalid"}


def test_load_rejects_non_string_or_empty_session_id() -> None:
    adapter = make_adapter()
    with pytest.raises(InvalidArgumentError) as info:
        adapter.load(session_id=123)  # type: ignore[arg-type]
    assert info.value.details == {"field": "session_id", "reason": "session_id_invalid"}
    with pytest.raises(InvalidArgumentError):
        adapter.load(session_id="")


def test_load_missing_session_raises_stable_not_found() -> None:
    repo = _FakeRepo()  # 空仓库
    storage = _FakeStorage()
    adapter = make_adapter(repo, storage)
    with pytest.raises(NotFoundError) as info:
        adapter.load(session_id=SID)
    assert info.value.code is ErrorCode.NOT_FOUND
    assert info.value.details == {"field": "session_id", "reason": REASON_SESSION_NOT_FOUND}
    assert SID not in info.value.message
    assert repo.get_calls == [SID]
    assert storage.calls == []


def test_load_only_reads_the_requested_session() -> None:
    other = make_session(manifest_bytes(media=[entry("m_other", media_bytes("o"))]),
                         session_id=SID_OTHER)
    repo = _FakeRepo(other)
    adapter = make_adapter(repo, _FakeStorage())
    with pytest.raises(NotFoundError):
        adapter.load(session_id=SID)
    assert repo.get_calls == [SID]
    # 从未触碰其它 Session（即便存储里有它的媒体也不会读取）
    assert SID_OTHER not in repo.get_calls


# ---------------------------------------------------------------------------
# 纯文本 Session（零媒体读取）
# ---------------------------------------------------------------------------


def test_text_only_session_loads_no_media_and_keeps_input_text() -> None:
    repo = _FakeRepo(make_session(_EMPTY_DOC.encode("utf-8"),
                                  input_text="Zapatilla roja."))
    storage = _FakeStorage()  # 即便放媒体也不应被读取
    adapter = make_adapter(repo, storage)
    result = adapter.load(session_id=SID)
    assert isinstance(result, IntakeAiInput)
    assert result.context == {"input_text": "Zapatilla roja."}
    assert result.media == ()
    assert result.has_media is False
    assert storage.calls == []
    assert repo.get_calls == [SID]


def test_text_only_session_without_input_text_returns_empty_context() -> None:
    repo = _FakeRepo(make_session(_EMPTY_DOC.encode("utf-8")))
    adapter = make_adapter(repo, _FakeStorage())
    result = adapter.load(session_id=SID)
    assert result.context == {}
    assert result.media == ()
    assert result.has_media is False


def test_text_only_session_with_media_never_reads_storage() -> None:
    blob = media_bytes("a")
    repo = _FakeRepo(make_session(_EMPTY_DOC.encode("utf-8")))
    storage = _FakeStorage({(SID, "m_a"): blob})
    adapter = make_adapter(repo, storage)
    result = adapter.load(session_id=SID)
    assert result.media == ()
    assert storage.calls == []


# ---------------------------------------------------------------------------
# 图文 / 多图：顺序、单次读取、bytes 与元数据自洽
# ---------------------------------------------------------------------------


def test_single_media_session_loads_content_and_sanitized_metadata() -> None:
    blob = media_bytes("a")
    digest = sha256_hex(blob)
    manifest = manifest_bytes(media=[entry("m_0001", blob)])
    repo = _FakeRepo(make_session(manifest, input_text="Zapatilla con foto."))
    storage = _FakeStorage({(SID, "m_0001"): blob})
    adapter = make_adapter(repo, storage)
    result = adapter.load(session_id=SID)

    assert result.context == {
        "input_text": "Zapatilla con foto.",
        "media": [
            {"media_id": "m_0001", "mime_type": "image/png",
             "sha256": digest, "width": 1200, "height": 1600},
        ],
    }
    assert result.has_media is True
    assert len(result.media) == 1
    media = result.media[0]
    assert isinstance(media, AiRunMedia)
    assert media.media_id == "m_0001"
    assert media.mime_type == "image/png"
    assert media.sha256 == digest
    assert media.content == blob
    # 每条媒体恰读取一次
    assert storage.calls == [(SID, "m_0001")]


def test_multi_media_loads_all_in_manifest_order_each_exactly_once() -> None:
    blobs = {tag: media_bytes(tag) for tag in ("a", "b", "c")}
    manifest = manifest_bytes(media=[
        entry("m_b", blobs["b"], index=5),
        entry("m_a", blobs["a"], index=0),
        entry("m_c", blobs["c"], index=9),
    ])
    repo = _FakeRepo(make_session(manifest, input_text="多图"))
    storage = _FakeStorage({
        (SID, "m_b"): blobs["b"],
        (SID, "m_a"): blobs["a"],
        (SID, "m_c"): blobs["c"],
    })
    adapter = make_adapter(repo, storage)
    result = adapter.load(session_id=SID)

    # metadata 与 AiRunMedia 均按 manifest 顺序（非 index / 字典序）
    assert [item["media_id"] for item in result.context["media"]] == \
        ["m_b", "m_a", "m_c"]
    assert [media.media_id for media in result.media] == ["m_b", "m_a", "m_c"]
    assert [media.content for media in result.media] == \
        [blobs["b"], blobs["a"], blobs["c"]]
    assert result.context["media"][0] == {
        "media_id": "m_b", "mime_type": "image/png",
        "sha256": sha256_hex(blobs["b"]), "width": 1200, "height": 1600,
    }
    # 恰按 manifest 顺序各读一次，无重复
    assert storage.calls == [(SID, "m_b"), (SID, "m_a"), (SID, "m_c")]


def test_thirty_large_images_are_compressed_before_ai_request_total_limit() -> None:
    """30 张有效 PNG 原始总量超过 64 MiB，经 Intake 预压缩后可构造 run。"""
    rng = random.Random(17)
    image = Image.frombytes("RGB", (950, 950), rng.randbytes(950 * 950 * 3))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    original = buffer.getvalue()
    assert len(original) * 30 > 64 * 1024 * 1024
    media_ids = [f"m_{index:02d}" for index in range(30)]
    manifest = manifest_bytes(media=[
        entry(media_id, original, index=index, width=950, height=950)
        for index, media_id in enumerate(media_ids)
    ])
    storage = _FakeStorage({(SID, media_id): original for media_id in media_ids})
    result = make_adapter(_FakeRepo(make_session(manifest)), storage).load(session_id=SID)

    assert [media.media_id for media in result.media] == media_ids
    assert [item["media_id"] for item in result.context["media"]] == media_ids
    assert all(item["sha256"] == sha256_hex(original) for item in result.context["media"])
    assert all(media.content != original for media in result.media)
    assert all(media.sha256 == sha256_hex(media.content) for media in result.media)
    assert all(media.sha256 != sha256_hex(original) for media in result.media)
    assert all(len(media.content) < 150_000 for media in result.media)
    profile = ProfileSnapshot(
        profile_key="intake_vision", task_type="intake",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://api.example.com/v1", model="gpt-4o",
        prompt_version="v1", schema_version="v1",
        capabilities=(AiCapability.TEXT, AiCapability.VISION),
        parameters={}, credential_ref=None,
    )
    request = AiRunRequest(
        run_id="run-intake", profile=profile, prompt="Describe.",
        context=result.context, schema={"type": "object", "properties": {}},
        media=result.media,
    )
    assert len(request.media) == 30
    assert storage.calls == [(SID, media_id) for media_id in media_ids]


def test_oversized_unreadable_media_compression_failure_is_sanitized() -> None:
    invalid = b"x" * 150_000
    manifest = manifest_bytes(media=[entry("m_bad", invalid)])
    storage = _FakeStorage({(SID, "m_bad"): invalid})
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value.details == {"reason": REASON_MEDIA_COMPRESSION_FAILURE}
    assert "m_bad" not in info.value.message
    assert storage.calls == [(SID, "m_bad")]


def test_too_many_media_are_rejected_before_storage_reads() -> None:
    blob = media_bytes("a")
    media_ids = [f"m_{index:02d}" for index in range(65)]
    manifest = manifest_bytes(media=[
        entry(media_id, blob, index=index) for index, media_id in enumerate(media_ids)
    ])
    storage = _FakeStorage({(SID, media_id): blob for media_id in media_ids})
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidArgumentError) as info:
        adapter.load(session_id=SID)
    assert info.value.details == {"field": "media", "reason": "too_many"}
    assert storage.calls == []


def test_media_session_without_text_omits_input_text_key() -> None:
    blob = media_bytes("d")
    manifest = manifest_bytes(media=[entry("m_0001", blob)])
    repo = _FakeRepo(make_session(manifest))
    storage = _FakeStorage({(SID, "m_0001"): blob})
    adapter = make_adapter(repo, storage)
    result = adapter.load(session_id=SID)
    assert list(result.context.keys()) == ["media"]
    assert result.context["media"][0]["media_id"] == "m_0001"


def test_loads_authoritative_manifest_document_bytes() -> None:
    """跨包回归：直接消费 product-ingest ``ManifestDocument.to_json_bytes()``。"""
    blobs = [media_bytes("p"), media_bytes("q")]
    digests = [sha256_hex(blob) for blob in blobs]
    controlled = (
        ControlledMediaEntry(
            index=0, media_id="m_" + digests[0],
            original_path="0000-foto-a.jpg",
            staging_relative_path="media/m_" + digests[0] + ".jpg",
            detected_mime="image/jpeg", width=1000, height=1200,
            raw_sha256=digests[0], normalized_sha256=digests[0],
        ),
        ControlledMediaEntry(
            index=3, media_id="m_" + digests[1],
            original_path="0003-foto-b.webp",
            staging_relative_path="media/m_" + digests[1] + ".webp",
            detected_mime="image/webp", width=800, height=800,
            raw_sha256=digests[1], normalized_sha256=digests[1],
        ),
    )
    manifest = ManifestDocument(media=controlled).to_json_bytes()
    storage = _FakeStorage({
        (SID, "m_" + digests[0]): blobs[0],
        (SID, "m_" + digests[1]): blobs[1],
    })
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    result = adapter.load(session_id=SID)
    assert [item["media_id"] for item in result.context["media"]] == \
        ["m_" + digests[0], "m_" + digests[1]]
    assert [media.mime_type for media in result.media] == ["image/jpeg", "image/webp"]
    assert [media.content for media in result.media] == blobs


# ---------------------------------------------------------------------------
# 媒体缺失 / 类型 / hash 漂移（fail-closed，不静默跳过）
# ---------------------------------------------------------------------------


def test_declared_media_missing_fails_closed_without_partial_input() -> None:
    blobs = {tag: media_bytes(tag) for tag in ("a", "b")}
    manifest = manifest_bytes(media=[entry("m_a", blobs["a"], index=0),
                                     entry("m_b", blobs["b"], index=1)])
    storage = _FakeStorage({(SID, "m_a"): blobs["a"]})  # m_b 缺失
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value.code is ErrorCode.INVALID_STATE
    assert info.value.details == {"reason": REASON_MEDIA_MISSING}
    # 错误不回显 session/media/正文
    assert SID not in info.value.message and "m_b" not in info.value.message
    assert storage.calls == [(SID, "m_a"), (SID, "m_b")]


def test_missing_media_is_not_silently_skipped() -> None:
    blob = media_bytes("a")
    manifest = manifest_bytes(media=[entry("m_a", blob, index=0),
                                     entry("m_b", blob, index=1)])
    storage = _FakeStorage({(SID, "m_a"): blob})  # 只有第一条存在
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidStateError):
        adapter.load(session_id=SID)


@pytest.mark.parametrize("bad_value,reason", [
    ("not-bytes", REASON_MEDIA_INVALID),
    ([b"x"], REASON_MEDIA_INVALID),
    (b"", REASON_MEDIA_INVALID),
])
def test_media_non_bytes_or_empty_fails_closed(bad_value: object,
                                               reason: str) -> None:
    blob = media_bytes("a")
    manifest = manifest_bytes(media=[entry("m_a", blob)])
    storage = _FakeStorage({(SID, "m_a"): bad_value})
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value.details == {"reason": reason}


def test_media_hash_drift_fails_closed() -> None:
    declared = media_bytes("declared")
    actual = media_bytes("actual-drift")
    manifest = manifest_bytes(media=[entry("m_a", declared)])  # sha 按 declared
    storage = _FakeStorage({(SID, "m_a"): actual})  # 读回内容不同
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value.code is ErrorCode.INVALID_STATE
    assert info.value.details == {"reason": REASON_MEDIA_HASH_MISMATCH}
    # 不泄漏 bytes / media_id / 哈希值
    leaked = info.value.message + json.dumps(info.value.details)
    for fragment in ("m_a", "declared", "actual-drift",
                     sha256_hex(declared), sha256_hex(actual)):
        assert fragment not in leaked


def test_unknown_storage_exception_is_sanitized() -> None:
    blob = media_bytes("a")
    manifest = manifest_bytes(media=[entry("m_a", blob)])
    secret = "boom-details TOP-SECRET-INTERNAL"
    storage = _FakeStorage({(SID, "m_a"): blob},
                           exc=RuntimeError(secret),
                           raise_on=lambda media_id: True)
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(CommerceOpsError) as info:
        adapter.load(session_id=SID)
    assert info.value.code is ErrorCode.INTERNAL_ERROR
    assert info.value.details == {"reason": REASON_STORAGE_FAILURE}
    surface = info.value.message + info.value.public_code + json.dumps(info.value.details)
    assert secret not in surface
    assert "boom" not in surface and "TOP-SECRET" not in surface
    assert SID not in info.value.message and "m_a" not in info.value.message
    # 内部异常只作 __cause__，不进入公开输出 / repr
    assert info.value.__cause__ is not None
    assert secret not in repr(info.value)


def test_storage_commerce_ops_error_passes_through_unchanged() -> None:
    blob = media_bytes("a")
    manifest = manifest_bytes(media=[entry("m_a", blob)])
    inner = InvalidStateError("media is not safe",
                              details={"reason": "intake_media_unsafe"})
    storage = _FakeStorage({(SID, "m_a"): blob}, exc=inner,
                           raise_on=lambda media_id: True)
    adapter = make_adapter(_FakeRepo(make_session(manifest)), storage)
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value is inner


# ---------------------------------------------------------------------------
# strict manifest 负例（统一 intake_manifest_corrupt；零存储读取）
# ---------------------------------------------------------------------------


def _wrap_entry(surgery: str) -> bytes:
    """entry 级改写包进文档（保证命中 media[] 条目校验路径）。"""
    return _entry_doc(surgery)


CORRUPT_BUILDERS: list[tuple[str, bytes]] = [
    ("empty_bytes", b""),
    ("non_utf8", b"\xff\xfe\x00{\"a\":1}"),
    ("invalid_json", b'{"a": 1'),
    ("trailing_garbage", _EMPTY_DOC.encode("utf-8") + b"x"),
    ("top_level_array", b"[1, 2]"),
    ("top_level_scalar", b"42"),
    ("duplicate_top_key", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"schema_version":1', '"schema_version":1,"schema_version":2'))),
    ("duplicate_media_entry_key", _wrap_entry(_replace(
        _ENTRY_TEXT, '"media_id":"m_a"', '"media_id":"m_a","media_id":"m_a2"'))),
    ("nan_width", _wrap_entry(_replace(_ENTRY_TEXT, '"width":1200', '"width":NaN'))),
    ("infinity_width", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200', '"width":Infinity'))),
    ("negative_infinity_width", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200', '"width":-Infinity'))),
    ("exponent_overflow_width", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200', '"width":1e999'))),
    ("binary_float_width", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200', '"width":1200.5'))),
    ("wrong_manifest_kind", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"manifest_kind":"product_ingest.intake.v1"',
        '"manifest_kind":"other.kind.v1"'))),
    ("missing_manifest_kind", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"manifest_kind":"product_ingest.intake.v1",', ""))),
    ("schema_version_two", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"schema_version":1', '"schema_version":2'))),
    ("schema_version_string", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"schema_version":1', '"schema_version":"1"'))),
    ("schema_version_bool", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"schema_version":1', '"schema_version":true'))),
    ("schema_version_float", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"schema_version":1', '"schema_version":1.0'))),
    ("missing_top_key", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"exact_duplicates":[],', ""))),
    ("extra_top_key", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"media":[]', '"media":[],"extra":1'))),
    ("media_not_list", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"media":[]', '"media":{}'))),
    ("duplicates_not_list", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"exact_duplicates":[]', '"exact_duplicates":{}'))),
    ("near_not_list", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"near_duplicates":[]', '"near_duplicates":"x"'))),
    ("entry_not_dict", _doc_with_surgery(_replace(
        _EMPTY_DOC, '"media":[]', '"media":["m_a"]'))),
    ("entry_missing_field", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200,', ""))),
    ("entry_extra_field", _wrap_entry(_replace(
        _ENTRY_TEXT, '"media_id":"m_a"', '"media_id":"m_a","junk":1'))),
    ("media_id_not_string", _wrap_entry(_replace(
        _ENTRY_TEXT, '"media_id":"m_a"', '"media_id":7'))),
    ("media_id_invalid_token", _wrap_entry(_replace(
        _ENTRY_TEXT, '"media_id":"m_a"', '"media_id":"../m_a"'))),
    ("media_id_too_long", _wrap_entry(_replace(
        _ENTRY_TEXT, '"media_id":"m_a"', '"media_id":"' + "m" * 129 + '"'))),
    ("duplicate_media_id", manifest_bytes(media=[entry("m_a", media_bytes("a")),
                                                 entry("m_a", media_bytes("b"))])),
    ("negative_index", _wrap_entry(_replace(_ENTRY_TEXT, '"index":0', '"index":-1'))),
    ("bool_index", _wrap_entry(_replace(_ENTRY_TEXT, '"index":0', '"index":true'))),
    ("width_zero", _wrap_entry(_replace(_ENTRY_TEXT, '"width":1200', '"width":0'))),
    ("width_negative", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200', '"width":-5'))),
    ("width_bool", _wrap_entry(_replace(_ENTRY_TEXT, '"width":1200', '"width":true'))),
    ("width_string", _wrap_entry(_replace(
        _ENTRY_TEXT, '"width":1200', '"width":"800"'))),
    ("height_zero", _wrap_entry(_replace(_ENTRY_TEXT, '"height":1600', '"height":0'))),
    ("raw_hash_uppercase", _wrap_entry(_replace(
        _ENTRY_TEXT, '"raw_sha256":"' + _DIGEST_A + '"',
        '"raw_sha256":"' + _DIGEST_A.upper() + '"'))),
    ("raw_hash_short", _wrap_entry(_replace(
        _ENTRY_TEXT, '"raw_sha256":"' + _DIGEST_A + '"',
        '"raw_sha256":"' + _DIGEST_A[:-1] + '"'))),
    ("raw_hash_non_hex", _wrap_entry(_replace(
        _ENTRY_TEXT, '"raw_sha256":"' + _DIGEST_A + '"',
        '"raw_sha256":"' + "g" * 64 + '"'))),
    ("normalized_hash_missing_key", _wrap_entry(_replace(
        _ENTRY_TEXT, '"normalized_sha256":"' + _DIGEST_A + '"',
        '"normalized_sha2562":"' + _DIGEST_A + '"'))),
    ("mime_unsupported", _wrap_entry(_replace(
        _ENTRY_TEXT, '"detected_mime":"image/png"', '"detected_mime":"image/gif"'))),
    ("mime_empty", _wrap_entry(_replace(
        _ENTRY_TEXT, '"detected_mime":"image/png"', '"detected_mime":""'))),
    ("mime_not_string", _wrap_entry(_replace(
        _ENTRY_TEXT, '"detected_mime":"image/png"', '"detected_mime":5'))),
    ("original_path_empty", _wrap_entry(_replace(
        _ENTRY_TEXT, '"original_path":"0000-m_a.png"', '"original_path":""'))),
    ("original_path_absolute", _wrap_entry(_replace(
        _ENTRY_TEXT, '"original_path":"0000-m_a.png"',
        '"original_path":"/etc/passwd"'))),
    ("original_path_parent", _wrap_entry(_replace(
        _ENTRY_TEXT, '"original_path":"0000-m_a.png"', '"original_path":"../up.png"'))),
    ("original_path_nested", _wrap_entry(_replace(
        _ENTRY_TEXT, '"original_path":"0000-m_a.png"', '"original_path":"a/b.png"'))),
    ("original_path_backslash", _wrap_entry(_replace(
        _ENTRY_TEXT, '"original_path":"0000-m_a.png"',
        '"original_path":"C:\\\\x.png"'))),
    ("original_path_dot_segment", _wrap_entry(_replace(
        _ENTRY_TEXT, '"original_path":"0000-m_a.png"', '"original_path":".."'))),
    ("staging_absolute", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":"/media/m_a.png"'))),
    ("staging_parent", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":"media/../m_a.png"'))),
    ("staging_no_basename", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":"media"'))),
    ("staging_empty", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":""'))),
    ("staging_extra_segment", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":"media/sub/m_a.png"'))),
    ("staging_wrong_dir", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":"other/m_a.png"'))),
    ("staging_dot_basename", _wrap_entry(_replace(
        _ENTRY_TEXT, '"staging_relative_path":"media/m_a.png"',
        '"staging_relative_path":"media/."'))),
]


@pytest.mark.parametrize("case_id,raw", CORRUPT_BUILDERS,
                         ids=[case[0] for case in CORRUPT_BUILDERS])
def test_strict_manifest_negative_cases_fail_closed(case_id: str, raw: bytes) -> None:
    del case_id
    # 破坏性 bytes 一律经最小 Session 替身喂入（部分连 IntakeSession 都拒收）
    repo = _FakeRepo(_RawSession(SID, raw, input_text="内部文本"))
    storage = _FakeStorage({(SID, "m_a"): media_bytes("a")})
    adapter = make_adapter(repo, storage)
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value.code is ErrorCode.INVALID_STATE
    assert info.value.details == {"reason": REASON_MANIFEST_CORRUPT}
    # 错误不回显文档/正文/媒体
    assert "内部文本" not in info.value.message
    assert "m_a" not in info.value.message
    assert "passwd" not in info.value.message
    # 结构违约发生在任何媒体读取之前：零 read_media
    assert storage.calls == []


def test_session_storage_permits_float_but_adapter_rejects() -> None:
    """跨层从严：IntakeSession 存储允许有限 float，Adapter 仍按 v1 整数合同拒绝。"""
    manifest = compact(media_doc(media=[{**entry(), "width": 1200.5}])).encode("utf-8")
    session = make_session(manifest)  # Session 存储层接受（strict 但可含有限 float）
    adapter = make_adapter(_FakeRepo(session), _FakeStorage())
    with pytest.raises(InvalidStateError) as info:
        adapter.load(session_id=SID)
    assert info.value.details == {"reason": REASON_MANIFEST_CORRUPT}


# ---------------------------------------------------------------------------
# 脱敏面：repr / context / 错误不泄漏 manifest 原文、路径、正文、bytes
# ---------------------------------------------------------------------------


def test_repr_and_context_never_leak_manifest_or_paths_or_bytes() -> None:
    blob = media_bytes("secret-bytes")
    manifest = media_doc(media=[entry("m_0001", blob)])
    # 携带敏感味的 manifest 原文（含路径字段 / raw hash / dup 记录）
    manifest["exact_duplicates"] = [
        {"kept_media_id": "m_0001",
         "kept_original_path": "0000-m_0001.png",
         "duplicate_original_paths": ["dup/private-name.png"]},
    ]
    raw_manifest = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    session = _RawSession(SID, raw_manifest, input_text="PRIVATE-INPUT-TEXT")
    storage = _FakeStorage({(SID, "m_0001"): blob})
    adapter = make_adapter(_FakeRepo(session), storage)
    result = adapter.load(session_id=SID)

    assert repr(adapter) == "IntakeAiInputAdapter(<redacted>)"
    assert "PRIVATE" not in repr(adapter) and "secret" not in repr(adapter)

    context = result.context
    assert set(context.keys()) == {"input_text", "media"}
    assert context["input_text"] == "PRIVATE-INPUT-TEXT"
    assert set(context["media"][0].keys()) == \
        {"media_id", "mime_type", "sha256", "width", "height"}
    serialized = json.dumps(context, ensure_ascii=False, sort_keys=True)
    # context 不含 manifest 原文、路径字段、raw hash、index、去重记录或 bytes
    # （input_text 是按合同允许携带的正文键，只出现在其专属键内）
    for fragment in ("original_path", "staging_relative_path", "raw_sha256",
                     "index", "exact_duplicates", "near_duplicates",
                     "manifest_kind", "schema_version", "private-name",
                     "dup/", "0000-m_0001", "secret-bytes"):
        assert fragment not in serialized

    # 媒体 bytes 只存在于 AiRunMedia；媒体 / 输入对象 repr 均脱敏
    assert result.media[0].content == blob
    assert "secret-bytes" not in repr(result.media[0])
    assert "secret-bytes" not in repr(result)
