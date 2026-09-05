"""product_v1 非破坏迁移：只读源清单执行器（S2-04A）。

``run_inventory`` 对调用方显式提供的旧 products 源根做**只读**确定性盘点并产出
``MigrationReport``（含 READY 商品的 ``SourceProductSnapshot``），供后续转换/Apply
编排复用。本执行器：

- 不做任何写入：不创建/修改源与目标任何文件/目录；目标可能尚不存在，**绝不创建**。
- 根级校验 fail-closed（``InvalidArgumentError`` + 稳定 ``details.reason``，公开
  错误不回显路径值）：两根 realpath 相同/互相嵌套；source/target 路径的**任意
  组件**是符号链接（含祖先）→ 拒绝；源缺失/非目录、目标符号链接/非目录/非空。
- **模式阶段语义（S2-04C3B 扩展）**：``dry_run`` 继续强制目标不存在或为空
  （目标任何条目 → ``target_not_empty`` 拒绝）；``apply`` 允许**只读盘点**一个
  安全但可能非空的目标数据根（供受控续跑），但本执行器仍**不写目标**——目标
  是否属于同一 run、是否可写必须由 C3B target guard 判定，不能仅因
  ``mode=apply`` 放行任何写入。
- **从文件系统根目录 fd 逐级 openat（无绝对路径重开，P1）**：先 ``os.open("/")``
  得到根 fd，再对每个路径组件用 ``dir_fd`` + ``O_DIRECTORY`` + ``O_NOFOLLOW``
  打开、open 后 ``fstat`` 验证目录、关闭上一级 fd，逐级推进；source 最终返回
  这样锚定的目录 fd，target 已存在时用同一 walk 并只用最终 fd 做空目录检查。
  祖先在 nofollow stat 与 openat 之间被替换为 symlink 只会使该步 openat 安全
  失败（Linux ELOOP；mac 的 ``O_DIRECTORY|O_NOFOLLOW`` 对 symlink 返回 ENOTDIR，
  由固定父 fd 上的 nofollow stat 重分类为 symlink），**不可能把 fd 锚定到源根外**。
- **fd 锚定遍历（TOCTOU 防护）**：源根 fd 固定后，所有子目录、``product.json``、
  ``media`` 目录与递归媒体条目一律以 ``dir_fd``/openat 风格打开
  （``O_NOFOLLOW`` + 按对象类型的 ``O_DIRECTORY``/``O_NONBLOCK``），open 后
  ``fstat`` 再验证类型；**绝不**在校验后重新通过未锚定绝对路径读取。目录条目在
  枚举后被替换只会导致安全失败（ELOOP/ENOTDIR → 固定 issue）或继续读已固定的
  inode，不可能逃逸源根。
- **特殊文件不阻塞（P1）**：候选文件以 ``O_NONBLOCK`` 打开；open 后 ``fstat``
  必须是 regular file，否则关闭 fd 并记录稳定 issue；对 regular file 内容读取无
  副作用。
- **平台能力 fail-closed（P2）**：缺少 ``O_NOFOLLOW``/``O_DIRECTORY``/
  ``O_NONBLOCK``、``dir_fd``（openat）、fd 锚定 ``scandir`` 或
  ``os.stat(dir_fd=..., follow_symlinks=False)`` 支持时立即拒绝，不静默降级；
  公开错误只含 reason 与缺失能力名，不含路径。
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

S2-04C1 追加（迁移源复核，先于任何 Apply）：

- ``rescan_source_tree``（**target-independent**）：只接受显式源根词法路径（没有
  target 参数、不 stat/open/list/read 任何目标路径或其后代），从文件系统根 fd
  逐级 openat 复用本模块全部根/条目安全规则与逐商品盘点，返回不可变
  ``SourceTreeFacts``——与 ``MigrationReport`` 的源侧事实（root issues / 逐商品
  记录 / canonical 源根）完全同构；同一源树经 ``run_inventory`` 与
  ``rescan_source_tree`` 两种入口产出的事实逐项一致。确定性比较见
  ``report_source_facts_bytes`` / ``source_facts_match``（只含
  schema_version/source_products_root/root_issues/products，不含 mode/target）。
- 媒体正文读取、逐文件 size+sha 复核与不可变内存 payload 见 ``source_payload``
  （S2-04C1 新增模块，不经本子包 ``__init__`` 导出）。
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from dataclasses import dataclass
from typing import ClassVar, Final

from commerce_ops.application.contracts.errors import InvalidArgumentError

from .contracts import (
    SCHEMA_VERSION,
    MigrationIssue,
    MigrationIssueCode,
    MigrationPhase,
    MigrationReport,
    MigrationRequest,
    MigrationRunMode,
    ProductMigrationReport,
    ProductMigrationStatus,
    REASON_CONTROL_CHARACTERS,
    REASON_EMPTY,
    REASON_INVALID_TYPE,
    REASON_NOT_ABSOLUTE,
    REASON_NOT_CANONICAL_ABSOLUTE,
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
    canonical_json_bytes,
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

#: 根路径逐级 fd walk 的稳定状态（不携带路径/内容）。
_WALK_OK: Final[str] = "ok"
_WALK_MISSING: Final[str] = "missing"
_WALK_SYMLINK: Final[str] = "symlink"
_WALK_NOT_DIRECTORY: Final[str] = "not_directory"
_WALK_ERROR: Final[str] = "error"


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

    # 逐级 fd walk：从 "/" 开始按组件 openat，绝不在组件校验后按绝对路径重开。
    src_status, root_fd = _walk_open_root(src_raw)
    _reject_unless_ok("source_products_root", src_status, root_fd)
    try:
        tgt_status, tgt_fd = _walk_open_root(tgt_raw)
        _reject_unless_ok("target_data_root", tgt_status, tgt_fd, missing_allowed=True)
        if tgt_fd is not None:
            try:
                if _list_dir_names(tgt_fd):
                    # 模式阶段语义：dry_run 强制目标不存在/为空；apply 允许只读盘点
                    # 一个安全但非空的目标根（受控续跑由 C3B target guard 决定）。
                    if request.mode is MigrationRunMode.DRY_RUN:
                        _reject_root("target_data_root", REASON_TARGET_NOT_EMPTY)
            finally:
                os.close(tgt_fd)
        root_issues, products = _collect_root_facts(root_fd)
        return MigrationReport(
            source_products_root=src_real,
            target_data_root=tgt_real,
            mode=request.mode,
            root_issues=root_issues,
            products=products,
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
    if os.stat not in os.supports_dir_fd:
        gaps.append("stat_dir_fd")
    if os.stat not in os.supports_follow_symlinks:
        gaps.append("stat_nofollow")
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


# ── 根级校验（逐级 fd walk + realpath 词法比对；无读取、零写入） ────────────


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


def _walk_open_root(path: str) -> tuple[str, int | None]:
    """从文件系统根目录 fd 起逐级 fd walk（无绝对路径重开）。

    path 必须是绝对、无控制字符、normpath 后等于自身的清洗路径。流程：

    - ``os.open("/")`` 得到根目录 fd（根目录不可能是 symlink，仍 fstat 验证）；
    - 每个组件：先在固定父 fd 上做 nofollow stat 分类（symlink → 立即拒绝；非目录
      → ``not_directory``），再 ``os.open(part, O_DIRECTORY|O_NOFOLLOW, dir_fd=父fd)``
      （安全边界），open 后 ``fstat`` 验证目录，关闭上一级 fd 后推进；
    - mac 的 ``O_DIRECTORY|O_NOFOLLOW`` 对 symlink 返回 ENOTDIR（Linux 返回
      ELOOP）：openat 失败时在固定父 fd 上做一次 nofollow stat 重分类，把
      symlink 稳定映射为 ``symlink``（分类只决定拒绝 reason；安全边界仍是 openat
      + fstat，失败后绝不继续推进，也绝不按绝对路径重开）。

    返回 ``(status, fd|None)``：

    - ``"ok"``：fd = 锚定的最终目录 fd（所有权交调用方）；
    - ``"missing"`` / ``"symlink"`` / ``"not_directory"`` / ``"error"``：拒绝
      （已关闭本 walk 打开的全部 fd，fd=None）。
    """
    try:
        current = os.open("/", _dir_open_flags())
    except OSError:
        return _WALK_ERROR, None
    try:
        for part in path.split("/"):
            if not part:
                continue
            status, next_fd = _step_into_directory(current, part)
            if status != _WALK_OK:
                os.close(current)
                return status, None
            os.close(current)
            current = next_fd
        return _WALK_OK, current
    except BaseException:
        os.close(current)
        raise


def _step_into_directory(parent_fd: int, part: str) -> tuple[str, int | None]:
    """在固定父目录 fd 内推进一个组件（分类 stat → openat → fstat）。"""
    try:
        mode = os.stat(part, dir_fd=parent_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return _WALK_MISSING, None
    except OSError:
        return _WALK_ERROR, None
    if stat.S_ISLNK(mode):
        return _WALK_SYMLINK, None
    if not stat.S_ISDIR(mode):
        return _WALK_NOT_DIRECTORY, None
    try:
        fd = _open_child_anchored(parent_fd, part, directory=True)
    except FileNotFoundError:
        return _WALK_MISSING, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _WALK_SYMLINK, None
        if exc.errno == errno.ENOENT:
            return _WALK_MISSING, None
        if exc.errno == errno.ENOTDIR:
            # mac：O_DIRECTORY|O_NOFOLLOW 对 symlink 返回 ENOTDIR；在固定父 fd 上
            # nofollow stat 重分类（只决定稳定 reason，失败后绝不推进）。
            try:
                again = os.stat(part, dir_fd=parent_fd, follow_symlinks=False).st_mode
            except OSError:
                return _WALK_ERROR, None
            if stat.S_ISLNK(again):
                return _WALK_SYMLINK, None
            return _WALK_NOT_DIRECTORY, None
        return _WALK_ERROR, None
    try:
        is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
    except OSError:
        os.close(fd)  # openat 成功但 fstat 失败：先关 fd 再安全返回，不泄漏、不 double-close
        return _WALK_ERROR, None
    if not is_dir:
        os.close(fd)
        return _WALK_NOT_DIRECTORY, None
    return _WALK_OK, fd


def _reject_unless_ok(
    field: str,
    status: str,
    fd: int | None,
    *,
    missing_allowed: bool = False,
) -> None:
    """把逐级 fd walk 状态映射为既有稳定 reason；ok 时 fd 所有权归调用方。"""
    if status == _WALK_OK:
        return
    if fd is not None:  # pragma: no cover - walk 失败路径不带 fd；防御
        os.close(fd)
    if status == _WALK_SYMLINK:
        reason = REASON_SOURCE_SYMLINK if field == "source_products_root" else REASON_TARGET_SYMLINK
        _reject_root(field, reason)
    if status == _WALK_NOT_DIRECTORY:
        reason = (
            REASON_SOURCE_NOT_DIRECTORY
            if field == "source_products_root"
            else REASON_TARGET_NOT_DIRECTORY
        )
        _reject_root(field, reason)
    if status == _WALK_MISSING:
        if missing_allowed:
            return
        _reject_root(field, REASON_SOURCE_MISSING)
    _reject_root(field, _root_unreadable_reason(field))


def _root_unreadable_reason(field: str) -> str:
    if field == "source_products_root":
        return REASON_SOURCE_ROOT_UNREADABLE
    return REASON_TARGET_UNREADABLE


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
        try:
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        except OSError:
            os.close(fd)  # openat 成功但 fstat 失败：先关 fd 再安全返回，不泄漏
            return _RES_KIND_DIR_ERROR, None
        if is_dir:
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
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        os.close(fd)  # open 成功但 fstat 失败：先关 fd 再安全返回，不泄漏
        return _RES_KIND_ERROR, None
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
    issue 并返回 None（不逃逸、不阻塞）。非 dir 分支带出的任何已打开 fd 先关闭。"""
    kind, fd = _resolve_child(root_fd, name)
    if kind == _RES_KIND_DIR:
        return fd
    if fd is not None:
        os.close(fd)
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
    """解析可选 ``media`` 目录：真实目录 → 递归盘点（``_walk_media_dir`` 接管并
    关闭该 dir fd）；其余形态一律在返回前把本分支带出的任何已打开 fd 恰好关闭一次。"""
    media_kind, media_fd = _resolve_child(product_fd, "media")
    if media_kind == _RES_KIND_DIR:
        # 所有权交 _walk_media_dir（无论成功/异常都会关闭）；本分支不带 fd 返回。
        return _walk_media_dir(media_fd, "", codes)  # type: ignore[arg-type]
    # 非 dir：kind=file 会带一个已打开 fd；special/symlink/missing/error 不带 fd。
    if media_fd is not None:
        os.close(media_fd)
    if media_kind == _RES_KIND_MISSING:
        return []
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


