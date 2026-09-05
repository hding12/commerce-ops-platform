"""V2 S3-01 media gates: decode, orientation, geometry, metadata stripping.

Tests exercise decode_image()/render_normalized() directly and the full
IntakeService path for extension/MIME/format/geometry rejections.  All images
are synthesized in memory; no network / workspace access.
"""
from __future__ import annotations

import hashlib
import itertools
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, PngImagePlugin

from product_ingest import (
    BatchLimits,
    IntakeService,
    ItemStatus,
    ProblemCode,
    UploadItem,
    decode_image,
    render_normalized,
)
from product_ingest.media import MediaProcessingError

_ISO_COUNTER = itertools.count()


# ── Synthetic image builders ──


def _png(
    size: tuple[int, int] = (1000, 1200),
    color: tuple[int, int, int] = (200, 30, 30),
    mode: str = "RGB",
    optimize: bool = False,
) -> bytes:
    buf = BytesIO()
    Image.new(mode, size, color).save(buf, "PNG", optimize=optimize)
    return buf.getvalue()


def _png_with_alpha(size: tuple[int, int] = (1000, 1200)) -> bytes:
    img = Image.new("RGBA", size, (10, 200, 10, 128))
    buf = BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _jpeg(
    size: tuple[int, int] = (1000, 1200),
    color: tuple[int, int, int] = (30, 60, 200),
    quality: int = 95,
    exif: bytes | None = None,
    dpi: tuple[int, int] | None = None,
) -> bytes:
    img = Image.new("RGB", size, color)
    buf = BytesIO()
    kw: dict = {"quality": quality}
    if exif is not None:
        kw["exif"] = exif
    if dpi is not None:
        img.info["dpi"] = dpi
        kw["dpi"] = dpi
    img.save(buf, "JPEG", **kw)
    return buf.getvalue()


def _webp(
    size: tuple[int, int] = (1000, 1200),
    color: tuple[int, int, int] = (40, 40, 40),
) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "WEBP", lossless=True)
    return buf.getvalue()


def _gif(size: tuple[int, int] = (100, 100)) -> bytes:
    buf = BytesIO()
    Image.new("P", size, 1).save(buf, "GIF")
    return buf.getvalue()


def _tiff(size: tuple[int, int] = (100, 100)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (1, 2, 3)).save(buf, "TIFF")
    return buf.getvalue()


def _exif_blob(orientation: int) -> bytes:
    """Minimal EXIF APP1 payload carrying a single Orientation (0x0112) tag."""
    tiff = bytearray()
    tiff += b"II" + b"*\x00"  # little-endian TIFF header
    tiff += b"\x08\x00\x00\x00"  # IFD0 offset
    tiff += b"\x01\x00"  # one entry
    tiff += b"\x12\x01\x03\x00\x01\x00\x00\x00"  # tag 274, SHORT, count 1
    tiff += orientation.to_bytes(2, "little") + b"\x00\x00"
    tiff += b"\x00\x00\x00\x00"  # next IFD
    return b"Exif\x00\x00" + bytes(tiff)


def _run(upload: UploadItem, tmp_path: Path, limits: BatchLimits | None = None):
    # 每批次必须使用一个全新的空隔离根（隔离根一次只服务一批）。
    root = tmp_path / f"iso-{next(_ISO_COUNTER)}"
    root.mkdir()
    service = IntakeService(limits or BatchLimits())
    return service.process([upload], root)


def _accepted_item(path: str, mime: str, content: bytes, tmp_path: Path):
    result = _run(UploadItem(path, mime, content), tmp_path)
    (file_result,) = result.results
    return result, file_result


def _batch_root(tmp_path: Path) -> Path:
    """返回 tmp_path 下唯一的批次隔离根（供单批次测试检查落盘文件）。"""
    dirs = sorted(p for p in tmp_path.iterdir() if p.is_dir())
    assert len(dirs) == 1, f"expected one batch root under tmp_path, got {dirs}"
    return dirs[0]


# ── decode/render round-trip per allowed format ──


