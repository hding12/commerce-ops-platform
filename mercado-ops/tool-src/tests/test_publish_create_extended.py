"""Extended tests for publish_create.py — hero validation, repair, MLC2514, upload retry."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

import pytest

from mercado_ops.core.publish_create import (
    PublishCreateError,
    PublishCreateRequest,
    _build_dimension_attributes,
    _preflight_validate,
    _validate_variant_hero_coverage,
    parse_size_scheme_hint,
    run_repair_pictures,
)


# ── _validate_variant_hero_coverage ─────────────────────────────────


class TestValidateVariantHeroCoverage:
    def test_all_variants_have_hero(self):
        """Every variant has a hero → empty missing list."""
        draft: dict[str, Any] = {"media_assets": []}
        uploads = [
            {"key": "img-1", "variant_key": "rojo", "sub_role": "hero"},
            {"key": "img-2", "variant_key": "rojo", "sub_role": "detail"},
            {"key": "img-3", "variant_key": "negro", "sub_role": "hero"},
        ]
        missing = _validate_variant_hero_coverage(draft, uploads)
        assert missing == []

    def test_variant_missing_hero(self):
        """One variant has no hero → listed as missing."""
        draft: dict[str, Any] = {"media_assets": []}
        uploads = [
            {"key": "img-1", "variant_key": "rojo", "sub_role": "detail"},
            {"key": "img-2", "variant_key": "rojo", "sub_role": "detail"},
            {"key": "img-3", "variant_key": "negro", "sub_role": "hero"},
        ]
        missing = _validate_variant_hero_coverage(draft, uploads)
        assert missing == ["rojo"]

    def test_empty_uploads(self):
        """No picture_uploads → no missing."""
        draft: dict[str, Any] = {"media_assets": []}
        missing = _validate_variant_hero_coverage(draft, [])
        assert missing == []

    def test_no_variant_keys(self):
        """picture_uploads without variant_key are not checked."""
        draft: dict[str, Any] = {"media_assets": []}
        uploads = [
            {"key": "img-1", "variant_key": "", "sub_role": "hero"},
        ]
        missing = _validate_variant_hero_coverage(draft, uploads)
        assert missing == []


# ── parse_size_scheme_hint ──────────────────────────────────────────


class TestParseSizeSchemeHint:
    def test_two_dimensions_x(self):
        result = parse_size_scheme_hint("40x60cm")
        assert result == {"length": "40", "width": "60", "unit": "cm"}

    def test_two_dimensions_times(self):
        result = parse_size_scheme_hint("40×60cm")
        assert result == {"length": "40", "width": "60", "unit": "cm"}

    def test_single_dimension(self):
        result = parse_size_scheme_hint("50cm")
        assert result == {"length": "50", "width": None, "unit": "cm"}

    def test_no_unit_defaults_cm(self):
        result = parse_size_scheme_hint("40x60")
        assert result["unit"] == "cm"

    def test_mm_unit(self):
        result = parse_size_scheme_hint("100x150mm")
        assert result == {"length": "100", "width": "150", "unit": "mm"}

    def test_empty_none(self):
        assert parse_size_scheme_hint("") is None

    def test_invalid_text(self):
        assert parse_size_scheme_hint("some random text") is None

    def test_none_input(self):
        assert parse_size_scheme_hint(None) is None  # type: ignore[arg-type]


# ── _build_dimension_attributes ─────────────────────────────────────


class TestBuildDimensionAttributes:
    def test_mlc2514_with_40x60cm(self):
        """MLC2514 + 40x60cm in facts.size_scheme_hint → LENGTH=40 cm, WIDTH=60 cm."""
        draft = {"category_id": "MLC2514", "facts": {"size_scheme_hint": "40x60cm"}}
        attrs, errors = _build_dimension_attributes(draft, None)
        assert errors == []
        assert {"id": "LENGTH", "value_name": "40 cm"} in attrs
        assert {"id": "WIDTH", "value_name": "60 cm"} in attrs

    def test_mlc2514_facts_first_channel_hints_fallback(self):
        """facts.size_scheme_hint takes priority; channel_hints is fallback."""
        draft = {
            "category_id": "MLC2514",
            "facts": {"size_scheme_hint": "50cm"},
            "channel_hints": {"attributes": {"size_scheme_hint": "40x60cm"}},
        }
        attrs, errors = _build_dimension_attributes(draft, None)
        assert errors == []
        # facts wins over channel_hints
        length_attr = [a for a in attrs if a["id"] == "LENGTH"]
        assert len(length_attr) == 1
        assert length_attr[0]["value_name"] == "50 cm"

    def test_mlc2514_facts_empty_fallback_to_channel_hints(self):
        """facts.size_scheme_hint empty → falls back to channel_hints."""
        draft = {
            "category_id": "MLC2514",
            "facts": {"size_scheme_hint": ""},
            "channel_hints": {"attributes": {"size_scheme_hint": "40x60cm"}},
        }
        attrs, errors = _build_dimension_attributes(draft, None)
        assert errors == []
        assert {"id": "LENGTH", "value_name": "40 cm"} in attrs
        assert {"id": "WIDTH", "value_name": "60 cm"} in attrs

    def test_mlc2514_with_50cm(self):
        """MLC2514 + 50cm in facts → LENGTH=50 cm, no WIDTH, no error."""
        draft = {"category_id": "MLC2514", "facts": {"size_scheme_hint": "50cm"}}
        attrs, errors = _build_dimension_attributes(draft, None)
        assert errors == []
        assert {"id": "LENGTH", "value_name": "50 cm"} in attrs
        wids = [a for a in attrs if a["id"] == "WIDTH"]
        assert len(wids) == 0  # single-dimension → no WIDTH

    def test_mlc2514_parse_failure(self):
        """MLC2514 + unparseable hint → error."""
        draft = {"category_id": "MLC2514", "channel_hints": {"attributes": {"size_scheme_hint": "invalid size"}}}
        attrs, errors = _build_dimension_attributes(draft, None)
        assert len(errors) == 1
        assert "cannot parse" in errors[0].lower()

    def test_non_mlc2514_ignored(self):
        """Non-MLC2514 category → no dimension attributes, no errors."""
        draft = {"category_id": "MLC412051", "channel_hints": {"attributes": {"size_scheme_hint": "40x60cm"}}}
        attrs, errors = _build_dimension_attributes(draft, None)
        assert attrs == []
        assert errors == []

    def test_no_hint_no_attrs(self):
        """MLC2514 without size_scheme_hint → no attributes, no errors."""
        draft = {"category_id": "MLC2514", "channel_hints": {"attributes": {}}}
        attrs, errors = _build_dimension_attributes(draft, None)
        assert attrs == []
        assert errors == []


# ── _preflight_validate with MLC2514 dimension error ────────────────


class TestPreflightValidateDimensions:
    def test_mlc2514_parse_fail_preflight_error(self):
        """MLC2514 + unparseable size_scheme_hint → preflight returns error."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        draft = {
            "category_id": "MLC2514",
            "facts": {"brand": "Generic", "model": "Test"},
            "channel_hints": {"attributes": {"size_scheme_hint": "garbage"}},
            "media_assets": [{"variant_key": "rojo"}],
        }
        attr_cache = {"attributes": {"required": [], "variation": [{"id": "COLOR"}]}}
        result = _preflight_validate(req, draft, attr_cache)
        assert any("cannot parse" in e for e in result["errors"])


