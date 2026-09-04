"""product_v1 非破坏迁移：只读源清单执行器（S2-04A）。

``run_inventory`` 对调用方显式提供的旧 products 源根做**只读**确定性盘点并产出
``MigrationReport``（含 READY 商品的 ``SourceProductSnapshot``），供后续转换/Apply
编排复用。本执行器：

- 不做任何写入：不创建/修改源与目标任何文件/目录；目标可能尚不存在，**绝不创建**。
- 根级校验 fail-closed（``InvalidArgumentError`` + 稳定 ``details.reason``，公开
  错误不回显路径值）：两根 realpath 相同/互相嵌套、源缺失/符号链接/非目录/不可读、
  目标符号链接/非目录/非空。
- 只把源根下的**直接子目录**当作商品候选；顶层符号链接/普通文件/无法安全命名
  的条目收集为 ROOT issue；逐商品错误不中断其他商品盘点。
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
    SourceMediaEntry,
    SourceProductSnapshot,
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
    is_safe_legacy_key,
    is_safe_path_entry_name,
    parse_product_json_document,
)

_READ_CHUNK: Final[int] = 1 << 16


def run_inventory(request: MigrationRequest) -> MigrationReport:
    """对 ``request`` 源根做只读盘点并返回确定性报告（从不写源/目标）。"""
    src_raw = request.source_products_root
    tgt_raw = request.target_data_root
    src_real = os.path.realpath(src_raw)
    tgt_real = os.path.realpath(tgt_raw)
    if src_real == tgt_real:
        _reject_root("source_products_root", REASON_ROOTS_IDENTICAL)
    if _strictly_nested(src_real, tgt_real) or _strictly_nested(tgt_real, src_real):
        _reject_root("source_products_root", REASON_ROOTS_NESTED)

    _validate_source_root(src_raw)
    _validate_target_root(tgt_raw, tgt_real)

    candidate_names, root_codes = _scan_source_root(src_real)
    products = tuple(
        _inventory_product(src_real, name) for name in candidate_names
    )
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
        products=products,
    )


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


def _validate_source_root(src_raw: str) -> None:
    try:
        st = os.lstat(src_raw)
    except FileNotFoundError:
        _reject_root("source_products_root", REASON_SOURCE_MISSING)
    except OSError:
        _reject_root("source_products_root", REASON_SOURCE_ROOT_UNREADABLE)
    if stat.S_ISLNK(st.st_mode):
        _reject_root("source_products_root", REASON_SOURCE_SYMLINK)
    if not stat.S_ISDIR(st.st_mode):
        _reject_root("source_products_root", REASON_SOURCE_NOT_DIRECTORY)


def _validate_target_root(tgt_raw: str, tgt_real: str) -> None:
    try:
        st = os.lstat(tgt_raw)
    except FileNotFoundError:
        return  # 目标可以尚不存在；本任务绝不创建它。
    except OSError:
        _reject_root("target_data_root", REASON_TARGET_UNREADABLE)
    if stat.S_ISLNK(st.st_mode):
        _reject_root("target_data_root", REASON_TARGET_SYMLINK)
    if not stat.S_ISDIR(st.st_mode):
        _reject_root("target_data_root", REASON_TARGET_NOT_DIRECTORY)
    try:
        with os.scandir(tgt_real) as it:
            if any(True for _ in it):
                _reject_root("target_data_root", REASON_TARGET_NOT_EMPTY)
    except OSError:
        _reject_root("target_data_root", REASON_TARGET_UNREADABLE)


def _issue_sort_key(issue: MigrationIssue) -> tuple[str, str]:
    return (issue.phase.value, issue.code.value)


def _scan_source_root(src_real: str) -> tuple[list[str], set[MigrationIssueCode]]:
    """列源根：只把**直接子目录**（非符号链接）当商品候选；其余异常收集 ROOT issue。"""
    try:
        with os.scandir(src_real) as it:
            entries = sorted(it, key=lambda entry: entry.name)
    except OSError:
        _reject_root("source_products_root", REASON_SOURCE_ROOT_UNREADABLE)
    candidates: list[str] = []
    codes: set[MigrationIssueCode] = set()
    for entry in entries:
        name = entry.name
        if not is_safe_path_entry_name(name):
            codes.add(MigrationIssueCode.UNSAFE_SOURCE_ENTRY)
            continue
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except OSError:
            codes.add(MigrationIssueCode.SOURCE_ENTRY_UNREADABLE)
            continue
        if stat.S_ISLNK(mode):
            codes.add(MigrationIssueCode.SOURCE_ENTRY_SYMLINK)
        elif stat.S_ISDIR(mode):
            candidates.append(name)
        else:
            codes.add(MigrationIssueCode.UNEXPECTED_SOURCE_ENTRY)
    return candidates, codes


def _inventory_product(src_real: str, name: str) -> ProductMigrationReport:
    """盘点单个商品目录：收集独立问题（去重），全清 → READY + snapshot，否则 BLOCKED。"""
    product_dir = os.path.join(src_real, name)
    codes: set[MigrationIssueCode] = set()
    content, logical_key = _read_and_identify_product(product_dir, name, codes)
    media_entries = _scan_media(product_dir, codes)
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
    # 无任何问题 ⇒ READY：product_key 必为与目录名一致的字符串（已在上层校验安全）。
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
    product_dir: str, name: str, codes: set[MigrationIssueCode]
) -> tuple[bytes | None, str | None]:
    """读取并严格解析 product.json，核对 product_key 与目录名（逻辑权威）。"""
    pj_path = os.path.join(product_dir, "product.json")
    content: bytes | None = None
    try:
        st = os.lstat(pj_path)
    except FileNotFoundError:
        codes.add(MigrationIssueCode.PRODUCT_JSON_MISSING)
        return None, None
    except OSError:
        codes.add(MigrationIssueCode.PRODUCT_JSON_UNREADABLE)
        return None, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        codes.add(MigrationIssueCode.PRODUCT_JSON_NOT_REGULAR_FILE)
        return None, None
    try:
        content = _read_file_fully(pj_path)
    except OSError:
        codes.add(MigrationIssueCode.PRODUCT_JSON_UNREADABLE)
        return None, None
    parsed, code = parse_product_json_document(content)
    if code is not None or parsed is None:
        assert code is not None
        codes.add(code)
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


def _scan_media(
    product_dir: str, codes: set[MigrationIssueCode]
) -> list[SourceMediaEntry]:
    """递归扫描 media/（不跟随符号链接）；返回按 relative_path 升序的条目。"""
    media_path = os.path.join(product_dir, "media")
    try:
        st = os.lstat(media_path)
    except FileNotFoundError:
        return []  # media 可选：缺失即无媒体条目
    except OSError:
        codes.add(MigrationIssueCode.MEDIA_DIR_UNREADABLE)
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        codes.add(MigrationIssueCode.MEDIA_INVALID_ENTRY)
        return []
    entries: list[SourceMediaEntry] = []
    _walk_media_dir(media_path, "", entries, codes)
    return sorted(entries, key=lambda entry: entry.relative_path)


def _walk_media_dir(
    dir_path: str,
    prefix: str,
    out: list[SourceMediaEntry],
    codes: set[MigrationIssueCode],
) -> None:
    try:
        with os.scandir(dir_path) as it:
            entries = sorted(it, key=lambda entry: entry.name)
    except OSError:
        codes.add(MigrationIssueCode.MEDIA_DIR_UNREADABLE)
        return
    for entry in entries:
        name = entry.name
        if not is_safe_path_entry_name(name):
            codes.add(MigrationIssueCode.MEDIA_ENTRY_UNSAFE_NAME)
            continue
        relative_path = "media/" + prefix + name
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except OSError:
            codes.add(MigrationIssueCode.MEDIA_ENTRY_UNREADABLE)
            continue
        if stat.S_ISLNK(mode):
            codes.add(MigrationIssueCode.MEDIA_ENTRY_SYMLINK)
        elif stat.S_ISDIR(mode):
            _walk_media_dir(entry.path, prefix + name + "/", out, codes)
        elif not stat.S_ISREG(mode):
            codes.add(MigrationIssueCode.MEDIA_ENTRY_SPECIAL)
        else:
            try:
                digest, size = _hash_file(entry.path)
            except OSError:
                codes.add(MigrationIssueCode.MEDIA_ENTRY_UNREADABLE)
                continue
            out.append(
                SourceMediaEntry(relative_path=relative_path, sha256=digest, size=size)
            )


def _open_read_only_no_follow(path: str) -> int:
    """只读打开且不跟随最终符号链接（TOCTOU 加固；链接在 open 时被内核拒绝）。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags)


def _read_file_fully(path: str) -> bytes:
    fd = _open_read_only_no_follow(path)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        os.close(fd)


def _hash_file(path: str) -> tuple[str, int]:
    """流式计算文件内容 SHA-256 与字节数（不把大文件整体载入内存）。"""
    fd = _open_read_only_no_follow(path)
    digest = hashlib.sha256()
    total = 0
    try:
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                return digest.hexdigest(), total
            digest.update(chunk)
            total += len(chunk)
    finally:
        os.close(fd)


__all__ = ["run_inventory"]
