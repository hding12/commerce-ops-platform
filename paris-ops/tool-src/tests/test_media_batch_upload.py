"""Comprehensive tests for multi-file batch upload of media upload-temp.

Tests CLI helper functions, batch splitting, MIME detection, resume,
fail-fast, keep-going, and output structure.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock, call

from paris_ops.clients.http import ApiResult
from paris_ops.clients.pim_bff import PimBffClient, _mime_from_ext


# ── Fixtures ─────────────────────────────────────────────────────────


def _fake_bff_client() -> PimBffClient:
    """显式构造带无效 fake base_url/api_key 的 PimBffClient。

    不用真实 store 名、不触发旧 store/env 凭据解析（不读任何 workspace/secrets）。
    """
    return PimBffClient(base_url="https://bff.example.test", api_key="fake-bff-apikey")


def _make_images(count: int, prefix: str = "img") -> list[Path]:
    """Create temporary image files with varied sizes."""
    tmpdir = Path(tempfile.mkdtemp())
    paths = []
    for i in range(count):
        ext = ".jpg" if i % 3 != 2 else ".png"
        name = f"{prefix}-{i:03d}{ext}"
        path = tmpdir / name
        # Vary sizes so bytes-based splitting is testable
        size = 100 + (i * 37)
        path.write_bytes(b"x" * size)
        paths.append(path)
    return paths


def _make_manifest(paths: list[Path], as_json: bool = True) -> Path:
    """Create a manifest file listing image paths."""
    tmpdir = Path(tempfile.mkdtemp())
    manifest = tmpdir / "manifest.txt"
    if as_json:
        manifest.write_text(json.dumps([str(p) for p in paths]), encoding="utf-8")
    else:
        manifest.write_text("\n".join(str(p) for p in paths), encoding="utf-8")
    return manifest


def _fake_args(**overrides) -> object:
    """Build a fake argparse Namespace."""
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
        "max_total_bytes": 10485760,
        "resume_from": None,
        "only_failed_from": None,
        "fail_fast": False,
        "keep_going": True,
    }
    base.update(overrides)
    # Ensure image_paths is a list
    if base["image_paths"] is None:
        base["image_paths"] = []
    return type("FakeArgs", (), base)()


# ── Tests ────────────────────────────────────────────────────────────


class TestMimeDetection(unittest.TestCase):
    """Test _detect_mime and _mime_from_ext."""

    def test_mime_jpg(self) -> None:
        from paris_ops.commands.media import _detect_mime
        self.assertEqual(_detect_mime(Path("test.jpg")), "image/jpeg")
        self.assertEqual(_detect_mime(Path("test.jpeg")), "image/jpeg")

    def test_mime_png(self) -> None:
        from paris_ops.commands.media import _detect_mime
        self.assertEqual(_detect_mime(Path("test.png")), "image/png")

    def test_mime_gif(self) -> None:
        from paris_ops.commands.media import _detect_mime
        self.assertEqual(_detect_mime(Path("test.gif")), "image/gif")

    def test_mime_webp(self) -> None:
        from paris_ops.commands.media import _detect_mime
        self.assertEqual(_detect_mime(Path("test.webp")), "image/webp")

    def test_mime_default(self) -> None:
        from paris_ops.commands.media import _detect_mime
        self.assertEqual(_detect_mime(Path("test.unknown")), "image/jpeg")

    def test_mime_from_ext_pim_client(self) -> None:
        self.assertEqual(_mime_from_ext("test.jpg"), "image/jpeg")
        self.assertEqual(_mime_from_ext("test.png"), "image/png")
        self.assertEqual(_mime_from_ext("test.gif"), "image/gif")
        self.assertEqual(_mime_from_ext("test.webp"), "image/webp")
        self.assertEqual(_mime_from_ext("test.xyz"), "image/jpeg")


class TestCollectImagePaths(unittest.TestCase):
    """Test _collect_image_paths."""

    def test_from_positional_args(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        paths = _make_images(3)
        args = _fake_args(image_paths=[str(p) for p in paths])
        result = _collect_image_paths(args)
        self.assertEqual(len(result), 3)
        for p in paths:
            self.assertIn(p.resolve(), result)

    def test_from_manifest_json(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        paths = _make_images(3)
        manifest = _make_manifest(paths, as_json=True)
        args = _fake_args(manifest=str(manifest))
        result = _collect_image_paths(args)
        self.assertEqual(len(result), 3)
        for p in paths:
            self.assertIn(p.resolve(), result)

    def test_from_manifest_text(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        paths = _make_images(3)
        manifest = _make_manifest(paths, as_json=False)
        args = _fake_args(manifest=str(manifest))
        result = _collect_image_paths(args)
        self.assertEqual(len(result), 3)

    def test_from_directory(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        paths = _make_images(5)
        dir_path = paths[0].parent
        args = _fake_args(dir=str(dir_path))
        result = _collect_image_paths(args)
        self.assertEqual(len(result), 5)

    def test_from_directory_with_glob(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        paths = _make_images(6)  # mix of .jpg and .png
        dir_path = paths[0].parent
        args = _fake_args(dir=str(dir_path), glob="*.png")
        result = _collect_image_paths(args)
        self.assertTrue(all(p.suffix == ".png" for p in result))

    def test_deduplicate_paths(self) -> None:
        """Same path from positional and manifest should be deduplicated."""
        from paris_ops.commands.media import _collect_image_paths
        paths = _make_images(2)
        manifest = _make_manifest(paths, as_json=True)
        args = _fake_args(
            image_paths=[str(paths[0]), str(paths[0])],
            manifest=str(manifest),
        )
        result = _collect_image_paths(args)
        self.assertEqual(len(result), 2)  # 2 unique files, not 3

    def test_empty_raises_error(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        args = _fake_args()
        with self.assertRaises(ValueError):
            _collect_image_paths(args)

    def test_missing_file_raises_error(self) -> None:
        from paris_ops.commands.media import _collect_image_paths
        args = _fake_args(image_paths=["/nonexistent/file.jpg"])
        with self.assertRaises(FileNotFoundError):
            _collect_image_paths(args)


class TestBatchSplit(unittest.TestCase):
    """Test _split_batches."""

    def test_batch_split_by_count(self) -> None:
        from paris_ops.commands.media import _split_batches
        files = [(Path(f"img{i}.jpg"), 100) for i in range(25)]
        batches = _split_batches(files, batch_size=10, max_bytes=999999)
        self.assertEqual(len(batches), 3)  # 10+10+5
        self.assertEqual(len(batches[0]), 10)
        self.assertEqual(len(batches[1]), 10)
        self.assertEqual(len(batches[2]), 5)

    def test_batch_split_by_bytes(self) -> None:
        from paris_ops.commands.media import _split_batches
        # Each file is 300 bytes, max_bytes=1000 => 3 per batch
        files = [(Path(f"img{i}.jpg"), 300) for i in range(10)]
        batches = _split_batches(files, batch_size=100, max_bytes=1000)
        self.assertEqual(len(batches), 4)  # 3+3+3+1
        self.assertEqual(len(batches[0]), 3)
        self.assertEqual(len(batches[1]), 3)
        self.assertEqual(len(batches[2]), 3)
        self.assertEqual(len(batches[3]), 1)

    def test_single_file_exceeds_max_bytes_error(self) -> None:
        from paris_ops.commands.media import _split_batches
        files = [(Path("/tmp/big.png"), 6_500_000)]
        with self.assertRaises(ValueError) as ctx:
            _split_batches(files, batch_size=10, max_bytes=5_000_000)
        msg = str(ctx.exception)
        self.assertIn("Try: --max-total-bytes", msg)

    def test_file_at_exact_limit_passes(self) -> None:
        from paris_ops.commands.media import _split_batches
        files = [(Path("/tmp/just_right.png"), 10_485_760)]
        batches = _split_batches(files, batch_size=10, max_bytes=10_485_760)
        self.assertEqual(len(batches), 1)

    def test_empty_files_list(self) -> None:
        from paris_ops.commands.media import _split_batches
        batches = _split_batches([], batch_size=10, max_bytes=5_242_880)
        self.assertEqual(batches, [])


class TestExtractTempUrls(unittest.TestCase):
    """Test _extract_temp_urls."""

    def test_list_str(self) -> None:
        from paris_ops.commands.media import _extract_temp_urls
        result = _extract_temp_urls(["https://cdn.example.com/img1.jpg"])
        self.assertEqual(result, ["https://cdn.example.com/img1.jpg"])

    def test_results_dict(self) -> None:
        from paris_ops.commands.media import _extract_temp_urls
        result = _extract_temp_urls({
            "results": ["https://cdn.example.com/img1.jpg",
                        "https://cdn.example.com/img2.jpg"]
        })
        self.assertEqual(len(result), 2)

    def test_url_field(self) -> None:
        from paris_ops.commands.media import _extract_temp_urls
        result = _extract_temp_urls({"url": "https://cdn.example.com/img1.jpg"})
        self.assertEqual(result, ["https://cdn.example.com/img1.jpg"])

    def test_tempUrl_field(self) -> None:
        from paris_ops.commands.media import _extract_temp_urls
        result = _extract_temp_urls({"tempUrl": "https://cdn.example.com/img1.jpg"})
        self.assertEqual(result, ["https://cdn.example.com/img1.jpg"])

    def test_returns_empty_for_unknown_shape(self) -> None:
        from paris_ops.commands.media import _extract_temp_urls
        result = _extract_temp_urls({"foo": "bar"})
        self.assertEqual(result, [])

    def test_filters_non_urls(self) -> None:
        from paris_ops.commands.media import _extract_temp_urls
        result = _extract_temp_urls(["not-a-url", "https://cdn.example.com/img.jpg"])
        self.assertEqual(result, ["https://cdn.example.com/img.jpg"])


class TestSingleFileBackwardCompat(unittest.TestCase):
    """Test that single file upload still works with backward compat."""

    def test_single_file_still_works(self) -> None:
        """Single file gets temp_url and filename fields."""
        path = _make_images(1)[0]
        args = _fake_args(image_paths=[str(path)])

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/single.jpg"],
                raw_body='["https://cdn.paris.cl/temp/single.jpg"]',
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)

        self.assertEqual(code, 0)
        # Verify upload_temp_medias was called with single file
        pim_client.upload_temp_medias.assert_called_once()

    def test_filename_override_used_in_upload(self) -> None:
        """--filename override is passed to upload_temp_medias instead of path.name."""
        paths = _make_images(1)
        path = paths[0]
        args = _fake_args(image_paths=[str(path)], filename="override-name.jpg", apply=True)

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=[f"https://cdn.paris.cl/temp/override-name.jpg"],
                raw_body='["https://cdn.paris.cl/temp/override-name.jpg"]',
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)

        self.assertEqual(code, 0)
        # Verify upload_temp_medias was called with the override filename
        call_args = pim_client.upload_temp_medias.call_args
        self.assertIsNotNone(call_args)
        files_arg = call_args[0][0]
        self.assertEqual(len(files_arg), 1)
        called_filename = files_arg[0][0]
        self.assertEqual(called_filename, "override-name.jpg")

    def test_single_auth_call(self) -> None:
        """verify auth is called only once for batch."""
        paths = _make_images(2)
        args = _fake_args(image_paths=[str(p) for p in paths])

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=[f"https://cdn.paris.cl/temp/img{i}.jpg" for i in range(2)],
                raw_body="[]",
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)

        self.assertEqual(code, 0)
        mock_pub.assert_called_once()
        mock_pim.assert_called_once()


class TestMultiFileBatchUpload(unittest.TestCase):
    """Test multi-file upload with various scenarios."""

    def _run_batch(
        self,
        paths: list[Path],
        response_data: object = None,
        response_ok: bool = True,
        response_error: str | None = None,
        **kwargs,
    ) -> tuple[int, str, object]:
        """Run upload-temp with given paths and mocked PIM response."""
        if response_data is None:
            response_data = [f"https://cdn.paris.cl/temp/{p.name}" for p in paths]

        args = _fake_args(image_paths=[str(p) for p in paths], **kwargs)

        import sys
        from io import StringIO

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=response_ok,
                status_code=201 if response_ok else 500,
                data=response_data,
                raw_body=json.dumps(response_data) if response_data else "",
                error=response_error,
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        return code, output, pim_client

    def _parse_output(self, output: str) -> dict:
        """Parse JSON output from stdout."""
        # In json format, the entire output is JSON
        output = output.strip()
        try:
            parsed = json.loads(output)
            if isinstance(parsed, dict):
                return parsed
            return {}
        except json.JSONDecodeError:
            pass
        return {}

    def test_multi_file_url_order_matches(self) -> None:
        """URLs are mapped to files in the correct order."""
        paths = _make_images(3)
        expected_urls = [
            "https://cdn.paris.cl/temp/first.jpg",
            "https://cdn.paris.cl/temp/second.jpg",
            "https://cdn.paris.cl/temp/third.jpg",
        ]
        code, out, _ = self._run_batch(paths, response_data=expected_urls)
        self.assertEqual(code, 0)
        parsed = self._parse_output(out)
        self.assertEqual(parsed.get("uploaded_count"), 3)
        self.assertEqual(parsed.get("temp_urls"), expected_urls)

    def test_json_output_parseable(self) -> None:
        """Full output dict is valid JSON with expected structure."""
        paths = _make_images(4)
        code, out, _ = self._run_batch(paths)
        self.assertEqual(code, 0)
        parsed = self._parse_output(out)
        self.assertIn("success", parsed)
        self.assertIn("input_count", parsed)
        self.assertIn("uploaded_count", parsed)
        self.assertIn("batch_count", parsed)
        self.assertIn("batches", parsed)
        self.assertIn("files", parsed)
        self.assertIn("temp_urls", parsed)
        self.assertIn("file_map", parsed)
        self.assertEqual(parsed["input_count"], 4)
        self.assertEqual(parsed["uploaded_count"], 4)

    def test_list_str_response_parsing(self) -> None:
        """list[str] response shape is correctly handled."""
        paths = _make_images(2)
        code, out, _ = self._run_batch(paths, response_data=[
            "https://cdn.paris.cl/temp/a.jpg",
            "https://cdn.paris.cl/temp/b.jpg",
        ])
        self.assertEqual(code, 0)
        parsed = self._parse_output(out)
        self.assertEqual(len(parsed["temp_urls"]), 2)

    def test_results_dict_response_parsing(self) -> None:
        """{\"results\": [...]} response shape is correctly handled."""
        paths = _make_images(2)
        code, out, _ = self._run_batch(paths, response_data={
            "results": [
                "https://cdn.paris.cl/temp/a.jpg",
                "https://cdn.paris.cl/temp/b.jpg",
            ]
        })
        self.assertEqual(code, 0)
        parsed = self._parse_output(out)
        self.assertEqual(len(parsed["temp_urls"]), 2)

    def test_keep_going_on_batch_failure(self) -> None:
        """With keep-going (default), batch failure continues to next batch."""
        paths = _make_images(5)  # 2 batches (batch_size=3 -> 3+2)

        call_count = [0]

        class CountingMock:
            def upload_temp_medias(self, files):
                call_count[0] += 1
                # First batch always fails (even across retries)
                if call_count[0] <= 3:
                    return ApiResult(
                        success=False, status_code=500,
                        data=None, error="Internal server error",
                    )
                return ApiResult(
                    success=True, status_code=201,
                    data=["https://cdn.paris.cl/temp/ok.jpg", "https://cdn.paris.cl/temp/ok2.jpg"],
                    raw_body="[]",
                )

        args = _fake_args(
            image_paths=[str(p) for p in paths],
            batch_size=3, keep_going=True, fail_fast=False,
        )

        import sys
        from io import StringIO

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
        ):
            mock_pim.return_value = CountingMock()
            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        # First batch fails after 3 retries (1 initial + 2 retries),
        # second batch succeeds on 4th call
        self.assertEqual(code, 1)  # overall failure
        parsed = self._parse_output(output)
        self.assertEqual(parsed["uploaded_count"], 2)
        self.assertFalse(parsed["success"])

    def test_fail_fast_on_batch_failure(self) -> None:
        """With fail-fast, abort immediately on first batch failure (after retries exhausted)."""
        paths = _make_images(5)  # 2 batches

        call_count = [0]

        class FailFastMock:
            def upload_temp_medias(self, files):
                call_count[0] += 1
                # First batch always fails (3+ retries)
                if call_count[0] <= 3:
                    return ApiResult(
                        success=False, status_code=500,
                        data=None, error="Internal server error",
                    )
                return ApiResult(
                    success=True, status_code=201,
                    data=["https://cdn.paris.cl/temp/ok.jpg"],
                    raw_body="[]",
                )

        args = _fake_args(
            image_paths=[str(p) for p in paths],
            batch_size=3, fail_fast=True, keep_going=False,
        )

        import sys
        from io import StringIO

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
        ):
            mock_pim.return_value = FailFastMock()
            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        # Should abort after first batch failure
        self.assertEqual(code, 1)
        # First batch: 1 initial + 2 retries = 3 calls, second batch never attempted
        self.assertEqual(call_count[0], 3)
        self.assertIn("fail_fast", output)

    def test_partial_success_filename_override(self) -> None:
        """Partial success with --filename override still reports override name (retries remaining file)."""
        paths = _make_images(2)
        args = _fake_args(image_paths=[str(p) for p in paths],
                          filename="override-name.jpg", apply=True)

        call_log: list[list[tuple[str, bytes, str]]] = []

        def _mock_upload(files):
            call_log.append(files)
            # Always return only 1 URL regardless of how many files
            return ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/img1.jpg"],
                raw_body='["https://cdn.paris.cl/temp/img1.jpg"]',
            )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            mock_pim.return_value.upload_temp_medias = _mock_upload
            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)

        # With retry: attempt 1 uploads 2 files, gets 1 URL → partial success
        # Attempt 2 retries 1 file, gets 1 URL → full success
        # So code = 0 (all files uploaded)
        self.assertEqual(code, 0)
        # Override filename was used in all upload calls
        for files in call_log:
            for entry in files:
                self.assertEqual(entry[0], "override-name.jpg")

    def test_resume_from_skips_existing(self) -> None:
        """--resume-from skips files that already have temp URLs."""
        paths = _make_images(3)

        # Create a resume file with 2 already-uploaded files
        resume_data = {
            "file_map": {
                str(paths[0].resolve()): "https://cdn.paris.cl/temp/img000.jpg",
                str(paths[1].resolve()): "https://cdn.paris.cl/temp/img001.jpg",
            },
        }
        resume_path = Path(tempfile.mkdtemp()) / "resume.json"
        resume_path.write_text(json.dumps(resume_data), encoding="utf-8")

        args = _fake_args(
            image_paths=[str(p) for p in paths],
            resume_from=str(resume_path),
        )

        import sys
        from io import StringIO

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/img002.jpg"],
                raw_body='["https://cdn.paris.cl/temp/img002.jpg"]',
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = self._parse_output(output)
        self.assertEqual(parsed["uploaded_count"], 1)  # Only 1 new upload
        self.assertEqual(parsed["skipped_count"], 2)
        # file_map should include all 3 (2 resumed + 1 uploaded)
        self.assertEqual(len(parsed["file_map"]), 3)

    def test_only_failed_from(self) -> None:
        """--only-failed-from re-uploads only failed files."""
        paths = _make_images(3)

        # Create a previous run result with 1 failed file
        failed_data = {
            "files": [
                {"path": str(paths[0].resolve()), "success": True, "temp_url": "https://cdn.paris.cl/temp/ok.jpg"},
                {"path": str(paths[1].resolve()), "success": False, "temp_url": None, "error": "Upload failed"},
                {"path": str(paths[2].resolve()), "success": True, "temp_url": "https://cdn.paris.cl/temp/ok2.jpg"},
            ],
        }
        failed_path_ = Path(tempfile.mkdtemp()) / "failed.json"
        failed_path_.write_text(json.dumps(failed_data), encoding="utf-8")

        args = _fake_args(
            image_paths=[str(p) for p in paths],
            only_failed_from=str(failed_path_),
        )

        import sys
        from io import StringIO

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
        ):
            pim_client = mock_pim.return_value
            pim_client.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/retry-ok.jpg"],
                raw_body='["https://cdn.paris.cl/temp/retry-ok.jpg"]',
            )

            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = self._parse_output(output)
        self.assertEqual(parsed["uploaded_count"], 1)  # Only 1 file re-uploaded
        self.assertEqual(parsed["input_count"], 1)  # Only 1 file in input


