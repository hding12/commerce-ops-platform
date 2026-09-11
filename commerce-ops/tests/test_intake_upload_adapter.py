"""S3-04C Intake 临时上传 Adapter 定向测试（Infrastructure，真实 tmp_path）。

覆盖（任务合同验收标准）：正常 accepted 生成 MediaFact（sha256 = 暂存归一化 bytes
的 normalized_sha256）、精确/近似重复、格式/MIME/方向/800px/批次限制、异常回滚、
目录冲突、符号链接、损坏 manifest、哈希漂移、跨 Session 读取、清理幂等与未知条目
零删除、纯文本/全拒绝不保留空临时目录。

只使用 tmp_path / 合成 JPEG/PNG/WebP；不触碰任何正式数据 / secrets / 敏感路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from io import BytesIO

import pytest
from PIL import Image

from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.intake.workflow_upload import (
    DuplicateUpload,
    PreparedUpload,
    RejectedUpload,
    UploadFileInput,
    UploadIssueCode,
    UploadWarning,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.intake import IntakeStagingError, IntakeUploadAdapter
from commerce_ops.infrastructure.intake import upload as _upload_module
from commerce_ops.infrastructure.paths import DataPaths

from product_ingest import BatchLimits, IntakeService, ProblemCode

# ── synthetic image builders（用 Pillow；仅测试用合成数据） ──


def _png(size=(1000, 1200), color=(200, 30, 30)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg(size=(1000, 1200), color=(30, 60, 200)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=95)
    return buf.getvalue()


def _webp(size=(1000, 1200), color=(40, 40, 40)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "WEBP", lossless=True)
    return buf.getvalue()


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# ── fixtures / helpers ──


def _config(tmp_path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )


def _adapter(
    tmp_path, limits: BatchLimits | None = None,
) -> tuple[IntakeUploadAdapter, DataPaths]:
    paths = DataPaths(_config(tmp_path))
    paths.initialize()
    service = IntakeService() if limits is None else IntakeService(limits)
    return IntakeUploadAdapter(paths=paths, intake=service), paths


def _upload_input(
    file_ref: str,
    content: bytes,
    *,
    client_filename: str = "foto.png",
    declared_mime: str = "image/png",
) -> UploadFileInput:
    return UploadFileInput(
        file_ref=file_ref,
        client_filename=client_filename,
        declared_mime=declared_mime,
        content=content,
    )


def _session_dir(paths: DataPaths, session_id: str) -> str:
    return paths.intake_session_root(session_id)


def _media_files(session_dir: str) -> list[str]:
    media_dir = os.path.join(session_dir, "media")
    assert os.path.isdir(media_dir), "expected a media directory"
    return sorted(os.listdir(media_dir))


def _manifest_object(session_dir: str) -> dict:
    with open(os.path.join(session_dir, "canonical.manifest.json"), "rb") as handle:
        return json.loads(handle.read().decode("utf-8"))


# ── 正常 accepted ──


def test_upload_accepted_png_generates_mediafact_and_staged_media(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    content = _png()
    prepared = adapter.upload("isn-0001", (_upload_input("f-1", content, client_filename="hero.png"),))

    assert isinstance(prepared, PreparedUpload)
    assert len(prepared.accepted) == 1
    assert prepared.duplicates == ()
    assert prepared.rejected == ()
    accepted = prepared.accepted[0]
    assert accepted.file_ref == "f-1"
    fact = accepted.fact
    assert fact.media_id == "m_" + _sha(content)
    assert fact.sha256  # == normalized_sha256 of staged bytes
    assert fact.filename == "hero.png"
    assert fact.image_format == "png"
    assert not fact.decode_failed
    assert (fact.width, fact.height) == (1000, 1200)
    # manifest strict object，原样取自 product-ingest 权威输出
    manifest = json.loads(prepared.manifest_json.decode("utf-8"))
    assert isinstance(manifest, dict)
    assert manifest["media"][0]["media_id"] == fact.media_id

    session_dir = _session_dir(paths, "isn-0001")
    assert os.path.isdir(session_dir)
    assert stat.S_IMODE(os.stat(session_dir).st_mode) == 0o700
    files = _media_files(session_dir)
    assert len(files) == 1 and files[0] == fact.media_id + ".png"

    # read_media 返回的是暂存归一化 bytes，sha256 与 fact.sha256 一致
    blob = adapter.read_media("isn-0001", fact.media_id)
    assert blob is not None and isinstance(blob, bytes)
    assert _sha(blob) == fact.sha256
    with open(os.path.join(session_dir, "media", files[0]), "rb") as handle:
        assert blob == handle.read()
    reopened = Image.open(BytesIO(blob))
    assert reopened.format == "PNG"
    assert reopened.size == (1000, 1200)


def test_append_adds_media_to_existing_session_and_merges_manifest(tmp_path) -> None:
    """追加详情图从独立暂存批次搬入原会话，并保留旧媒体与顺序。"""
    adapter, paths = _adapter(tmp_path)
    first = adapter.upload(
        "isn-append",
        (_upload_input("f-1", _png(color=(200, 30, 30)), client_filename="hero.png"),),
    )
    old_id = first.accepted[0].fact.media_id
    appended = adapter.append(
        "isn-append",
        (_upload_input("f-2", _jpeg(color=(30, 60, 200)), client_filename="detail.jpg",
                       declared_mime="image/jpeg"),),
    )
    assert len(appended.accepted) == 1
    new_id = appended.accepted[0].fact.media_id
    assert new_id != old_id
    assert _media_files(_session_dir(paths, "isn-append")) == sorted([old_id + ".png", new_id + ".jpg"])
    manifest = _manifest_object(_session_dir(paths, "isn-append"))
    assert [entry["media_id"] for entry in manifest["media"]] == [old_id, new_id]
    assert [entry["index"] for entry in manifest["media"]] == [0, 1]
    assert adapter.read_media("isn-append", new_id) is not None


@pytest.mark.parametrize(
    ("builder", "mime", "ext", "fmt"),
    [
        (_jpeg, "image/jpeg", ".jpg", "jpeg"),
        (_png, "image/png", ".png", "png"),
        (_webp, "image/webp", ".webp", "webp"),
    ],
)
def test_upload_accepted_all_allowed_formats(
    tmp_path, builder, mime: str, ext: str, fmt: str
) -> None:
    adapter, paths = _adapter(tmp_path)
    name = "foto" + ext
    prepared = adapter.upload(
        "isn-0001",
        (_upload_input("f-1", builder(), client_filename=name, declared_mime=mime),),
    )
    fact = prepared.accepted[0].fact
    assert fact.image_format == fmt
    assert _media_files(_session_dir(paths, "isn-0001")) == [fact.media_id + ext]


# ── 精确 / 近似重复 ──


def test_exact_duplicate_keeps_one_media_and_maps_duplicate(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    content = _jpeg()
    prepared = adapter.upload(
        "isn-0001",
        (_upload_input("f-a", content, client_filename="a.jpg", declared_mime="image/jpeg"),
         _upload_input("f-b", content, client_filename="b.jpg", declared_mime="image/jpeg")),
    )
    assert len(prepared.accepted) == 1
    assert len(prepared.duplicates) == 1
    dup = prepared.duplicates[0]
    assert isinstance(dup, DuplicateUpload)
    assert dup.file_ref == "f-b"
    assert dup.media_id == prepared.accepted[0].fact.media_id
    # 只保留一份受控媒体
    assert len(_media_files(_session_dir(paths, "isn-0001"))) == 1


def test_near_duplicate_warns_but_keeps_both(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    a = _png(color=(200, 30, 30))
    b = _png(color=(200, 30, 31))  # 几乎相同：感知相近、raw bytes 不同
    prepared = adapter.upload(
        "isn-0001",
        (_upload_input("f-a", a, client_filename="a.png"),
         _upload_input("f-b", b, client_filename="b.png")),
    )
    assert len(prepared.accepted) == 2
    ids = {item.fact.media_id for item in prepared.accepted}
    assert len(ids) == 2
    assert prepared.warnings, "expected a near-duplicate warning"
    for warning in prepared.warnings:
        assert isinstance(warning, UploadWarning)
        assert warning.left_media_id in ids and warning.right_media_id in ids
        assert isinstance(warning.distance, int) and warning.distance >= 0
    assert len(_media_files(_session_dir(paths, "isn-0001"))) == 2


# ── 拒绝：格式 / MIME / 方向 / 800px / 批次限制 ──


def test_rejection_format_mime_orientation_and_min_side(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    inputs = (
        # 声明 MIME 与扩展名不符
        _upload_input("f-badmime", _jpeg(), client_filename="bad.png", declared_mime="image/png"),
        # 内容根本不是图片
        _upload_input("f-ud", b"this is not an image", client_filename="x.jpg", declared_mime="image/jpeg"),
        # 横图（width>height）→ orientation_invalid
        _upload_input("f-land", _jpeg(size=(1200, 800)), client_filename="land.jpg", declared_mime="image/jpeg"),
        # 最短边 < 800
        _upload_input("f-small", _png(size=(100, 120)), client_filename="small.png", declared_mime="image/png"),
    )
    prepared = adapter.upload("isn-0001", inputs)
    assert prepared.accepted == ()
    assert prepared.rejected, "expected rejections"
    by_ref = {item.file_ref: item.issues for item in prepared.rejected}
    assert isinstance(prepared.rejected[0], RejectedUpload)
    assert by_ref["f-badmime"] == (UploadIssueCode.FORMAT_UNSUPPORTED,)
    assert by_ref["f-ud"] == (UploadIssueCode.DECODE_FAILED,)
    assert by_ref["f-land"] == (UploadIssueCode.ORIENTATION_INVALID,)
    assert by_ref["f-small"] == (UploadIssueCode.DIMENSIONS_TOO_SMALL,)
    # 全拒绝：不保留空临时目录
    assert not os.path.exists(_session_dir(paths, "isn-0001"))


def test_rejection_empty_and_too_large_per_file(tmp_path) -> None:
    adapter, paths = _adapter(
        tmp_path,
        limits=BatchLimits(max_files=40, max_file_bytes=100, max_total_bytes=1_000_000),
    )
    prepared = adapter.upload(
        "isn-0001",
        (_upload_input("f-empty", b"", client_filename="e.png"),
         _upload_input("f-big", _png(), client_filename="big.png")),
    )
    assert prepared.accepted == ()
    by_ref = {item.file_ref: item.issues for item in prepared.rejected}
    assert by_ref["f-empty"] == (UploadIssueCode.EMPTY,)
    assert by_ref["f-big"] == (UploadIssueCode.TOO_LARGE,)
    assert not os.path.exists(_session_dir(paths, "isn-0001"))


def test_batch_limits_count_and_total_reject_whole_batch(tmp_path) -> None:
    adapter, _ = _adapter(tmp_path, limits=BatchLimits(max_files=1))
    # max_files=1，但提交 2 个 → 整批拒绝（两个都 TOO_MANY_FILES）
    prepared = adapter.upload(
        "isn-0001",
        (_upload_input("f-a", _png(), client_filename="a.png"),
         _upload_input("f-b", _png(), client_filename="b.png")),
    )
    assert prepared.accepted == ()
    assert all(item.issues == (UploadIssueCode.TOO_MANY_FILES,) for item in prepared.rejected)

    adapter2, _ = _adapter(tmp_path, limits=BatchLimits(max_total_bytes=500))
    prepared2 = adapter2.upload(
        "isn-0001",
        (_upload_input("f-a", _png(), client_filename="a.png"),
         _upload_input("f-b", _png(), client_filename="b.png")),
    )
    assert prepared2.accepted == ()
    assert all(item.issues == (UploadIssueCode.BATCH_TOO_LARGE,) for item in prepared2.rejected)


def test_pure_text_no_uploads_leaves_no_session_dir(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    prepared = adapter.upload("isn-0001", ())
    assert isinstance(prepared, PreparedUpload)
    assert prepared.accepted == () and prepared.rejected == ()
    json.loads(prepared.manifest_json.decode("utf-8"))  # strict object
    assert not os.path.exists(_session_dir(paths, "isn-0001"))


# ── 异常回滚与目录冲突 ──


def test_process_failure_rolls_back_new_session_dir(tmp_path, monkeypatch) -> None:
    adapter, paths = _adapter(tmp_path)
    session_dir = _session_dir(paths, "isn-0001")

    def boom(*args, **kwargs):
        raise RuntimeError("injected process failure")

    monkeypatch.setattr(adapter._intake, "process", boom)
    with pytest.raises(IntakeStagingError) as exc_info:
        adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    assert exc_info.value.details["reason"] == "intake_process_failed"
    # 本次新建目录已清理
    assert not os.path.exists(session_dir)


def test_upload_refuses_reusing_existing_session_dir(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    session_dir = _session_dir(paths, "isn-0001")
    os.mkdir(session_dir)
    with pytest.raises(ConflictError):
        adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    # 旧目录不被覆盖 / 不被删除
    assert os.path.isdir(session_dir)
    assert os.listdir(session_dir) == []


def test_upload_refuses_symlink_session_dir(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    session_dir = _session_dir(paths, "isn-0001")
    target = tmp_path / "outside-target"
    target.mkdir()
    os.symlink(target, session_dir)
    with pytest.raises(ConflictError):
        adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    # 符号链接目标不受影响
    assert os.listdir(target) == []


def test_upload_validates_bad_session_id_and_uploads(tmp_path) -> None:
    adapter, _ = _adapter(tmp_path)
    with pytest.raises(InvalidArgumentError):
        adapter.upload("../evil", (_upload_input("f-a", _png()),))
    with pytest.raises(InvalidArgumentError):
        adapter.upload("isn-0001", "not a tuple")


# ── read_media：不存在 / 损坏 / 哈希漂移 / 越界 / 跨 Session ──


def test_read_media_missing_and_unknown_media_id_returns_none(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    prepared = adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    known = prepared.accepted[0].fact.media_id
    assert adapter.read_media("isn-0001", known) is not None
    assert adapter.read_media("isn-0001", "m_" + "0" * 64) is None
    # Session 已清理 → 不存在 → None
    adapter.cleanup_session("isn-0001")
    assert adapter.read_media("isn-0001", known) is None


def test_read_media_hash_drift_rejected(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    prepared = adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    fact = prepared.accepted[0].fact
    session_dir = _session_dir(paths, "isn-0001")
    media_file = os.path.join(session_dir, "media", fact.media_id + ".png")
    # 篡改盘上 bytes（内容与 manifest normalized_sha256 漂移）
    with open(media_file, "wb") as handle:
        handle.write(_png(color=(1, 2, 3)))
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.read_media("isn-0001", fact.media_id)
    assert exc_info.value.details["reason"] == "intake_media_hash_mismatch"


def test_read_media_corrupt_manifest_rejected(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    prepared = adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    fact = prepared.accepted[0].fact
    session_dir = _session_dir(paths, "isn-0001")
    with open(os.path.join(session_dir, "canonical.manifest.json"), "wb") as handle:
        handle.write(b"{ not valid json")
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.read_media("isn-0001", fact.media_id)
    assert exc_info.value.details["reason"] == "intake_manifest_corrupt"


def test_read_media_duplicate_media_id_manifest_rejected(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    prepared = adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    fact = prepared.accepted[0].fact
    session_dir = _session_dir(paths, "isn-0001")
    manifest_path = os.path.join(session_dir, "canonical.manifest.json")
    doc = json.loads(open(manifest_path).read())
    entry = dict(doc["media"][0])
    doc["media"] = [entry, entry]  # 重复 media_id
    with open(manifest_path, "w") as handle:
        json.dump(doc, handle)
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.read_media("isn-0001", fact.media_id)
    assert exc_info.value.details["reason"] == "intake_manifest_corrupt"


def test_read_media_symlinked_media_file_rejected_cross_session(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    # Session A：一份受控媒体
    a = _png(color=(200, 30, 30))
    prepared_a = adapter.upload("isn-A", (_upload_input("f-a", a, client_filename="a.png"),))
    fact_a = prepared_a.accepted[0].fact
    session_a = _session_dir(paths, "isn-A")
    file_a = os.path.join(session_a, "media", fact_a.media_id + ".png")

    # Session B：声明同名 media_id，但把盘上文件换成指向 Session A 的符号链接
    prepared_b = adapter.upload("isn-B", (_upload_input("f-b", a, client_filename="b.png"),))
    fact_b = prepared_b.accepted[0].fact
    assert fact_b.media_id == fact_a.media_id
    session_b = _session_dir(paths, "isn-B")
    file_b = os.path.join(session_b, "media", fact_b.media_id + ".png")
    os.unlink(file_b)
    os.symlink(file_a, file_b)
    # read_media 拒绝符号链接（路径越界解析，而非跟随读取另一个 Session 的内容）
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.read_media("isn-B", fact_b.media_id)
    assert exc_info.value.details["reason"] == "path_escape"
    # manifest 越界路径也稳定拒绝
    doc = json.loads(open(os.path.join(session_b, "canonical.manifest.json")).read())
    doc["media"][0]["staging_relative_path"] = "media/../../isn-A/media/" + fact_a.media_id + ".png"
    with open(os.path.join(session_b, "canonical.manifest.json"), "w") as handle:
        json.dump(doc, handle)
    with pytest.raises(InvalidStateError) as exc_info2:
        adapter.read_media("isn-B", fact_b.media_id)
    assert exc_info2.value.details["reason"] == "intake_manifest_corrupt"


# ── cleanup_session：幂等 / 未知条目零删除 / 符号链接 / 损坏 ──


def test_cleanup_session_idempotent(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    session_dir = _session_dir(paths, "isn-0001")
    assert os.path.isdir(session_dir)
    adapter.cleanup_session("isn-0001")
    assert not os.path.exists(session_dir)
    # 幂等：再次清理不抛错
    adapter.cleanup_session("isn-0001")
    assert not os.path.exists(session_dir)


def test_cleanup_unknown_entry_zero_deletion(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    session_dir = _session_dir(paths, "isn-0001")
    stray = os.path.join(session_dir, "stray.txt")
    with open(stray, "w") as handle:
        handle.write("extra")
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.cleanup_session("isn-0001")
    assert exc_info.value.details["reason"] == "unexpected_entry"
    # 零删除：manifest/media/stray 全部仍在
    assert os.path.exists(stray)
    assert os.path.exists(os.path.join(session_dir, "canonical.manifest.json"))
    assert os.path.isdir(os.path.join(session_dir, "media"))


def test_cleanup_symlink_entry_zero_deletion(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    session_dir = _session_dir(paths, "isn-0001")
    target = tmp_path / "keep"
    target.mkdir()
    os.symlink(target, os.path.join(session_dir, "media", "sneaky"))
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.cleanup_session("isn-0001")
    assert exc_info.value.details["reason"] == "unexpected_entry"
    # 无部分清理
    assert os.path.isdir(session_dir)
    assert len(_media_files(session_dir)) == 2  # 原媒体 + sneaky 符号链接仍在


def test_cleanup_corrupt_manifest_and_declared_missing_zero_deletion(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    adapter.upload("isn-0001", (_upload_input("f-a", _png()),))
    session_dir = _session_dir(paths, "isn-0001")
    with open(os.path.join(session_dir, "canonical.manifest.json"), "wb") as handle:
        handle.write(b"corrupt")
    with pytest.raises(InvalidStateError):
        adapter.cleanup_session("isn-0001")
    assert os.path.exists(os.path.join(session_dir, "canonical.manifest.json"))
    assert os.path.isdir(os.path.join(session_dir, "media"))


# ── strict manifest v1 合同违约（统一 intake_manifest_corrupt） ──


def _upload_single(adapter, paths, sid: str = "isn-0001") -> str:
    """上传一份合格 PNG，返回其 media_id（session 内留有一份合法 manifest）。"""
    prepared = adapter.upload(sid, (_upload_input("f-a", _png()),))
    return prepared.accepted[0].fact.media_id


def _session_manifest(paths, sid: str) -> dict:
    with open(os.path.join(_session_dir(paths, sid), "canonical.manifest.json")) as handle:
        return json.loads(handle.read())


def _write_manifest(paths, sid: str, text: str | bytes) -> None:
    manifest_path = os.path.join(_session_dir(paths, sid), "canonical.manifest.json")
    with open(manifest_path, "wb") as handle:
        handle.write(text if isinstance(text, bytes) else text.encode("utf-8"))


def _read_expect_corrupt(adapter, paths, sid: str, media_id: str) -> None:
    with pytest.raises(InvalidStateError) as exc_info:
        adapter.read_media(sid, media_id)
    assert exc_info.value.details["reason"] == "intake_manifest_corrupt"


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema_version": 1, "schema_version": 2}',  # 顶层重复键
    ],
)
def test_manifest_duplicate_key_rejected(tmp_path, raw: bytes) -> None:
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    _write_manifest(paths, "isn-0001", raw)
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema_version": NaN, "manifest_kind": "x"}',
        b'{"schema_version": Infinity, "manifest_kind": "x"}',
        b'{"schema_version": -Infinity, "manifest_kind": "x"}',
        b'{"schema_version": 1.0, "manifest_kind": "x"}',   # binary float
        b'{"schema_version": 1e999, "manifest_kind": "x"}',  # 溢出形态
    ],
)
def test_manifest_nonfinite_and_binary_float_rejected(tmp_path, raw: bytes) -> None:
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    _write_manifest(paths, "isn-0001", raw)
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)


def test_manifest_non_utf8_rejected(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    _write_manifest(paths, "isn-0001", b"\xff\xfe\x00 garbage")
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)


def test_manifest_wrong_kind_and_schema_rejected(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    doc = _session_manifest(paths, "isn-0001")
    # 错误 manifest_kind
    bad_kind = dict(doc)
    bad_kind["manifest_kind"] = "some.other.kind"
    _write_manifest(paths, "isn-0001", json.dumps(bad_kind))
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)
    # 错误 / 非整数 schema_version
    for bad_schema in (2, "1", 1.0):
        bad = dict(doc)
        bad["schema_version"] = bad_schema
        _write_manifest(paths, "isn-0001", json.dumps(bad))
        _read_expect_corrupt(adapter, paths, "isn-0001", media_id)


def test_manifest_unknown_or_missing_top_key_rejected(tmp_path) -> None:
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    doc = _session_manifest(paths, "isn-0001")
    unknown = dict(doc)
    unknown["extra_top"] = True
    _write_manifest(paths, "isn-0001", json.dumps(unknown))
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)
    missing = dict(doc)
    del missing["near_duplicates"]
    _write_manifest(paths, "isn-0001", json.dumps(missing))
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)
    # 集合字段必须是 list
    non_list = dict(doc)
    non_list["media"] = {}
    _write_manifest(paths, "isn-0001", json.dumps(non_list))
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)


@pytest.mark.parametrize("mutate", [
    lambda e: e.pop("normalized_sha256"),                      # 缺字段
    lambda e: e.__setitem__("media_id", 5),                    # 非法类型
    lambda e: e.__setitem__("media_id", "m_/../../etc/passwd"),  # 非不透明 token
    lambda e: e.__setitem__("staging_relative_path", "media/../x.png"),  # 越出 media/ 单段
    lambda e: e.__setitem__("staging_relative_path", "outside/x.png"),
    lambda e: e.__setitem__("staging_relative_path", 7),            # 非 str
    lambda e: e.__setitem__("staging_relative_path", None),         # null
    lambda e: e.__setitem__("staging_relative_path", ""),          # 空串
    lambda e: e.__setitem__("staging_relative_path", "media/evil\\path.png"),  # 反斜杠
    lambda e: e.__setitem__("width", -1),                      # 非负 int 违约
    lambda e: e.__setitem__("normalized_sha256", "ABC"),       # 非法 hash（非 64 小写 hex）
    lambda e: e.__setitem__("normalized_sha256", "a" * 63),    # 长度不足
    lambda e: e.__setitem__("raw_sha256", "Z" + "a" * 63),     # 含大写
    lambda e: e.__setitem__("extra", True),                    # 多余字段
])
def test_manifest_invalid_media_entry_rejected(tmp_path, mutate) -> None:
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    doc = _session_manifest(paths, "isn-0001")
    entry = dict(doc["media"][0])
    mutate(entry)
    doc["media"] = [entry]
    _write_manifest(paths, "isn-0001", json.dumps(doc))
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)


# ── 问题码映射（MEDIA_ENCODE_FAILED / TYPE_UNSUPPORTED / STAGING / PATH） ──


def test_problem_code_mapping_to_issue_codes() -> None:
    assert _upload_module._issue_code(ProblemCode.MEDIA_ENCODE_FAILED) \
        == UploadIssueCode.PROCESSING_FAILED
    assert _upload_module._issue_code(ProblemCode.TYPE_UNSUPPORTED) \
        == UploadIssueCode.FORMAT_UNSUPPORTED
    assert _upload_module._issue_code(ProblemCode.STAGING_WRITE_FAILED) \
        == UploadIssueCode.PROCESSING_FAILED
    assert _upload_module._issue_code(ProblemCode.PATH_ESCAPE) \
        == UploadIssueCode.PROCESSING_FAILED
    # 既有稳定映射保持不变
    assert _upload_module._issue_code(ProblemCode.TYPE_UNDECODABLE) \
        == UploadIssueCode.DECODE_FAILED
    assert _upload_module._issue_code(ProblemCode.TYPE_EMPTY) == UploadIssueCode.EMPTY
    # 未知/缺失 → 回退 PROCESSING_FAILED
    assert _upload_module._issue_code(ProblemCode.PATH_DUPLICATE) \
        == UploadIssueCode.PROCESSING_FAILED
    assert _upload_module._issue_code(None) == UploadIssueCode.PROCESSING_FAILED


@pytest.mark.parametrize(
    "raw",
    [
        # schema_version 使用超过解释器整数字面量上限的超长整数
        lambda: ('{"schema_version": ' + "9" * 5000
                 + ', "manifest_kind": "x", "media": [], "exact_duplicates": [], "near_duplicates": []}').encode("utf-8"),
        # media entry 的整数字段（width）使用超长整数
        lambda: ('{"schema_version": 1, "manifest_kind": "x", '
                 + '"media": [{"index": 0, "media_id": "m_' + "a" * 64 + '", '
                 + '"original_path": "x.png", "staging_relative_path": "media/x.png", '
                 + '"detected_mime": "image/png", "width": ' + "9" * 5000 + ', '
                 + '"height": 100, "raw_sha256": "' + "a" * 64 + '", '
                 + '"normalized_sha256": "' + "b" * 64 + '"}], '
                 + '"exact_duplicates": [], "near_duplicates": []}').encode("utf-8"),
    ],
)
def test_manifest_oversized_integer_literal_rejected(tmp_path, raw) -> None:
    # json.loads 对超过 sys.get_int_max_str_digits 的整数字面量抛 ValueError；
    # 必须统一映射 intake_manifest_corrupt，不让内建异常外逸。
    adapter, paths = _adapter(tmp_path)
    media_id = _upload_single(adapter, paths)
    _write_manifest(paths, "isn-0001", raw())
    _read_expect_corrupt(adapter, paths, "isn-0001", media_id)