@pytest.mark.parametrize(
    ("builder", "fmt", "mime", "ext"),
    [
        (_png, "PNG", "image/png", ".png"),
        (_jpeg, "JPEG", "image/jpeg", ".jpg"),
        (_webp, "WEBP", "image/webp", ".webp"),
    ],
)
def test_decode_identifies_allowed_formats(
    builder, fmt: str, mime: str, ext: str
) -> None:
    decoded = decode_image(builder())
    assert decoded.format == fmt
    assert decoded.mime == mime
    assert decoded.ext == ext
    assert (decoded.width, decoded.height) == (1000, 1200)
    rendered = render_normalized(decoded)
    assert rendered.startswith(b"\x89PNG" if fmt == "PNG" else b"")
    reopened = Image.open(BytesIO(rendered))
    assert reopened.format == fmt
    assert reopened.size == (1000, 1200)


def test_render_normalized_is_deterministic() -> None:
    content = _png()
    first = render_normalized(decode_image(content))
    second = render_normalized(decode_image(content))
    assert first == second
    assert hashlib.sha256(first).hexdigest() == hashlib.sha256(second).hexdigest()


def test_alpha_png_keeps_pixels_and_mode() -> None:
    content = _png_with_alpha()
    decoded = decode_image(content)
    assert decoded.mode == "RGBA"
    assert (decoded.width, decoded.height) == (1000, 1200)
    reopened = Image.open(BytesIO(render_normalized(decoded)))
    assert reopened.mode == "RGBA"
    assert reopened.getpixel((500, 600))[3] == 128


# ── Extension / declared MIME / detected format consistency ──


def test_extension_gate_rejects_unsupported_extensions(tmp_path: Path) -> None:
    content = _png()
    for path in ("a.gif", "b.heic", "c.svg", "d.tiff", "e.txt", "photo"):
        _, file_result = _accepted_item(path, "image/png", content, tmp_path)
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is ProblemCode.TYPE_EXTENSION_UNSUPPORTED


def test_declared_mime_must_match_extension(tmp_path: Path) -> None:
    cases = [
        ("a.png", "image/jpeg", _png()),
        ("a.png", "image/webp", _png()),
        ("a.jpg", "image/png", _jpeg()),
        ("a.webp", "image/jpeg", _webp()),
        ("a.png", "text/plain", _png()),
        ("a.png", "", _png()),
    ]
    for path, mime, content in cases:
        _, file_result = _accepted_item(path, mime, content, tmp_path)
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is ProblemCode.TYPE_MIME_EXTENSION_MISMATCH


def test_detected_format_must_match_extension_and_mime(tmp_path: Path) -> None:
    cases = [
        ("a.png", "image/png", _jpeg()),  # JPEG bytes masquerading as PNG
        ("a.jpg", "image/jpeg", _png()),  # PNG bytes masquerading as JPEG
        ("a.jpg", "image/jpeg", _webp()),  # WebP bytes masquerading as JPEG
        ("a.webp", "image/webp", _png()),
    ]
    for path, mime, content in cases:
        _, file_result = _accepted_item(path, mime, content, tmp_path)
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is ProblemCode.TYPE_FORMAT_MISMATCH


def test_decodable_but_disallowed_format_rejected(tmp_path: Path) -> None:
    # GIF / TIFF bytes inside an allowed extension: decodable, not allowed.
    cases = [
        ("a.png", "image/png", _gif()),
        ("a.png", "image/png", _tiff()),
    ]
    for path, mime, content in cases:
        _, file_result = _accepted_item(path, mime, content, tmp_path)
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is ProblemCode.TYPE_UNSUPPORTED


