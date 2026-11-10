from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from PIL import Image

from commerce_ops.application.contracts import ValidationFailedError
from commerce_ops.infrastructure.media.thumbnail import PillowGalleryThumbnailRenderer
from commerce_ops.infrastructure.media import thumbnail as thumbnail_module


def image_bytes(size: tuple[int, int], color: tuple[int, ...], mode: str = "RGBA") -> bytes:
    image = Image.new(mode, size, color)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def test_thumbnail_contains_and_does_not_enlarge_small_image_or_drop_alpha() -> None:
    renderer = PillowGalleryThumbnailRenderer()
    large = image_bytes((960, 480), (20, 40, 60, 80))
    small = image_bytes((120, 90), (20, 40, 60, 80))
    out_large = renderer.render(large, sha256=hashlib.sha256(large).hexdigest())
    out_small = renderer.render(small, sha256=hashlib.sha256(small).hexdigest())
    with Image.open(BytesIO(out_large)) as result:
        assert result.format == "WEBP"
        assert result.size == (480, 240)
        assert result.mode == "RGBA"
    with Image.open(BytesIO(out_small)) as result:
        assert result.size == (120, 90)

    luminance_alpha = Image.new("LA", (64, 48), (100, 40))
    stream = BytesIO()
    luminance_alpha.save(stream, format="PNG")
    la_content = stream.getvalue()
    la_output = renderer.render(la_content, sha256=hashlib.sha256(la_content).hexdigest())
    with Image.open(BytesIO(la_output)) as result:
        assert result.mode == "RGBA"
        assert result.getpixel((0, 0))[3] == 40


def test_thumbnail_rejects_forged_hash_and_animated_input() -> None:
    renderer = PillowGalleryThumbnailRenderer()
    content = image_bytes((10, 10), (0, 0, 0, 0))
    with pytest.raises(ValidationFailedError):
        renderer.render(content, sha256="0" * 64)
    first, second = Image.new("RGB", (4, 4)), Image.new("RGB", (4, 4))
    stream = BytesIO()
    first.save(stream, format="GIF", save_all=True, append_images=[second], duration=100)
    animated = stream.getvalue()
    with pytest.raises(ValidationFailedError):
        renderer.render(animated, sha256=hashlib.sha256(animated).hexdigest())


def test_cache_eviction_is_bounded_and_concurrent_calls_encode_once(monkeypatch) -> None:
    renderer = PillowGalleryThumbnailRenderer()
    content = image_bytes((32, 32), (1, 2, 3, 255))
    sha = hashlib.sha256(content).hexdigest()
    encode_calls = 0
    original_save = Image.Image.save

    def counted_save(self, *args, **kwargs):
        nonlocal encode_calls
        if kwargs.get("format") == "WEBP":
            encode_calls += 1
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", counted_save)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: renderer.render(content, sha256=sha), range(16)))
    assert len(set(results)) == 1
    assert encode_calls == 1


def test_byte_budget_evicts_independently_of_entry_budget(monkeypatch) -> None:
    samples = [image_bytes((16, 16), (index, 2, 3, 255)) for index in (11, 22)]
    keys = [hashlib.sha256(sample).hexdigest() for sample in samples]
    probe = PillowGalleryThumbnailRenderer()
    sizes = [len(probe.render(sample, sha256=key)) for sample, key in zip(samples, keys)]
    monkeypatch.setattr(thumbnail_module, "MAX_CACHE_ENTRIES", 10)
    monkeypatch.setattr(thumbnail_module, "MAX_CACHE_BYTES", max(sizes))
    renderer = PillowGalleryThumbnailRenderer()
    renderer.render(samples[0], sha256=keys[0])
    renderer.render(samples[1], sha256=keys[1])
    assert len(renderer._cache) == 1
    assert (keys[0], thumbnail_module.PRESET) not in renderer._cache
    assert (keys[1], thumbnail_module.PRESET) in renderer._cache


def test_single_item_over_byte_budget_is_returned_but_not_cached(monkeypatch) -> None:
    content = image_bytes((64, 64), (45, 2, 3, 255))
    key = hashlib.sha256(content).hexdigest()
    probe = PillowGalleryThumbnailRenderer()
    output_size = len(probe.render(content, sha256=key))
    monkeypatch.setattr(thumbnail_module, "MAX_CACHE_BYTES", output_size - 1)
    renderer = PillowGalleryThumbnailRenderer()
    assert renderer.render(content, sha256=key)
    assert renderer._cache == {}
    assert renderer._cache_bytes == 0


def test_lru_hit_refreshes_order_before_entry_eviction(monkeypatch) -> None:
    monkeypatch.setattr(thumbnail_module, "MAX_CACHE_ENTRIES", 2)
    monkeypatch.setattr(thumbnail_module, "MAX_CACHE_BYTES", 1024 * 1024)
    samples = [image_bytes((16, 16), (index, 2, 3, 255)) for index in (11, 22, 33)]
    keys = [hashlib.sha256(sample).hexdigest() for sample in samples]
    renderer = PillowGalleryThumbnailRenderer()
    renderer.render(samples[0], sha256=keys[0])
    renderer.render(samples[1], sha256=keys[1])
    renderer.render(samples[0], sha256=keys[0])
    renderer.render(samples[2], sha256=keys[2])
    assert (keys[0], thumbnail_module.PRESET) in renderer._cache
    assert (keys[1], thumbnail_module.PRESET) not in renderer._cache
    assert (keys[2], thumbnail_module.PRESET) in renderer._cache


def test_byte_limit_and_pixel_limit_reject_before_decode(monkeypatch) -> None:
    content = image_bytes((8, 8), (1, 2, 3, 255))
    renderer = PillowGalleryThumbnailRenderer()
    monkeypatch.setattr(thumbnail_module, "MAX_SOURCE_BYTES", len(content) - 1)
    with pytest.raises(ValidationFailedError):
        renderer.render(content, sha256=hashlib.sha256(content).hexdigest())
    monkeypatch.setattr(thumbnail_module, "MAX_SOURCE_BYTES", 20 * 1024 * 1024)
    monkeypatch.setattr(thumbnail_module, "DEFAULT_MAX_PIXELS", 4)
    with pytest.raises(ValidationFailedError):
        renderer.render(content, sha256=hashlib.sha256(content).hexdigest())


def test_exif_orientation_and_corrupt_bytes() -> None:
    image = Image.new("RGB", (64, 48), "red")
    exif = Image.Exif()
    exif[274] = 6
    stream = BytesIO()
    image.save(stream, format="JPEG", exif=exif)
    source = stream.getvalue()
    rendered = PillowGalleryThumbnailRenderer().render(
        source, sha256=hashlib.sha256(source).hexdigest())
    with Image.open(BytesIO(rendered)) as result:
        assert result.size == (48, 64)
        assert not result.getexif()
    corrupted = source[:-12]
    with pytest.raises(ValidationFailedError):
        PillowGalleryThumbnailRenderer().render(
            corrupted, sha256=hashlib.sha256(corrupted).hexdigest())
