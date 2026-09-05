"""V2 S3-01 batch semantics + canonical manifest through IntakeService.

Covers input-order results, exact/near duplicate handling, staging writes,
batch limits, canonical manifest JSON (no absolute paths / bytes) and staged
file/hash consistency.  Synthetic in-memory images only.
"""
from __future__ import annotations

import hashlib
import json
import os
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from product_ingest import (
    BatchLimits,
    IntakeService,
    ItemStatus,
    ProblemCode,
    UploadItem,
)


# ── helpers ──


def _png(
    size: tuple[int, int] = (1000, 1200),
    color: tuple[int, int, int] = (10, 90, 200),
    optimize: bool = False,
) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG", optimize=optimize)
    return buf.getvalue()


def _jpg(color: tuple[int, int, int] = (90, 10, 200)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1000, 1200), color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _item(path: str, content: bytes, mime: str | None = None) -> UploadItem:
    if mime is None:
        ext = Path(path).suffix.lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}[ext]
    return UploadItem(path, mime, content)


def _process(uploads, root, limits: BatchLimits | None = None):
    return IntakeService(limits or BatchLimits()).process(list(uploads), root)


def _media_files(root: Path) -> list[Path]:
    media_dir = root / "media"
    if not media_dir.is_dir():
        return []
    return sorted(media_dir.iterdir())


# ── ordering & basic acceptance ──


def test_results_ordered_by_input_and_accepted(tmp_path: Path) -> None:
    a, b, c = _png(color=(1, 1, 1)), _jpg(color=(2, 2, 2)), _png(color=(3, 3, 3), size=(800, 900))
    result = _process(
        [_item("a.png", a), _item("b.jpg", b), _item("c.png", c)], tmp_path
    )
    assert [r.index for r in result.results] == [0, 1, 2]
    assert [r.status for r in result.results] == [
        ItemStatus.ACCEPTED,
        ItemStatus.ACCEPTED,
        ItemStatus.ACCEPTED,
    ]
    assert len(result.controlled_media) == 3
    assert [m.original_path for m in result.controlled_media] == ["a.png", "b.jpg", "c.png"]
    assert [m.index for m in result.controlled_media] == [0, 1, 2]
    assert len(_media_files(tmp_path)) == 3


def test_media_ids_are_content_derived_and_stable(tmp_path: Path) -> None:
    content = _png()
    first_root = tmp_path / "r1"
    second_root = tmp_path / "r2"
    first_root.mkdir()
    second_root.mkdir()
    first = _process([_item("a.png", content)], first_root)
    second = _process([_item("b.png", content)], second_root)
    assert first.controlled_media[0].media_id == second.controlled_media[0].media_id
    # 内容寻址 ID = 完整 SHA-256（无截断，避免不同内容前缀碰撞）
    assert first.controlled_media[0].media_id == "m_" + hashlib.sha256(content).hexdigest()
    assert len(first.controlled_media[0].media_id) == 2 + 64
    assert first.controlled_media[0].staging_relative_path == (
        "media/" + first.controlled_media[0].media_id + ".png"
    )


def test_mixed_accepted_and_rejected_same_batch(tmp_path: Path) -> None:
    good = _png()
    landscape = _png(size=(1200, 800))
    below_min = _png(size=(500, 900))
    bad_ext = _png()
    result = _process(
        [
            _item("good.png", good),
            _item("wide.png", landscape),
            _item("small.png", below_min),
            _item("nope.gif", bad_ext, "image/gif"),
        ],
        tmp_path,
    )
    assert [r.status for r in result.results] == [
        ItemStatus.ACCEPTED,
        ItemStatus.REJECTED,
        ItemStatus.REJECTED,
        ItemStatus.REJECTED,
    ]
    codes = [r.problem_code for r in result.results if r.status is ItemStatus.REJECTED]
    assert codes == [
        ProblemCode.GEOMETRY_LANDSCAPE,
        ProblemCode.GEOMETRY_MIN_SIDE,
        ProblemCode.TYPE_EXTENSION_UNSUPPORTED,
    ]
    assert len(result.controlled_media) == 1
    assert result.controlled_media[0].original_path == "good.png"
    # only accepted files staged
    assert [p.name for p in _media_files(tmp_path)] == [
        "m_" + hashlib.sha256(good).hexdigest() + ".png"
    ]
    assert (tmp_path / "canonical.manifest.json").exists()