# ── run_repair_pictures ─────────────────────────────────────────────


def _make_draft(media_assets: list[dict], picture_uploads: list[dict]) -> dict[str, Any]:
    return {
        "media_assets": media_assets,
        "picture_uploads": picture_uploads,
        "facts": {"brand": "Test", "model": "X"},
    }


class TestRepairPictures:
    def test_all_already_uploaded(self, tmp_path: Path):
        """All media assets have corresponding picture_uploads → nothing to repair."""
        ws = tmp_path / "workspace"
        store_key = "test_store"
        product_key = "test_prod"
        draft_dir = ws / "state" / store_key / "publish-drafts"
        draft_dir.mkdir(parents=True)
        draft = _make_draft(
            media_assets=[{"asset_key": "img-1", "source_path": "/fake/a.png"}],
            picture_uploads=[{"key": "img-1", "picture_id": "pid-1"}],
        )
        (draft_dir / f"{product_key}.json").write_text(json.dumps(draft, ensure_ascii=False))

        result = run_repair_pictures(store_key, product_key, workspace_dir=str(ws))
        assert result["total"] == 1
        assert result["already_uploaded"] == 1
        assert result["newly_uploaded"] == 0
        assert result["updated_draft"] is False

    def test_skips_missing_file(self, tmp_path: Path):
        """An asset with a non-existing source_path → skipped, listed in failed."""
        ws = tmp_path / "workspace"
        store_key = "test_store"
        product_key = "test_prod"
        draft_dir = ws / "state" / store_key / "publish-drafts"
        draft_dir.mkdir(parents=True)
        draft = _make_draft(
            media_assets=[{"asset_key": "img-1", "source_path": str(tmp_path / "nonexistent.png"), "sub_role": "hero"}],
            picture_uploads=[],
        )
        (draft_dir / f"{product_key}.json").write_text(json.dumps(draft, ensure_ascii=False))

        result = run_repair_pictures(store_key, product_key, workspace_dir=str(ws))
        assert result["total"] == 1
        assert result["newly_uploaded"] == 0
        assert result["failed"] == ["img-1"]
        assert result["updated_draft"] is False

    def test_image_missing_but_all_uploaded_in_draft(self, tmp_path: Path, caplog):
        """Partial upload: one asset already in picture_uploads, one missing.
        
        Verifies that repair handles mixed state correctly.
        """
        ws = tmp_path / "workspace"
        store_key = "test_store"
        product_key = "test_prod"
        draft_dir = ws / "state" / store_key / "publish-drafts"
        draft_dir.mkdir(parents=True)

        draft = _make_draft(
            media_assets=[
                {"asset_key": "img-1", "source_path": str(tmp_path / "src_a.png"), "sub_role": "hero", "variant_key": "rojo"},
                {"asset_key": "img-2", "source_path": str(tmp_path / "src_b.png"), "sub_role": "detail", "variant_key": "rojo"},
            ],
            picture_uploads=[
                {"key": "img-1", "variant_key": "rojo", "sub_role": "hero", "picture_id": "pid-1", "url": "http://mlc/1.jpg"},
            ],
        )
        (draft_dir / f"{product_key}.json").write_text(json.dumps(draft, ensure_ascii=False))

        # img-2 has no source file → will be skipped
        result = run_repair_pictures(store_key, product_key, workspace_dir=str(ws))
        assert result["total"] == 2
        assert result["already_uploaded"] == 1
        assert result["newly_uploaded"] == 0
        assert result["failed"] == ["img-2"]
        assert result["updated_draft"] is False


