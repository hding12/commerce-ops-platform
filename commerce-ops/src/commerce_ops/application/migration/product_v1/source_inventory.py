"""product_v1 非破坏迁移：只读源清单执行器（S2-04A）。

``run_inventory`` 对调用方显式提供的旧 products 源根做**只读**确定性盘点并产出
``MigrationReport``（含 READY 商品的 ``SourceProductSnapshot``），供后续转换/Apply
编排复用。本执行器：

- 不做任何写入：不创建/修改源与目标任何文件/目录；目标可能尚不存在，**绝不创建**。
- 根级校验 fail-closed（``InvalidArgumentError`` + 稳定 ``details.reason``，公开
  错误不回显路径值）：两根 realpath 相同/互相嵌套；source 或 target 路径的**任意
  已存在组件**是符号链接（含祖先）→ 拒绝；源缺失/非目录、目标符号链接/非目录/
  非空。
- **fd 锚定遍历（TOCTOU 防护，P1）**：打开并固定 source root 目录 fd 后，所有
  子目录、``product.json``、``media`` 目录与递归媒体条目一律以 ``dir_fd``/openat
  风格打开（``O_NOFOLLOW`` + 按对象类型的 ``O_DIRECTORY``/``O_NONBLOCK``），
  open 后 ``fstat`` 再验证类型；**绝不**在校验后重新通过未锚定绝对路径读取。
  目录条目在枚举后被替换只会导致安全失败（ELOOP/ENOTDIR → 固定 issue）或继续读
  已固定的 inode，不可能逃逸源根。
- **特殊文件不阻塞（P1）**：候选文件以 ``O_NONBLOCK`` 打开；open 后 ``fstat``
  必须是 regular file，否则关闭 fd 并记录稳定 issue；对 regular file 内容读取无
  副作用。
- **平台能力 fail-closed（P2）**：缺少 ``O_NOFOLLOW``/``O_DIRECTORY``/
  ``O_NONBLOCK``、``dir_fd``（openat）或 fd 锚定 ``scandir`` 时立即拒绝，不静默
  降级；公开错误只含 reason 与缺失能力名，不含路径。
- 只把源根下的**直接子目录**当作商品候选；顶层符号链接/普通文件/特殊文件/无法
  安全命名的条目收集为 ROOT issue；逐商品错误不中断其他商品盘点。
- 商品级扫描（详见 contracts 的 ``CODE_SPEC``）：``product.json`` 必须是普通文件
  且是严格 JSON object（坏 UTF-8/坏 JSON/重复键/非有限数/非 object → 固定 issue
  code）；顶层 ``product_key`` 与目录名精确核对且必须是安全 legacy key 才 READY；
  可选 ``media/`` 必须是真实目录，递归扫描**不跟随任何符号链接**，FIFO/socket/
  device/不安全名称/无法稳定读取 → 固定 issue code 并阻断该商品。
- 同一输入重复盘点产出 canonical JSON 字节完全一致（确定性）；源树内容/mtime/
  权限不变；目标零写入。
- 本阶段不转换商品、不生成 SKU/Revision、不写 SQLite/Files Repository；不导入
  旧 ``runtime.product_store``；不读取环境变量；不调用网络/shell/渠道 API。
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from typing import Final

from commerce_ops.application.contracts.errors import InvalidArgumentError

from .contracts import (
    MigrationIssue,
    MigrationIssueCode,
    MigrationReport,
    MigrationRequest,
    ProductMigrationReport,
    ProductMigrationStatus,
    REASON_PLATFORM_CAPABILITY_MISSING,
    REASON_ROOTS_IDENTICAL,
    REASON_ROOTS_NESTED,
    REASON_SOURCE_MISSING,
    REASON_SOURCE_NOT_DIRECTORY,
    REASON_SOURCE_ROOT_UNREADABLE,
    REASON_SOURCE_SYMLINK,
    REASON_TARGET_NOT_DIRECTORY,
    REASON_TARGET_NOT_EMPTY,
    REASON_TARGET_SYMLINK,
    REASON_TARGET_UNREADABLE,
    SourceMediaEntry,
    SourceProductSnapshot,
    is_safe_legacy_key,
    is_safe_path_entry_name,
    parse_product_json_document,
)

_READ_CHUNK: Final[int] = 1 << 16

#: resolve_child 的稳定结果类型（不携带路径/内容）。
_RES_KIND_DIR: Final[str] = "dir"
_RES_KIND_FILE: Final[str] = "file"
_RES_KIND_SYMLINK: Final[str] = "symlink"
_RES_KIND_SPECIAL: Final[str] = "special"
_RES_KIND_MISSING: Final[str] = "missing"
_RES_KIND_DIR_ERROR: Final[str] = "dir_error"
_RES_KIND_ERROR: Final[str] = "error"


def run_inventory(request: MigrationRequest) -> MigrationReport:
    """对 ``request`` 源根做只读盘点并返回确定性报告（从不写源/目标）。"""
    _require_platform_capabilities()
    src_raw = request.source_products_root
    tgt_raw = request.target_data_root
    src_real = os.path.realpath(src_raw)
    tgt_real = os.path.realpath(tgt_raw)
    if src_real == tgt_real:
        _reject_root("source_products_root", REASON_ROOTS_IDENTICAL)
    if _strictly_nested(src_real, tgt_real) or _strictly_nested(tgt_real, src_real):
        _reject_root("source_products_root", REASON_ROOTS_NESTED)

    _validate_source_path_components(src_raw)
    _validate_target_path_components(tgt_raw)

    root_fd = _open_anchored_dir_by_path(src_raw)
    try:
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            _reject_root("source_products_root", REASON_SOURCE_NOT_DIRECTORY)
        _validate_target_dir(tgt_raw)
        candidate_names, root_codes = _scan_root_names(root_fd)
        product_records: list[ProductMigrationReport] = []
        for name in candidate_names:
            product_fd = _open_candidate_dir(root_fd, name, root_codes)
            if product_fd is None:
                continue  # 该条目已变化为符号链接/特殊/不可读 → 已在 root_codes 记录
            try:
                product_records.append(_inventory_product(product_fd, name))
            finally:
                os.close(product_fd)
        root_issues = tuple(
            sorted(
                (MigrationIssue(code) for code in root_codes),
                key=_issue_sort_key,
            )
        )
        return MigrationReport(
            source_products_root=src_real,
            target_data_root=tgt_real,
            mode=request.mode,
            root_issues=root_issues,
            products=tuple(product_records),
        )
    finally:
        os.close(root_fd)


# ── 平台能力（P2：fail-closed，不静默降级） ─────────────────────────────


def _platform_capability_gaps() -> list[str]:
    """返回缺失的必要 POSIX fd 遍历能力名（用于公开错误，不含路径）。"""
    gaps: list[str] = []
    for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"):
        if not hasattr(os, flag):
            gaps.append(flag)
    if os.open not in os.supports_dir_fd:
        gaps.append("dir_fd")
    if os.scandir not in os.supports_fd:
        gaps.append("scandir_fd")
    return gaps


def _require_platform_capabilities() -> None:
    gaps = _platform_capability_gaps()
    if gaps:
        raise InvalidArgumentError(
            "platform lacks required safe fd traversal primitives",
            details={
                "reason": REASON_PLATFORM_CAPABILITY_MISSING,
                "capabilities": gaps,
            },
        )


# ── 根级校验（全部 lstat/realpath；无读取、零写入） ─────────────────────


def _reject_root(field: str, reason: str) -> None:
    raise InvalidArgumentError(
        "invalid migration request",
        details={"field": field, "reason": reason},
    )


def _strictly_nested(ancestor: str, descendant: str) -> bool:
    try:
        common = os.path.commonpath([ancestor, descendant])
    except ValueError:  # 不同盘符（POSIX 不发生）→ 不算嵌套
        return False
    return common == ancestor and ancestor != descendant


def _walk_path_components(path: str) -> str:
    """对每个**已存在**路径组件做不跟随 lstat 校验。

    返回 ``"ok"`` / ``"symlink"`` / ``"missing"`` / ``"error"``。任一组件的
    lstat 显示为符号链接即返回 ``"symlink"``（祖先与最终组件一视同仁）；
    首个不存在组件起停止（更长路径尚不存在，不做无谓检查）。
    """
    current = "/"
    for part in path.split("/"):
        if not part:
            continue
        current = "/" + part if current == "/" else current + "/" + part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "error"
        if stat.S_ISLNK(st.st_mode):
            return "symlink"
    return "ok"


def _validate_source_path_components(src_raw: str) -> None:
    status = _walk_path_components(src_raw)
    if status == "symlink":
        _reject_root("source_products_root", REASON_SOURCE_SYMLINK)
    if status == "missing":
        _reject_root("source_products_root", REASON_SOURCE_MISSING)
    if status == "error":
        _reject_root("source_products_root", REASON_SOURCE_ROOT_UNREADABLE)


def _validate_target_path_components(tgt_raw: str) -> None:
    status = _walk_path_components(tgt_raw)
    if status == "symlink":
        _reject_root("target_data_root", REASON_TARGET_SYMLINK)
    if status == "error":
        _reject_root("target_data_root", REASON_TARGET_UNREADABLE)
    # "missing"：目标可以尚不存在；本任务绝不创建它（且最长已有祖先已验证无 symlink）。


def _open_anchored_dir_by_path(path: str) -> int:
    """打开已校验（无 symlink 组件）目录的固定 fd；失败映射稳定 reason。"""
    try:
        return os.open(path, _dir_open_flags())
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _reject_root("source_products_root", REASON_SOURCE_SYMLINK)
        if exc.errno == errno.ENOTDIR:
            _reject_root("source_products_root", REASON_SOURCE_NOT_DIRECTORY)
        _reject_root("source_products_root", REASON_SOURCE_ROOT_UNREADABLE)


def _validate_target_dir(tgt_raw: str) -> None:
    status = _walk_path_components(tgt_raw)
    if status == "missing":
        return
    try:
        tgt_fd = os.open(tgt_raw, _dir_open_flags())
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _reject_root("target_data_root", REASON_TARGET_SYMLINK)
        if exc.errno == errno.ENOTDIR:
            _reject_root("target_data_root", REASON_TARGET_NOT_DIRECTORY)
        _reject_root("target_data_root", REASON_TARGET_UNREADABLE)
    try:
        if not stat.S_ISDIR(os.fstat(tgt_fd).st_mode):
            _reject_root("target_data_root", REASON_TARGET_NOT_DIRECTORY)
        if _list_dir_names(tgt_fd):
            _reject_root("target_data_root", REASON_TARGET_NOT_EMPTY)
    finally:
        os.close(tgt_fd)


# ── openat 风格原语（fd 锚定；open 后必 fstat 验证） ────────────────────


def _dir_open_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _file_open_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _list_dir_names(dir_fd: int) -> list[str]:
    """读取已固定目录 fd 的直接子条目名（排序；锚定，不重新按路径打开）。"""
    with os.scandir(dir_fd) as iterator:
        return sorted(entry.name for entry in iterator)


def _open_child_anchored(dir_fd: int, name: str, *, directory: bool) -> int:
    """openat：在固定父目录 fd 内打开子条目；``directory`` 决定 O_DIRECTORY 或
    O_NONBLOCK flavor（O_NOFOLLOW 恒开）。只抛 OSError，绝不静默跟随链接。"""
    flags = _dir_open_flags() if directory else _file_open_flags()
    return os.open(name, flags, dir_fd=dir_fd)


def _resolve_child(dir_fd: int, name: str) -> tuple[str, int | None]:
    """锚定解析单个子条目 → (kind, fd|None)。

    流程：锚定 nofollow stat 作为类型提示 → 按提示 flavor openat → open 后 fstat
    再验证类型并据此分发。条目在提示与 open 之间被替换只能导致安全失败（ELOOP/
    ENOTDIR/类型不符）或返回已固定 inode 的 fd；任何返回的 fd 都由调用方关闭。
    """
    try:
        mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return _RES_KIND_MISSING, None
    except OSError:
        return _RES_KIND_ERROR, None
    if stat.S_ISLNK(mode):
        return _RES_KIND_SYMLINK, None
    if stat.S_ISDIR(mode):
        try:
            fd = _open_child_anchored(dir_fd, name, directory=True)
        except FileNotFoundError:
            return _RES_KIND_MISSING, None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return _RES_KIND_SYMLINK, None
            if exc.errno in (errno.ENOTDIR, errno.EISDIR, errno.ENOENT):
                # 提示后条目不再是目录：尝试 file flavor（mac 对 O_DIRECTORY symlink
                # 返回 ENOTDIR，Linux 返回 ELOOP；此分支覆盖 mac 形态）。
                return _open_file_flavor(dir_fd, name)
            return _RES_KIND_DIR_ERROR, None
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            return _RES_KIND_DIR, fd
        os.close(fd)
        return _RES_KIND_DIR_ERROR, None
    return _open_file_flavor(dir_fd, name)


def _open_file_flavor(dir_fd: int, name: str) -> tuple[str, int | None]:
    try:
        fd = _open_child_anchored(dir_fd, name, directory=False)
    except FileNotFoundError:
        return _RES_KIND_MISSING, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _RES_KIND_SYMLINK, None
        return _RES_KIND_ERROR, None
    mode = os.fstat(fd).st_mode
    if stat.S_ISREG(mode):
        return _RES_KIND_FILE, fd
    if stat.S_ISDIR(mode):  # 竞态：条目已变为目录；fd 本身可直接当目录递归
        return _RES_KIND_DIR, fd
    os.close(fd)
    return _RES_KIND_SPECIAL, None


# ── 源根扫描与候选收集 ─────────────────────────────────────────────────


def _scan_root_names(root_fd: int) -> tuple[list[str], set[MigrationIssueCode]]:
    try:
        names = _list_dir_names(root_fd)
    except OSError:
        _reject_root("source_products_root", REASON_SOURCE_ROOT_UNREADABLE)
    codes: set[MigrationIssueCode] = set()
    candidates: list[str] = []
    for name in names:
        if not is_safe_path_entry_name(name):
            codes.add(MigrationIssueCode.UNSAFE_SOURCE_ENTRY)
            continue
        kind, fd = _resolve_child(root_fd, name)
        if fd is not None:
            os.close(fd)
        if kind == _RES_KIND_DIR:
            candidates.append(name)
        elif kind == _RES_KIND_SYMLINK:
            codes.add(MigrationIssueCode.SOURCE_ENTRY_SYMLINK)
        elif kind in (_RES_KIND_FILE, _RES_KIND_SPECIAL):
            codes.add(MigrationIssueCode.UNEXPECTED_SOURCE_ENTRY)
        elif kind in (_RES_KIND_ERROR, _RES_KIND_DIR_ERROR):
            codes.add(MigrationIssueCode.SOURCE_ENTRY_UNREADABLE)
        # missing：条目已消失 → 跳过（确定性枚举中的正常安全路径）
    return candidates, codes


def _open_candidate_dir(
    root_fd: int, name: str, root_codes: set[MigrationIssueCode]
) -> int | None:
    """打开候选商品目录的固定 fd；条目被替换为 symlink/FIFO/不可读 → 记录 root
    issue 并返回 None（不逃逸、不阻塞）。"""
    kind, fd = _resolve_child(root_fd, name)
    if kind == _RES_KIND_DIR:
        return fd
    if kind == _RES_KIND_SYMLINK:
        root_codes.add(MigrationIssueCode.SOURCE_ENTRY_SYMLINK)
    elif kind in (_RES_KIND_ERROR, _RES_KIND_DIR_ERROR):
        root_codes.add(MigrationIssueCode.SOURCE_ENTRY_UNREADABLE)
    elif kind in (_RES_KIND_FILE, _RES_KIND_SPECIAL):
        root_codes.add(MigrationIssueCode.UNEXPECTED_SOURCE_ENTRY)
    # missing → 条目消失，跳过
    return None


# ── 单商品盘点 ─────────────────────────────────────────────────────────


def _inventory_product(product_fd: int, name: str) -> ProductMigrationReport:
    """盘点单个商品（fd 已固定为真实目录）：收集独立问题（去重），全清 →
    READY + snapshot，否则 BLOCKED。"""
    codes: set[MigrationIssueCode] = set()
    content, logical_key = _read_and_identify_product(product_fd, name, codes)
    media_entries = _read_media_dir(product_fd, codes)
    issues = tuple(
        sorted((MigrationIssue(code) for code in codes), key=_issue_sort_key)
    )
    if issues:
        return ProductMigrationReport(
            status=ProductMigrationStatus.BLOCKED,
            source_dir=name,
            product_key=logical_key,
            issues=issues,
            snapshot=None,
        )
    if content is None or logical_key != name or not is_safe_legacy_key(logical_key):
        raise InvalidArgumentError(
            "internal invariant violation: ready product without matching product_key",
            details={"field": "product_key", "reason": "internal_invariant"},
        )
    snapshot = SourceProductSnapshot(
        product_key=logical_key,
        product_json=content,
        media_entries=tuple(media_entries),
    )
    return ProductMigrationReport(
        status=ProductMigrationStatus.READY,
        source_dir=name,
        product_key=logical_key,
        issues=(),
        snapshot=snapshot,
    )


def _read_and_identify_product(
    product_fd: int, name: str, codes: set[MigrationIssueCode]
) -> tuple[bytes | None, str | None]:
    """读取并严格解析 product.json，核对 product_key 与目录名（逻辑权威）。"""
    pj_kind, pj_fd = _resolve_child(product_fd, "product.json")
    content: bytes | None = None
    if pj_kind == _RES_KIND_MISSING:
        codes.add(MigrationIssueCode.PRODUCT_JSON_MISSING)
        return None, None
    if pj_kind == _RES_KIND_DIR:
        if pj_fd is not None:
            os.close(pj_fd)
        codes.add(MigrationIssueCode.PRODUCT_JSON_NOT_REGULAR_FILE)
        return None, None
    if pj_kind in (_RES_KIND_SYMLINK, _RES_KIND_SPECIAL):
        codes.add(MigrationIssueCode.PRODUCT_JSON_NOT_REGULAR_FILE)
        return None, None
    if pj_kind in (_RES_KIND_ERROR, _RES_KIND_DIR_ERROR):
        codes.add(MigrationIssueCode.PRODUCT_JSON_UNREADABLE)
        return None, None
    if pj_kind != _RES_KIND_FILE or pj_fd is None:  # pragma: no cover - 防御
        raise InvalidArgumentError(
            "internal invariant violation: unexpected product.json resolution",
            details={"field": "product.json", "reason": "internal_invariant"},
        )
    try:
        content = _read_fd_fully(pj_fd)
    except OSError:
        codes.add(MigrationIssueCode.PRODUCT_JSON_UNREADABLE)
        return None, None
    finally:
        os.close(pj_fd)
    parsed, code = parse_product_json_document(content)
    if code is not None or parsed is None:
        codes.add(code)  # type: ignore[arg-type]
        return content, None
    if "product_key" not in parsed:
        codes.add(MigrationIssueCode.PRODUCT_KEY_MISSING)
        return content, None
    key_value = parsed["product_key"]
    if not isinstance(key_value, str):
        codes.add(MigrationIssueCode.PRODUCT_KEY_INVALID_TYPE)
        return content, None
    if key_value != name:
        codes.add(MigrationIssueCode.PRODUCT_KEY_MISMATCH)
    if not is_safe_legacy_key(key_value):
        codes.add(MigrationIssueCode.UNSAFE_LEGACY_KEY)
    return content, key_value


def _read_media_dir(
    product_fd: int, codes: set[MigrationIssueCode]
) -> list[SourceMediaEntry]:
    """解析可选 ``media`` 目录：真实目录 → 递归盘点；其余形态映射稳定 code。"""
    media_kind, media_fd = _resolve_child(product_fd, "media")
    if media_kind == _RES_KIND_MISSING:
        return []
    if media_kind == _RES_KIND_DIR:
        return _walk_media_dir(media_fd, "", codes)  # type: ignore[arg-type]
    if media_kind == _RES_KIND_SYMLINK:
        codes.add(MigrationIssueCode.MEDIA_INVALID_ENTRY)
        return []
    if media_kind in (_RES_KIND_FILE, _RES_KIND_SPECIAL):
        codes.add(MigrationIssueCode.MEDIA_INVALID_ENTRY)
        return []
    codes.add(MigrationIssueCode.MEDIA_DIR_UNREADABLE)
    return []


def _walk_media_dir(
    dir_fd: int, prefix: str, codes: set[MigrationIssueCode]
) -> list[SourceMediaEntry]:
    """递归扫描固定目录 fd（不跟随任何符号链接）；返回升序媒体条目。

    拥有 ``dir_fd`` 的所有权：无论成功/异常都在 finally 中关闭。
    """
    entries: list[SourceMediaEntry] = []
    try:
        try:
            names = _list_dir_names(dir_fd)
        except OSError:
            codes.add(MigrationIssueCode.MEDIA_DIR_UNREADABLE)
            return entries
        for name in names:
            if not is_safe_path_entry_name(name):
                codes.add(MigrationIssueCode.MEDIA_ENTRY_UNSAFE_NAME)
                continue
            relative_path = "media/" + prefix + name
            kind, fd = _resolve_child(dir_fd, name)
            if kind == _RES_KIND_DIR:
                entries.extend(_walk_media_dir(fd, prefix + name + "/", codes))  # type: ignore[arg-type]
            elif kind == _RES_KIND_FILE:
                try:
                    digest, size = _hash_fd(fd)  # type: ignore[arg-type]
                except OSError:
                    codes.add(MigrationIssueCode.MEDIA_ENTRY_UNREADABLE)
                else:
                    entries.append(
                        SourceMediaEntry(relative_path=relative_path, sha256=digest, size=size)
                    )
                finally:
                    os.close(fd)  # type: ignore[arg-type]
            elif kind == _RES_KIND_SYMLINK:
                codes.add(MigrationIssueCode.MEDIA_ENTRY_SYMLINK)
            elif kind == _RES_KIND_SPECIAL:
                codes.add(MigrationIssueCode.MEDIA_ENTRY_SPECIAL)
            elif kind == _RES_KIND_DIR_ERROR:
                codes.add(MigrationIssueCode.MEDIA_DIR_UNREADABLE)
            elif kind == _RES_KIND_ERROR:
                codes.add(MigrationIssueCode.MEDIA_ENTRY_UNREADABLE)
            # missing：条目消失 → 跳过（安全路径）
    finally:
        os.close(dir_fd)
    return sorted(entries, key=lambda entry: entry.relative_path)


# ── fd 读取/哈希（只经已固定 fd；绝不用未锚定路径重开） ──────────────────


def _read_fd_fully(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, _READ_CHUNK)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _hash_fd(fd: int) -> tuple[str, int]:
    """流式计算已打开 fd 的内容 SHA-256 与字节数（不整体载入大文件）。"""
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(fd, _READ_CHUNK)
        if not chunk:
            return digest.hexdigest(), total
        digest.update(chunk)
        total += len(chunk)


def _issue_sort_key(issue: MigrationIssue) -> tuple[str, str]:
    return (issue.phase.value, issue.code.value)


__all__ = ["run_inventory"]
