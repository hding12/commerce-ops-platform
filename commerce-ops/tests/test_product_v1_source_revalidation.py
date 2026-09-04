"""S2-04C1 product_v1 迁移源复核与安全媒体读取测试（先写后实现）。

覆盖（只使用 tmp_path 合成旧商品/媒体；不读取正式 workspace/state/secrets/
logs/媒体；不设置/读取数据根环境变量）：

- 目标无关源树重扫 ``rescan_source_tree``：签名只有源根（无 target），复用
  S2-04A 根/条目安全规则；返回与既有 ``MigrationReport`` 源侧事实同构的
  ``SourceTreeFacts``，canonical 字节比较见 ``source_facts_match``；以 inode
  探针证明目标目录零 stat/open/list/read。
- ``read_product_payload``：对指定 READY ``SourceProductSnapshot`` 先重扫当前
  商品并精确比较 → 逐文件 fd 锚定读取（O_NOFOLLOW + open 后 fstat）核对 exact
  size+sha256 → 读取后再次精确比较；任何 product.json/媒体内容/条目新增删除
  重命名/类型变化都以稳定安全错误 fail-closed。
- 不可变内存 payload DTO（原始 product.json bytes + 按 relative_path 升序的
  媒体 bytes/sha/size）；媒体正文绝不进入 repr / 公开 JSON / 错误 / 日志；
  调用方可变容器无法反向修改 DTO。
- 覆盖：无媒体/多层媒体、目标不存在/不可访问仍可重扫、源新增删除变化、
  product.json 变化、媒体 hash/size 变化、各层 symlink/竞态替换、特殊文件、
  重复调用确定性；不做 fuzz 或海量随机测试。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from pathlib import Path

import pytest

from commerce_ops.application.contracts import ErrorCode, InvalidArgumentError, InvalidStateError
from commerce_ops.application.migration.product_v1 import (
    MigrationRequest,
    ProductMigrationStatus,
    SourceProductSnapshot,
    run_inventory,
)
import commerce_ops.application.migration.product_v1.source_inventory as source_inventory
import commerce_ops.application.migration.product_v1.source_payload as source_payload


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _write_product_json(path: Path, payload: dict[str, object]) -> None:
    _write_bytes(
        path,
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"),
    )


def _make_products_root(tmp_path: Path, name: str = "products") -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


def _add_product(
    src: Path,
    dirname: str,
    *,
    product_key: str | None = None,
    media: dict[str, bytes] | None = None,
) -> Path:
    """写入常规可盘点商品；media 键为相对 ``media/`` 的路径。"""
    pdir = src / dirname
    pdir.mkdir()
    body: dict[str, object] = {"schema_version": "1"}
    body["product_key"] = dirname if product_key is None else product_key
    _write_product_json(pdir / "product.json", body)
    for rel, data in (media or {}).items():
        _write_bytes(pdir / "media" / rel, data)
    return pdir


def _request(src: Path, target: Path) -> MigrationRequest:
    return MigrationRequest(source_products_root=os.fspath(src), target_data_root=os.fspath(target))


def _report(src: Path, target: Path):
    """对给定源树做 S2-04A 盘点（目标可以是尚不存在的路径）。"""
    return run_inventory(_request(src, target))


def _ready_snapshot(report, source_dir: str) -> SourceProductSnapshot:
    for record in report.products:
        if record.source_dir == source_dir:
            assert record.status is ProductMigrationStatus.READY
            assert record.snapshot is not None
            return record.snapshot
    raise AssertionError(f"no READY record for {source_dir!r}")


def _public(exc: BaseException) -> dict[str, object]:
    return exc.to_public()  # type: ignore[attr-defined]


def _assert_drift(exc: BaseException, *, field: str, reason: str) -> None:
    public = _public(exc)
    assert public["code"] == ErrorCode.INVALID_STATE.value
    assert public["details"] == {"field": field, "reason": reason}
    assert isinstance(public["message"], str) and public["message"]


def _assert_root_reject(exc: BaseException, *, reason: str) -> None:
    public = _public(exc)
    assert public["code"] == ErrorCode.INVALID_ARGUMENT.value
    assert public["details"] == {"field": "source_products_root", "reason": reason}


def _tree_fingerprint(root: Path) -> tuple[tuple[str, int, str, int], ...]:
    rows: list[tuple[str, int, str, int]] = []
    for base, _dirs, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = os.path.join(base, name)
            st = os.lstat(path)
            with open(path, "rb") as handle:
                digest = _sha256(handle.read())
            rows.append((os.path.relpath(path, root), st.st_size, digest, st.st_mtime_ns))
    return tuple(sorted(rows))


def _subtree_inodes(root: Path) -> set[int]:
    inodes: set[int] = set()
    for base, dirs, files in os.walk(root, followlinks=False):
        inodes.add(os.lstat(base).st_ino)
        for name in list(dirs) + list(files):
            inodes.add(os.lstat(os.path.join(base, name)).st_ino)
    return inodes


# ── 竞态注入工具（确定性；非 fuzz；与 S2-04A 同风格） ─────────────────


def _proc_fd_count() -> int:
    """当前进程已打开 fd 数（/dev/fd 计数；读取本身的自增偏移前后一致，可抵消）。"""
    return len(os.listdir("/dev/fd"))


def _run_with_watchdog(fn: object, timeout: float = 15.0) -> object:
    """守护线程执行；超时即判定阻塞（特殊文件替换不得阻塞）。"""
    box: dict[str, object] = {}

    def worker() -> None:
        try:
            box["result"] = fn()  # type: ignore[operator]
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        pytest.fail("调用阻塞：条目被替换为特殊文件/symlink 时 open/read 被卡住")
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box["result"]


def _swap_name_to_fifo(dir_fd: int, name: str) -> None:
    os.rename(name, name + ".swapped", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.mkfifo(name, dir_fd=dir_fd)


def _swap_name_to_dir(dir_fd: int, name: str) -> None:
    """在固定目录 fd 内把普通文件条目替换为同名目录（类型漂移竞态）。"""
    os.rename(name, name + ".swapped", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.mkdir(name, dir_fd=dir_fd)


def _rewrite_entry_in_place(dir_fd: int, name: str, content: bytes) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_TRUNC, dir_fd=dir_fd)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)


def _swap_on_open(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dir_inode: int,
    name: str,
    directory: bool,
    swap_fn: object,
    want_call: int = 1,
) -> None:
    """monkeypatch ``source_inventory._open_child_anchored``：第 want_call 次匹配的
    open 前先替换。payload 读取路径全部经该原语，故探针同样生效。"""
    original = source_inventory._open_child_anchored
    state: dict[str, object] = {"calls": 0}

    def wrapper(dir_fd: int, entry_name: str, **kwargs: object) -> int:
        matched = (
            os.fstat(dir_fd).st_ino == dir_inode
            and entry_name == name
            and bool(kwargs.get("directory")) == directory
        )
        if matched:
            state["calls"] = int(state["calls"]) + 1  # type: ignore[assignment]
            if int(state["calls"]) == want_call:
                swap_fn(dir_fd, entry_name)  # type: ignore[operator]
        return original(dir_fd, entry_name, **kwargs)

    monkeypatch.setattr(source_inventory, "_open_child_anchored", wrapper)


def _add_entry_on_list(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dir_inode: int,
    name: str,
    content: bytes,
    want_call: int,
) -> None:
    """monkeypatch ``source_inventory._list_dir_names``：第 want_call 次对给定目录
    的枚举前，在该目录内新增条目（模拟读取窗口内的条目新增）。"""
    original = source_inventory._list_dir_names
    state: dict[str, object] = {"calls": 0}

    def wrapper(dir_fd: int) -> list[str]:
        if os.fstat(dir_fd).st_ino == dir_inode:
            state["calls"] = int(state["calls"]) + 1  # type: ignore[assignment]
            if int(state["calls"]) == want_call:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
                try:
                    os.write(fd, content)
                finally:
                    os.close(fd)
        return original(dir_fd)

    monkeypatch.setattr(source_inventory, "_list_dir_names", wrapper)


class _InodeRecorder:
    """包裹 open/list 原语并记录所有被打开/枚举目录的 inode（探针）。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.opened: set[int] = set()
        real_open = source_inventory._open_child_anchored
        real_list = source_inventory._list_dir_names

        def wrap_open(dir_fd: int, name: str, **kwargs: object) -> int:
            fd = real_open(dir_fd, name, **kwargs)
            try:
                self.opened.add(os.fstat(fd).st_ino)
            except OSError:
                pass
            return fd

        def wrap_list(dir_fd: int) -> list[str]:
            self.opened.add(os.fstat(dir_fd).st_ino)
            return real_list(dir_fd)

        monkeypatch.setattr(source_inventory, "_open_child_anchored", wrap_open)
        monkeypatch.setattr(source_inventory, "_list_dir_names", wrap_list)


