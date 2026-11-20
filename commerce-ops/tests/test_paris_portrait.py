from io import BytesIO

import pytest
from PIL import Image

from commerce_ops.application.contracts import ValidationFailedError
from commerce_ops.infrastructure.media.paris_portrait import (
    CANVAS_SIZE,
    MAX_INPUT_BYTES,
    MAX_INPUT_PIXELS,
    MAX_OUTPUT_BYTES,
    PillowParisPortraitRenderer,
)


def encoded(image: Image.Image, fmt: str, **save: object) -> bytes:
    stream = BytesIO()
    image.save(stream, format=fmt, **save)
    return stream.getvalue()


def rendered(image: Image.Image, fmt: str = "PNG", **save: object) -> Image.Image:
    return Image.open(BytesIO(PillowParisPortraitRenderer().render(encoded(image, fmt, **save))))


def test_canvas_contain_and_aspect_ratio_are_preserved():
    source = Image.new("RGB", (1000, 1200), (200, 10, 20))
    result = rendered(source)
    assert result.size == CANVAS_SIZE
    assert result.getpixel((500, 50)) == (255, 255, 255)
    assert result.getpixel((500, 700))[0] > 190


def test_small_source_is_not_upscaled():
    with pytest.raises(ValidationFailedError):
        PillowParisPortraitRenderer().render(encoded(Image.new("RGB", (999, 1500)), "JPEG"))


def test_transparency_is_composited_on_white():
    image = Image.new("RGBA", (1000, 1000), (255, 0, 0, 0))
    image.putpixel((500, 500), (255, 0, 0, 128))
    result = rendered(image)
    pixel = result.getpixel((500, 700))
    assert pixel[0] > 250 and pixel[1] > 110 and pixel[2] > 110


def test_exif_orientation_is_applied_and_metadata_removed():
    image = Image.new("RGB", (1500, 1000), "blue")
    exif = Image.Exif()
    exif[274] = 6
    exif[315] = "synthetic-private"
    source = encoded(image, "JPEG", exif=exif, comment=b"private")
    result = Image.open(BytesIO(PillowParisPortraitRenderer().render(source)))
    assert result.size == CANVAS_SIZE
    assert not result.getexif()
    assert "comment" not in result.info
    assert result.info.get("dpi") == (72, 72)


def test_output_is_deterministic_and_bounded():
    source = encoded(Image.new("RGB", (1000, 1000), (20, 80, 120)), "PNG")
    renderer = PillowParisPortraitRenderer()
    first = renderer.render(source)
    assert first == renderer.render(source)
    assert len(first) <= MAX_OUTPUT_BYTES


@pytest.mark.parametrize("content", [b"not an image", b"", b"GIF89a"])
def test_bad_content_is_rejected_without_echo(content: bytes):
    with pytest.raises(ValidationFailedError) as exc:
        PillowParisPortraitRenderer().render(content)
    if content:
        assert content.decode("latin1") not in str(exc.value)


def test_oversized_input_bytes_rejected_before_decode():
    with pytest.raises(ValidationFailedError):
        PillowParisPortraitRenderer().render(b"x" * (MAX_INPUT_BYTES + 1))


def test_pixel_bomb_header_rejected_before_full_decode():
    # Header-only synthetic PNG advertises over-budget dimensions.
    stream = BytesIO()
    Image.new("RGB", (1, 1)).save(stream, format="PNG")
    header = bytearray(stream.getvalue())
    header[16:24] = (MAX_INPUT_PIXELS + 1).to_bytes(4, "big") + (1).to_bytes(4, "big")
    with pytest.raises(ValidationFailedError):
        PillowParisPortraitRenderer().render(bytes(header))


def test_embedded_srgb_profile_is_converted_to_srgb():
    from PIL import ImageCms

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    source = encoded(Image.new("RGB", (1000, 1000), (128, 128, 128)), "JPEG", icc_profile=profile)
    result = Image.open(BytesIO(PillowParisPortraitRenderer().render(source)))
    assert max(abs(a-b) for a, b in zip(result.getpixel((500, 700)), (128, 128, 128))) <= 3
    assert "icc_profile" not in result.info


def test_invalid_embedded_color_profile_is_rejected():
    source = encoded(Image.new("RGB", (1000, 1000), "red"), "JPEG", icc_profile=b"broken-profile")
    with pytest.raises(ValidationFailedError):
        PillowParisPortraitRenderer().render(source)


def test_truncated_decoder_global_override_is_not_silently_accepted(monkeypatch):
    from PIL import ImageFile

    source = encoded(Image.new("RGB", (1000, 1000), "red"), "JPEG")
    monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", True)
    with pytest.raises(ValidationFailedError):
        PillowParisPortraitRenderer().render(source)
