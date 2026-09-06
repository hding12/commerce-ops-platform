"""S4-02D1 ``infrastructure.media.image_probe`` Pillow 事实探测适配器定向测试。

覆盖（全部为**内存合成** bytes，零真实 IO；不读取/写入任何正式 data root /
workspace / state / secrets / 日志 / 媒体文件 / 环境变量；不生成大体积图片，
炸弹与像素上限场景用显式小图 + 显式小 ``max_pixels`` 或头部级小 fixture 验证）：

- 结构 conform：``PillowGalleryImageProbe`` 满足 runtime_checkable
  ``GalleryImageProbe``（isinstance）；``probe`` 返回精确 ``GalleryImageFacts``；
  模块导入面受限（AST 审计：stdlib + PIL + application.contracts +
  application.media.gallery_service），导入即显式关闭 ``LOAD_TRUNCATED_IMAGES``。
- 接受面（白名单格式与规范映射）：JPEG→``jpeg``、PNG→``png``、WEBP→``webp``；
  方图/竖图/横图事实与物理尺寸一致；输入 bytes 不被修改；同内容重复探测事实一致。
- EXIF orientation 不改变物理宽高：带 Orientation 标签的 JPEG 仍报告存储像素尺寸。
- 拒绝面：GIF（单帧与动画）稳定 ``unsupported_format``；BMP/TIFF/ICO 稳定
  ``unsupported_format``；AVIF/未知插件形态（头部级 fixture）稳定拒绝且 reason 属
  有限稳定集合；动画 WEBP 以 ``n_frames``/``is_animated`` 解码事实拒绝
  （``animated``）；损坏/截断（JPEG 头部截断在 open、JPEG 深截断在 load、PNG 截断
  在 verify/load、WEBP 截断在 open、零宽 PNG、乱码 bytes）稳定 ``undecodable``。
- 像素上限：Pillow 炸弹警告/错误区头部 fixture 与超预算真实小图 → ``too_large``
  （默认预算与显式小 ``max_pixels`` 边界：超限拒绝、恰好等于通过）。
- 构造参数：bool/非 int/零/负值在任何解码前稳定 ``InvalidArgumentError``；
  显式正整数可用；默认值存在且为正；实例 ``repr`` 恒为脱敏（不含动态配置值）。
- 错误脱敏：message 静态、details 只含固定 field/reason、``__cause__``/``__context__``
  均不保留；内容 bytes 与库消息不进入公开输出。
"""

from __future__ import annotations

import ast
import struct
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageFile

from commerce_ops.application.contracts import (
    ErrorCode,
    InvalidArgumentError,
    ValidationFailedError,
)
from commerce_ops.application.media.gallery_service import (
    GalleryImageFacts,
    GalleryImageProbe,
)
from commerce_ops.infrastructure.media import (
    DEFAULT_MAX_PIXELS,
    PillowGalleryImageProbe,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_PROBE_PATH = (
    _SRC / "commerce_ops" / "infrastructure" / "media" / "image_probe.py"
)

# 稳定 reason（与实现冻结值一致；测试断言公开合同值）。
_REASON_INVALID_TYPE = "invalid_type"
_REASON_EMPTY = "empty"
_REASON_UNSUPPORTED_FORMAT = "unsupported_format"
_REASON_ANIMATED = "animated"
_REASON_TOO_LARGE = "too_large"
_REASON_UNDECODABLE = "undecodable"


# ---------------------------------------------------------------------------
# 合成图片生成器（全部内存；不放任何真实媒体/运行态）
# ---------------------------------------------------------------------------


def _encode(
    fmt: str,
    size: tuple[int, int] = (120, 200),
    color: tuple[int, int, int] = (30, 60, 200),
    **save_kwargs: Any,
) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, fmt, **save_kwargs)
    return buf.getvalue()


def _animated(fmt: str) -> bytes:
    """双帧动画 bytes（WEBP/GIF）：每帧 60×60，确定性纯色。"""
    buf = BytesIO()
    frame0 = Image.new("RGB", (60, 60), (255, 0, 0))
    frame1 = Image.new("RGB", (60, 60), (0, 255, 0))
    frame0.save(
        buf, fmt, save_all=True, append_images=[frame1], duration=[200, 200]
    )
    return buf.getvalue()


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    """标准 PNG chunk：长度 + 类型 + 载荷 + CRC32。"""
    return (
        struct.pack(">I", len(payload))
        + chunk_type
        + payload
        + struct.pack(">I", zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
    )


def _png_header_with_idat(width: int, height: int) -> bytes:
    """只含签名 + IHDR + 一个最小 IDAT 占位的头部级 PNG fixture。

    文件体量极小（几十字节），不产生真实像素数据；``Image.open`` 只解析到头部并
    返回声明尺寸（可用于炸弹区 / 像素预算门槛验证，不触发完整解码）。
    """
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", b"\x00")
    )