def test_empty_and_undecodable_content_rejected(tmp_path: Path) -> None:
    good = _png()
    truncated_png = good[: len(good) // 3]
    good_jpeg = _jpeg()
    truncated_jpeg = good_jpeg[: len(good_jpeg) // 2]
    cases = [
        ("a.png", "image/png", b"", ProblemCode.TYPE_EMPTY),
        ("a.png", "image/png", b"this is not an image at all", ProblemCode.TYPE_UNDECODABLE),
        ("a.png", "image/png", truncated_png, ProblemCode.TYPE_UNDECODABLE),
        ("a.jpg", "image/jpeg", truncated_jpeg, ProblemCode.TYPE_UNDECODABLE),
    ]
    for path, mime, content, code in cases:
        _, file_result = _accepted_item(path, mime, content, tmp_path)
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is code


def test_truncated_jpeg_raises_decode_error_directly() -> None:
    good = _jpeg()
    with pytest.raises(MediaProcessingError) as exc_info:
        decode_image(good[: len(good) // 2])
    assert exc_info.value.code is ProblemCode.TYPE_UNDECODABLE


# ── Geometry gate (after EXIF orientation applied) ──


def test_portrait_and_square_accepted(tmp_path: Path) -> None:
    for size in ((1000, 1200), (800, 800), (800, 1200), (1200, 1200)):
        result, file_result = _accepted_item(
            "a.png", "image/png", _png(size=size), tmp_path
        )
        assert file_result.status is ItemStatus.ACCEPTED, file_result
        assert (file_result.width, file_result.height) == size
        assert file_result.width <= file_result.height
        assert min(file_result.width, file_result.height) >= 800


def test_landscape_rejected(tmp_path: Path) -> None:
    for size in ((1200, 800), (2000, 1000), (800, 700), (900, 700)):
        _, file_result = _accepted_item(
            "a.png", "image/png", _png(size=size), tmp_path
        )
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is ProblemCode.GEOMETRY_LANDSCAPE


def test_min_side_below_800_rejected_when_portrait(tmp_path: Path) -> None:
    for size in ((500, 900), (799, 1200), (600, 600), (799, 799)):
        _, file_result = _accepted_item(
            "a.png", "image/png", _png(size=size), tmp_path
        )
        assert file_result.status is ItemStatus.REJECTED
        assert file_result.problem_code is ProblemCode.GEOMETRY_MIN_SIDE


def test_orientation_6_swaps_dimensions_and_gate_uses_oriented(tmp_path: Path) -> None:
    # Stored pixels are landscape (1200x1000); EXIF says rotate 90 CW to view,
    # yielding a 1000x1200 portrait that must pass the gate.
    content = _jpeg(size=(1200, 1000), exif=_exif_blob(6))
    assert Image.open(BytesIO(content)).size == (1200, 1000)
    decoded = decode_image(content)
    assert (decoded.width, decoded.height) == (1000, 1200)

    result, file_result = _accepted_item("a.jpg", "image/jpeg", content, tmp_path)
    assert file_result.status is ItemStatus.ACCEPTED, file_result
    assert (file_result.width, file_result.height) == (1000, 1200)
    # staged normalized file bakes the rotation in and drops EXIF
    root = _batch_root(tmp_path)
    staged = root / file_result.staging_relative_path  # type: ignore[arg-type]
    assert staged.exists()
    reopened = Image.open(staged)
    assert reopened.size == (1000, 1200)
    assert not reopened.getexif()


def test_orientation_that_turns_portrait_landscape_rejected(tmp_path: Path) -> None:
    content = _jpeg(size=(1000, 1200), exif=_exif_blob(6))
    _, file_result = _accepted_item("a.jpg", "image/jpeg", content, tmp_path)
    assert file_result.status is ItemStatus.REJECTED
    assert file_result.problem_code is ProblemCode.GEOMETRY_LANDSCAPE


def test_orientation_1_is_noop(tmp_path: Path) -> None:
    content = _jpeg(size=(1000, 1200), exif=_exif_blob(1))
    result, file_result = _accepted_item("a.jpg", "image/jpeg", content, tmp_path)
    assert file_result.status is ItemStatus.ACCEPTED, file_result
    assert (file_result.width, file_result.height) == (1000, 1200)
    assert len(result.controlled_media) == 1


# ── Metadata stripping on the normalized copy ──


def test_jpeg_metadata_stripped(tmp_path: Path) -> None:
    img = Image.new("RGB", (1000, 1200), (30, 60, 200))
    buf = BytesIO()
    img.save(
        buf,
        "JPEG",
        quality=95,
        exif=_exif_blob(1),
        dpi=(300, 300),
        icc_profile=b"fake-icc-profile\x00" * 4,
    )
    content = buf.getvalue()
    original = Image.open(BytesIO(content))
    assert original.getexif().get(0x0112) == 1
    assert "dpi" in original.info
    assert "icc_profile" in original.info

    result, file_result = _accepted_item("a.jpg", "image/jpeg", content, tmp_path)
    assert file_result.status is ItemStatus.ACCEPTED
    root = _batch_root(tmp_path)
    staged = root / file_result.staging_relative_path  # type: ignore[arg-type]
    reopened = Image.open(staged)
    exif = reopened.getexif()
    assert dict(exif) == {}
    info = reopened.info
    assert "exif" not in info
    assert "icc_profile" not in info
    assert "dpi" not in info
    # metadata removal changed the bytes
    assert file_result.raw_sha256 != file_result.normalized_sha256


def test_png_text_and_dpi_stripped(tmp_path: Path) -> None:
    img = Image.new("RGB", (1000, 1200), (5, 5, 5))
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Comment", "secret device note")
    pnginfo.add_text("GPS", "loc: -33.0,-70.0")
    buf = BytesIO()
    img.save(buf, "PNG", pnginfo=pnginfo, dpi=(144, 144))
    content = buf.getvalue()

    original = Image.open(BytesIO(content))
    assert _png_text_keys(original) >= {"Comment", "GPS"}
    assert "dpi" in original.info

    result, file_result = _accepted_item("a.png", "image/png", content, tmp_path)
    assert file_result.status is ItemStatus.ACCEPTED
    root = _batch_root(tmp_path)
    staged = root / file_result.staging_relative_path  # type: ignore[arg-type]
    reopened = Image.open(staged)
    assert _png_text_keys(reopened) == set()
    assert "dpi" not in reopened.info
    assert "icc_profile" not in reopened.info


def _png_text_keys(img: Image.Image) -> set[str]:
    keys: set[str] = set()
    text = getattr(img, "text", None)
    if text:
        keys |= set(text.keys())
    info = getattr(img, "info", {}) or {}
    for key, value in info.items():
        # PNG tEXt/zTXt chunks surface as plain string info entries.
        if isinstance(value, str):
            keys.add(str(key))
    return keys


# ── FileResult fields on accepted/rejected items ──


def test_accepted_file_result_carries_full_contract_fields(tmp_path: Path) -> None:
    content = _png()
    result, file_result = _accepted_item("dir/a.png", "image/png", content, tmp_path)
    assert file_result.status is ItemStatus.ACCEPTED
    assert file_result.original_path == "dir/a.png"
    assert file_result.raw_sha256 == hashlib.sha256(content).hexdigest()
    assert file_result.media_id is not None and file_result.media_id.startswith("m_")
    assert file_result.detected_mime == "image/png"
    assert file_result.width == 1000 and file_result.height == 1200
    assert file_result.staging_relative_path is not None
    assert file_result.duplicate_of is None
    assert file_result.problem_code is None and file_result.problem_detail is None
    root = _batch_root(tmp_path)
    staged = root / file_result.staging_relative_path
    assert staged.is_file()
    assert (
        file_result.normalized_sha256
        == hashlib.sha256(staged.read_bytes()).hexdigest()
    )


def test_rejected_file_result_carries_code_without_leaking(tmp_path: Path) -> None:
    _, file_result = _accepted_item("a.png", "image/png", b"garbage", tmp_path)
    assert file_result.status is ItemStatus.REJECTED
    assert file_result.problem_code is ProblemCode.TYPE_UNDECODABLE
    assert file_result.problem_detail
    assert file_result.media_id is None
    assert file_result.staging_relative_path is None
    assert file_result.raw_sha256 is None
    # 拒绝项不落盘：隔离根内只有 canonical manifest，没有 media 文件
    root = _batch_root(tmp_path)
    assert not (root / "media").exists()
    assert sorted(p.name for p in root.iterdir()) == ["canonical.manifest.json"]
