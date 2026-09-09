"""受控 final-gate 证据 bundle 读取器（S7-05A；``infrastructure.system``）。

把「受控 final-gate evidence bundle」目录严格解析为
``application.system.write_authorization.EvidenceBundleData``。

bundle 冻结布局（schema v1）：:

    <bundle_dir>/
      final-gate-report.json   # migration_replica final-gate 报告（canonical JSON，必填）
      evidence-manifest.json   # canonical JSON 对象 {artifact 相对路径: sha256}（必填；
                               # 每个条目对应的文件必须存在、为普通文件、sha256 逐项一致）
      origins/                 # 可选：<report_id>.json（原报告；文件名 == 报告 report_id）

安全/健壮性（全部 fail-closed，公开错误只带稳定 reason token，绝不回显路径或正文）：

- bundle 根必须为**真实绝对目录**：路径整体解析后不得含符号链接（realpath ==
  规范化绝对路径），目录本身必须为常规目录。
- 每个 JSON 文档都限长读取；经 ``acceptance.canonical_loads`` 严格解析（拒绝
  非 UTF-8、重复键、NaN/Infinity/-Infinity、畸形 JSON）。
- report/manifest/origins 路径与 manifest 内每个 artifact 文件：lstat 逐级检查
  ——任何组件为符号链接 → ``symlink_*`` 拒绝；文件非普通文件（目录/其它）→
  ``*_not_regular`` 拒绝；读取/哈希超限 → ``*_too_large`` 拒绝；manifest 声明的
  sha256 与实际内容不符 → ``manifest_hash_mismatch`` 拒绝；manifest 条目路径或
  origins 文件名形状非法（绝对路径/``..``/反斜杠/冒号/空白/控制字符）→
  ``invalid_manifest_path`` / ``invalid_origin_name`` 拒绝。
- ``EvidenceBundleData.manifest_sha256`` = manifest **内容**（canonical 形态）的
  sha256（``manifest_sha256`` 纯函数），作为 bundle 指纹供授权记录保存与复验。

本读取器不做任何语义判定（报告类别/维度/自哈希/绑定/复用由 acceptance 纯内核
完成）；不做任何写操作、不读取 env/secrets/正式运行态。
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from typing import Any

from commerce_ops.application.acceptance.canonical import CanonicalJsonError, canonical_loads
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.system.write_authorization import (
    MANIFEST_FILE,
    ORIGINS_DIR,
    REPORT_FILE,
    EvidenceBundleData,
    manifest_sha256,
)

#: 文档（report/manifest/origin report）读取上限。
_MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
#: 单个 artifact（证据工件）读取/哈希上限。
_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
#: origins 文件名的 report_id 部件形状（与 report_id token 规则一致）。
_REPORT_ID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: manifest 条目的最大数量（防御海量条目）。
_MAX_MANIFEST_ENTRIES = 10_000
#: origins 目录最大文件数。
_MAX_ORIGIN_FILES = 128


def _bundle_error(reason: str) -> ConfigurationError:
    """稳定 bundle 拒绝错误（消息不含路径/正文/输入值）。"""
    return ConfigurationError(
        "the evidence bundle is not acceptable",
        details={"reason": reason},
    )


def _artifact_path_valid(path: str) -> bool:
    """manifest artifact 路径形状（与 acceptance 冻结规则一致）。"""
    if not path or path != path.strip():
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return False
    if "\\" in path or ":" in path:
        return False
    if path.startswith("/") or path.endswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _open_no_follow(path: str) -> int:
    """O_NOFOLLOW 只读打开；符号链接/缺失 → OSError（调用方转稳定错误）。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    return os.open(path, flags)