# ---------------------------------------------------------------------------
# 结构 conform / 模块面
# ---------------------------------------------------------------------------


def test_probe_conforms_to_runtime_checkable_gallery_image_probe() -> None:
    probe = PillowGalleryImageProbe()
    # runtime_checkable：结构 conform 对象过 isinstance（组合根注入依赖判定方式）。
    assert isinstance(probe, GalleryImageProbe)
    assert isinstance(PillowGalleryImageProbe(max_pixels=1), GalleryImageProbe)


def test_module_import_surface_is_limited() -> None:
    """AST 审计：只允许 stdlib + PIL + 两个 application 公共模块导入。"""
    source = _PROBE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None and node.level == 0:
                targets.append(node.module)
    allowed = {
        "__future__",
        "warnings",
        "io",
        "typing",
        "PIL",
        "commerce_ops.application.contracts",
        "commerce_ops.application.media.gallery_service",
    }
    assert targets, "expected at least one import"
    for target in targets:
        assert target in allowed, f"unexpected import: {target}"
    # 导入即显式关闭“宽容截断”（截断按失败处理，不依赖其它包先导入 PIL）。
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


def test_public_exports() -> None:
    from commerce_ops.infrastructure import media as media_pkg

    assert media_pkg.__all__ == ["DEFAULT_MAX_PIXELS", "PillowGalleryImageProbe"]
    assert isinstance(DEFAULT_MAX_PIXELS, int) and DEFAULT_MAX_PIXELS > 0


# ---------------------------------------------------------------------------
# 接受面：白名单格式、方/竖/横图事实、映射与确定性
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("image_bytes", "expected_format", "size"),
    [
        (_encode("JPEG", (200, 120)), "jpeg", (200, 120)),
        (_encode("PNG", (150, 150)), "png", (150, 150)),
        (_encode("WEBP", (120, 200), color=(200, 30, 30)), "webp", (120, 200)),
        (_encode("JPEG", (100, 300), color=(5, 5, 5)), "jpeg", (100, 300)),
    ],
)
def test_probe_returns_stable_facts_for_whitelisted_formats(
    image_bytes: bytes, expected_format: str, size: tuple[int, int]
) -> None:
    probe = PillowGalleryImageProbe()
    original = image_bytes
    facts = probe.probe(image_bytes)
    assert type(facts) is GalleryImageFacts
    assert facts.image_format == expected_format
    assert (facts.width, facts.height) == size
    assert image_bytes == original, "probe must not modify its input"


def test_probe_is_deterministic_and_does_not_mutate_input() -> None:
    content = _encode("PNG", (90, 120))
    probe = PillowGalleryImageProbe()
    first = probe.probe(content)
    second = probe.probe(content)
    assert (first.image_format, first.width, first.height) == (
        second.image_format,
        second.width,
        second.height,
    )
    assert content == _encode("PNG", (90, 120))


def test_exif_orientation_does_not_change_physical_dimensions() -> None:
    """带 EXIF Orientation 的 JPEG 仍报告存储物理尺寸（探测不应用方向）。"""
    exif = Image.Exif()
    exif[274] = 6  # Orientation: Rotate 90 CW（应用后 300×100 → 100×300）
    buf = BytesIO()
    Image.new("RGB", (300, 100), (1, 2, 3)).save(buf, "JPEG", exif=exif.tobytes())
    facts = PillowGalleryImageProbe().probe(buf.getvalue())
    assert facts.image_format == "jpeg"
    assert (facts.width, facts.height) == (300, 100)


# ---------------------------------------------------------------------------
# 拒绝面：格式白名单外（GIF/BMP/TIFF/ICO）与动画/多帧
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "image_bytes",
    [
        _encode("GIF", (50, 40)),            # 单帧 GIF
        _animated("GIF"),                     # 动画 GIF
        _encode("BMP", (30, 40)),
        _encode("TIFF", (30, 40)),
        _encode("ICO", (32, 32)),
    ],
)
def test_non_whitelisted_formats_are_stably_rejected(
    image_bytes: bytes,
) -> None:
    error = _probe_rejects(PillowGalleryImageProbe(), image_bytes)
    assert error.details["reason"] == _REASON_UNSUPPORTED_FORMAT