def test_all_invalid_batch_returns_stable_empty_result(tmp_path: Path) -> None:
    result = _process(
        [
            _item("a.gif", b"x", "image/gif"),
            _item("b.png", b"garbage", "image/png"),
            _item("c.jpg", _png(), "image/jpeg"),
        ],
        tmp_path,
    )
    assert len(result.results) == 3
    assert all(r.status is ItemStatus.REJECTED for r in result.results)
    assert result.controlled_media == ()
    assert result.exact_duplicates == ()
    assert result.near_duplicates == ()
    assert _media_files(tmp_path) == []
    manifest = json.loads(result.manifest.decode("utf-8"))
    assert manifest["media"] == []
    assert (tmp_path / "canonical.manifest.json").exists()


def test_empty_batch_stable(tmp_path: Path) -> None:
    result = _process([], tmp_path)
    assert result.results == ()
    assert result.controlled_media == ()
    assert json.loads(result.manifest.decode("utf-8"))["media"] == []


# ── exact duplicates (SHA-256) ──


def test_exact_duplicate_stored_once_with_duplicate_of(tmp_path: Path) -> None:
    content = _png()
    result = _process(
        [_item("original/foto.png", content), _item("copy/foto.png", content)],
        tmp_path,
    )
    first, second = result.results
    assert first.status is ItemStatus.ACCEPTED
    assert second.status is ItemStatus.ACCEPTED
    assert second.duplicate_of == first.media_id
    assert second.staging_relative_path is None
    assert second.normalized_sha256 is None
    assert len(result.controlled_media) == 1
    assert len(_media_files(tmp_path)) == 1
    (dup_record,) = result.exact_duplicates
    assert dup_record.kept_media_id == first.media_id
    assert dup_record.kept_original_path == "original/foto.png"
    assert dup_record.duplicate_original_paths == ("copy/foto.png",)


def test_duplicate_same_path_rejected_not_deduped(tmp_path: Path) -> None:
    # identical bytes but the same client path twice = ambiguous, rejected.
    content = _png()
    result = _process(
        [_item("same.png", content), _item("same.png", content)], tmp_path
    )
    assert result.results[0].status is ItemStatus.ACCEPTED
    second = result.results[1]
    assert second.status is ItemStatus.REJECTED
    assert second.problem_code is ProblemCode.PATH_DUPLICATE
    assert len(result.controlled_media) == 1
    assert result.exact_duplicates == ()


def test_rejected_first_occurrence_does_not_block_second(tmp_path: Path) -> None:
    content = _png()
    result = _process(
        [
            _item("broken.png", b"not an image", "image/png"),
            _item("valid.png", content),
        ],
        tmp_path,
    )
    assert result.results[0].status is ItemStatus.REJECTED
    assert result.results[1].status is ItemStatus.ACCEPTED
    assert len(result.controlled_media) == 1


# ── near duplicates (perceptual hash) ──


def test_near_duplicate_warns_but_keeps_both(tmp_path: Path) -> None:
    # Same pixels, different byte streams: raw SHA differs, dHash identical.
    a = _png(optimize=False)
    b = _png(optimize=True)
    assert a != b
    assert hashlib.sha256(a).hexdigest() != hashlib.sha256(b).hexdigest()
    result = _process([_item("one.png", a), _item("two.png", b)], tmp_path)
    assert [r.status for r in result.results] == [ItemStatus.ACCEPTED, ItemStatus.ACCEPTED]
    assert len(result.controlled_media) == 2
    assert len(_media_files(tmp_path)) == 2
    (warning,) = result.near_duplicates
    assert {warning.left_media_id, warning.right_media_id} == {
        result.controlled_media[0].media_id,
        result.controlled_media[1].media_id,
    }
    assert warning.hamming_distance >= 0
    assert warning.hamming_distance <= 64


def test_distinct_images_produce_no_warning(tmp_path: Path) -> None:
    # Two random-noise images are far apart in dHash space.
    import random

    rng = random.Random(20260905)
    bufs = []
    for _ in range(2):
        img = Image.new("RGB", (1000, 1200))
        img.putdata([(rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255)) for _ in range(1000 * 1200)])
        buf = BytesIO()
        img.save(buf, "PNG")
        bufs.append(buf.getvalue())
    result = _process(
        [_item("noise1.png", bufs[0]), _item("noise2.png", bufs[1])], tmp_path
    )
    assert len(result.controlled_media) == 2
    if result.near_duplicates:
        for w in result.near_duplicates:
            assert w.hamming_distance > 10