def _read_bounded_fd(fd: int, *, limit: int, reason: str) -> bytes:
    """限长读取 fd 全部字节；超限抛稳定 bundle 错误。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        try:
            chunk = os.read(fd, 1 << 20)
        except OSError as exc:
            raise _bundle_error(reason) from exc
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise _bundle_error(reason)
        chunks.append(chunk)


def _read_document(path: str, *, name: str) -> bytes:
    """读取一个限长 JSON 文档：lstat 分类 + O_NOFOLLOW + fstat 复核。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise _bundle_error(f"{name}_missing") from exc
    except OSError as exc:
        raise _bundle_error(f"{name}_unreadable") from exc
    if stat.S_ISLNK(info.st_mode):
        raise _bundle_error(f"{name}_symlink")
    if not stat.S_ISREG(info.st_mode):
        raise _bundle_error(f"{name}_not_regular")
    try:
        fd = _open_no_follow(path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOENT):
            raise _bundle_error(f"{name}_symlink") from exc
        raise _bundle_error(f"{name}_unreadable") from exc
    try:
        try:
            file_info = os.fstat(fd)
        except OSError as exc:
            raise _bundle_error(f"{name}_unreadable") from exc
        if not stat.S_ISREG(file_info.st_mode):
            raise _bundle_error(f"{name}_not_regular")
        if file_info.st_size > _MAX_DOCUMENT_BYTES:
            raise _bundle_error(f"{name}_too_large")
        return _read_bounded_fd(fd, limit=_MAX_DOCUMENT_BYTES, reason=f"{name}_too_large")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _parse_canonical_object(content: bytes, *, name: str) -> dict[str, Any]:
    """严格 canonical 解析为对象；重复键/NaN/畸形 → 稳定 bundle 错误。"""
    try:
        parsed = canonical_loads(content)
    except CanonicalJsonError as exc:
        raise _bundle_error(f"{name}_invalid_json") from exc
    except UnicodeError as exc:
        raise _bundle_error(f"{name}_invalid_json") from exc
    if not isinstance(parsed, dict):
        raise _bundle_error(f"{name}_not_object")
    return parsed


def _require_sha256_value(value: object) -> str:
    if not isinstance(value, str) or len(value) != 64:
        raise _bundle_error("invalid_manifest_sha256")
    if any(ch not in "0123456789abcdef" for ch in value):
        raise _bundle_error("invalid_manifest_sha256")
    return value


def _walk_regular_no_symlink(bundle_dir: str, relative: str) -> None:
    """逐级 lstat：任何组件符号链接 → 拒绝；末级必须是普通文件（限长由调用方）。"""
    current = bundle_dir
    parts = relative.split("/")
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError as exc:
            raise _bundle_error("artifact_missing") from exc
        except OSError as exc:
            raise _bundle_error("artifact_unreadable") from exc
        if stat.S_ISLNK(info.st_mode):
            raise _bundle_error("artifact_symlink")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise _bundle_error("artifact_path_invalid")
        else:
            if not stat.S_ISREG(info.st_mode):
                raise _bundle_error("artifact_not_regular")