# ── S2-04C1：目标无关源树重扫（target-independent rescan） ──────────────


def _has_any_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _clean_source_root(value: object) -> str:
    """源根的词法清洗（同 ``MigrationRequest``：str/非空/无控制字符/绝对路径）。

    只做词法检查、零 IO；存在性/符号链接/嵌套由调用方逐级 fd walk 校验。失败以
    ``InvalidArgumentError`` + 稳定 reason 拒绝，不回显路径值。
    """
    if not isinstance(value, str):
        _reject_root("source_products_root", REASON_INVALID_TYPE)
    stripped = value.strip()
    if not stripped:
        _reject_root("source_products_root", REASON_EMPTY)
    if _has_any_control(stripped):
        _reject_root("source_products_root", REASON_CONTROL_CHARACTERS)
    if not os.path.isabs(stripped):
        _reject_root("source_products_root", REASON_NOT_ABSOLUTE)
    return os.path.normpath(stripped)


def _collect_root_facts(
    root_fd: int,
) -> tuple[tuple[MigrationIssue, ...], tuple[ProductMigrationReport, ...]]:
    """盘点已锚定源根 fd → (排序 root issues, 按 source_dir 升序的逐商品记录)。

    供 ``run_inventory``（带目标校验）与 ``rescan_source_tree``（目标无关）共用，
    保证同一源树的两种入口产出完全一致的逐商品/root 事实。
    """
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
    return root_issues, tuple(product_records)