def test_animated_webp_rejected_by_frame_facts() -> None:
    """动画 WEBP 属白名单容器族，必须按 n_frames/is_animated 解码事实拒绝。"""
    error = _probe_rejects(PillowGalleryImageProbe(), _animated("WEBP"))
    assert error.details["reason"] == _REASON_ANIMATED
    # 同族单帧 WEBP 正常接受（拒绝不凭扩展名/格式字符串，而凭实际帧数）。
    facts = PillowGalleryImageProbe().probe(_encode("WEBP", (60, 60)))
    assert (facts.image_format, facts.width, facts.height) == ("webp", 60, 60)


def test_avif_and_unknown_plugin_forms_never_accepted() -> None:
    """AVIF / 未知容器形态稳定拒绝，且不随本机插件集合扩大接受面。

    头部级 AVIF（ISO-BMFF ftyp，brand ``avif``）体积极小：本机有 AVIF 插件时
    也缺像素盒无法解码，无插件时不可识别——两种路径都必须稳定拒绝，reason 属
    有限稳定集合，message 保持静态。
    """
    avif_container = b"\x00\x00\x00\x20ftypavif\x00\x00\x00\x00avifmif1miaf"
    probe = PillowGalleryImageProbe()
    error = _probe_rejects(probe, avif_container)
    assert error.details["field"] == "content"
    assert error.details["reason"] in {
        _REASON_UNSUPPORTED_FORMAT,
        _REASON_UNDECODABLE,
    }
    # 同环境内判定确定：同内容重复探测得到同一 reason。
    again = _probe_rejects(probe, avif_container)
    assert again.details["reason"] == error.details["reason"]


# ---------------------------------------------------------------------------
# 拒绝面：损坏 / 截断 / 空 / 类型错误
# ---------------------------------------------------------------------------


def _truncated(image_bytes: bytes, keep_ratio: float) -> bytes:
    return image_bytes[: max(1, int(len(image_bytes) * keep_ratio))]


@pytest.mark.parametrize(
    "image_bytes",
    [
        # JPEG 头部截断 → open 失败
        _truncated(_encode("JPEG", (400, 400), color=(10, 20, 30)), 1 / 3),
        # JPEG 头部以下深截断 → open 通过，verify 后重新 load 失败
        _truncated(_encode("JPEG", (400, 400), color=(10, 20, 30)), 0.9),
        # PNG 中部截断 → open 通过，verify/load 失败
        _truncated(_encode("PNG", (300, 300)), 0.5),
        # WEBP 截断 → open 失败（解码器整体解析）
        _truncated(_encode("WEBP", (200, 150), color=(9, 8, 7)), 0.9),
        # 零宽/零高 PNG（头部级 fixture）→ 不可识别
        _png_header_with_idat(0, 5),
        _png_header_with_idat(5, 0),
        # 非图片乱码
        b"\x00\x01\x02\x03not-an-image\xff\xfe",
        b"plain text upload",
    ],
)
def test_corrupt_truncated_and_unrecognizable_content_rejected(
    image_bytes: bytes,
) -> None:
    error = _probe_rejects(PillowGalleryImageProbe(), image_bytes)
    assert error.details["reason"] == _REASON_UNDECODABLE


def test_empty_and_wrong_type_content_rejected() -> None:
    probe = PillowGalleryImageProbe()
    empty = _probe_rejects(probe, b"")
    assert empty.details["reason"] == _REASON_EMPTY
    for bad in ("not bytes", None, bytearray(b"\x89PNG"), memoryview(b"x")):
        error = _probe_rejects(probe, bad)  # type: ignore[arg-type]
        assert error.details["reason"] == _REASON_INVALID_TYPE


# ---------------------------------------------------------------------------
# 像素上限 / 解压炸弹
# ---------------------------------------------------------------------------