def _hash_artifact(bundle_dir: str, relative: str) -> str:
    """打开普通 artifact（O_NOFOLLOW + fstat 复核）并限长流式 sha256。"""
    path = os.path.join(bundle_dir, relative)
    try:
        fd = _open_no_follow(path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOENT):
            raise _bundle_error("artifact_symlink") from exc
        raise _bundle_error("artifact_unreadable") from exc
    try:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise _bundle_error("artifact_unreadable") from exc
        if not stat.S_ISREG(info.st_mode):
            raise _bundle_error("artifact_not_regular")
        if info.st_size > _MAX_ARTIFACT_BYTES:
            raise _bundle_error("artifact_too_large")
        digest = hashlib.sha256()
        total = 0
        while True:
            try:
                chunk = os.read(fd, 1 << 20)
            except OSError as exc:
                raise _bundle_error("artifact_unreadable") from exc
            if not chunk:
                return digest.hexdigest()
            total += len(chunk)
            if total > _MAX_ARTIFACT_BYTES:
                raise _bundle_error("artifact_too_large")
            digest.update(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class EvidenceBundleReader:
    """把 bundle 目录解析为 ``EvidenceBundleData``（构造零副作用）。"""

    def read(self, bundle_dir: str) -> EvidenceBundleData:
        """读取并核验 bundle；任何结构/内容问题抛稳定 ``ConfigurationError``。

        只做读取与形状核验；不做报告语义判定。``bundle_dir`` 必须是**已解析后
        不含符号链接**的绝对目录。
        """
        if not isinstance(bundle_dir, str) or not bundle_dir:
            raise _bundle_error("bundle_path_invalid")
        normalized = os.path.normpath(bundle_dir)
        if not os.path.isabs(normalized):
            raise _bundle_error("bundle_path_not_absolute")
        try:
            info = os.lstat(normalized)
        except FileNotFoundError as exc:
            raise _bundle_error("bundle_missing") from exc
        except OSError as exc:
            raise _bundle_error("bundle_unreadable") from exc
        if stat.S_ISLNK(info.st_mode):
            raise _bundle_error("bundle_path_symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise _bundle_error("bundle_not_directory")
        # 祖先目录允许经系统级解析（如 /var → /private/var）；bundle 根自身必须
        # 是真实目录，其后代成员再逐级 lstat 拒绝符号链接（防换链/逃逸）。
        real = os.path.realpath(normalized)

        # ---- 报告 ----
        report_bytes = _read_document(os.path.join(real, REPORT_FILE), name="report")
        report = _parse_canonical_object(report_bytes, name="report")

        # ---- 证据 manifest ----
        manifest_bytes = _read_document(os.path.join(real, MANIFEST_FILE), name="manifest")
        manifest = _parse_canonical_object(manifest_bytes, name="manifest")
        manifest_clean: dict[str, str] = {}
        if len(manifest) > _MAX_MANIFEST_ENTRIES:
            raise _bundle_error("manifest_too_large")
        for raw_path, raw_sha in manifest.items():
            if not isinstance(raw_path, str) or not _artifact_path_valid(raw_path):
                raise _bundle_error("invalid_manifest_path")
            declared = _require_sha256_value(raw_sha)
            if raw_path in manifest_clean:
                raise _bundle_error("invalid_manifest_path")
            manifest_clean[raw_path] = declared
        # 逐项核对 manifest 条目：路径无符号链接/为普通文件 + 内容哈希一致。
        for relative, declared in manifest_clean.items():
            _walk_regular_no_symlink(real, relative)
            computed = _hash_artifact(real, relative)
            if computed != declared:
                raise _bundle_error("manifest_hash_mismatch")

        # ---- 复用出处 origins ----
        origins: dict[str, dict[str, Any]] = {}
        origins_dir = os.path.join(real, ORIGINS_DIR)
        try:
            origin_root_info = os.lstat(origins_dir)
        except FileNotFoundError:
            origin_root_info = None
        except OSError as exc:
            raise _bundle_error("origins_unreadable") from exc
        if origin_root_info is not None:
            if stat.S_ISLNK(origin_root_info.st_mode):
                raise _bundle_error("origins_symlink")
            if not stat.S_ISDIR(origin_root_info.st_mode):
                raise _bundle_error("origins_not_directory")
            try:
                names = sorted(os.listdir(origins_dir))
            except OSError as exc:
                raise _bundle_error("origins_unreadable") from exc
            if len(names) > _MAX_ORIGIN_FILES:
                raise _bundle_error("origins_too_many")
            for name in names:
                if not name.endswith(".json"):
                    raise _bundle_error("invalid_origin_name")
                stem = name[: -len(".json")]
                if _REPORT_ID_NAME_RE.fullmatch(stem) is None:
                    raise _bundle_error("invalid_origin_name")
                origin_bytes = _read_document(
                    os.path.join(origins_dir, name), name="origin"
                )
                origin = _parse_canonical_object(origin_bytes, name="origin")
                origin_id = origin.get("report_id")
                if not isinstance(origin_id, str) or origin_id != stem:
                    raise _bundle_error("origin_id_mismatch")
                origins[stem] = origin

        return EvidenceBundleData(
            bundle_dir=real,
            report_bytes=report_bytes,
            report=report,
            manifest=manifest_clean,
            manifest_sha256=manifest_sha256(manifest_clean),
            origins=origins,
        )
