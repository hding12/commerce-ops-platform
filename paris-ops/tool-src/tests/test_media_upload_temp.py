"""Tests for media upload-temp response parsing.

Covers all known Paris BFF upload-temp response shapes:
- list[str] (direct URL array)
- {"results": ["https://..."]}
- {"url": "https://..."}
- {"tempUrl": "https://..."}
- Unknown shape rejection
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from paris_ops.clients.http import ApiResult


def _fake_args(**overrides):
    """Build a fake argparse Namespace for media upload-temp tests."""
    base = {
        "store": "mingzhao",
        "format": "json",
        "image_paths": None,
        "filename": None,
        "apply": True,
        "save": False,
        "save_raw_dir": None,
        "manifest": None,
        "dir": None,
        "glob": None,
        "batch_size": 10,
        "max_total_bytes": 5242880,
        "resume_from": None,
        "only_failed_from": None,
        "fail_fast": False,
        "keep_going": True,
    }
    base.update(overrides)
    return type("FakeArgs", (), base)()


def _make_temp_image(name: str = "test.jpg", content: bytes = b"fake-image-data-123") -> Path:
    """Create a real temp image file and return its path."""
    tmpdir = Path(tempfile.mkdtemp())
    path = tmpdir / name
    path.write_bytes(content)
    return path


def _run_upload_temp_with_mock(data: object, path: Path | None = None) -> tuple[int, str]:
    """Helper: run media upload-temp with a mocked upload response."""
    import sys
    from io import StringIO

    if path is None:
        path = _make_temp_image()

    args = _fake_args(image_paths=[str(path)])

    with (
        patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
        patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
        patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        patch("sys.stderr", new_callable=StringIO),
    ):
        pim_client = mock_pim.return_value
        pim_client.upload_temp_medias.return_value = ApiResult(
            success=True,
            status_code=201,
            data=data,
            raw_body=json.dumps(data) if data else "",
        )

        from paris_ops.commands.media import run_media_upload_temp
        exit_code = run_media_upload_temp(args)
        output = mock_stdout.getvalue()

    return exit_code, output


class TestMediaUploadTempResponseParsing(unittest.TestCase):
    """Test upload-temp response shape normalization."""

    def test_list_of_strings(self) -> None:
        """list[str] — direct URL array."""
        code, out = _run_upload_temp_with_mock(
            ["https://cdn.paris.cl/temp/img1.jpg"]
        )
        self.assertEqual(code, 0)
        self.assertIn("img1.jpg", out)
        self.assertIn("temp_url", out)
        self.assertIn("temp_urls", out)

    def test_results_dict(self) -> None:
        """{"results": ["https://..."]} — wrapped array."""
        code, out = _run_upload_temp_with_mock({
            "results": ["https://cdn.paris.cl/temp/img1.jpg",
                        "https://cdn.paris.cl/temp/img2.jpg"]
        })
        self.assertEqual(code, 0)
        self.assertIn("temp_url", out)
        self.assertIn("temp_urls", out)

    def test_url_field(self) -> None:
        """{"url": "https://..."} — single URL."""
        code, out = _run_upload_temp_with_mock({
            "url": "https://cdn.paris.cl/temp/img1.jpg"
        })
        self.assertEqual(code, 0)
        self.assertIn("temp_url", out)
        self.assertIn("https://cdn.paris.cl/temp/img1.jpg", out)

    def test_tempUrl_field(self) -> None:
        """{"tempUrl": "https://..."} — another single URL shape."""
        code, out = _run_upload_temp_with_mock({
            "tempUrl": "https://cdn.paris.cl/temp/img1.jpg"
        })
        self.assertEqual(code, 0)
        self.assertIn("temp_url", out)

    def test_unknown_shape_rejected(self) -> None:
        """Unknown shape returns non-zero exit."""
        code, out = _run_upload_temp_with_mock({
            "something_else": "not-a-url"
        })
        self.assertEqual(code, 1)
        self.assertIn("No URLs returned", out)

    def test_empty_list_rejected(self) -> None:
        """Empty list returns non-zero."""
        code, out = _run_upload_temp_with_mock([])
        self.assertEqual(code, 1)

    def test_none_data_rejected(self) -> None:
        """None data returns non-zero."""
        code, out = _run_upload_temp_with_mock(None)
        self.assertEqual(code, 1)

    def test_save_writes_state(self) -> None:
        """--save writes state even for list[str] shape."""
        path = _make_temp_image()
        args = _fake_args(image_paths=[str(path)], save=True)

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("paris_ops.commands.media.write_state_json") as mock_write,
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/img1.jpg"],
                raw_body='["https://cdn.paris.cl/temp/img1.jpg"]',
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)

        self.assertEqual(code, 0)
        mock_write.assert_called()


if __name__ == "__main__":
    unittest.main()