def test_pixel_budget_rejects_over_limit_before_full_decode() -> None:
    probe = PillowGalleryImageProbe()
    # 48 MP 头部 fixture：低于 Pillow 自带炸弹阈值（开得起来），由本模块固定预算拒绝。
    over_default = _png_header_with_idat(8000, 6000)
    error = _probe_rejects(probe, over_default)
    assert error.details["reason"] == _REASON_TOO_LARGE
    # 真实小图 + 显式小 max_pixels：同样在完整解码前按头部尺寸拒绝。
    small = _encode("PNG", (40, 30))  # 1200 px
    strict = PillowGalleryImageProbe(max_pixels=600)
    assert _probe_rejects(strict, small).details["reason"] == _REASON_TOO_LARGE


def test_pixel_budget_boundary_exact_equality_is_accepted() -> None:
    small = _encode("PNG", (40, 30))  # 1200 px
    facts = PillowGalleryImageProbe(max_pixels=1200).probe(small)
    assert (facts.width, facts.height) == (40, 30)
    assert _probe_rejects(
        PillowGalleryImageProbe(max_pixels=1199), small
    ).details["reason"] == _REASON_TOO_LARGE


def test_pillow_decompression_bomb_warning_and_error_rejected() -> None:
    probe = PillowGalleryImageProbe()
    # 炸弹警告区（约 117 MP > Pillow 默认阈值）：头部级 fixture，open 即被升级拒绝。
    warning_zone = _png_header_with_idat(13000, 9000)
    assert _probe_rejects(probe, warning_zone).details["reason"] == _REASON_TOO_LARGE
    # 炸弹错误区（约 240 MP > 2× 阈值）。
    error_zone = _png_header_with_idat(20000, 12000)
    assert _probe_rejects(probe, error_zone).details["reason"] == _REASON_TOO_LARGE


# ---------------------------------------------------------------------------
# 构造参数与 repr
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_value", "expected_reason"),
    [
        (True, _REASON_INVALID_TYPE),
        (False, _REASON_INVALID_TYPE),
        (0, "not_positive"),
        (-1, "not_positive"),
        (-10_000, "not_positive"),
        (1.5, _REASON_INVALID_TYPE),
        ("100", _REASON_INVALID_TYPE),
        (None, _REASON_INVALID_TYPE),
        ([], _REASON_INVALID_TYPE),
    ],
)
def test_constructor_rejects_bad_max_pixels_before_any_decode(
    bad_value: object, expected_reason: str
) -> None:
    with pytest.raises(InvalidArgumentError) as raised:
        PillowGalleryImageProbe(max_pixels=bad_value)  # type: ignore[arg-type]
    error = raised.value
    assert error.public_code == ErrorCode.INVALID_ARGUMENT.value
    assert error.details == {
        "field": "max_pixels",
        "reason": expected_reason,
    }
    # message 为静态文本（不回显输入值）。
    assert error.message == "max_pixels must be a positive integer"


def test_constructor_accepts_explicit_positive_max_pixels() -> None:
    facts = PillowGalleryImageProbe(max_pixels=10 * 10).probe(
        _encode("PNG", (10, 10))
    )
    assert (facts.width, facts.height) == (10, 10)


def test_repr_is_redacted_and_static() -> None:
    assert repr(PillowGalleryImageProbe()) == "PillowGalleryImageProbe(<redacted>)"
    # 动态配置值（含超大/奇异 max_pixels）不得进入 repr。
    assert (
        repr(PillowGalleryImageProbe(max_pixels=12_345_678))
        == "PillowGalleryImageProbe(<redacted>)"
    )
    facts = PillowGalleryImageProbe().probe(_encode("JPEG", (50, 50)))
    assert repr(facts) == "GalleryImageFacts(<redacted>)"


# ---------------------------------------------------------------------------
# 错误脱敏助手与断言
# ---------------------------------------------------------------------------


def _probe_rejects(probe: PillowGalleryImageProbe, content: object) -> ValidationFailedError:
    """probe 必须抛稳定 ValidationFailedError；返回该异常供断言。"""
    with pytest.raises(ValidationFailedError) as raised:
        probe.probe(content)  # type: ignore[arg-type]
    error = raised.value
    assert error.public_code == ErrorCode.VALIDATION_FAILED.value
    # 脱敏：公开错误只含固定 field/reason（ValidationFailedError 会自动附带空
    # ``fields`` 列表）；不携带显式 __cause__；若 Python 隐式保留了
    # __context__（在 except 处理器内翻译时），必须被抑制（traceback 不回显
    # 底层库消息/内容）。
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__ is True
    assert error.details["field"] == "content"
    assert isinstance(error.details["reason"], str) and error.details["reason"]
    return error