# ── PublishCreateRequest.allow_missing_hero ─────────────────────────


def test_allow_missing_hero_field():
    """PublishCreateRequest accepts allow_missing_hero."""
    req = PublishCreateRequest(store_key="x", product_key="x", allow_missing_hero=True)
    assert req.allow_missing_hero is True

    req2 = PublishCreateRequest(store_key="x", product_key="x")
    assert req2.allow_missing_hero is False  # default


# ── meli_multipart_post retry behaviour (unit, no network) ──────────


class TestMeliMultipartPostRetry:
    def test_retryable_urlerror_criteria(self):
        """_is_retryable_urlerror detects SSL, EOF, connection, timeout."""
        from mercado_ops.meli.api_client import _is_retryable_urlerror

        # SSL errors
        ssl_err = URLError("SSL: CERTIFICATE_VERIFY_FAILED")
        assert _is_retryable_urlerror(ssl_err)

        # EOF
        eof_err = URLError("EOF occurred in violation of protocol")
        assert _is_retryable_urlerror(eof_err)

        # Connection reset
        reset_err = URLError("Connection reset by peer")
        assert _is_retryable_urlerror(reset_err)

        # Timeout
        timeout_err = URLError("The read operation timed out")
        assert _is_retryable_urlerror(timeout_err)

        # Non-retryable
        other_err = URLError("Name or service not known")
        assert not _is_retryable_urlerror(other_err)

        # Non-retryable (generic)
        dns_err = URLError("getaddrinfo failed")
        assert not _is_retryable_urlerror(dns_err)

    def test_non_retryable_url_error_not_caught(self):
        """_is_retryable_urlerror returns False for non-retryable."""
        from mercado_ops.meli.api_client import _is_retryable_urlerror

        err = URLError("404 Not Found")
        assert not _is_retryable_urlerror(err)

    def test_meli_api_error_has_attempts_attribute(self):
        """MeliApiError accepts attempts parameter."""
        from mercado_ops.meli.api_client import MeliApiError

        err = MeliApiError("test", attempts=3)
        assert err.attempts == 3
        assert str(err) == "test"

        err2 = MeliApiError("no attempts")
        # Default attempts is 0 in this version
        assert err2.attempts == 0


# ── meli_multipart_post control-flow tests ─────────────────────────


