"""S2-04A product_v1 只读源清单集成测试（先写后实现；只用 tmp_path 合成源/目标）。

覆盖：

- 根级校验 fail-closed：源缺失/非目录/符号链接、目标符号链接/非目录/非空、
  两根 realpath 相同/互相嵌套一律立即抛 ``InvalidArgumentError``（稳定 reason，
  不回显路径值）；目标不存在或为已存在空目录合法，但**本任务绝不创建目标**。
- 源根只把**直接子目录**当作商品候选；顶层符号链接/普通文件/不可安全命名条目
  收集为 root issue；逐商品错误不中断其他商品盘点。
- 每个商品目录：必须含普通文件 ``product.json``；可选 ``media/`` 必须为真实目录；
  任何层级符号链接、FIFO/socket/device、不安全相对路径、无法稳定读取都使该商品
  ``blocked``，不跟随链接；媒体不转换、不写目标。
- 旧 key 逻辑：product.json 顶层 ``product_key`` 与目录名精确核对；不安全 legacy
  key 以 ``unsafe_legacy_key`` 阻断，不 trim/slugify/改名。
- 坏 UTF-8/坏 JSON/重复键/非 object/缺 product_key/类型错/不一致/缺 product.json/
  坏媒体入口 → 固定 issue code；一个商品可收集多个独立问题（去重后排序）。
- 盘点确定性/幂等：同一输入两次盘点 canonical JSON 字节完全一致；源树内容、
  mtime、权限在盘点前后不变；目标根零写入。
- 公开 issue 与错误不回显路径/JSON 正文/异常 repr/文件内容。

不读取正式 workspace/state/secrets/媒体/日志；不设置/读取数据根环境变量。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from commerce_ops.application.contracts import ErrorCode, InvalidArgumentError
from commerce_ops.application.migration.product_v1 import (
    MigrationIssueCode,
    MigrationReport,
    MigrationRequest,
    MigrationRunMode,
    ProductMigrationReport,
    ProductMigrationStatus,
    run_inventory,
)
import commerce_ops.application.migration.product_v1.source_inventory as source_inventory
_REQUIRE_NON_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root 不受文件权限门禁限制",
)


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
    """写入一个常规可盘点商品目录；product_key 缺省等于 dirname；media 键为
    相对 ``media/`` 的路径（无 ``media/`` 前缀）。"""
    pdir = src / dirname
    pdir.mkdir()
    body: dict[str, object] = {"schema_version": "1"}
    if product_key is not None:
        body["product_key"] = product_key
    elif "product_key" not in body:
        body["product_key"] = dirname
    _write_product_json(pdir / "product.json", body)
    for rel, data in (media or {}).items():
        _write_bytes(pdir / "media" / rel, data)
    return pdir


def _request(src: Path, target: Path) -> MigrationRequest:
    return MigrationRequest(source_products_root=os.fspath(src), target_data_root=os.fspath(target))


def _tree_fingerprint(root: Path) -> tuple[tuple[str, int, str, int, int], ...]:
    """递归快照：相对路径、size、sha256、mode、mtime_ns（不跟随符号链接）。"""
    rows: list[tuple[str, int, str, int, int]] = []
    for base, _dirs, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = os.path.join(base, name)
            st = os.lstat(path)
            with open(path, "rb") as handle:
                digest = _sha256(handle.read())
            rel = os.path.relpath(path, root)
            rows.append((rel, st.st_size, digest, stat.S_IMODE(st.st_mode), st.st_mtime_ns))
    return tuple(sorted(rows))


def _issues_of(report: MigrationReport, source_dir: str) -> list[dict[str, object]]:
    for record in report.products:
        if record.source_dir == source_dir:
            return [issue.to_jsonable() for issue in record.issues]
    raise AssertionError(f"no record for {source_dir!r}")


def _codes(report: MigrationReport, source_dir: str) -> list[str]:
    return [str(issue["code"]) for issue in _issues_of(report, source_dir)]


def _record(report: MigrationReport, source_dir: str) -> ProductMigrationReport:
    for record in report.products:
        if record.source_dir == source_dir:
            return record
    raise AssertionError(f"no record for {source_dir!r}")


# ── 根级校验（fail-closed；不回显路径） ────────────────────────────────


class TestRootValidation:
    def _run_raises(self, src: Path, target: Path, *, reason: str) -> None:
        request = _request(src, target)
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(request)
        public = excinfo.value.to_public()
        assert public["code"] == ErrorCode.INVALID_ARGUMENT.value
        assert public["details"]["reason"] == reason
        assert public["details"]["field"] in {"source_products_root", "target_data_root"}

    def test_source_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "no-such-products"
        self._run_raises(missing, tmp_path / "target", reason="source_missing")

    def test_source_is_file(self, tmp_path: Path) -> None:
        source_file = tmp_path / "products.txt"
        _write_bytes(source_file, b"x")
        self._run_raises(source_file, tmp_path / "target", reason="source_not_directory")

    def test_source_is_symlink(self, tmp_path: Path) -> None:
        real = _make_products_root(tmp_path, "real-products")
        link = tmp_path / "products-link"
        link.symlink_to(real, target_is_directory=True)
        self._run_raises(link, tmp_path / "target", reason="source_symlink")

    def test_target_is_symlink(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        real_target = tmp_path / "real-target"
        real_target.mkdir()
        link = tmp_path / "target-link"
        link.symlink_to(real_target, target_is_directory=True)
        self._run_raises(src, link, reason="target_symlink")

    def test_target_is_file(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target_file = tmp_path / "target-file"
        _write_bytes(target_file, b"x")
        self._run_raises(src, target_file, reason="target_not_directory")

    def test_target_not_empty(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        _write_bytes(target / "stale.bin", b"x")
        self._run_raises(src, target, reason="target_not_empty")

    def test_roots_identical(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        self._run_raises(src, src, reason="roots_identical")

    def test_roots_nested(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target_inside = src / "nested-target"
        self._run_raises(src, target_inside, reason="roots_nested")
        # 反向嵌套（target 是 source 祖先；source 尚不存在也先拒绝嵌套）。
        outer = tmp_path / "outer"
        self._run_raises(outer / "products", outer, reason="roots_nested")

    def test_root_error_never_echoes_paths(self, tmp_path: Path) -> None:
        secret = tmp_path / "very-secret-marker"
        _write_bytes(secret, b"x")
        target = tmp_path / "secret-target"
        target.mkdir()
        _write_bytes(target / "keep.bin", b"x")
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(secret, target))
        payload = json.dumps(excinfo.value.to_public())
        assert "very-secret-marker" not in payload
        assert "secret-target" not in payload


# ── 常规盘点（ready / blocked / 排序 / 快照） ──────────────────────────


class TestInventoryBasics:
    def test_single_ready_product_with_media(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        media_bytes = {
            "z-last.jpg": b"zzz",
            "a-first.png": b"aaa",
            "nested/x.bin": b"xyz",
        }
        _add_product(src, "buzo-001", media=media_bytes)
        report = run_inventory(_request(src, target))
        assert report.mode is MigrationRunMode.DRY_RUN
        assert report.root_issues == ()
        assert len(report.products) == 1
        record = _record(report, "buzo-001")
        assert record.status is ProductMigrationStatus.READY
        assert record.product_key == "buzo-001"
        assert record.issues == ()
        assert record.snapshot is not None
        # product.json 原始字节原样保留（不被重序列化/规范化）。
        raw_pj = (src / "buzo-001" / "product.json").read_bytes()
        assert record.snapshot.product_json == raw_pj
        # 媒体条目按相对路径升序，sha/size 与实际内容一致，且严格位于 media/ 内。
        entries = [(e.relative_path, e.sha256, e.size) for e in record.snapshot.media_entries]
        expected = sorted(
            ("media/" + rel, _sha256(data), len(data)) for rel, data in media_bytes.items()
        )
        assert entries == expected
        for rel, data in media_bytes.items():
            assert (src / "buzo-001" / "media" / rel).read_bytes() == data
        # 目标不存在且未被创建。
        assert not target.exists()

    def test_target_empty_existing_dir_is_allowed_and_untouched(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        _add_product(src, "socks-001")
        report = run_inventory(_request(src, target))
        assert len(report.products) == 1
        assert sorted(os.listdir(target)) == []

    def test_products_sorted_by_source_dir(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        for name in ("zeta-9", "alpha-1", "mike-5"):
            _add_product(src, name)
        report = run_inventory(_request(src, tmp_path / "target"))
        assert [r.source_dir for r in report.products] == ["alpha-1", "mike-5", "zeta-9"]

    def test_blocked_product_does_not_stop_others(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "good-1")
        pdir = src / "broken-1"
        pdir.mkdir()  # 缺 product.json
        _add_product(src, "good-2")
        report = run_inventory(_request(src, tmp_path / "target"))
        names = [r.source_dir for r in report.products]
        assert names == ["broken-1", "good-1", "good-2"]
        assert _codes(report, "broken-1") == ["product_json_missing"]
        assert _codes(report, "good-1") == []
        assert _codes(report, "good-2") == []

    def test_empty_source_root_yields_empty_report(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        report = run_inventory(_request(src, tmp_path / "target"))
        assert report.products == ()
        assert report.root_issues == ()
        assert report.schema_version == 1

    def test_single_issue_codes_per_product_json_failure(self, tmp_path: Path) -> None:
        cases: list[tuple[bytes, str]] = [
            (b"\xff\xfe", "product_json_invalid_utf8"),
            (b"", "product_json_invalid_syntax"),
            (b"{oops", "product_json_invalid_syntax"),
            (b'{"product_key": "a", "product_key": "b"}', "product_json_duplicate_key"),
            (b'{"product_key": "a", "v": NaN}', "product_json_non_finite_number"),
            (b"[1, 2]", "product_json_not_object"),
            (b'{"schema": 1}', "product_key_missing"),
            (b'{"product_key": 5}', "product_key_invalid_type"),
        ]
        for index, (raw, expected_code) in enumerate(cases):
            src = _make_products_root(tmp_path, f"products-{index}")
            dirname = "target-dir"
            pdir = src / dirname
            pdir.mkdir()
            _write_bytes(pdir / "product.json", raw)
            report = run_inventory(_request(src, tmp_path / f"target-{index}"))
            codes = _codes(report, dirname)
            assert expected_code in codes, (index, raw, codes)
            record = _record(report, dirname)
            assert record.status is ProductMigrationStatus.BLOCKED
            assert record.snapshot is None

    def test_unsafe_legacy_key_blocks_without_renaming(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        # 空格 key：product_key 与目录名一致 → 只报 unsafe_legacy_key（不 trim/改名）。
        _add_product(src, "cafe loco", product_key="cafe loco")
        # 非 ASCII key
        _add_product(src, "café", product_key="café")
        report = run_inventory(_request(src, tmp_path / "target"))
        for dirname in ("cafe loco", "café"):
            assert _codes(report, dirname) == ["unsafe_legacy_key"], dirname
            record = _record(report, dirname)
            assert record.status is ProductMigrationStatus.BLOCKED
            assert record.snapshot is None

    def test_overlong_legacy_key_blocks(self, tmp_path: Path) -> None:
        # 超长 key：目录名最长 255 字节（APFS），超长只可能出现在 product.json 值中
        # （与目录名不一致 → 同时收集 mismatch 与 unsafe_legacy_key 两个独立问题）。
        src = _make_products_root(tmp_path)
        long_key = "x" * 256
        pdir = src / "short-dir"
        pdir.mkdir()
        _write_product_json(pdir / "product.json", {"product_key": long_key})
        report = run_inventory(_request(src, tmp_path / "target"))
        assert _codes(report, "short-dir") == ["product_key_mismatch", "unsafe_legacy_key"]
        record = _record(report, "short-dir")
        assert record.product_key == long_key
        assert record.status is ProductMigrationStatus.BLOCKED
        assert record.snapshot is None

    def test_product_key_mismatch_with_dirname(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = src / "dir-name-001"
        pdir.mkdir()
        _write_product_json(pdir / "product.json", {"product_key": "other-name-001"})
        report = run_inventory(_request(src, tmp_path / "target"))
        assert _codes(report, "dir-name-001") == ["product_key_mismatch"]
        record = _record(report, "dir-name-001")
        assert record.product_key == "other-name-001"
        assert record.status is ProductMigrationStatus.BLOCKED

    def test_multiple_independent_issues_collected_and_deduped(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        dirname = "multi"
        pdir = src / dirname
        pdir.mkdir()
        _write_bytes(pdir / "product.json", b"{bad json")
        media = pdir / "media"
        media.mkdir()
        for name in ("a.jpg", "b.jpg"):
            (media / name).symlink_to(pdir / "product.json")
        report = run_inventory(_request(src, tmp_path / "target"))
        codes = _codes(report, dirname)
        # 坏 JSON 与两个同类的媒体符号链接：独立问题全收集，同 code 去重。
        assert sorted(codes) == ["media_entry_symlink", "product_json_invalid_syntax"]
        issues = _issues_of(report, dirname)
        assert len(issues) == 2


# ── media 子树的坏入口 ──────────────────────────────────────────────────


class TestMediaProblems:
    def test_missing_media_is_fine(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "no-media-1")
        report = run_inventory(_request(src, tmp_path / "target"))
        record = _record(report, "no-media-1")
        assert record.status is ProductMigrationStatus.READY
        assert record.snapshot is not None
        assert record.snapshot.media_entries == ()

    def test_media_not_a_directory_blocks(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "bad-media-1")
        _write_bytes(pdir / "media", b"i am a file")
        report = run_inventory(_request(src, tmp_path / "target"))
        assert _codes(report, "bad-media-1") == ["media_invalid_entry"]

    def test_media_dir_is_symlink_blocks(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "bad-media-2")
        outside = tmp_path / "outside-media"
        outside.mkdir()
        _write_bytes(outside / "x.jpg", b"x")
        (pdir / "media").symlink_to(outside, target_is_directory=True)
        report = run_inventory(_request(src, tmp_path / "target"))
        assert _codes(report, "bad-media-2") == ["media_invalid_entry"]

    def test_symlink_inside_media_blocks_and_is_not_followed(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "sym-media-1")
        media = pdir / "media"
        media.mkdir()
        _write_bytes(pdir / "secret.txt", b"secret-content")
        (media / "evil.jpg").symlink_to(pdir / "secret.txt")
        _write_bytes(media / "ok.jpg", b"ok")
        report = run_inventory(_request(src, tmp_path / "target"))
        codes = _codes(report, "sym-media-1")
        assert codes == ["media_entry_symlink"]
        record = _record(report, "sym-media-1")
        assert record.status is ProductMigrationStatus.BLOCKED
        assert record.snapshot is None

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="平台不支持 mkfifo")
    def test_special_file_inside_media_blocks(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "fifo-media-1")
        media = pdir / "media"
        media.mkdir()
        os.mkfifo(os.fspath(media / "pipe.bin"))
        report = run_inventory(_request(src, tmp_path / "target"))
        assert _codes(report, "fifo-media-1") == ["media_entry_special"]

    def test_unsafe_media_name_blocks(self, tmp_path: Path) -> None:
        # 注：APFS 不允许非 UTF-8 文件名字节，故以「控制字符文件名」作为不安全名称
        # 的代表（同属不安全相对路径；非 UTF-8 名称在允许的平台走同一 issue code）。
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "bad-name-media-1")
        media = pdir / "media"
        media.mkdir()
        _write_bytes(media / "bad\nname.jpg", b"x")
        report = run_inventory(_request(src, tmp_path / "target"))
        codes = _codes(report, "bad-name-media-1")
        assert codes == ["media_entry_unsafe_name"]
        record = _record(report, "bad-name-media-1")
        assert record.status is ProductMigrationStatus.BLOCKED

    def test_control_char_product_dir_name_is_root_issue(self, tmp_path: Path) -> None:
        # 同上：顶层目录名含控制字符 → 不可安全命名条目 → root issue（不泄露名称）。
        src = tmp_path / "products"
        src.mkdir()
        (src / "bad\nname-dir").mkdir()
        report = run_inventory(_request(src, tmp_path / "target"))
        assert report.products == ()
        codes = [issue.code.value for issue in report.root_issues]
        assert codes == ["unsafe_source_entry"]

    @_REQUIRE_NON_ROOT
    def test_unreadable_media_file_blocks(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "unread-media-1")
        media = pdir / "media"
        media.mkdir()
        locked = media / "locked.jpg"
        locked.write_bytes(b"secret")
        locked.chmod(0o000)
        try:
            report = run_inventory(_request(src, tmp_path / "target"))
            assert _codes(report, "unread-media-1") == ["media_entry_unreadable"]
        finally:
            locked.chmod(0o600)

    @_REQUIRE_NON_ROOT
    def test_unreadable_media_dir_blocks(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "unread-media-dir")
        media = pdir / "media"
        media.mkdir()
        _write_bytes(media / "a.jpg", b"a")
        media.chmod(0o000)
        try:
            report = run_inventory(_request(src, tmp_path / "target"))
            assert _codes(report, "unread-media-dir") == ["media_dir_unreadable"]
        finally:
            media.chmod(0o700)

    @_REQUIRE_NON_ROOT
    def test_unreadable_product_json_blocks(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "unread-pj-1")
        locked = pdir / "product.json"
        locked.chmod(0o000)
        try:
            report = run_inventory(_request(src, tmp_path / "target"))
            assert _codes(report, "unread-pj-1") == ["product_json_unreadable"]
        finally:
            locked.chmod(0o600)

    def test_product_json_symlink_is_not_regular(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        pdir = src / "pj-symlink-1"
        pdir.mkdir()
        outside = tmp_path / "outside-pj.json"
        _write_bytes(outside, b'{"product_key": "pj-symlink-1"}')
        (pdir / "product.json").symlink_to(outside)
        report = run_inventory(_request(src, tmp_path / "target"))
        assert _codes(report, "pj-symlink-1") == ["product_json_not_regular_file"]


# ── 顶层非候选条目 → root issues ───────────────────────────────────────


class TestRootLevelEntries:
    def test_stray_file_and_symlink_at_root_are_root_issues(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _write_bytes(src / "leeme.txt", b"not a product")
        real = tmp_path / "real-holder"
        real.mkdir()
        _write_bytes(real / "x.txt", b"x")
        (src / "linked").symlink_to(real, target_is_directory=True)
        _add_product(src, "good-1")
        report = run_inventory(_request(src, tmp_path / "target"))
        assert [r.source_dir for r in report.products] == ["good-1"]
        codes = [issue.code.value for issue in report.root_issues]
        assert codes == ["source_entry_symlink", "unexpected_source_entry"]
        # root issue 的公开结构只有受控字段，无条目名/路径。
        for issue in report.root_issues:
            public = issue.to_jsonable()
            assert public["field"] is None
            assert public["phase"] == "root"


# ── 确定性 / 幂等 / 零写入 ─────────────────────────────────────────────


class TestDeterminismAndNoWrites:
    def test_repeat_inventory_canonical_bytes_identical(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        _add_product(src, "good-1", media={"media/foto.jpg": b"img", "media/v/x.png": b"p"})
        pdir = src / "bad-1"
        pdir.mkdir()
        (pdir / "media").mkdir()
        (pdir / "media" / "evil.jpg").symlink_to(target)
        _write_bytes(pdir / "product.json", b'{"product_key": "bad-1", "product_key": "dup"}')
        _write_bytes(src / "stray.txt", b"stray")

        first = run_inventory(_request(src, target))
        second = run_inventory(_request(src, target))
        assert first.to_canonical_bytes() == second.to_canonical_bytes()
        assert first.to_canonical_bytes() == first.to_canonical_bytes()
        # 两次运行的逐记录快照也一致。
        first_ready = _record(first, "good-1")
        second_ready = _record(second, "good-1")
        assert first_ready.snapshot is not None
        assert second_ready.snapshot is not None
        assert (
            first_ready.snapshot.to_canonical_bytes()
            == second_ready.snapshot.to_canonical_bytes()
        )

    def test_source_tree_unchanged_and_target_zero_writes(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        _add_product(src, "buzo-1", media={"media/a.jpg": b"data-a", "media/sub/b.png": b"data-b"})
        pdir = src / "rotos"
        pdir.mkdir()
        _write_bytes(pdir / "product.json", b"[1,2,3]")
        before_source = _tree_fingerprint(src)
        run_inventory(_request(src, target))
        assert _tree_fingerprint(src) == before_source
        assert not target.exists()  # 目标从未被创建
        # product.json 原字节未被改写。
        assert (src / "buzo-1" / "product.json").read_bytes().startswith(b"{")

    def test_run_never_creates_target_directory(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "a-1")
        target = tmp_path / "deeply" / "nested" / "target"
        run_inventory(_request(src, target))
        assert not target.exists()

    def test_report_reflects_realpath_and_no_env_dependency(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT"):
            monkeypatch.delenv(var, raising=False)
        src = _make_products_root(tmp_path)
        target = tmp_path / "target"
        _add_product(src, "env-free-1")
        report = run_inventory(_request(src, target))
        assert report.source_products_root == os.path.realpath(os.fspath(src))
        assert report.target_data_root == os.path.realpath(os.fspath(target))
        assert report.schema_version == 1


# ── 竞态注入工具（确定性；非 fuzz） ────────────────────────────────────


def _run_inventory_with_watchdog(fn: object, timeout: float = 15.0) -> MigrationReport:
    """在守护线程中执行 run_inventory；超时即判定阻塞（特殊文件替换不得阻塞）。"""
    box: dict[str, object] = {}

    def worker() -> None:
        try:
            box["report"] = fn()  # type: ignore[operator]
        except BaseException as exc:  # noqa: BLE001 - 测试需要捕获线程内任意失败
            box["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        pytest.fail("run_inventory 阻塞：open 在条目被替换为特殊文件/symlink 时被卡住")
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    assert isinstance(box.get("report"), MigrationReport)
    return box["report"]  # type: ignore[return-value]


def _swap_name_to_symlink(dir_fd: int, name: str, target: str) -> None:
    """在固定目录 fd 内把条目替换为指向 target 的符号链接（不跟随）。"""
    os.rename(name, name + ".swapped", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.symlink(target, name, dir_fd=dir_fd)


def _swap_name_to_fifo(dir_fd: int, name: str) -> None:
    """在固定目录 fd 内把条目替换为 FIFO（无写端；O_NONBLOCK 打开不得阻塞）。"""
    os.rename(name, name + ".swapped", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.mkfifo(name, dir_fd=dir_fd)


def _swap_on_open(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dir_inode: int,
    name: str,
    directory: bool,
    swap_fn: object,
    want_call: int = 1,
) -> None:
    """monkeypatch ``_open_child_anchored``：第 ``want_call`` 次匹配的 open 前先替换。"""
    original = source_inventory._open_child_anchored
    dir_flavor = directory
    state: dict[str, object] = {"calls": 0}

    def wrapper(dir_fd: int, entry_name: str, **kwargs: object) -> int:
        matched = (
            os.fstat(dir_fd).st_ino == dir_inode
            and entry_name == name
            and bool(kwargs.get("directory")) == dir_flavor
        )
        if matched:
            state["calls"] = int(state["calls"]) + 1  # type: ignore[assignment]
            if int(state["calls"]) == want_call:
                state["done"] = True  # type: ignore[assignment]
                swap_fn(dir_fd, entry_name)  # type: ignore[operator]
        return original(dir_fd, entry_name, **kwargs)

    monkeypatch.setattr(source_inventory, "_open_child_anchored", wrapper)


# ── Codex 回归：#7 根路径祖先 symlink 拒绝 ──────────────────────────────


class TestAncestorSymlinkRejection:
    def _make_link_chain(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        base = tmp_path / "base"
        base.mkdir()
        real = tmp_path / "real"
        real.mkdir()
        link = base / "link"
        link.symlink_to(real, target_is_directory=True)
        return base, real, link

    def test_source_ancestor_symlink_rejected(self, tmp_path: Path) -> None:
        _base, real, link = self._make_link_chain(tmp_path)
        products = real / "products"
        products.mkdir()
        _add_product(products, "buzo-001")
        source = link / "products"  # 祖先 link 是 symlink
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(source, tmp_path / "target"))
        public = excinfo.value.to_public()
        assert public["code"] == "invalid_argument"
        assert public["details"]["reason"] == "source_symlink"
        assert public["details"]["field"] == "source_products_root"

    def test_existing_target_with_symlink_ancestor_rejected(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path, "products-src")
        _add_product(src, "buzo-001")
        _base, real, link = self._make_link_chain(tmp_path)
        target = real / "target"
        target.mkdir()
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(src, link / "target"))
        public = excinfo.value.to_public()
        assert public["details"]["reason"] == "target_symlink"
        assert public["details"]["field"] == "target_data_root"

    def test_nonexistent_target_under_symlink_ancestor_rejected(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path, "products-src")
        _add_product(src, "buzo-001")
        _base, real, link = self._make_link_chain(tmp_path)
        # 最长已有祖先含 symlink（link），target 本身尚不存在 → 仍拒绝且零写入。
        target = link / "notyet"
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(src, target))
        public = excinfo.value.to_public()
        assert public["details"]["reason"] == "target_symlink"
        assert not target.exists()
        assert not (real / "notyet").exists()  # 未沿 symlink 创建任何东西


# ── Codex 回归：确定性 TOCTOU（monkeypatch 在 stat/打开间替换） ─────────


class TestTOCTOURaceSafety:
    def test_product_dir_swapped_to_outside_symlink_does_not_escape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001")
        target = tmp_path / "target"
        # 源根之外的 decoy：若实现跟随 symlink，会把 decoy 当 READY 商品读入。
        decoy_parent = tmp_path / "decoy-outside"
        decoy_parent.mkdir()
        decoy = decoy_parent / "buzo-001"
        _add_product(decoy_parent, "buzo-001", media={"secret.jpg": b"outside-secret"})
        root_inode = os.stat(os.fspath(src)).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=root_inode,
            name="buzo-001",
            directory=True,
            swap_fn=lambda fd, n: _swap_name_to_symlink(fd, n, os.fspath(decoy)),
            want_call=2,  # 第一次 open 是候选分类；第二次是候选目录 open（其间替换）
        )
        report = _run_inventory_with_watchdog(lambda: run_inventory(_request(src, target)))
        # 不逃逸：buzo-001 不是 READY（也没有任何产品记录/快照），只记录 root issue。
        assert report.products == ()
        assert [issue.code.value for issue in report.root_issues] == ["source_entry_symlink"]
        assert not target.exists()
        # decoy 内容从未进入任何快照。
        assert b"outside-secret" not in report.to_canonical_bytes()

    def test_product_dir_swapped_to_fifo_does_not_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not hasattr(os, "mkfifo"):
            pytest.skip("平台不支持 mkfifo")
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001")
        root_inode = os.stat(os.fspath(src)).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=root_inode,
            name="buzo-001",
            directory=True,
            swap_fn=lambda fd, n: _swap_name_to_fifo(fd, n),
            want_call=2,
        )
        report = _run_inventory_with_watchdog(lambda: run_inventory(_request(src, tmp_path / "target")))
        assert report.products == ()
        assert [issue.code.value for issue in report.root_issues] == ["unexpected_source_entry"]

    def test_media_file_swapped_to_fifo_does_not_block_and_blocks_product(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not hasattr(os, "mkfifo"):
            pytest.skip("平台不支持 mkfifo")
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"x.jpg": b"img"})
        media_inode = os.stat(os.fspath(src / "p1" / "media")).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=media_inode,
            name="x.jpg",
            directory=False,
            swap_fn=lambda fd, n: _swap_name_to_fifo(fd, n),
        )
        report = _run_inventory_with_watchdog(lambda: run_inventory(_request(src, tmp_path / "target")))
        record = _record(report, "p1")
        assert record.status is ProductMigrationStatus.BLOCKED
        assert record.snapshot is None
        assert _codes(report, "p1") == ["media_entry_special"]
        assert not (tmp_path / "target").exists()

    def test_media_dir_swapped_to_outside_symlink_does_not_escape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "p1", media={"ok.jpg": b"img"})
        decoy_media = tmp_path / "decoy-media"
        _write_bytes(decoy_media / "secret.bin", b"outside-media-secret")
        product_inode = os.stat(os.fspath(src / "p1")).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=product_inode,
            name="media",
            directory=True,
            swap_fn=lambda fd, n: _swap_name_to_symlink(fd, n, os.fspath(decoy_media)),
        )
        report = _run_inventory_with_watchdog(lambda: run_inventory(_request(src, tmp_path / "target")))
        record = _record(report, "p1")
        assert record.status is ProductMigrationStatus.BLOCKED
        assert record.snapshot is None
        assert _codes(report, "p1") == ["media_invalid_entry"]
        assert b"outside-media-secret" not in report.to_canonical_bytes()

    def test_product_json_swapped_to_fifo_does_not_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not hasattr(os, "mkfifo"):
            pytest.skip("平台不支持 mkfifo")
        src = _make_products_root(tmp_path)
        _add_product(src, "p1")
        product_inode = os.stat(os.fspath(src / "p1")).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=product_inode,
            name="product.json",
            directory=False,
            swap_fn=lambda fd, n: _swap_name_to_fifo(fd, n),
        )
        report = _run_inventory_with_watchdog(lambda: run_inventory(_request(src, tmp_path / "target")))
        record = _record(report, "p1")
        assert record.status is ProductMigrationStatus.BLOCKED
        assert record.snapshot is None
        assert _codes(report, "p1") == ["product_json_not_regular_file"]


# ── Codex 回归：P2 平台能力 fail-closed ────────────────────────────────


class TestPlatformCapabilityGate:
    def test_real_platform_has_required_capabilities(self) -> None:
        assert source_inventory._platform_capability_gaps() == []

    def test_missing_capability_fails_closed_without_path_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(source_inventory, "_platform_capability_gaps", lambda: ["O_NOFOLLOW"])
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001")
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(src, tmp_path / "target"))
        public = excinfo.value.to_public()
        assert public["code"] == "invalid_argument"
        assert public["details"]["reason"] == "platform_capability_missing"
        assert public["details"]["capabilities"] == ["O_NOFOLLOW"]
        assert os.fspath(src) not in json.dumps(public)


# ── Codex 回归：盘点只产出 ready/blocked（already_migrated 由编排使用） ──


class TestProducedStatuses:
    def test_products_are_only_ready_or_blocked(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "good-1")
        pdir = src / "bad-1"
        pdir.mkdir()  # 缺 product.json
        report = run_inventory(_request(src, tmp_path / "target"))
        assert {r.status for r in report.products} <= {
            ProductMigrationStatus.READY,
            ProductMigrationStatus.BLOCKED,
        }
        assert b"already_migrated" not in report.to_canonical_bytes()


# ── Codex 第二轮：#1/#2/#3 祖先组件逐级 openat——在 nofollow stat 与 openat 间替换 ──


class TestRootWalkAncestorSwapRace:
    """逐级 fd walk：祖先组件在 nofollow stat 之后、openat 之前被替换为指向外部
    目录的 symlink，必须稳定拒绝且绝不把 fd 锚定到源根外/读取外部目录。

    判别器：若实现（错误地）跟随祖先 symlink，source 场景会扫到外部 decoy 商品并
    返回报告（不抛错），target 场景会因外部空 target 目录继续并返回报告；本类断言
    ``InvalidArgumentError`` + 稳定 reason，故能区分「拒绝」与「逃逸后继续」。
    """

    def _make_chain(self, tmp_path: Path, leaf: str) -> tuple[Path, Path, Path]:
        """返回 (base, link, link/leaf)；base 与 link 均为真实目录。"""
        base = tmp_path / "base"
        base.mkdir()
        link = base / "link"
        link.mkdir()
        leaf_dir = link / leaf
        return base, link, leaf_dir

    def test_source_ancestor_swapped_to_external_symlink_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base, link, products = self._make_chain(tmp_path, "products")
        products.mkdir()
        _add_product(products, "real-product")
        # 外部 decoy：若 walk 跟随了祖先 symlink，会继续打开 decoy/products 并扫描
        # 出 READY 商品（不抛错），从而与「稳定拒绝」区分。
        decoy_parent = tmp_path / "decoy-external"
        decoy_parent.mkdir()
        _add_product(decoy_parent, "decoy-product")
        target = tmp_path / "target"
        base_inode = os.stat(os.fspath(base)).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=base_inode,
            name="link",
            directory=True,
            swap_fn=lambda fd, n: _swap_name_to_symlink(fd, n, os.fspath(decoy_parent)),
        )
        source = link / "products"
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(source, target))
        public = excinfo.value.to_public()
        assert public["code"] == "invalid_argument"
        assert public["details"]["reason"] == "source_symlink"
        assert public["details"]["field"] == "source_products_root"
        assert not target.exists()  # 零写入
        assert os.fspath(decoy_parent) not in json.dumps(public)

    def test_existing_target_ancestor_swapped_to_external_symlink_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = _make_products_root(tmp_path, "src-products")
        _add_product(src, "buzo-001")
        base, link, target_dir = self._make_chain(tmp_path, "target")
        target_dir.mkdir()  # link 下真实空 target 目录
        # 外部 decoy 含空 target 目录：若实现跟随祖先 symlink，会继续 → 返回报告。
        decoy_parent = tmp_path / "decoy-target-external"
        decoy_parent.mkdir()
        (decoy_parent / "target").mkdir()
        base_inode = os.stat(os.fspath(base)).st_ino
        _swap_on_open(
            monkeypatch,
            dir_inode=base_inode,
            name="link",
            directory=True,
            swap_fn=lambda fd, n: _swap_name_to_symlink(fd, n, os.fspath(decoy_parent)),
        )
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(src, link / "target"))
        public = excinfo.value.to_public()
        assert public["details"]["reason"] == "target_symlink"
        assert public["details"]["field"] == "target_data_root"
        # 外部/原目标均零写入，且外部空 target 从未被当作目标检查（仍为空）。
        assert sorted(os.listdir(decoy_parent / "target")) == []
        assert sorted(os.listdir(target_dir)) == []
        assert os.fspath(decoy_parent) not in json.dumps(public)


# ── Codex 三轮：资源所有权——media=普通文件时 fd 恰好关闭；fstat 异常路径关闭 ──


def _proc_fd_count() -> int:
    """当前进程已打开 fd 数（/dev/fd 计数；读取本身的自增偏移前后一致，可抵消）。"""
    return len(os.listdir("/dev/fd"))


class TestResourceOwnership:
    @pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="平台无 /dev/fd 可计数")
    def test_media_regular_file_does_not_leak_fd(self, tmp_path: Path) -> None:
        # media 是普通文件 → _read_media_dir 走 FILE 分支并记录 MEDIA_INVALID_ENTRY；
        # 若 FILE 分支带出的 fd 未关闭，每次盘点都会 +1 泄漏（warm 后稳态仍增长）。
        src = _make_products_root(tmp_path)
        pdir = _add_product(src, "p1")
        _write_bytes(pdir / "media", b"i am a regular file, not a directory")
        target = tmp_path / "target"
        request = _request(src, target)

        run_inventory(request)  # warm：触发并计入任何懒初始化
        steady = _proc_fd_count()
        for _ in range(3):
            report = run_inventory(request)
            assert _codes(report, "p1") == ["media_invalid_entry"]
            assert _proc_fd_count() == steady  # 无泄漏（每次应回到同一稳态）

    def test_step_into_directory_closes_fd_when_fstat_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # openat 成功后 os.fstat 抛异常：fd 必须关闭且恰好一次，不能泄漏/double-close。
        parent = tmp_path / "parent"
        parent.mkdir()
        (parent / "sub").mkdir()
        opened: list[int] = []
        closed: list[int] = []
        real_close = os.close

        def boom_fstat(fd: int, *args: object, **kwargs: object) -> object:
            opened.append(fd)
            raise OSError(errno.EIO, "synthetic fstat failure")

        def record_close(fd: int) -> None:
            closed.append(fd)
            return real_close(fd)

        monkeypatch.setattr(source_inventory.os, "fstat", boom_fstat)
        monkeypatch.setattr(source_inventory.os, "close", record_close)
        parent_fd = os.open(os.fspath(parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            status, fd = source_inventory._step_into_directory(parent_fd, "sub")
        finally:
            os.close(parent_fd)
        assert status == source_inventory._WALK_ERROR
        assert fd is None
        # fstat 收到的 fd 正是 openat 刚打开的 sub 目录 fd → 已被关闭且恰好一次。
        assert len(opened) == 1
        leaked_fd = opened[0]
        assert closed.count(leaked_fd) == 1


# ── S2-04C3B：模式阶段语义（dry_run 强制空目标；apply 允许只读盘点非空目标） ──


class TestApplyModeStageSemantics:
    """C3B 扩展：``apply`` 可只读盘点一个安全但非空的目标根（供受控续跑），但
    ``run_inventory`` 仍**不写目标**；目标是否可写由 C3B target guard 决定。"""

    def _apply_request(self, src: Path, target: Path) -> MigrationRequest:
        return MigrationRequest(
            source_products_root=os.fspath(src),
            target_data_root=os.fspath(target),
            mode=MigrationRunMode.APPLY,
        )

    def test_apply_mode_allows_read_only_inventory_of_non_empty_target(
        self, tmp_path: Path
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001", media={"raw/a1.png": b"png-a1"})
        target = tmp_path / "target"
        target.mkdir()
        _write_bytes(target / "stale.bin", b"x")  # 未知内容只允许被只读盘点
        report = run_inventory(self._apply_request(src, target))
        assert report.mode is MigrationRunMode.APPLY
        assert [r.source_dir for r in report.products] == ["buzo-001"]
        assert _record(report, "buzo-001").status is ProductMigrationStatus.READY
        # 目标保持原样（不写、不改、不删）。
        assert sorted(os.listdir(target)) == ["stale.bin"]
        assert (target / "stale.bin").read_bytes() == b"x"

    def test_dry_run_still_rejects_non_empty_target(self, tmp_path: Path) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001")
        target = tmp_path / "target"
        target.mkdir()
        _write_bytes(target / "stale.bin", b"x")
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(_request(src, target))
        public = excinfo.value.to_public()
        assert public["details"]["reason"] == "target_not_empty"
        assert public["details"]["field"] == "target_data_root"
        assert sorted(os.listdir(target)) == ["stale.bin"]

    def test_apply_mode_keeps_root_safety_checks(self, tmp_path: Path) -> None:
        # APPLY 不放松根级安全：源/目标 symlink、目标非目录仍拒绝。
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001")
        target_file = tmp_path / "target-file"
        _write_bytes(target_file, b"x")
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(self._apply_request(src, target_file))
        assert excinfo.value.to_public()["details"]["reason"] == "target_not_directory"
        real = _make_products_root(tmp_path, "real-target")
        link = tmp_path / "target-link"
        link.symlink_to(real, target_is_directory=True)
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_inventory(self._apply_request(src, link))
        assert excinfo.value.to_public()["details"]["reason"] == "target_symlink"

    def test_apply_mode_same_input_yields_same_canonical_report(
        self, tmp_path: Path
    ) -> None:
        src = _make_products_root(tmp_path)
        _add_product(src, "buzo-001", media={"raw/a1.png": b"png-a1"})
        target = tmp_path / "target"
        target.mkdir()
        _write_bytes(target / "stale.bin", b"x")
        first = run_inventory(self._apply_request(src, target))
        second = run_inventory(self._apply_request(src, target))
        assert first.to_canonical_bytes() == second.to_canonical_bytes()
        # 与 rescan 的源侧事实一致（apply 只读盘点不改变源树）。
        facts = source_inventory.rescan_source_tree(os.fspath(src))
        assert source_inventory.source_facts_match(facts, first)