class TestPimBffClientBatch(unittest.TestCase):
    """Test the PimBffClient.upload_temp_medias method."""

    def test_upload_temp_medias_called_with_mime(self) -> None:
        """upload_temp_medias passes correct MIME types."""
        client = _fake_bff_client()
        client._token = "fake-token"

        # Mock the http client
        mock_http = MagicMock()
        mock_http.post.return_value = ApiResult(
            success=True, status_code=201,
            data=["https://cdn.paris.cl/temp/img.jpg"],
            raw_body='["https://cdn.paris.cl/temp/img.jpg"]',
        )
        client._http = mock_http

        files = [
            ("test.jpg", b"fake-jpg", "image/jpeg"),
            ("test.png", b"fake-png", "image/png"),
        ]
        result = client.upload_temp_medias(files)

        self.assertTrue(result.ok)
        # Verify the body contains correct MIME types
        call_kwargs = mock_http.post.call_args[1]
        body = call_kwargs["body"]
        self.assertIn(b"image/jpeg", body)
        self.assertIn(b"image/png", body)
        self.assertIn(b"test.jpg", body)
        self.assertIn(b"test.png", body)

    def test_upload_temp_media_delegates(self) -> None:
        """Single-file upload_temp_media delegates to upload_temp_medias."""
        client = _fake_bff_client()
        client._token = "fake-token"

        mock_http = MagicMock()
        mock_http.post.return_value = ApiResult(
            success=True, status_code=201,
            data=["https://cdn.paris.cl/temp/single.jpg"],
            raw_body='["https://cdn.paris.cl/temp/single.jpg"]',
        )
        client._http = mock_http

        result = client.upload_temp_media(b"fake-data", filename="single.jpg")

        self.assertTrue(result.ok)
        call_kwargs = mock_http.post.call_args[1]
        body = call_kwargs["body"]
        self.assertIn(b"single.jpg", body)
        self.assertIn(b"image/jpeg", body)

    def test_upload_temp_medias_multiple_files(self) -> None:
        """Batch upload builds multipart with multiple file parts."""
        client = _fake_bff_client()
        client._token = "fake-token"

        mock_http = MagicMock()
        mock_http.post.return_value = ApiResult(
            success=True, status_code=201,
            data=["https://cdn.paris.cl/temp/a.jpg", "https://cdn.paris.cl/temp/b.jpg"],
            raw_body='["https://cdn.paris.cl/temp/a.jpg","https://cdn.paris.cl/temp/b.jpg"]',
        )
        client._http = mock_http

        files = [
            ("a.jpg", b"aaa", "image/jpeg"),
            ("b.png", b"bbb", "image/png"),
        ]
        result = client.upload_temp_medias(files)

        self.assertTrue(result.ok)
        call_kwargs = mock_http.post.call_args[1]
        body = call_kwargs["body"]
        # Check both filenames and types appear
        self.assertIn(b'a.jpg', body)
        self.assertIn(b'b.png', body)
        self.assertIn(b'image/jpeg', body)
        self.assertIn(b'image/png', body)
        # Check both file contents
        self.assertIn(b'aaa', body)
        self.assertIn(b'bbb', body)
        # Verify Content-Type header
        headers = call_kwargs["headers"]
        ct = headers.get("Content-Type", "")
        self.assertIn("multipart/form-data", ct)
        self.assertIn("boundary=", ct)