# ── batch limits（整批上传门禁：max_files / max_total_bytes） ──


def test_batch_file_count_limit_rejects_whole_batch_without_writes(
    tmp_path: Path,
) -> None:
    # 文件数超限是整批门禁：任一超限即整批拒绝，不写任何媒体/manifest。
    content_a = _png(color=(1, 0, 0))
    content_b = _png(color=(0, 1, 0))
    result = _process(
        [_item("a.png", content_a), _item("b.png", content_b)],
        tmp_path,
        BatchLimits(max_files=1),
    )
    assert [r.status for r in result.results] == [
        ItemStatus.REJECTED,
        ItemStatus.REJECTED,
    ]
    assert [r.problem_code for r in result.results] == [
        ProblemCode.LIMIT_FILE_COUNT,
        ProblemCode.LIMIT_FILE_COUNT,
    ]
    assert [r.index for r in result.results] == [0, 1]
    assert all(r.problem_detail for r in result.results)
    assert result.controlled_media == ()
    assert result.exact_duplicates == ()
    assert result.near_duplicates == ()
    # 不写任何文件：无 media、无 manifest
    assert _media_files(tmp_path) == []
    assert list(tmp_path.iterdir()) == []
    assert json.loads(result.manifest.decode("utf-8"))["media"] == []


def test_batch_total_limit_rejects_whole_batch_without_writes(
    tmp_path: Path,
) -> None:
    a = _png(color=(1, 0, 0))
    b = _png(color=(0, 1, 0))
    total = len(a) + len(b)
    result = _process(
        [_item("a.png", a), _item("b.png", b)],
        tmp_path,
        BatchLimits(max_total_bytes=total - 1),
    )
    assert [r.status for r in result.results] == [
        ItemStatus.REJECTED,
        ItemStatus.REJECTED,
    ]
    assert [r.problem_code for r in result.results] == [
        ProblemCode.LIMIT_TOTAL_BYTES,
        ProblemCode.LIMIT_TOTAL_BYTES,
    ]
    assert result.controlled_media == ()
    assert _media_files(tmp_path) == []
    assert list(tmp_path.iterdir()) == []
    assert json.loads(result.manifest.decode("utf-8"))["media"] == []


def test_total_bytes_counts_duplicates_and_invalid_files(
    tmp_path: Path,
) -> None:
    # max_total_bytes 统计所有提交 bytes：重复文件与无效文件都计入，不能绕过。
    a = _png(color=(1, 0, 0))
    duplicate = a  # 完全重复内容
    invalid = b"this is not an image at all"  # 无效格式
    # limit 只允许单独提交 a，任何多提交（dup/bad 的 bytes 也计入）都会整批超限
    limit = len(a) + len(duplicate) + len(invalid) - 1
    assert limit >= len(a)  # 单独 a 不超限
    result = _process(
        [
            _item("a.png", a),
            _item("dup.png", duplicate),
            _item("bad.png", invalid, "image/png"),
        ],
        tmp_path,
        BatchLimits(max_total_bytes=limit),
    )
    assert [r.problem_code for r in result.results] == [
        ProblemCode.LIMIT_TOTAL_BYTES,
        ProblemCode.LIMIT_TOTAL_BYTES,
        ProblemCode.LIMIT_TOTAL_BYTES,
    ]
    assert result.controlled_media == ()
    assert _media_files(tmp_path) == []
    assert list(tmp_path.iterdir()) == []

    # sanity：单独 a 在相同 limit 下正常通过（证明上面是 dup/bad 的 bytes 导致超限）
    ok_root = tmp_path / "ok"
    ok_root.mkdir()
    ok = _process(
        [_item("a.png", a)], ok_root, BatchLimits(max_total_bytes=limit)
    )
    assert ok.results[0].status is ItemStatus.ACCEPTED