# ── S2-04C1：目标无关源树重扫 ─────────────────────────────────────────


class TestSourceTreeRescan:
    def test_rescan_matches_report_when_source_unchanged(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        _add_product(src, "buzo-001", media={"z.jpg": b"zzz", "nested/x.bin": b"xy"})
        _add_product(src, "rotos-02")
        report = _report(src, target)
        facts = source_inventory.rescan_source_tree(os.fspath(src))
        assert source_inventory.source_facts_match(facts, report)
        assert facts.to_canonical_bytes() == source_inventory.report_source_facts_bytes(report)
        assert facts.root_issues == report.root_issues
        assert facts.products == report.products
        assert facts.source_products_root == report.source_products_root
        assert not target.exists()  # rescan 不创建任何目标

    def test_rescan_requires_no_target_and_ignores_target_state(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        _add_product(src, "a-1", media={"m.jpg": b"m1"})
        report = _report(src, target)  # S2-04A 需要目标；rescan 不需要
        facts_before = source_inventory.rescan_source_tree(os.fspath(src))
        assert source_inventory.source_facts_match(facts_before, report)
        # 目标删除 / 被放哨兵内容 → rescan 事实不变。
        shutil.rmtree(target)
        assert (
            source_inventory.rescan_source_tree(os.fspath(src)).to_canonical_bytes()
            == facts_before.to_canonical_bytes()
        )
        target.mkdir()
        (target / "inner").mkdir()
        _write_bytes(target / "inner" / "product.json", b'{"product_key": "decoy"}')
        _write_bytes(target / "keep.bin", b"sentinel")
        before_poison = _tree_fingerprint(target)
        after = source_inventory.rescan_source_tree(os.fspath(src))
        assert source_inventory.source_facts_match(after, report)
        assert _tree_fingerprint(target) == before_poison  # 哨兵目标从未被动过

    def test_rescan_zero_target_access_inode_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path, "src")
        pdir = _add_product(src, "p1", media={"m.jpg": b"media", "sub/n.bin": b"bin"})
        target = tmp_path / "target-root"
        target.mkdir()
        (target / "inner").mkdir()
        _write_bytes(target / "inner" / "x.bin", b"trap")
        recorder = _InodeRecorder(monkeypatch)
        source_inventory.rescan_source_tree(os.fspath(src))
        # 目标子树（含目标目录自身与全部后代）从未被打开/枚举。
        assert _subtree_inodes(target).isdisjoint(recorder.opened)
        # 探针自检：源侧商品目录内容确实被打开过（探针非空转）。
        assert not _subtree_inodes(pdir).isdisjoint(recorder.opened)

    def test_rescan_detects_added_removed_changed_product(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        _add_product(src, "alpha-1", media={"a.jpg": b"AAA"})
        _add_product(src, "beta-2")
        report = _report(src, target)
        facts = source_inventory.rescan_source_tree(os.fspath(src))
        assert source_inventory.source_facts_match(facts, report)
        # 新增商品 → 事实变化；既有商品记录 canonical 字节不变。
        _add_product(src, "gamma-3", media={"g.bin": b"g"})
        added = source_inventory.rescan_source_tree(os.fspath(src))
        assert not source_inventory.source_facts_match(added, report)
        assert [r.source_dir for r in added.products] == ["alpha-1", "beta-2", "gamma-3"]
        for index in (0, 1):
            assert added.products[index].to_canonical_bytes() == report.products[index].to_canonical_bytes()
        # 删除商品 → 事实变化（移出源树根；改名留在源根内会成为新候选目录）。
        (src / "beta-2").rename(tmp_path / "beta-2.away")
        removed = source_inventory.rescan_source_tree(os.fspath(src))
        assert [r.source_dir for r in removed.products] == ["alpha-1", "gamma-3"]
        assert not source_inventory.source_facts_match(removed, report)
        # product.json 内容变化 → 仅对应商品记录变化。
        _write_product_json(
            src / "alpha-1" / "product.json",
            {"schema_version": "1", "product_key": "alpha-1", "extra": 1},
        )
        changed = source_inventory.rescan_source_tree(os.fspath(src))
        assert not source_inventory.source_facts_match(changed, report)
        by_dir = {r.source_dir: r for r in changed.products}
        report_by_dir = {r.source_dir: r for r in report.products}
        assert by_dir["alpha-1"].to_canonical_bytes() != report_by_dir["alpha-1"].to_canonical_bytes()
        assert "gamma-3" in by_dir and "beta-2" not in by_dir

    def test_rescan_detects_media_hash_and_size_changes(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"a.jpg": b"same-len", "b.bin": b"12345"})
        report = _report(src, tmp_path / "target")
        _write_bytes(src / "p1" / "media" / "a.jpg", b"SAME-LEN")
        _write_bytes(src / "p1" / "media" / "b.bin", b"123456")
        after = source_inventory.rescan_source_tree(os.fspath(src))
        assert not source_inventory.source_facts_match(after, report)
        snapshot = after.products[0].snapshot
        assert snapshot is not None
        entries = {e.relative_path: e for e in snapshot.media_entries}
        assert entries["media/a.jpg"].sha256 == _sha256(b"SAME-LEN")
        assert entries["media/b.bin"].size == 6

    def test_rescan_reuses_root_and_entry_safety_rules(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        _add_product(src, "good-1", media={"x.jpg": b"ok"})
        pdir = _add_product(src, "evil-1", media={"s.jpg": b"s"})
        (pdir / "media" / "link.jpg").symlink_to(pdir / "product.json")
        _write_bytes(src / "stray.txt", b"stray")
        outside = tmp_path / "outside"
        outside.mkdir()
        (src / "linked").symlink_to(outside, target_is_directory=True)
        report = _report(src, target)
        facts = source_inventory.rescan_source_tree(os.fspath(src))
        assert facts.root_issues == report.root_issues
        assert facts.products == report.products
        assert {r.source_dir: r.status for r in facts.products} == {
            "good-1": ProductMigrationStatus.READY,
            "evil-1": ProductMigrationStatus.BLOCKED,
        }

    def test_rescan_root_rejections(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree(os.fspath(tmp_path / "no-such"))
        _assert_root_reject(excinfo.value, reason="source_missing")
        (tmp_path / "src-link").symlink_to(src, target_is_directory=True)
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree(os.fspath(tmp_path / "src-link"))
        _assert_root_reject(excinfo.value, reason="source_symlink")
        src_file = tmp_path / "plain.txt"
        _write_bytes(src_file, b"x")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree(os.fspath(src_file))
        _assert_root_reject(excinfo.value, reason="source_not_directory")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree("relative/products")
        _assert_root_reject(excinfo.value, reason="not_absolute")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree(123)  # type: ignore[arg-type]
        _assert_root_reject(excinfo.value, reason="invalid_type")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree("\x00/products")
        _assert_root_reject(excinfo.value, reason="control_characters")
        # 祖先 symlink 拒绝且不回显路径。
        real = tmp_path / "real"
        real.mkdir()
        (real / "products").mkdir()
        base = tmp_path / "base"
        base.mkdir()
        (base / "link").symlink_to(real, target_is_directory=True)
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree(os.fspath(base / "link" / "products"))
        _assert_root_reject(excinfo.value, reason="source_symlink")
        assert os.fspath(real) not in json.dumps(_public(excinfo.value))

    def test_rescan_empty_source_and_repeat_determinism(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"x.jpg": b"x"})
        first = source_inventory.rescan_source_tree(os.fspath(src))
        second = source_inventory.rescan_source_tree(os.fspath(src))
        assert first.to_canonical_bytes() == second.to_canonical_bytes()
        assert first.products[0].to_canonical_bytes() == second.products[0].to_canonical_bytes()
        empty = _make_products_root(tmp_path, "empty-products")
        empty_facts = source_inventory.rescan_source_tree(os.fspath(empty))
        assert empty_facts.products == ()
        assert empty_facts.root_issues == ()

    def test_rescan_facts_bytes_shape_excludes_target_and_mode(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        report = _report(src, tmp_path / "target")
        payload = json.loads(source_inventory.report_source_facts_bytes(report).decode("ascii"))
        assert set(payload) == {
            "schema_version",
            "source_products_root",
            "root_issues",
            "products",
        }
        assert "target_data_root" not in payload
        assert "mode" not in payload
        facts_payload = json.loads(
            source_inventory.rescan_source_tree(os.fspath(src)).to_canonical_bytes().decode("ascii")
        )
        assert facts_payload == payload

    def test_rescan_platform_capability_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(source_inventory, "_platform_capability_gaps", lambda: ["O_NOFOLLOW"])
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_inventory.rescan_source_tree(os.fspath(src))
        public = _public(excinfo.value)
        assert public["details"]["reason"] == "platform_capability_missing"
        assert public["code"] == ErrorCode.INVALID_ARGUMENT.value


# ── S2-04C1：payload 读取正常路径 ──────────────────────────────────────


class TestPayloadReadBasics:
    def test_read_no_media_payload(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "socks-01")
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "socks-01")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert payload.product_key == "socks-01"
        raw = (src / "socks-01" / "product.json").read_bytes()
        assert payload.product_json == raw
        assert payload.media == ()
        assert payload.product_json_sha256 == _sha256(raw)
        assert payload.source_sha256 == snapshot.source_sha256

    def test_read_nested_media_payload_matches_disk(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        media = {
            "z-last.jpg": b"zzz-content",
            "a-first.png": b"aaa",
            "sub/deep/x.bin": b"deep-binary",
            "sub/top.y": b"top",
        }
        pdir = _add_product(src, "buzo-9", media=media)
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "buzo-9")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert [f.relative_path for f in payload.media] == sorted("media/" + k for k in media)
        for entry in payload.media:
            rel = entry.relative_path[len("media/") :]
            disk = (pdir / "media" / rel).read_bytes()
            assert entry.content == disk
            assert entry.sha256 == _sha256(disk)
            assert entry.size == len(disk)
        assert payload.source_sha256 == snapshot.source_sha256
        assert payload.product_json == (pdir / "product.json").read_bytes()

    def test_repeat_read_deterministic_and_source_untouched(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"m.bin": b"abc", "d/e.bin": b"de"})
        before = _tree_fingerprint(src)
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        first = source_payload.read_product_payload(os.fspath(src), snapshot)
        second = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert first == second
        assert first.to_canonical_bytes() == second.to_canonical_bytes()
        assert _tree_fingerprint(src) == before  # 源树零写入

    def test_public_json_and_repr_exclude_media_body(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        secret_media = b"TOP-SECRET-MEDIA-BODY"
        pdir = _add_product(src, "p1", media={"hidden.bin": secret_media})
        _write_product_json(
            pdir / "product.json",
            {"schema_version": "1", "product_key": "p1", "marker": "secret-inside-product-json"},
        )
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        public = json.dumps(payload.to_jsonable())
        assert "TOP-SECRET-MEDIA-BODY" not in public
        assert "secret-inside-product-json" not in public
        assert "TOP-SECRET-MEDIA-BODY" not in payload.to_canonical_bytes().decode("ascii")
        assert "TOP-SECRET-MEDIA-BODY" not in repr(payload)
        assert "TOP-SECRET-MEDIA-BODY" not in repr(payload.media[0])
        assert "TOP-SECRET-MEDIA-BODY" not in str(payload)
        assert payload.media[0].sha256 == _sha256(secret_media)
        assert payload.media[0].size == len(secret_media)

    def test_payload_immutable_against_caller_containers(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"m.jpg": b"m"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert isinstance(payload.media, tuple)
        with pytest.raises(AttributeError):
            payload.media = ()  # type: ignore[misc]
        with pytest.raises(AttributeError):
            payload.product_json = b"other"  # type: ignore[misc]
        with pytest.raises(AttributeError):
            payload.media[0].content = b"other"  # type: ignore[misc]
        with pytest.raises(TypeError):
            source_payload.MediaFilePayload(  # type: ignore[call-arg]
                relative_path="media/x.bin", content=bytearray(b"mutable")
            )

    def test_payload_dto_constructor_validations(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        good_file = source_payload.MediaFilePayload(relative_path="media/a.bin", content=b"a")
        bad_file = source_payload.MediaFilePayload(relative_path="media/z.bin", content=b"z")
        rebuilt = source_payload.SourceProductPayload(
            product_key="p1", product_json=payload.product_json, media=[good_file, bad_file]
        )
        assert isinstance(rebuilt.media, tuple)  # list 入参 → 转换为不可变 tuple
        with pytest.raises(InvalidArgumentError):
            source_payload.SourceProductPayload(
                product_key="p1", product_json=payload.product_json, media=[bad_file, good_file]
            )
        with pytest.raises(InvalidArgumentError):
            source_payload.MediaFilePayload(relative_path="other/x.bin", content=b"x")
        with pytest.raises(InvalidArgumentError):
            source_payload.SourceProductPayload(
                product_key="not a safe key", product_json=payload.product_json, media=()
            )

    def test_env_independent_read_and_rescan(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for var in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT"):
            monkeypatch.delenv(var, raising=False)
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"m.jpg": b"m"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert payload.media[0].content == b"m"
        facts = source_inventory.rescan_source_tree(os.fspath(src))
        assert source_inventory.source_facts_match(facts, _report(src, tmp_path / "target"))

    def test_read_platform_capability_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        monkeypatch.setattr(source_inventory, "_platform_capability_gaps", lambda: ["dir_fd"])
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        public = _public(excinfo.value)
        assert public["details"]["reason"] == "platform_capability_missing"

    def test_payload_never_leaks_root_level_reasons(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        secret_path = tmp_path / "secret-source"
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_payload.read_product_payload(os.fspath(secret_path), snapshot)
        rendered = json.dumps(_public(excinfo.value))
        assert "secret-source" not in rendered

    def test_read_root_level_rejections(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_payload.read_product_payload(os.fspath(tmp_path / "gone"), snapshot)
        _assert_root_reject(excinfo.value, reason="source_missing")
        (tmp_path / "link").symlink_to(src, target_is_directory=True)
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_payload.read_product_payload(os.fspath(tmp_path / "link"), snapshot)
        _assert_root_reject(excinfo.value, reason="source_symlink")
        with pytest.raises(InvalidArgumentError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), "not-a-snapshot")  # type: ignore[arg-type]
        public = _public(excinfo.value)
        assert public["details"] == {"field": "expected", "reason": "invalid_type"}

    def test_read_product_entry_drift(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1", media={"m.jpg": b"m"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        # 商品目录消失 → product_missing。
        away = tmp_path / "p1.away"
        pdir.rename(away)
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="product", reason="product_missing")
        # 条目被替换为普通文件 → product_not_ready。
        shutil.rmtree(away)
        _write_bytes(src / "p1", b"plain file now")
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="product", reason="product_not_ready")
        # 商品目录内 media 被替换为 symlink → 当前商品不再 READY。
        os.unlink(src / "p1")
        pdir = _add_product(src, "p1", media={"m.jpg": b"m"})
        (pdir / "media").unlink() if (pdir / "media").is_symlink() else (pdir / "media").rename(
            tmp_path / "media.away"
        )
        (pdir / "media").symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="product", reason="product_not_ready")

    def test_read_never_touches_target_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path, "src-products")
        pdir = _add_product(src, "p1", media={"m.bin": b"m"})
        target = tmp_path / "old-target"
        target.mkdir()  # S2-04A 只接受空目标 → 先建空目标出报告。
        snapshot = _ready_snapshot(_report(src, target), "p1")
        _write_bytes(target / "keep.txt", b"keep")  # 报告后再放哨兵。
        recorder = _InodeRecorder(monkeypatch)
        result = _run_with_watchdog(
            lambda: source_payload.read_product_payload(os.fspath(src), snapshot)
        )
        assert isinstance(result, source_payload.SourceProductPayload)
        assert _subtree_inodes(target).isdisjoint(recorder.opened)
        assert not _subtree_inodes(pdir).isdisjoint(recorder.opened)  # 探针非空转
        assert (target / "keep.txt").read_bytes() == b"keep"

    def test_read_survives_unrelated_tree_drift(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "keep-1", media={"k.bin": b"k"})
        _add_product(src, "other-2", media={"o.bin": b"o"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "keep-1")
        _add_product(src, "new-3")
        (src / "other-2" / "media" / "o.bin").unlink()
        _write_bytes(src / "stray.bin", b"stray")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert payload.product_key == "keep-1"
        assert payload.media[0].content == b"k"


# ── S2-04C1：payload 读取漂移 fail-closed ──────────────────────────────


class TestPayloadDriftFailures:
    def test_product_json_changed(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1", media={"m.jpg": b"m"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        _write_product_json(
            pdir / "product.json",
            {"schema_version": "1", "product_key": "p1", "changed": True},
        )
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="product_json", reason="product_json_changed")

    def test_product_json_no_longer_parses(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1")
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        _write_bytes(pdir / "product.json", b"{bad json")
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="product", reason="product_not_ready")

    def test_media_content_and_size_changed(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1", media={"same.bin": b"same-len", "big.bin": b"12345"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        _write_bytes(pdir / "media" / "same.bin", b"SAME-LEN")  # hash 变、size 不变
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="media", reason="media_entry_changed")
        _write_bytes(pdir / "media" / "same.bin", b"same-len")
        _write_bytes(pdir / "media" / "big.bin", b"123456")  # size 变
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="media", reason="media_entry_changed")

    def test_media_entry_added_and_removed(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1", media={"a.bin": b"a"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        _write_bytes(pdir / "media" / "late.bin", b"late")
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="media", reason="media_entry_added")
        (pdir / "media" / "late.bin").unlink()
        (pdir / "media" / "a.bin").unlink()
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="media", reason="media_entry_removed")

    def test_nested_media_drift_and_determinism(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1", media={"sub/a.bin": b"a", "sub/deep/b.bin": b"bb"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        _write_bytes(pdir / "media" / "sub" / "deep" / "b.bin", b"CHANGED!")
        for _ in range(2):  # 相同漂移两次 → 相同稳定错误。
            with pytest.raises(InvalidStateError) as excinfo:
                source_payload.read_product_payload(os.fspath(src), snapshot)
            _assert_drift(excinfo.value, field="media", reason="media_entry_changed")
            rendered = json.dumps(_public(excinfo.value))
            assert "p1" not in rendered
            assert "b.bin" not in rendered
            assert "CHANGED" not in rendered

    def test_media_dir_and_file_type_drift(self, tmp_path: Path) -> None:
        # 场景 1：media 目录被替换为指向外部的 symlink → product_not_ready。
        src1 = _make_products_root(tmp_path, "s1")
        p1 = _add_product(src1, "p1", media={"m.bin": b"m"})
        snapshot1 = _ready_snapshot(_report(src1, tmp_path / "target"), "p1")
        real_media = tmp_path / "real-media"
        (p1 / "media").rename(real_media)
        (p1 / "media").symlink_to(real_media, target_is_directory=True)
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src1), snapshot1)
        _assert_drift(excinfo.value, field="product", reason="product_not_ready")
        # 场景 2：媒体普通文件被替换为 FIFO → 不阻塞、product_not_ready。
        if hasattr(os, "mkfifo"):
            src2 = _make_products_root(tmp_path, "s2")
            p2 = _add_product(src2, "p1", media={"m.bin": b"m"})
            snapshot2 = _ready_snapshot(_report(src2, tmp_path / "target"), "p1")
            os.unlink(p2 / "media" / "m.bin")
            os.mkfifo(p2 / "media" / "m.bin")
            try:
                with pytest.raises(InvalidStateError) as excinfo:
                    _run_with_watchdog(
                        lambda: source_payload.read_product_payload(os.fspath(src2), snapshot2)
                    )
                _assert_drift(excinfo.value, field="product", reason="product_not_ready")
            finally:
                os.unlink(p2 / "media" / "m.bin")
        # 场景 3：product.json 被替换为 symlink → product_not_ready。
        src3 = _make_products_root(tmp_path, "s3")
        p3 = _add_product(src3, "p1")
        snapshot3 = _ready_snapshot(_report(src3, tmp_path / "target"), "p1")
        outside = tmp_path / "outside-pj.json"
        _write_bytes(outside, b'{"product_key": "p1"}')
        os.unlink(p3 / "product.json")
        (p3 / "product.json").symlink_to(outside)
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src3), snapshot3)
        _assert_drift(excinfo.value, field="product", reason="product_not_ready")
        # 场景 4：媒体普通文件被替换为目录 → 条目漂移（removed）。
        src4 = _make_products_root(tmp_path, "s4")
        p4 = _add_product(src4, "p1", media={"m.bin": b"m"})
        snapshot4 = _ready_snapshot(_report(src4, tmp_path / "target"), "p1")
        os.unlink(p4 / "media" / "m.bin")
        (p4 / "media" / "m.bin").mkdir()
        _write_bytes(p4 / "media" / "m.bin" / "inner.bin", b"inner")
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src4), snapshot4)
        _assert_drift(excinfo.value, field="media", reason="media_entry_removed")

    def test_drift_error_never_leaks_paths_or_content(self, tmp_path: Path) -> None:
        secret_dir = tmp_path / "very-secret-products"
        secret_dir.mkdir()
        pdir = _add_product(secret_dir, "p-secret-1", media={"leak.jpg": b"LEAK-MEDIA-BODY"})
        snapshot = _ready_snapshot(_report(secret_dir, tmp_path / "target"), "p-secret-1")
        _write_product_json(
            pdir / "product.json",
            {"schema_version": "1", "product_key": "p-secret-1", "sneaky": "SNEAKY-PAYLOAD"},
        )
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(secret_dir), snapshot)
        rendered = json.dumps(_public(excinfo.value))
        for marker in (
            "very-secret-products",
            "p-secret-1",
            "leak.jpg",
            "LEAK-MEDIA-BODY",
            "SNEAKY-PAYLOAD",
        ):
            assert marker not in rendered
        assert repr(excinfo.value) == (
            "InvalidStateError(message='source product no longer matches recorded snapshot')"
        )