class TestMeliMultipartPostControlFlow:
    """Mocked control-flow tests for meli_multipart_post().

    These verify the real retry orchestration: 401 → refresh → SSL EOF
    → success, without hitting the network.
    """

    def test_401_then_ssl_eof_then_success(self, monkeypatch):
        """401 refresh does not consume retry budget; refreshed request gets
        full error protection and eventually succeeds."""
        from mercado_ops.meli.api_client import meli_multipart_post

        call_log: list[str] = []

        def _fake_read_json(_path):
            return {"access_token": "token-1", "refresh_token": "rt-1"}

        def _fake_refresh_token(_ws, _sk):
            call_log.append("refresh")
            return "token-2"

        class _FakeUrlopen:
            def __init__(self):
                self.call_count = 0

            def __call__(self, req, **kw):
                self.call_count += 1
                auth = req.headers.get("Authorization", "")
                if self.call_count == 1:
                    call_log.append("request-1-401")
                    # First call uses old token → 401
                    raise HTTPError(
                        req.full_url, 401, "token expired",
                        {}, None,
                    )
                elif self.call_count == 2:
                    call_log.append("request-2-ssl-eof")
                    # Second call (refreshed token) → SSL EOF
                    raise URLError("EOF occurred in violation of protocol")
                elif self.call_count == 3:
                    call_log.append("request-3-success")
                    # Third call → success
                    import io
                    mock_resp = io.BytesIO(b'{"id": "pic-123", "status": "ok"}')
                    return FakeResp(mock_resp)

                raise RuntimeError(f"unexpected call #{self.call_count}")

        class FakeResp:
            def __init__(self, data):
                self.data = data

            def read(self):
                return self.data.read()

            def decode(self, enc):
                return self.data.getvalue().decode(enc)

        import json
        from unittest.mock import ANY

        monkeypatch.setattr(
            "mercado_ops.meli.api_client._read_json", _fake_read_json,
        )
        monkeypatch.setattr(
            "mercado_ops.meli.api_client._refresh_token", _fake_refresh_token,
        )
        # Patch the module-level urlopen reference, not urllib.request.urlopen
        fake_urlopen = _FakeUrlopen()
        monkeypatch.setattr(
            "mercado_ops.meli.api_client.urlopen", fake_urlopen,
        )

        ws_fake = Path("/tmp/fake_ws")
        result = meli_multipart_post(
            ws_fake, "test_store",
            "https://api.mercadolibre.com/pictures/items/upload",
            b"fake-body", "multipart/form-data; boundary=xyz",
            max_retries=3,
        )

        # Expected sequence: 401 → refresh → SSL EOF → success
        assert call_log == [
            "request-1-401",
            "refresh",
            "request-2-ssl-eof",
            "request-3-success",
        ], f"unexpected call sequence: {call_log}"
        assert result == {"id": "pic-123", "status": "ok"}

    def test_401_then_ssl_eof_exhaustion(self, monkeypatch):
        """401 refresh resets retry budget; after refresh, 3 consecutive
        SSL EOFs still cause eventual failure."""
        from mercado_ops.meli.api_client import MeliApiError, meli_multipart_post
        import json

        call_log: list[str] = []

        def _fake_read_json(_path):
            return {"access_token": "token-1", "refresh_token": "rt-1"}

        def _fake_refresh_token(_ws, _sk):
            call_log.append("refresh")
            return "token-2"

        class _FakeUrlopen:
            def __init__(self):
                self.call_count = 0

            def __call__(self, req, **kw):
                self.call_count += 1
                if self.call_count == 1:
                    call_log.append("request-1-401")
                    raise HTTPError(
                        req.full_url, 401, "token expired",
                        {}, None,
                    )
                else:
                    call_log.append(f"request-{self.call_count}-ssl-eof")
                    raise URLError("EOF occurred in violation of protocol")

        monkeypatch.setattr(
            "mercado_ops.meli.api_client._read_json", _fake_read_json,
        )
        monkeypatch.setattr(
            "mercado_ops.meli.api_client._refresh_token", _fake_refresh_token,
        )
        # Patch the module-level urlopen reference
        monkeypatch.setattr(
            "mercado_ops.meli.api_client.urlopen", _FakeUrlopen(),
        )

        with pytest.raises(MeliApiError) as excinfo:
            meli_multipart_post(
                Path("/tmp/fake_ws"), "test_store",
                "https://api.mercadolibre.com/pictures/items/upload",
                b"fake-body", "multipart/form-data; boundary=xyz",
                max_retries=3,
            )

        # After 401 refresh: 3 SSL EOFs exhausted → fails
        assert call_log == [
            "request-1-401",
            "refresh",
            "request-2-ssl-eof",  # 1st retry
            "request-3-ssl-eof",  # 2nd retry
            "request-4-ssl-eof",  # 3rd retry → exhausted
        ], f"unexpected call sequence: {call_log}"
        assert "EOF" in str(excinfo.value)