class TestDryRunMode(unittest.TestCase):
    """Test dry-run output structure."""

    def test_dry_run_shows_file_info(self) -> None:
        """Dry-run shows file count, batch count, file list."""
        paths = _make_images(7)
        args = _fake_args(
            image_paths=[str(p) for p in paths],
            apply=False,
        )

        import sys
        from io import StringIO

        with (
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
        ):
            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.assertIn("dry_run", output)
        self.assertIn("file_count", output)
        self.assertIn("batch_count", output)
        self.assertIn("files", output)


class TestRetryLogic(unittest.TestCase):
    """Test retry logic for media upload-temp batch uploads."""

    def _run_with_mock(self, paths: list[Path], mock_fn, **kwargs) -> tuple[int, dict]:
        """Run upload-temp with a custom upload mock function."""
        import sys
        from io import StringIO

        args = _fake_args(image_paths=[str(p) for p in paths], **kwargs)

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
            patch("sys.stderr", new_callable=StringIO),
            patch("time.sleep"),  # Don't actually sleep during retries
        ):
            mock_pim.return_value.upload_temp_medias = mock_fn
            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)
            output = mock_stdout.getvalue()

        output = output.strip()
        try:
            parsed = json.loads(output)
        except (json.JSONDecodeError, ValueError):
            parsed = {}
        return code, parsed

    def test_retry_transient_failure_then_success(self) -> None:
        """URLError (status_code=0) triggers retry, second attempt succeeds."""
        paths = _make_images(2)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            if call_count[0] == 1:
                return ApiResult(
                    success=False, status_code=0,
                    data=None, error="Connection error: [Errno 110] Connection timed out",
                )
            return ApiResult(
                success=True, status_code=201,
                data=[f"https://cdn.paris.cl/temp/{i}.jpg" for i in range(len(files))],
                raw_body="[]",
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 0)
        self.assertTrue(parsed.get("success"))
        self.assertEqual(parsed.get("uploaded_count"), 2)
        # 2 calls: 1 initial + 1 retry
        self.assertEqual(call_count[0], 2)

    def test_retry_timeout_then_success(self) -> None:
        """Timeout (status_code=0) triggers retry, second attempt succeeds."""
        paths = _make_images(1)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            if call_count[0] == 1:
                return ApiResult(
                    success=False, status_code=0,
                    data=None, error="Connection error: timed out",
                )
            return ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/retry-ok.jpg"],
                raw_body='["https://cdn.paris.cl/temp/retry-ok.jpg"]',
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 0)
        self.assertTrue(parsed.get("success"))
        self.assertEqual(parsed.get("uploaded_count"), 1)

    def test_retry_http_500_then_success(self) -> None:
        """HTTP 500 triggers retry, second attempt succeeds."""
        paths = _make_images(2)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            if call_count[0] == 1:
                return ApiResult(
                    success=False, status_code=500,
                    data=None, error="Internal server error",
                )
            return ApiResult(
                success=True, status_code=201,
                data=[f"https://cdn.paris.cl/temp/{i}.jpg" for i in range(len(files))],
                raw_body="[]",
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 0)
        self.assertTrue(parsed.get("success"))
        self.assertEqual(parsed.get("uploaded_count"), 2)

    def test_no_retry_on_http_400(self) -> None:
        """HTTP 400 does NOT retry."""
        paths = _make_images(1)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            return ApiResult(
                success=False, status_code=400,
                data=None, error="Bad request: invalid file",
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 1)
        self.assertFalse(parsed.get("success"))
        # Only 1 attempt (no retry)
        self.assertEqual(call_count[0], 1)

    def test_no_retry_on_http_403(self) -> None:
        """HTTP 403 does NOT retry."""
        paths = _make_images(1)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            return ApiResult(
                success=False, status_code=403,
                data=None, error="Forbidden",
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 1)
        self.assertFalse(parsed.get("success"))
        self.assertEqual(call_count[0], 1)

    def test_retry_partial_success_only_failed_files(self) -> None:
        """Partial success retries only files that didn't get URLs."""
        paths = _make_images(3)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            if call_count[0] == 1:
                # 3 files uploaded, only 2 URLs returned
                return ApiResult(
                    success=True, status_code=201,
                    data=[
                        "https://cdn.paris.cl/temp/img000.jpg",
                        "https://cdn.paris.cl/temp/img001.jpg",
                    ],
                    raw_body="[]",
                )
            if call_count[0] == 2:
                # Retry: 1 file remaining, 1 URL returned
                return ApiResult(
                    success=True, status_code=201,
                    data=["https://cdn.paris.cl/temp/img002.jpg"],
                    raw_body='["https://cdn.paris.cl/temp/img002.jpg"]',
                )
            return ApiResult(
                success=True, status_code=201,
                data=[f"https://cdn.paris.cl/temp/extra-{i}.jpg" for i in range(len(files))],
                raw_body="[]",
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 0)
        self.assertTrue(parsed.get("success"))
        self.assertEqual(parsed.get("uploaded_count"), 3)
        # 2 calls: 1 initial (got 2/3) + 1 retry (got 1/1)
        self.assertEqual(call_count[0], 2)
        # All 3 URLs present
        self.assertEqual(len(parsed.get("temp_urls", [])), 3)

    def test_partial_retry_preserves_successful_urls(self) -> None:
        """First attempt gets 2/3 URLs, retry gets the last one — no URLs lost."""
        paths = _make_images(3)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            if call_count[0] == 1:
                return ApiResult(
                    success=True, status_code=201,
                    data=[
                        "https://cdn.paris.cl/temp/first.jpg",
                        "https://cdn.paris.cl/temp/second.jpg",
                    ],
                    raw_body="[]",
                )
            return ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/third.jpg"],
                raw_body='["https://cdn.paris.cl/temp/third.jpg"]',
            )

        code, parsed = self._run_with_mock(paths, mock_upload)
        self.assertEqual(code, 0)
        temp_urls = parsed.get("temp_urls", [])
        self.assertIn("https://cdn.paris.cl/temp/first.jpg", temp_urls)
        self.assertIn("https://cdn.paris.cl/temp/second.jpg", temp_urls)
        self.assertIn("https://cdn.paris.cl/temp/third.jpg", temp_urls)
        self.assertEqual(len(temp_urls), 3)

    def test_http_timeout_param(self) -> None:
        """--http-timeout is passed through to PimBffClient."""
        paths = _make_images(1)

        args = _fake_args(
            image_paths=[str(p) for p in paths],
            http_timeout=60,
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(MagicMock(), "")) as mock_pub,
            patch("paris_ops.commands.media._ensure_pim_client") as mock_pim,
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            mock_pim.return_value.upload_temp_medias.return_value = ApiResult(
                success=True, status_code=201,
                data=["https://cdn.paris.cl/temp/test.jpg"],
                raw_body='["https://cdn.paris.cl/temp/test.jpg"]',
            )
            from paris_ops.commands.media import run_media_upload_temp
            code = run_media_upload_temp(args)

        self.assertEqual(code, 0)
        # Verify http_timeout was passed to _ensure_pim_client
        mock_pim.assert_called_once_with(
            "mingzhao",
            mock_pub.return_value[0],
            save_raw_dir=None,
            seller_id="",
            http_timeout=60,
        )

    def test_retry_attempts_in_output(self) -> None:
        """batch_results includes attempts list with attempt details."""
        paths = _make_images(2)
        call_count = [0]

        def mock_upload(files):
            call_count[0] += 1
            if call_count[0] == 1:
                return ApiResult(
                    success=False, status_code=500,
                    data=None, error="Internal server error",
                )
            return ApiResult(
                success=True, status_code=201,
                data=[f"https://cdn.paris.cl/temp/ok-{i}.jpg" for i in range(len(files))],
                raw_body="[]",
            )

        _, parsed = self._run_with_mock(paths, mock_upload)
        batches = parsed.get("batches", [])
        self.assertEqual(len(batches), 1)
        attempts = batches[0].get("attempts", [])
        self.assertEqual(len(attempts), 2)  # 2 attempts

        # First attempt: failed, transient error
        self.assertEqual(attempts[0]["attempt_number"], 1)
        self.assertFalse(attempts[0]["success"])
        self.assertIsNotNone(attempts[0]["error"])
        self.assertEqual(attempts[0]["retried_file_count"], 2)

        # Second attempt: success
        self.assertEqual(attempts[1]["attempt_number"], 2)
        self.assertTrue(attempts[1]["success"])
        self.assertEqual(attempts[1]["retried_file_count"], 2)
        self.assertEqual(len(attempts[1]["temp_urls"]), 2)


if __name__ == "__main__":
    unittest.main()