# ── S2-04C1：读取窗口竞态（确定性 TOCTOU；特殊文件不得阻塞） ──────────


class TestPayloadRaceSwaps:
    def test_media_file_swapped_to_fifo_does_not_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not hasattr(os, "mkfifo"):
            pytest.skip("平台不支持 mkfifo")
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"x.jpg": b"img"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        media_inode = os.stat(os.fspath(src / "p1" / "media")).st_ino
        # 第 2 次打开 = payload 读取窗口（第 1 次是读取前复核的哈希读取）。
        _swap_on_open(
            monkeypatch,
            dir_inode=media_inode,
            name="x.jpg",
            directory=False,
            swap_fn=lambda fd, n: _swap_name_to_fifo(fd, n),
            want_call=2,
        )
        with pytest.raises(InvalidStateError) as excinfo:
            _run_with_watchdog(
                lambda: source_payload.read_product_payload(os.fspath(src), snapshot)
            )
        _assert_drift(excinfo.value, field="media", reason="media_entry_changed")

    def test_media_file_rewritten_at_read_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"x.jpg": b"original"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        media_inode = os.stat(os.fspath(src / "p1" / "media")).st_ino
        # 读取窗口（第 2 次打开）原地改写内容 → 逐文件 size+sha 核对失败。
        _swap_on_open(
            monkeypatch,
            dir_inode=media_inode,
            name="x.jpg",
            directory=False,
            swap_fn=lambda fd, n: _rewrite_entry_in_place(fd, n, b"REWRITTEN"),
            want_call=2,
        )
        with pytest.raises(InvalidStateError) as excinfo:
            _run_with_watchdog(
                lambda: source_payload.read_product_payload(os.fspath(src), snapshot)
            )
        _assert_drift(excinfo.value, field="media", reason="media_entry_changed")

    def test_product_json_rewritten_at_read_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"m.bin": b"m"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        product_inode = os.stat(os.fspath(src / "p1")).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=product_inode,
            name="product.json",
            directory=False,
            swap_fn=lambda fd, n: _rewrite_entry_in_place(
                fd, n, b'{"product_key": "p1", "tampered": true}'
            ),
            want_call=2,  # 第 1 次=读取前复核；第 2 次=payload 读取阶段
        )
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="product_json", reason="product_json_changed")

    def test_media_entry_added_during_read_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"a.bin": b"a"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        media_inode = os.stat(os.fspath(src / "p1" / "media")).st_ino
        # 第 2 次 media 目录枚举 = 读取后复核（第 1 次=读取前复核）→ 新增条目。
        _add_entry_on_list(
            monkeypatch,
            dir_inode=media_inode,
            name="late.bin",
            content=b"late",
            want_call=2,
        )
        with pytest.raises(InvalidStateError) as excinfo:
            source_payload.read_product_payload(os.fspath(src), snapshot)
        _assert_drift(excinfo.value, field="media", reason="media_entry_added")