def _source_facts_payload(
    source_products_root: str,
    root_issues: tuple[MigrationIssue, ...],
    products: tuple[ProductMigrationReport, ...],
) -> dict[str, object]:
    """源侧事实的固定 JSON 结构（只含源根/root issues/逐商品；不含 mode/target）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "source_products_root": source_products_root,
        "root_issues": [issue.to_jsonable() for issue in root_issues],
        "products": [record.to_jsonable() for record in products],
    }


@dataclass(frozen=True, slots=True)
class SourceTreeFacts:
    """目标无关的当前源树事实（S2-04C1 冻结；不可变）。

    - 与 ``MigrationReport`` 的**源侧事实**同构：``root_issues`` / ``products``
      与报告逐项同类型，逐 root issue / 逐商品的 canonical 字节与报告完全一致。
    - ``to_canonical_bytes()`` 的字节定义与 ``report_source_facts_bytes()`` 完全
      一致（只含 schema_version / source_products_root / root_issues /
      products），因此「当前源事实」与既有 ``MigrationReport`` 的确定性比较
      = 两者 canonical 字节相等（``source_facts_match``）。
    - 本 DTO 构造只做词法/结构校验，零 IO；``source_products_root`` 为
      ``rescan_source_tree`` 在逐级 fd walk 成功后记录的 canonical realpath。
    """

    schema_version: ClassVar[int] = SCHEMA_VERSION
    source_products_root: str
    root_issues: tuple[MigrationIssue, ...]
    products: tuple[ProductMigrationReport, ...]

    def __post_init__(self) -> None:
        value = self.source_products_root
        if not isinstance(value, str) or not value:
            raise InvalidArgumentError(
                "invalid source rescan facts",
                details={
                    "field": "source_products_root",
                    "reason": REASON_INVALID_TYPE,
                },
            )
        if not os.path.isabs(value) or _has_any_control(value):
            raise InvalidArgumentError(
                "invalid source rescan facts",
                details={
                    "field": "source_products_root",
                    "reason": REASON_NOT_CANONICAL_ABSOLUTE,
                },
            )
        if os.path.normpath(value) != value:
            raise InvalidArgumentError(
                "invalid source rescan facts",
                details={
                    "field": "source_products_root",
                    "reason": REASON_NOT_CANONICAL_ABSOLUTE,
                },
            )
        if not isinstance(self.root_issues, tuple):
            object.__setattr__(self, "root_issues", tuple(self.root_issues))
        if not isinstance(self.products, tuple):
            object.__setattr__(self, "products", tuple(self.products))
        previous_issue: tuple[str, str] | None = None
        for issue in self.root_issues:
            if not isinstance(issue, MigrationIssue) or issue.phase is not MigrationPhase.ROOT:
                raise InvalidArgumentError(
                    "invalid source rescan facts",
                    details={"field": "root_issues", "reason": "invalid_phase"},
                )
            key = _issue_sort_key(issue)
            if previous_issue is not None and key <= previous_issue:
                raise InvalidArgumentError(
                    "invalid source rescan facts",
                    details={"field": "root_issues", "reason": "not_sorted_unique"},
                )
            previous_issue = key
        if not all(isinstance(record, ProductMigrationReport) for record in self.products):
            raise TypeError("products must contain ProductMigrationReport instances")
        previous_dir: str | None = None
        for record in self.products:
            if previous_dir is not None and record.source_dir <= previous_dir:
                raise InvalidArgumentError(
                    "invalid source rescan facts",
                    details={"field": "products", "reason": "not_sorted_unique"},
                )
            previous_dir = record.source_dir

    def to_jsonable(self) -> dict[str, object]:
        return _source_facts_payload(
            self.source_products_root, self.root_issues, self.products
        )

    def to_canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())


def rescan_source_tree(source_products_root: object) -> SourceTreeFacts:
    """目标无关的只读源树重扫（S2-04C1；迁移源复核）。

    - 只接受显式源根词法路径，**完全不涉及任何目标数据根**（没有 target 参数、
      不 stat/open/list/read 任何目标路径或其祖先/后代）；目标是否存在、是否可
      访问对本调用毫无影响。
    - 复用 S2-04A 根/条目安全规则与逐商品盘点：从文件系统根 fd 逐级 openat，
      祖先/商品/媒体 symlink fail-closed，O_NOFOLLOW + open 后 fstat，不按绝对
      路径重新打开。
    - 返回当前源树事实（``SourceTreeFacts``）——与既有 ``MigrationReport`` 的
      源侧事实同构，确定性比较见 ``source_facts_match``。
    - 零写入、零环境变量、零 SQLite/网络/shell/渠道调用；公开错误只含受控
      field/reason。
    """
    _require_platform_capabilities()
    cleaned = _clean_source_root(source_products_root)
    src_real = os.path.realpath(cleaned)
    status, root_fd = _walk_open_root(cleaned)
    _reject_unless_ok("source_products_root", status, root_fd)
    try:
        root_issues, products = _collect_root_facts(root_fd)
    finally:
        os.close(root_fd)
    return SourceTreeFacts(
        source_products_root=src_real,
        root_issues=root_issues,
        products=products,
    )


def report_source_facts_bytes(report: MigrationReport) -> bytes:
    """既有 ``MigrationReport`` 的**源侧事实** canonical 字节。

    与 ``SourceTreeFacts.to_canonical_bytes()`` 同构（只含 schema_version /
    source_products_root / root_issues / products，不含 mode/target）；源树未
    变化时两者字节相等，源树任何内容/条目变化时字节不同。
    """
    return canonical_json_bytes(
        _source_facts_payload(report.source_products_root, report.root_issues, report.products)
    )


def source_facts_match(facts: SourceTreeFacts, report: MigrationReport) -> bool:
    """当前源事实与既有报告是否确定性一致（canonical 字节相等）。"""
    return facts.to_canonical_bytes() == report_source_facts_bytes(report)


__all__ = [
    "run_inventory",
    "SourceTreeFacts",
    "rescan_source_tree",
    "report_source_facts_bytes",
    "source_facts_match",
]
