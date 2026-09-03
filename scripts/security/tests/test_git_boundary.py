"""S0-01 git_boundary 临时 fixture 测试。

所有测试只使用 tempfile 构造的临时目录，不接触项目真实工作区。
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import git_boundary as gb  # noqa: E402


def write_file(root: str, rel_path: str, content: str) -> str:
    full = os.path.join(root, *rel_path.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(content)
    return full


def run_cli(args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = gb.main(args)
    return code, out.getvalue(), err.getvalue()


def segmented_token():
    """确定性构造的高熵 token：分段拼接，含小写/大写/数字且非纯十六进制。"""
    return "".join(
        [
            "zQ8xKm2Pv5",
            "Rn9Yt3Wd1Fh",
            "6Jb4Lg7Cs0Xe",
        ]
    )


class GitBoundaryFixtureTests(unittest.TestCase):
    def test_preview_lists_safe_source_stably(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "zeta.py", "print(1)\n")
            write_file(tmp, "alpha.py", "print(2)\n")
            write_file(tmp, "sub/delta.py", "print(3)\n")
            write_file(tmp, "sub/beta.py", "# safe\n")
            code, out, _err = run_cli(["preview", tmp])
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            ["alpha.py", "sub/beta.py", "sub/delta.py", "zeta.py"],
        )

    def test_excluded_paths_never_read_or_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "src/ok.py", "print('ok')\n")
            write_file(
                tmp,
                "workspace/state/prod.sqlite",
                "secret db content\n",
            )
            env_secret = "API_" + "KEY=" + "secret\n"
            write_file(tmp, "secrets/prod.env", env_secret)
            write_file(tmp, "exports/sheet.xlsx", "binary")
            write_file(tmp, "experiments/trial.py", "raise RuntimeError('read me')\n")
            write_file(tmp, "agent-runs/pi/audit.json", '{"secret": true}\n')
            write_file(tmp, ".venv/bin/python", "binary")
            write_file(tmp, ".superpowers/note.md", "# private\n")
            write_file(tmp, "__pycache__/x.pyc", "binary")
            write_file(tmp, "dist/pkg.whl", "binary")
            write_file(tmp, ".env", env_secret)
            write_file(tmp, ".env.example", env_secret)
            write_file(tmp, "app.log", "secret log\n")
            write_file(tmp, "photo.png", "binary")
            write_file(tmp, "db.sqlite", "binary")

            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                norm = os.path.normpath(path)
                if not norm.endswith(os.path.join("src", "ok.py")):
                    raise AssertionError("forbidden read attempted: {0}".format(norm))
                return real_open(path, mode, *args, **kwargs)

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["src/ok.py"])
        for denied in (
            ".env",
            ".env.example",
            "workspace",
            "secrets",
            "exports",
            "experiments",
            "agent-runs",
            ".venv",
            ".superpowers",
            "__pycache__",
            "dist",
            "app.log",
            "photo.png",
            "db.sqlite",
        ):
            self.assertNotIn(denied, out)

    def test_unreadable_file_inside_denied_directory_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "src/ok.py", "print('ok')\n")
            trap = write_file(tmp, "secrets/trap", "do not read\n")
            os.chmod(trap, 0o000)
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join("src", "ok.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["src/ok.py"])
        self.assertNotIn("secrets/trap", out)

    @unittest.skipUnless(hasattr(os, "symlink"), "需要符号链接支持")
    def test_any_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            write_file(tmp, "safe.py", "print('safe')\n")
            target_file = write_file(outside, "secret.txt", "secret\n")
            os.symlink(target_file, os.path.join(tmp, "link.py"))
            os.symlink(outside, os.path.join(tmp, "dirlink"))
            code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["safe.py"])
        self.assertIn("link.py", err)
        self.assertIn("dirlink", err)
        self.assertIn("symlink", err)
        self.assertNotIn("secret.txt", out)

    def test_path_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_root = os.path.realpath(tmp)
            write_file(real_root, "sub/a.py", "print('x')\n")
            original_realpath = gb._realpath

            def fake_realpath(path):
                if path == real_root:
                    return real_root
                if os.path.normpath(path).endswith(os.path.join("sub", "a.py")):
                    return os.path.join(real_root, "..", "escape", "sub", "a.py")
                return original_realpath(path)

            with mock.patch("git_boundary._realpath", side_effect=fake_realpath):
                code, out, err = run_cli(["preview", real_root])

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("path-escape", err)
        self.assertIn("sub/a.py", err)

    def test_oversized_file_rejected_without_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = os.path.join(tmp, "big.py")
            with open(big, "wb") as fh:
                fh.write(b"x")
            os.truncate(big, gb.MAX_FILE_BYTES + 1)
            with mock.patch("git_boundary.open", side_effect=AssertionError):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("file-size-exceeded", err)
        self.assertIn("big.py", err)

    def test_private_key_header_reports_location_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            content = "-----BEGIN " + "RSA PRIVATE " + "KEY-----\n"
            write_file(tmp, "sample.txt", content)
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(
            payload["violations"],
            [{"path": "sample.txt", "rule": "private-key-header", "line": 1}],
        )
        combined = out + err
        self.assertNotIn("RSA PRIVATE", combined)
        self.assertNotIn("BEGIN", combined)

    def test_password_assignment_reports_location_without_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = "A1b2C3d4E5f6"
            prefix = "api_" + "token"
            content = prefix + " = '" + payload + "'\n"
            write_file(tmp, "config.py", content)
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload_data = json.loads(out)
        self.assertIn(
            {"path": "config.py", "rule": "credential-pattern", "line": 1},
            payload_data["violations"],
        )
        self.assertNotIn(payload, out + err)

    def test_high_entropy_assignment_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            value = segmented_token()
            name = "session_" + "fingerprint"
            write_file(tmp, "state_probe.py", name + " = '" + value + "'\n")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        rules = [item["rule"] for item in payload["violations"]]
        self.assertIn("high-entropy-assignment", rules)
        self.assertNotIn(value, out + err)

    def test_any_variable_name_high_entropy_token_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            value = segmented_token()
            write_file(tmp, "generic.py", "runtimeValue = \"" + value + "\"\n")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        rules = [item["rule"] for item in payload["violations"]]
        self.assertIn("high-entropy-assignment", rules)
        self.assertNotIn(value, out + err)

    def test_natural_language_sentence_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "note.py",
                "message = \"The quick brown fox jumps over the lazy dog "
                "and keeps running across the wide open field\"\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_package_name_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "pkg.py",
                "pkg = \"com.example.deep.nested.module.framework.service"
                ".repository.implementation\"\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_url_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "url.py",
                "endpoint = \"https://api.example.com/v1/charges/retrieve"
                "?expand[]=data&limit=25\"\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_hex_lockfile_hash_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            value = (
                "9f86d081884c7d659a2feaa0c55ad015"
                "a3bf4f1b2b0b822cd15d6c15b0f00a08"
            )
            write_file(tmp, "lock.py", "hash_value = \"" + value + "\"\n")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_letters_only_high_diversity_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            value = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
            write_file(tmp, "alpha.py", "phrase = \"" + value + "\"\n")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_check_json_clean_root_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\n")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["files"], ["ok.py"])
        self.assertEqual(payload["violations"], [])
        self.assertEqual(payload["violation_count"], 0)

    def test_media_word_directory_names_are_traversable(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "raw/notes.json", '{"ok": true}\n')
            write_file(tmp, "images.jpg/photo.txt", "safe alt\n")
            write_file(tmp, "assets.png/data.json", '{"b": 2}\n')
            code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.splitlines(),
            ["assets.png/data.json", "images.jpg/photo.txt", "raw/notes.json"],
        )

    def test_media_files_inside_media_word_dirs_stay_unopened(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "raw/capture.raw", "do not open\n")
            write_file(tmp, "images.jpg/photo.jpg", "do not open\n")
            write_file(tmp, "assets.png/logo.png", "do not open\n")
            write_file(tmp, "images.jpg/trick.png.txt", "do not open\n")
            ok = write_file(tmp, "raw/ok.json", '{"ok": true}\n')
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path) == os.path.normpath(ok):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["files"], ["raw/ok.json"])
        self.assertEqual(payload["violations"], [])

    def test_sensitive_deny_wins_over_media_word_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\n")
            for rel in (
                "workspace/raw/notes.json",
                "state/images.jpg/data.json",
                "secrets/assets.png/cap.png",
                "pkg.egg-info/raw/notes.txt",
                "girls-briefs-pattern-variants/raw/notes.json",
            ):
                write_file(tmp, rel, "do not open\n")
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join("ok.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["ok.py"])

    def test_check_violation_exit_code_is_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\n")
            write_file(
                tmp,
                "bad.txt",
                "-----BEGIN " + "OPENSSH " + "PRIVATE KEY-----\n",
            )
            code, _out, _err = run_cli(["check", tmp])

        self.assertEqual(code, 1)

    def test_directory_permission_error_is_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\n")
            locked_dir = os.path.join(tmp, "locked")
            os.makedirs(locked_dir)
            write_file(tmp, "locked/denied.py", "print('x')\n")
            original_scandir = os.scandir

            def guarded_scandir(path, *args, **kwargs):
                if os.path.normpath(path).rstrip(os.sep).endswith("locked"):
                    raise PermissionError(errno.EACCES, "denied", path)
                return original_scandir(path, *args, **kwargs)

            with mock.patch("git_boundary.os.scandir", side_effect=guarded_scandir):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["ok.py"])
        self.assertIn("locked", err)
        self.assertIn("permission-denied", err)

    def test_unreadable_candidate_file_is_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\n")
            write_file(tmp, "blocked.py", "print('x')\n")

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith("blocked.py"):
                    raise PermissionError(errno.EACCES, "denied", path)
                return open(path, mode, *args, **kwargs)

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIn(
            {"path": "blocked.py", "rule": "permission-denied"},
            payload["violations"],
        )

    @unittest.skipUnless(hasattr(os, "symlink"), "需要符号链接支持")
    def test_denied_named_and_suffixed_symlinks_are_reported(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            tempfile.TemporaryDirectory() as outside,
        ):
            write_file(tmp, "safe.py", "print('safe')\n")
            write_file(outside, "secret.txt", "topsecret\n")
            os.symlink(outside, os.path.join(tmp, "workspace"))
            os.symlink(outside, os.path.join(tmp, "archive"))
            photo_target = write_file(outside, "photo.png", "image-bytes\n")
            os.symlink(photo_target, os.path.join(tmp, "photo.png"))
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join(tmp, "safe.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["safe.py"])
        for denied in ("workspace", "archive", "photo.png"):
            self.assertIn(denied, err)
        self.assertIn("symlink", err)
        self.assertNotIn("topsecret", out + err)

    @unittest.skipUnless(hasattr(os, "symlink"), "需要符号链接支持")
    def test_root_symlink_is_rejected_without_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_root = os.path.join(tmp, "real-root")
            os.makedirs(real_root)
            write_file(real_root, "secret.txt", "secret-content\n")
            link = os.path.join(tmp, "root-link")
            os.symlink(real_root, link)

            def guarded_open(path, mode="r", *args, **kwargs):
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", link])

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("root-symlink", err)
        self.assertNotIn("secret-content", out + err)

    def test_root_regular_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_file = write_file(tmp, "not-a-dir.txt", "print(1)\n")
            code, out, err = run_cli(["preview", root_file])

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("root-not-directory", err)

    def test_missing_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing-root")
            code, out, err = run_cli(["preview", missing])

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("root-not-found", err)

    def test_archive_backup_dirs_and_dangerous_suffixes_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\n")
            for rel in (
                "archive/deep/notes.txt",
                "backup/data.txt",
                "backups/snapshot.txt",
            ):
                write_file(tmp, rel, "do not open\n")
            for rel in ("docs.pdf", "bundle.zip", "app.bin", "lib.so", "data.7z"):
                write_file(tmp, rel, "do not open\n")
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join(tmp, "ok.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["ok.py"])
        self.assertIn("dangerous-extension", err)
        for denied in (
            "archive/deep/notes.txt",
            "backup/data.txt",
            "backups/snapshot.txt",
        ):
            self.assertNotIn(denied, out + err)

    def test_extensionless_nul_content_is_binary_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.txt", "safe\n")
            full = os.path.join(tmp, "payload")
            with open(full, "wb") as fh:
                fh.write(b"alpha\x00bravo")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIn(
            {"path": "payload", "rule": "binary-content"},
            payload["violations"],
        )
        self.assertNotIn("alpha", out + err)
        self.assertNotIn("bravo", out + err)

    def test_extensionless_invalid_utf8_is_decode_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            full = os.path.join(tmp, "payload")
            with open(full, "wb") as fh:
                fh.write(b"\xff\xfe binary payload")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIn(
            {"path": "payload", "rule": "decode-error"},
            payload["violations"],
        )

    def test_dotted_attribute_reference_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "ref.py",
                "token = response.access_token\n"
                "auth_token = client.get_access_token()\n"
                "api_key = service.refresh(scope).access_key\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_qualified_name_doc_and_yaml_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "config.yaml",
                "settings:\n"
                "  access_token: SEC.access_token\n"
                "  client_secret: cfg.values.client_secret\n"
                "  api_token: store.resolver.api_token\n",
            )
            write_file(
                tmp,
                "note.txt",
                "wire token via SEC.access_token before calling refresh()\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_optional_type_annotation_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "typing_use.py",
                "from typing import Optional\n"
                "def refresh(auth_token: Optional[str]) -> str:\n"
                "    return ''\n"
                "result: Optional[str] = None\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_symbolic_and_markdown_refs_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(
                tmp,
                "README.md",
                "# API usage\n"
                "pass the key via env: X-Api-Key: $STAGE_API_KEY\n"
                "or set a placeholder: apiKey: <YOUR_TOKEN_HERE>\n"
                "inline code sample: auth_token = `Ab3Df9Gh2Jk4Lm6Np8Qr1TuVwXyZ2`\n"
                "brace ref in docs: password: ${STAGE_DB_PASSWORD}\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_quoted_credential_literal_still_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 键与值都在运行期由短片段拼接，测试源码单行不含完整凭据形态。
            key_d = "api_" + "token"
            key_s = "client_" + "secret"
            val = segmented_token()
            line_d = key_d + ' = "' + val + '"\n'
            line_s = key_s + " = '" + val + "'\n"
            write_file(tmp, "creds.py", line_d + line_s)
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        rules = [item["rule"] for item in json.loads(out)["violations"]]
        self.assertIn("credential-pattern", rules)
        self.assertNotIn(val, out + err)

    def test_obvious_unquoted_token_still_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 明显混合字符高熵裸 token：运行期由短片段拼接，源码无完整值。
            key = "api_" + "key"
            val = segmented_token()
            line = key + " = " + val + "\n"
            write_file(tmp, "bare_token.py", line)
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        rules = [item["rule"] for item in json.loads(out)["violations"]]
        self.assertIn("credential-pattern", rules)
        self.assertNotIn(val, out + err)

    def test_single_identifier_scalar_with_digits_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 单一合法符号标识符（含数字）默认是引用，不是直接凭据。
            write_file(
                tmp,
                "symbolic_id.py",
                "api_key = fallback1\n"
                "client_secret = backupKey2\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_lowercase_hyphen_digit_scalar_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 仅小写字母+数字+连字符的未加引号值（服务名/缓存名），无大写字母，
            # 不满足明显高熵 token 形态，不应误报。
            write_file(
                tmp,
                "service_refs.py",
                "api_key = service-name-2026-prod-cache\n"
                "token = cache-tier-2-backend-gateway-2026\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["violations"], [])

    def test_url_aws_and_jwt_still_reported_via_whole_line_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 各整行规则形态均在运行期由短片段拼接，避免测试源码自命中。
            url_p = "https" + "://" + "user:"
            url_q = "pass@" + "example.com/resource"
            write_file(tmp, "r.txt", url_p + url_q + "\n")

            aws_a = "AKI" + "A"
            aws_b = "0123456789" + "ABCDEF"
            write_file(tmp, "k.txt", aws_a + aws_b + "\n")

            jwt_key = "tok" + "en"
            j_head = "eyJ"
            j_a = "hbGciOiJIUzI1NiJ9"
            j_b = "eyJzdWIiOiIxMjM0fQ"
            j_c = "SflKxwRJSMeKKF2QT4fwp"
            j_d = "MeJf36POk6yJV_adQssw5c"
            jwt_line = (
                jwt_key + " = " + j_head + j_a
                + "." + j_b + "." + j_c + j_d + "\n"
            )
            write_file(tmp, "j.txt", jwt_line)
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(len(payload["violations"]), 3)
        for item in payload["violations"]:
            self.assertEqual(item["rule"], "credential-pattern")

    def test_extensionless_legit_candidates_still_scanned(self):
        # 不泛化为“所有无扩展名拒绝”：Makefile / PKG-INFO / pi-task 仍是合法候选。
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "Makefile", "all:\\n\\techo hi\\n")
            write_file(tmp, "PKG-INFO", "Name: demo\\nVersion: 0.1\\n")
            write_file(tmp, "scripts/agents/pi-task", "#!/usr/bin/env python3\\n")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(
            payload["files"],
            ["Makefile", "PKG-INFO", "scripts/agents/pi-task"],
        )

    def test_egg_info_dirs_any_depth_never_opened_or_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\\n")
            pk_head = "-----BEGIN " + "RSA PRIVATE " + "KEY-----\\n"
            write_file(tmp, "pkg.egg-info/PKG-INFO", pk_head)
            write_file(tmp, "pkg.egg-info/SOURCES.txt", "do not open\\n")
            write_file(tmp, "alpha/beta/gamma/tool.egg-info/top_level.txt", "x\\n")
            write_file(tmp, "alpha/beta/gamma/tool.egg-info/entry_points.txt", "y\\n")
            write_file(tmp, "alpha/beta/gamma/tool.egg-info/deep/notes.txt", "z\\n")
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join("ok.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["ok.py"])
        self.assertNotIn(".egg-info", out + err)
        self.assertNotIn("PKG-INFO", out + err)
        self.assertNotIn("do not open", out + err)

    def test_egg_info_unreadable_and_case_variants_not_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\\n")
            trap = write_file(tmp, "UPPER.EGG-INFO/trap", "do not open\\n")
            os.chmod(trap, 0o000)
            write_file(tmp, "mid/Other.EGG-Info/data.txt", "secret\\n")
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join("ok.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["ok.py"])
        self.assertNotIn(".egg-info", out + err)

    def test_egg_info_similar_names_not_wrongly_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\\n")
            write_file(tmp, "eggs-info/notes.txt", "safe notes\\n")
            write_file(tmp, "pkg.egg_info/notes.txt", "safe notes\\n")
            write_file(tmp, "pkg.egg-info-setup/notes.txt", "safe notes\\n")
            code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertIn("eggs-info/notes.txt", out.splitlines())
        self.assertIn("pkg.egg_info/notes.txt", out.splitlines())
        self.assertIn("pkg.egg-info-setup/notes.txt", out.splitlines())
        self.assertNotIn("pkg.egg-info/", out)

    def test_repo_deny_prefixes_excluded_and_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\\n")
            deny_targets = (
                "girls-briefs-pattern-variants/cat-1/list.json",
                "mercado-ops/tool-src/MLC417852/listing.txt",
                "mercado-ops/tool-src/src/calzon-mujer-713/nested/sheet.json",
            )
            for rel in deny_targets:
                write_file(tmp, rel, "do not open\\n")
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path).endswith(os.path.join("ok.py")):
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["ok.py"])

    def test_repo_deny_similar_but_different_paths_not_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\\n")
            write_file(tmp, "girls-briefs-pattern-variants-notes/ok.txt", "safe\\n")
            write_file(tmp, "mercado-ops/tool-src/MLC417853/data.txt", "safe\\n")
            write_file(tmp, "mercado-ops/tool-src/src/calzon-mujer-712/data.txt", "safe\\n")
            code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertIn("girls-briefs-pattern-variants-notes/ok.txt", lines)
        self.assertIn("mercado-ops/tool-src/MLC417853/data.txt", lines)
        self.assertIn("mercado-ops/tool-src/src/calzon-mujer-712/data.txt", lines)

    def test_egg_info_and_repo_prefixes_in_check_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "ok.py", "print('ok')\\n")
            write_file(tmp, "lib.egg-info/PKG-INFO", "do not open\\n")
            write_file(
                tmp,
                "mercado-ops/tool-src/src/calzon-mujer-713/data.txt",
                "do not open\\n",
            )
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["files"], ["ok.py"])
        self.assertEqual(payload["violations"], [])

    def test_runtime_lockdir_lists_only_gitignore_and_readme(self):
        with tempfile.TemporaryDirectory() as tmp:
            allow_gi = write_file(
                tmp, "mercado-oauth-callback/runtime/.gitignore", "*\n"
            )
            allow_md = write_file(
                tmp, "mercado-oauth-callback/runtime/README.md", "# runtime\n"
            )
            for rel in (
                "mercado-oauth-callback/runtime/config/oauth.json",
                "mercado-oauth-callback/runtime/nested/deep/state.txt",
                "mercado-oauth-callback/runtime/notes.txt",
            ):
                write_file(tmp, rel, "do not open\n")
            allowed = {os.path.normpath(allow_gi), os.path.normpath(allow_md)}
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path) in allowed:
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(
            payload["files"],
            [
                "mercado-oauth-callback/runtime/.gitignore",
                "mercado-oauth-callback/runtime/README.md",
            ],
        )
        self.assertEqual(payload["violations"], [])

    def test_runtime_lockdir_does_not_affect_other_runtime_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "mercado-oauth-callback/runtime/.gitignore", "*\n")
            write_file(tmp, "mercado-oauth-callback/runtime/README.md", "# runtime\n")
            keep = (
                "mercado-oauth-callback/runtime-extra/note.md",
                "mercado-ops/src/channel/runtime/handler.py",
                "product-core/src/domain/runtime/loader.py",
            )
            for rel in keep:
                write_file(tmp, rel, "print('keep')\n")
            code, out, err = run_cli(["preview", tmp])

        self.assertEqual(code, 0, err)
        for rel in keep:
            self.assertIn(rel, out.splitlines())

    def test_suffix_check_ignores_leading_filename_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            allowed_paths = tuple(
                write_file(tmp, name, "print('ok')\n")
                for name in ("backup.py", "raw.py", "photo.py")
            )
            for rel in (
                "x.png.txt",
                "data.backup.json",
                "photo.jpg",
                "capture.raw",
            ):
                write_file(tmp, rel, "do not open\n")
            allowed = {os.path.normpath(path) for path in allowed_paths}
            real_open = open

            def guarded_open(path, mode="r", *args, **kwargs):
                if os.path.normpath(path) in allowed:
                    return real_open(path, mode, *args, **kwargs)
                raise AssertionError("forbidden read attempted: {0}".format(path))

            with mock.patch("git_boundary.open", side_effect=guarded_open):
                code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["files"], ["backup.py", "photo.py", "raw.py"])
        self.assertEqual(payload["violations"], [])

    def test_extensionless_binary_stays_fail_closed_after_suffix_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "backup.py", "print('ok')\n")
            with open(os.path.join(tmp, "blob"), "wb") as fh:
                fh.write(b"alpha\x00bravo")
            code, out, err = run_cli(["check", tmp, "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIn(
            {"path": "blob", "rule": "binary-content"}, payload["violations"]
        )
        self.assertIn("backup.py", payload["files"])
        self.assertNotIn("alpha", out + err)


if __name__ == "__main__":
    unittest.main()