class TestReadResourceOwnership:
    """读取窗口内最终条目被换成目录：必须恰好关闭带出的 dir fd（不泄漏、不
    double-close），且以稳定漂移错误 fail-closed。"""

    @pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="平台无 /dev/fd 可计数")
    def test_product_json_swapped_to_dir_read_window_no_fd_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"m.bin": b"m"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert payload.product_key == "p1"
        steady = _proc_fd_count()
        real_open = source_inventory._open_child_anchored
        for _ in range(3):
            pdir = src / "p1"
            shutil.rmtree(pdir)
            _add_product(src, "p1", media={"m.bin": b"m"})  # 与快照字节一致
            product_inode = os.stat(os.fspath(pdir)).st_ino
            state: dict[str, object] = {"calls": 0}

            def wrapper(dir_fd: int, name: str, **kwargs: object) -> int:
                matched = (
                    os.fstat(dir_fd).st_ino == product_inode
                    and name == "product.json"
                    and not bool(kwargs.get("directory"))
                )
                if matched:
                    state["calls"] = int(state["calls"]) + 1  # type: ignore[assignment]
                    if int(state["calls"]) == 2:
                        _swap_name_to_dir(dir_fd, name)
                return real_open(dir_fd, name, **kwargs)

            monkeypatch.setattr(source_inventory, "_open_child_anchored", wrapper)
            with pytest.raises(InvalidStateError) as excinfo:
                source_payload.read_product_payload(os.fspath(src), snapshot)
            _assert_drift(excinfo.value, field="product_json", reason="product_json_changed")
            assert _proc_fd_count() == steady  # 无泄漏

    @pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="平台无 /dev/fd 可计数")
    def test_media_file_swapped_to_dir_read_window_no_fd_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"x.jpg": b"img"})
        snapshot = _ready_snapshot(_report(src, tmp_path / "target"), "p1")
        payload = source_payload.read_product_payload(os.fspath(src), snapshot)
        assert payload.media[0].content == b"img"
        steady = _proc_fd_count()
        real_open = source_inventory._open_child_anchored
        for _ in range(3):
            pdir = src / "p1"
            shutil.rmtree(pdir)
            _add_product(src, "p1", media={"x.jpg": b"img"})
            media_inode = os.stat(os.fspath(pdir / "media")).st_ino
            state: dict[str, object] = {"calls": 0}

            def wrapper(dir_fd: int, name: str, **kwargs: object) -> int:
                matched = (
                    os.fstat(dir_fd).st_ino == media_inode
                    and name == "x.jpg"
                    and not bool(kwargs.get("directory"))
                )
                if matched:
                    state["calls"] = int(state["calls"]) + 1  # type: ignore[assignment]
                    if int(state["calls"]) == 2:
                        _swap_name_to_dir(dir_fd, name)
                return real_open(dir_fd, name, **kwargs)

            monkeypatch.setattr(source_inventory, "_open_child_anchored", wrapper)
            with pytest.raises(InvalidStateError) as excinfo:
                source_payload.read_product_payload(os.fspath(src), snapshot)
            _assert_drift(excinfo.value, field="media", reason="media_entry_changed")
            assert _proc_fd_count() == steady  # 无泄漏