def test_limit_file_bytes_rejects_per_file_but_keeps_rest(
    tmp_path: Path,
) -> None:
    # 单文件 max_file_bytes 仍是逐项拒绝：其它合格文件可继续入库。
    big = _png(color=(1, 0, 0))
    small = _png(color=(0, 1, 0), size=(800, 800))
    assert len(big) > len(small)
    result = _process(
        [_item("big.png", big), _item("small.png", small)],
        tmp_path,
        BatchLimits(max_file_bytes=len(big) - 1),
    )
    assert result.results[0].status is ItemStatus.REJECTED
    assert result.results[0].problem_code is ProblemCode.LIMIT_FILE_BYTES
    assert result.results[1].status is ItemStatus.ACCEPTED
    assert len(result.controlled_media) == 1
    assert len(_media_files(tmp_path)) == 1


# ── staging failure containment ──


def test_staging_write_failure_rejects_item_without_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _png(color=(1, 0, 0))
    b = _png(color=(0, 1, 0))

    def _boom(src: str, dst: str) -> None:
        # 只让 media 落盘失败；canonical manifest 落盘保持成功，批次才能返回。
        if os.path.basename(dst) != "canonical.manifest.json":
            raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)
    result = IntakeService().process(
        [_item("a.png", a), _item("b.png", b)], tmp_path
    )
    (first, second) = result.results
    assert first.status is ItemStatus.REJECTED
    assert first.problem_code is ProblemCode.STAGING_WRITE_FAILED
    assert second.status is ItemStatus.REJECTED
    assert second.problem_code is ProblemCode.STAGING_WRITE_FAILED
    assert result.controlled_media == ()
    assert _media_files(tmp_path) == []
    for leftover in (tmp_path / "media").iterdir():
        assert not leftover.name.startswith(".tmp-")


# ── canonical manifest ──


def test_manifest_content_and_no_absolute_path_leaks(tmp_path: Path) -> None:
    good = _png()
    dup = _png()
    near = _png(optimize=True)  # same pixels as good, different bytes
    result = _process(
        [
            _item("dir/a.png", good),
            _item("dir/b.png", dup),
            _item("dir/c.png", near),
            _item("dir/bad.gif", b"xx", "image/gif"),
        ],
        tmp_path,
    )
    doc = json.loads(result.manifest.decode("utf-8"))
    assert doc["schema_version"] == 1
    assert doc["manifest_kind"] == "product_ingest.intake.v1"
    assert [m["original_path"] for m in doc["media"]] == [
        "dir/a.png",
        "dir/c.png",
    ]
    assert [m["index"] for m in doc["media"]] == [0, 2]
    first, third = doc["media"]
    assert first["raw_sha256"] == hashlib.sha256(good).hexdigest()
    assert first["normalized_sha256"]
    assert first["detected_mime"] == "image/png"
    assert first["width"] == 1000 and first["height"] == 1200
    # 内容寻址 media_id 使用完整 SHA-256（无截断），staging 路径与之一致
    assert first["media_id"] == "m_" + first["raw_sha256"]
    assert len(first["media_id"]) == 2 + 64
    assert first["staging_relative_path"] == f"media/{first['media_id']}.png"
    assert third["media_id"] == "m_" + third["raw_sha256"]
    assert len(doc["exact_duplicates"]) == 1
    assert doc["exact_duplicates"][0]["duplicate_original_paths"] == ["dir/b.png"]
    assert len(doc["near_duplicates"]) == 1

    raw_text = result.manifest.decode("utf-8")
    assert str(tmp_path) not in raw_text  # no absolute staging path
    assert "/private/" not in raw_text and "/tmp/" not in raw_text
    assert ".." not in raw_text
    assert "\\" not in raw_text
    # deterministic: byte-identical on repeat (fresh isolation root per batch)
    second_root = tmp_path / "r2"
    second_root.mkdir()
    again = _process(
        [
            _item("dir/a.png", good),
            _item("dir/b.png", dup),
            _item("dir/c.png", near),
            _item("dir/bad.gif", b"xx", "image/gif"),
        ],
        second_root,
    )
    assert again.manifest == result.manifest

    # manifest on disk matches result bytes
    assert (tmp_path / "canonical.manifest.json").read_bytes() == result.manifest


def test_manifest_staged_files_are_hash_consistent(tmp_path: Path) -> None:
    content = _png()
    result = _process([_item("a.png", content)], tmp_path)
    doc = json.loads(result.manifest.decode("utf-8"))
    (entry,) = doc["media"]
    staged = tmp_path / entry["staging_relative_path"]
    assert staged.is_file()
    assert hashlib.sha256(staged.read_bytes()).hexdigest() == entry["normalized_sha256"]
