"""V2 S3-01 contracts: frozen DTOs, stable problem codes, path/staging gates.

Only tmp_path fixtures and synthetic in-memory content are used.  No network,
no workspace/state/secrets/logs access.  This module locks the *public* data
contract so later stages (Application / S3-03) can rely on it.
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from product_ingest import (
    BatchLimits,
    BatchResult,
    ControlledMediaEntry,
    ExactDuplicateRecord,
    FileResult,
    ItemStatus,
    NearDuplicateWarning,
    ProblemCode,
    UploadItem,
)
from product_ingest.contracts import PROBLEM_DETAILS
from product_ingest.intake import (
    InvalidStagingRootError,
    IntakeService,
    StagingWriteError,
    atomic_write_staged,
    validate_client_path,
    validate_staging_root,
)


# ── Stable enums / problem codes ──


def test_problem_codes_are_stable_string_values() -> None:
    expected = [
        "STAGING_ROOT_INVALID",
        "PATH_EMPTY",
        "PATH_ABSOLUTE",
        "PATH_BACKSLASH",
        "PATH_NUL",
        "PATH_DOT",
        "PATH_DOTDOT",
        "PATH_EMPTY_SEGMENT",
        "PATH_DUPLICATE",
        "PATH_ESCAPE",
        "TYPE_EMPTY",
        "TYPE_EXTENSION_UNSUPPORTED",
        "TYPE_MIME_EXTENSION_MISMATCH",
        "TYPE_FORMAT_MISMATCH",
        "TYPE_UNSUPPORTED",
        "TYPE_UNDECODABLE",
        "GEOMETRY_LANDSCAPE",
        "GEOMETRY_MIN_SIDE",
        "LIMIT_FILE_COUNT",
        "LIMIT_FILE_BYTES",
        "LIMIT_TOTAL_BYTES",
        "MEDIA_ENCODE_FAILED",
        "STAGING_WRITE_FAILED",
    ]
    assert [c.value for c in ProblemCode] == expected
    # every member must equal its own name (stable wire value).
    for code in ProblemCode:
        assert code.value == code.name
    assert ItemStatus.ACCEPTED.value == "ACCEPTED"
    assert ItemStatus.REJECTED.value == "REJECTED"


def test_problem_details_map_covers_every_code() -> None:
    assert set(PROBLEM_DETAILS) == set(ProblemCode)
    for code, detail in PROBLEM_DETAILS.items():
        assert isinstance(detail, str) and detail
        # details must never embed absolute paths, backslashes or bytes blobs.
        assert "\\" not in detail
        assert "/private/" not in detail and "/tmp/" not in detail


def test_dtos_are_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        UploadItem("a.png", "image/png", b"x").content = b"y"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        FileResult(0, ItemStatus.ACCEPTED, "a.png", None, None, None, None, None, None, None, None, None, None).status = (  # type: ignore[misc]
            ItemStatus.REJECTED
        )
    with pytest.raises(FrozenInstanceError):
        BatchResult((), (), (), (), b"{}").results = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ControlledMediaEntry(0, "m_a", "a.png", "media/m_a.png", "image/png", 800, 800, "s", "s").media_id = "x"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ExactDuplicateRecord("m_a", "a.png", ("b.png",)).kept_media_id = "x"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        NearDuplicateWarning("m_a", "m_b", 3).hamming_distance = 4  # type: ignore[misc]


def test_batch_limits_defaults_are_positive() -> None:
    limits = BatchLimits()
    assert limits.max_files > 0
    assert limits.max_file_bytes > 0
    assert limits.max_total_bytes > 0
    assert limits.max_total_bytes >= limits.max_file_bytes


def test_batch_limits_reject_non_positive_values() -> None:
    with pytest.raises(ValueError):
        BatchLimits(max_files=0)
    with pytest.raises(ValueError):
        BatchLimits(max_file_bytes=-1)
    with pytest.raises(ValueError):
        BatchLimits(max_total_bytes=0)


def test_batch_limits_reject_non_int_and_bool_limits() -> None:
    # bool 是 int 子类，不得当作整数 limit；非 int（含 float/str）同样拒绝。
    for kwargs in (
        {"max_files": True},
        {"max_files": 1.5},
        {"max_files": "40"},
        {"max_file_bytes": True},
        {"max_file_bytes": 20.5},
        {"max_file_bytes": None},  # type: ignore[dict-item]
        {"max_total_bytes": True},
        {"max_total_bytes": 0.5},
    ):
        with pytest.raises(TypeError):
            BatchLimits(**kwargs)  # type: ignore[arg-type]


def test_upload_item_rejects_wrong_input_types() -> None:
    with pytest.raises(TypeError):
        UploadItem(None, "image/png", b"x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        UploadItem(42, "image/png", b"x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        UploadItem("a.png", None, b"x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        UploadItem("a.png", 7, b"x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        UploadItem("a.png", "image/png", "not-bytes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        UploadItem("a.png", "image/png", bytearray(b"x"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        UploadItem("a.png", "image/png", None)  # type: ignore[arg-type]


# ── Client relative path gate (pure function) ──


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("", ProblemCode.PATH_EMPTY),
        ("/abs/foto.png", ProblemCode.PATH_ABSOLUTE),
        ("a/b.png/", ProblemCode.PATH_EMPTY_SEGMENT),
        ("a//b.png", ProblemCode.PATH_EMPTY_SEGMENT),
        ("a/b//c.png", ProblemCode.PATH_EMPTY_SEGMENT),
        ("./foto.png", ProblemCode.PATH_DOT),
        ("a/./b.png", ProblemCode.PATH_DOT),
        (".", ProblemCode.PATH_DOT),
        ("..", ProblemCode.PATH_DOTDOT),
        ("fotos/../hero.png", ProblemCode.PATH_DOTDOT),
        ("a/../../b.png", ProblemCode.PATH_DOTDOT),
        ("foto\\hero.png", ProblemCode.PATH_BACKSLASH),
        ("\\server\\share\\x.png", ProblemCode.PATH_BACKSLASH),
        ("a\x00b.png", ProblemCode.PATH_NUL),
        ("C:/foto.png", ProblemCode.PATH_ABSOLUTE),
    ],
)
def test_validate_client_path_rejects(path: str, code: ProblemCode) -> None:
    assert validate_client_path(path) == code


@pytest.mark.parametrize(
    "path",
    [
        "foto.png",
        "fotos/hero.jpg",
        "product-1/front/IMG_0001.PNG",
        "x/y/z/deep.webp",
        "dir/name with spaces.png",
        "照片/主图.png",
        "a.b/c.d/e.png",
        "foto.jpeg",
    ],
)
def test_validate_client_path_accepts_clean_relative_paths(path: str) -> None:
    assert validate_client_path(path) is None


@pytest.mark.parametrize(
    "bad",
    [None, 1, 1.5, b"a/b.png", ["a.png"], {"p": "a.png"}, True],
)
def test_validate_client_path_rejects_non_str_inputs(bad) -> None:
    with pytest.raises(TypeError):
        validate_client_path(bad)  # type: ignore[arg-type]


# ── Staging root gate ──


def test_validate_staging_root_accepts_empty_dir(tmp_path: Path) -> None:
    root = tmp_path / "iso"
    root.mkdir()
    validate_staging_root(root)


def test_validate_staging_root_rejects_missing_root(tmp_path: Path) -> None:
    with pytest.raises(InvalidStagingRootError):
        validate_staging_root(tmp_path / "missing")


def test_validate_staging_root_rejects_plain_file_root(tmp_path: Path) -> None:
    root = tmp_path / "iso"
    root.write_bytes(b"not a dir")
    with pytest.raises(InvalidStagingRootError):
        validate_staging_root(root)


def test_validate_staging_root_rejects_symlink_root(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link-root"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(InvalidStagingRootError):
        validate_staging_root(link)


def test_validate_staging_root_rejects_non_empty_root(tmp_path: Path) -> None:
    root = tmp_path / "iso"
    root.mkdir()
    (root / "stray.txt").write_text("x")
    with pytest.raises(InvalidStagingRootError):
        validate_staging_root(root)


# ── Low-level atomic staged writer ──


def test_atomic_write_staged_writes_under_root(tmp_path: Path) -> None:
    root = tmp_path / "iso"
    root.mkdir()
    data = b"\x89PNG-fake-content"
    atomic_write_staged(root, ("media", "m_abc123.png"), data)
    target = root / "media" / "m_abc123.png"
    assert target.read_bytes() == data
    # no temp leftovers
    assert [p.name for p in (root / "media").iterdir()] == ["m_abc123.png"]


@pytest.mark.parametrize(
    "segments",
    [
        ("media", "..", "x.png"),
        ("media", ".", "x.png"),
        ("media", "", "x.png"),
        ("media", "a/b.png"),
        ("media", "a\\b.png"),
        ("media", "a\x00b.png"),
    ],
)
def test_atomic_write_staged_rejects_unsafe_segments(
    tmp_path: Path, segments: tuple[str, ...]
) -> None:
    root = tmp_path / "iso"
    root.mkdir()
    with pytest.raises(ValueError):
        atomic_write_staged(root, segments, b"data")
    assert list(root.iterdir()) == []


def test_atomic_write_staged_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "iso"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "media").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StagingWriteError) as exc_info:
        atomic_write_staged(root, ("media", "m_x.png"), b"data")
    assert exc_info.value.code == ProblemCode.PATH_ESCAPE
    assert list(outside.iterdir()) == []


def test_atomic_write_staged_leaves_no_partial_file_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    root = tmp_path / "iso"
    root.mkdir()
    (root / "media").mkdir()

    def _boom(src: str, dst: str) -> None:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(StagingWriteError) as exc_info:
        atomic_write_staged(root, ("media", "m_x.png"), b"data")
    assert exc_info.value.code == ProblemCode.STAGING_WRITE_FAILED
    media_dir = root / "media"
    assert [p.name for p in media_dir.iterdir()] == []
    assert not (media_dir / "m_x.png").exists()


# ── Public API presence ──


def test_public_api_surface() -> None:
    from product_ingest import (
        IntakeService,  # noqa: F401
        InvalidStagingRootError,  # noqa: F401
        StagingWriteError,  # noqa: F401
        decode_image,  # noqa: F401
        render_normalized,  # noqa: F401
    )

    service = IntakeService()
    assert isinstance(service.limits, BatchLimits)


# ── process() 入口 fail-closed 类型校验 ──


def _empty_root(tmp_path: Path) -> Path:
    root = tmp_path / "iso"
    root.mkdir()
    return root


def test_process_rejects_wrong_uploads_and_root_types(tmp_path: Path) -> None:
    service = IntakeService()
    root = _empty_root(tmp_path)
    good = UploadItem("a.png", "image/png", b"x")

    with pytest.raises(TypeError):
        service.process(None, root)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        service.process(good, root)  # type: ignore[arg-type]  # 单个 UploadItem 不是序列
    with pytest.raises(TypeError):
        service.process("a.png", root)  # type: ignore[arg-type]  # str 是字符序列
    with pytest.raises(TypeError):
        service.process([good, "junk"], root)  # type: ignore[list-item]
    with pytest.raises(TypeError):
        service.process([good, None], root)  # type: ignore[list-item]
    with pytest.raises(TypeError):
        service.process([good], None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        service.process([good], 123)  # type: ignore[arg-type]
    with pytest.raises(InvalidStagingRootError):
        service.process([good], Path("missing"))  # root 必须存在且为空（原有门禁）


def test_process_accepts_tuple_and_list_uploads(tmp_path: Path) -> None:
    service = IntakeService()
    root = _empty_root(tmp_path)
    item = UploadItem("a.png", "image/png", b"\x89PNG garbage")
    # 类型通过门禁后进入确定性处理：即使内容无效也不抛类型错误
    result = service.process([item], root)
    assert len(result.results) == 1
    assert result.results[0].status is ItemStatus.REJECTED
    assert result.results[0].problem_code is ProblemCode.TYPE_UNDECODABLE


class _Fspath:
    """自定义 os.PathLike：产出 str 或 bytes（视 value 而定）。"""

    def __init__(self, value) -> None:
        self._value = value

    def __fspath__(self):
        return self._value


def test_process_accepts_str_and_pathlike_staging_root(tmp_path: Path) -> None:
    # 统一入口语义：str 与产出 str 的 PathLike 必须安全转成 pathlib.Path 后正常处理。
    service = IntakeService()
    item = UploadItem("a.png", "image/png", b"not-an-image")
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    r3 = tmp_path / "r3"
    r1.mkdir()
    r2.mkdir()
    r3.mkdir()
    by_path = service.process([item], r1)
    by_str = service.process([item], str(r2))
    by_fs = service.process([item], _Fspath(str(r3)))
    codes = [r.results[0].problem_code for r in (by_path, by_str, by_fs)]
    assert codes == [ProblemCode.TYPE_UNDECODABLE] * 3


@pytest.mark.parametrize(
    "bad_root",
    [
        b"/tmp/iso",  # bytes 拒绝
        None,
        123,
        3.5,
        "",  # 空串（Path("") == "."，必须显式拒绝）
        _Fspath(b"/tmp/iso"),  # PathLike 产出 bytes 拒绝
    ],
)
def test_process_rejects_invalid_staging_root_types(
    tmp_path: Path, bad_root
) -> None:
    service = IntakeService()
    item = UploadItem("a.png", "image/png", b"x")
    with pytest.raises(TypeError):
        service.process([item], bad_root)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_root",
    [
        "/tmp/some-dir",
        b"/tmp/some-dir",
        123,
        None,
        _Fspath("/tmp/some-dir"),
    ],
)
def test_validate_staging_root_rejects_non_path_inputs(bad_root) -> None:
    # 公共入口明确只接受 pathlib.Path；其它类型（含 str/PathLike）稳定 TypeError。
    with pytest.raises(TypeError):
        validate_staging_root(bad_root)  # type: ignore[arg-type]


def test_intake_service_limits_only_accepts_none_or_batch_limits() -> None:
    assert IntakeService().limits == BatchLimits()
    custom = BatchLimits(max_files=3)
    assert IntakeService(custom).limits is custom
    # 不得把 falsy 伪对象当默认；非 BatchLimits 一律稳定 TypeError。
    for bad in (object(), "40", 0, False, [], 5, 5.0):
        with pytest.raises(TypeError):
            IntakeService(bad)  # type: ignore[arg-type]
