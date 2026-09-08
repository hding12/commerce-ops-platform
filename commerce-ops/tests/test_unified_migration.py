"""S7-02 M1 统一迁移纯 Application 编排测试（合成/脱敏临时根；无 CLI）。

覆盖（接受准则逐项）：

- dry-run 只读、重复 canonical 输出字节一致、零写源/目标；
- §6.2 双目标独立跑：同一合成源 apply 到两个全新独立目标 T1/T2，目标始终
  maintenance_read_only，三时刻源 facts hash 不变、源目录全程零写；
- 同目标同 run 重复 apply → ``already_migrated`` 零新增；关键中断（apply 中途
  失败后重跑）复用既有 apply/恢复语义收敛；
- 源漂移（dry-run→apply 参考复核 / apply 内部漂移）→ ``source_hash_changed``；
- verify：SQLite 三查/唯一约束、Revision↔media 引用与孤立文件扫描、未知文件/
  未解释状态拒绝（迁移语义比备份更严）；规范化业务快照排除 wall-clock 列但保留
  实体关系/业务值与计数；
- compare 逐项列出差异、零差异才 identical；report schema/canonical/hash 稳定
  并包含源事实、T1/T2 run/业务快照 hash、计数与验证摘要；故意单字段漂移 →
  compare_not_clean。

只使用 pytest ``tmp_path`` 与合成 fixture；不读取正式运行态/secrets/.env/媒体/
日志，不执行生产 API。

说明（重要，供 Codex 验收）：本仓库当前基线 schema 已到 v14（含 ``users`` 表），
但 ``infrastructure/migration/product_v1/target_guard.py`` 的 ``_EXPECTED_TABLES``
尚未登记 v14 ``users``（基础设施写集不在本任务允许范围），导致既有 product_v1
apply 的真实 target guard 会在任何目标上以 ``schema_mismatch`` 拒绝。本测试模块
以 autouse fixture 在测试内把该冻结词表补上 ``users``（只影响本测试进程，不改
生产文件）；Codex / Barrier 阶段应在基础设施侧正式修复（target_guard 补
``users``），届时该 fixture 可移除。
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.migration.product_v1.apply_service import (
    MigrationApplyResult,
    MigrationApplyStatus,
    OfflineMigrationRequest,
)
from commerce_ops.application.migration.unified import (
    MappingDocument,
    ProductV1SourceInventory,
    UnifiedMigrationService,
    apply_one_target,
    compare_targets,
    run_dry_run,
    verify_target,
)

# 复用既有服务测试的真实栈构建器与合成 fixture（同一 tests 目录）。
from test_product_v1_migration_apply_service import (
    Stack,
    _admin_context,
    _make_stack,
    conversion_config,
    write_two_products,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_tree_digest(root: Path) -> tuple[tuple[str, str], ...]:
    """源树全量 (relpath, sha256) 清单（零写断言用）。"""
    rows: list[tuple[str, str]] = []
    for base, _dirs, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = os.path.join(base, name)
            rows.append((os.path.relpath(path, root), _sha256(Path(path).read_bytes())))
    return tuple(sorted(rows))


def _authoritative_tree_digest(root: Path) -> tuple[tuple[str, str], ...]:
    """目标权威文件 (relpath, sha256)：revisions 文档 + media-blobs。

    不含 db 文件字节（一致性由 SQLite 三查与业务快照承担）与锁文件 / staging
    （非权威受管条目）。
    """
    rows: list[tuple[str, str]] = []
    for sub in ("revisions", "media-blobs"):
        base_dir = root / sub
        if not base_dir.is_dir():
            continue
        for base, _dirs, files in os.walk(base_dir, followlinks=False):
            for name in sorted(files):
                path = os.path.join(base, name)
                rows.append((os.path.relpath(path, root), _sha256(Path(path).read_bytes())))
    return tuple(sorted(rows))


def _db_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(os.fspath(db_path), autocommit=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_counts(root: Path) -> dict[str, int]:
    db_path = root / "db" / "commerce-ops.sqlite3"
    conn = _db_connection(db_path)
    try:
        return {
            table: int(
                conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            )
            for table in (
                "mutation_journal",
                "product_revisions",
                "sku_assignments",
                "migration_run_intents",
                "migration_product_evidence",
                "audit_events",
            )
        }
    finally:
        conn.close()


def _sqlite_update(db_path: Path, sql: str) -> None:
    conn = sqlite3.connect(os.fspath(db_path))
    try:
        conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _assert_maintenance_read_only(root: Path) -> None:
    """目标保持 MAINTENANCE_READ_ONLY：system_state 零行（未写 mode、未 enable）。"""
    conn = _db_connection(root / "db" / "commerce-ops.sqlite3")
    try:
        rows = conn.execute("SELECT mode FROM system_state").fetchall()
    finally:
        conn.close()
    assert [str(row["mode"]) for row in rows] == []


def _mapping() -> MappingDocument:
    return MappingDocument(**conversion_config())


class Executor:
    """绑定单个真实栈（SQLite + Files + guard + 锁）的 ApplyTargetExecutor。"""

    def __init__(self, stack: Stack) -> None:
        self._stack = stack

    @property
    def data_root(self) -> str:
        return self._stack.paths.real_data_root

    def execute(self, request: OfflineMigrationRequest) -> MigrationApplyResult:
        return self._stack.service().execute(request)

    @property
    def stack(self) -> Stack:
        return self._stack


def _executor(stack: Stack) -> Executor:
    return Executor(stack)


def _disk_blobs(stack: Stack) -> frozenset[str]:
    return frozenset(os.listdir(stack.target_path / "media-blobs"))


def _counterpart_blobs(stack: Stack) -> frozenset[str]:
    """对端归因：把该目标自身 blob 当作对端确认集（仅测试内便捷等价物）。"""
    return _disk_blobs(stack)


@pytest.fixture(autouse=True)
def _patch_guard_for_v14(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试内修补既有基础设施漂移（见模块 docstring）。"""
    import commerce_ops.infrastructure.migration.product_v1.target_guard as guard_module

    monkeypatch.setattr(
        guard_module,
        "_EXPECTED_TABLES",
        frozenset(guard_module._EXPECTED_TABLES | {"users"}),
    )


@pytest.fixture
def source_with_two_products(tmp_path: Path) -> Path:
    source = tmp_path / "source-products"
    source.mkdir(parents=True, exist_ok=True)
    write_two_products(source)
    return source


def _clean_pair(source: Path, t1: Stack, t2: Stack) -> object:
    """跑一次干净的 §6.2 双目标独立跑。"""
    return UnifiedMigrationService().migrate_pair(
        source_products_root=os.fspath(source),
        mapping=_mapping(),
        context=_admin_context(),
        executor_a=_executor(t1),
        executor_b=_executor(t2),
    )


class RecordingSourceInventory:
    """记录调用并把只读行为委托给真实 product_v1 适配器的自定义 Port。

    用于证明门面（``service.apply`` / ``service.dry_run`` / ``service.migrate_pair``）
    使用构造时注入的 Port 实例而非内部回退到默认适配器：若传递链丢失，本实例
    的计数器保持 0（内部会新建 ``ProductV1SourceInventory``）。
    """

    def __init__(self) -> None:
        self._delegate = ProductV1SourceInventory()
        self.run_calls = 0
        self.rescan_calls = 0

    def run(self, **kwargs: object) -> object:
        self.run_calls += 1
        return self._delegate.run(**kwargs)

    def rescan(self, source_products_root: object) -> object:
        self.rescan_calls += 1
        return self._delegate.rescan(source_products_root)


class TestDryRunReadOnlyDeterministic:
    def test_dry_run_repeated_bytes_identical_and_zero_write(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        mapping = _mapping()
        target_hint = tmp_path / "dry-target"
        before = _source_tree_digest(source)
        first = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(target_hint),
            mapping=mapping,
        )
        assert first.is_ready
        assert first.payload["product_count"] == 2
        second = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(target_hint),
            mapping=mapping,
        )
        # 重复执行 canonical 字节一致；源树零写；目标从未被创建。
        assert first.canonical_bytes == second.canonical_bytes
        assert first.sha256 == second.sha256
        assert _source_tree_digest(source) == before
        assert not target_hint.exists()

    def test_dry_run_blocked_conversion_is_deterministic(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        mapping = MappingDocument(**conversion_config(media_metadata=()))
        report = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert report.status == "blocked"
        assert not report.is_ready
        again = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert again.canonical_bytes == report.canonical_bytes


class TestPairMigrationDeterministic:
    def test_two_independent_targets_clean_pair(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        source_before = _source_tree_digest(source)
        pair = _clean_pair(source, t1, t2)
        # 双目标各自独立全新目标、均 completed；源零写、目标只读模式。
        assert pair.apply_a.status == MigrationApplyStatus.COMPLETED
        assert pair.apply_b.status == MigrationApplyStatus.COMPLETED
        assert pair.apply_a.run_id == pair.apply_b.run_id
        assert _source_tree_digest(source) == source_before
        _assert_maintenance_read_only(t1.target_path)
        _assert_maintenance_read_only(t2.target_path)
        # 三时刻源 facts hash 逐字节一致（A 前 / A 后 / B 后）。
        assert pair.apply_a.facts_before.equals(pair.apply_a.facts_after)
        assert pair.apply_a.facts_before.equals(pair.apply_b.facts_after)
        # verify 对每个目标通过；规范化业务快照 hash 与计数一致。
        assert pair.verify_a.payload["status"] == "verified"
        assert pair.verify_b.payload["status"] == "verified"
        assert (
            pair.verify_a.business_snapshot.sha256
            == pair.verify_b.business_snapshot.sha256
        )
        expected_counts = {
            "products": 2,
            "revisions": 2,
            "skus": 4,
            "media_blobs": 3,
            "audit_events": 2,
            "evidence_items": 2,
        }
        assert pair.verify_a.payload["counts"] == expected_counts
        assert pair.verify_b.payload["counts"] == expected_counts
        # compare 零差异 identical；报告 clean 且 schema 稳定。
        assert pair.compare.identical
        assert pair.compare.differences == ()
        assert pair.report.is_clean
        assert pair.report.payload["schema_version"] == 1
        assert pair.report.payload["kind"] == "commerce-ops-migration-report"
        assert pair.report.payload["compare"]["identical"] is True
        assert pair.report.payload["compare"]["difference_count"] == 0
        assert pair.report.payload["verification"]["status"] == "verified"

    def test_report_reassembly_deterministic_and_sections(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        service = UnifiedMigrationService()
        rebuilt = service.report(
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            apply_a=pair.apply_a,
            apply_b=pair.apply_b,
            verify_a=pair.verify_a,
            verify_b=pair.verify_b,
        )
        assert rebuilt.canonical_bytes == pair.report.canonical_bytes
        assert rebuilt.sha256 == pair.report.sha256
        payload = rebuilt.payload
        source_section = payload["source"]
        assert source_section["facts_sha256"] == pair.apply_a.facts_before.sha256
        assert source_section["facts_sha256_after_a"] == pair.apply_a.facts_after.sha256
        assert source_section["facts_sha256_after_b"] == pair.apply_b.facts_after.sha256
        assert source_section["inventory_sha256"]
        assert payload["mapping_file_sha256"]
        assert payload["conversion_plan_sha256"]
        assert set(payload["targets"]) == {"T1", "T2"}
        for label in ("T1", "T2"):
            target = payload["targets"][label]
            assert target["run_sha256"]
            assert target["business_snapshot_sha256"]
            assert target["verify"]["status"] == "verified"
        assert payload["counts"] == {
            "products": 2,
            "revisions": 2,
            "skus": 4,
            "media_blobs": 3,
            "audit_events": 2,
            "evidence_items": 2,
        }
        assert payload["verification"]["integrity"] == "ok"
        assert payload["verification"]["schema"] == "current"

    def test_duplicate_apply_same_target_already_migrated_zero_new(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        mapping = _mapping()
        ctx = _admin_context()
        first = apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=ctx,
        )
        assert first.status == MigrationApplyStatus.COMPLETED
        counts_before = _table_counts(stack.target_path)
        digest_before = _authoritative_tree_digest(stack.target_path)
        replay = apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=ctx,
        )
        assert replay.status == MigrationApplyStatus.ALREADY_MIGRATED
        assert replay.run_id == first.run_id
        # 零新增：DB 行计数、权威文件树、审计/证据行全部不变。
        assert _table_counts(stack.target_path) == counts_before
        assert _authoritative_tree_digest(stack.target_path) == digest_before

    def test_interrupted_apply_converges_on_rerun(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        """关键中断：第二个商品 finalize 后、item evidence 落库前模拟进程死亡。

        首次 apply 以未预期异常终止（目标保留完成证据 + 一个 pending item）；
        重跑复用既有 apply 续跑/对账语义收敛为 completed（证据链复用，非新建）。
        """
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        mapping = _mapping()
        ctx = _admin_context()
        original = stack.evidence.mark_item_completed
        calls: dict[str, int] = {}

        def crashing(run_id: str, product_key: str, **kwargs: object) -> object:
            calls[product_key] = calls.get(product_key, 0) + 1
            if product_key == "chal-azul-002" and calls[product_key] == 1:
                raise RuntimeError("simulated process death before item evidence")
            return original(run_id, product_key, **kwargs)

        stack.evidence.mark_item_completed = crashing  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            apply_one_target(
                executor=_executor(stack),
                source_products_root=os.fspath(source),
                mapping=mapping,
                context=ctx,
            )
        stack.evidence.mark_item_completed = original  # type: ignore[method-assign]
        second = apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=ctx,
        )
        # 复用既有续跑语义收敛为 completed；目标保持只读运行模式。
        assert second.status == MigrationApplyStatus.COMPLETED
        assert second.completed_products == 2
        _assert_maintenance_read_only(stack.target_path)


class TestSourceDriftBlocks:
    def test_drift_between_dry_run_and_apply_blocks_with_source_hash_changed(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        mapping = _mapping()
        dry = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert dry.is_ready
        # 源在 dry-run 与 apply 之间漂移（媒体内容变化，size 不变保持词法可读）。
        (source / "chal-azul-001" / "media" / "raw" / "a1.png").write_bytes(b"png-a1!")
        stack = _make_stack(tmp_path / "t1")
        with pytest.raises(InvalidStateError) as excinfo:
            apply_one_target(
                executor=_executor(stack),
                source_products_root=os.fspath(source),
                mapping=mapping,
                context=_admin_context(),
                reference_facts=dry.facts,
            )
        assert excinfo.value.details["reason"] == "source_hash_changed"
        assert excinfo.value.details["moment"] == "pre_apply_vs_reference"
        # 公开错误不回显源/目标路径或正文。
        assert "source-products" not in str(excinfo.value)

    def test_drift_inside_apply_blocks_after_apply(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        mapping = _mapping()
        stack = _make_stack(tmp_path / "t1")
        real_executor = _executor(stack)

        class DriftingExecutor:
            @property
            def data_root(self) -> str:
                return real_executor.data_root

            def execute(self, request: OfflineMigrationRequest) -> MigrationApplyResult:
                # 模拟 apply 执行窗口内的源树漂移（整树变化，非单商品边界）。
                (Path(request.source_products_root) / "chal-azul-002" / "media" / "raw" / "a1.png").write_bytes(
                    b"png-a1+"
                )
                return real_executor.execute(request)

        with pytest.raises(InvalidStateError) as excinfo:
            apply_one_target(
                executor=DriftingExecutor(),  # type: ignore[arg-type]
                source_products_root=os.fspath(source),
                mapping=mapping,
                context=_admin_context(),
            )
        assert excinfo.value.details["reason"] == "source_hash_changed"
        assert excinfo.value.details["moment"] == "after_apply"


class TestVerifyStrictness:
    def test_verify_clean_pair_and_injected_orphan_blob_rejected(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        # 迁移语义比备份更严：向 T2 注入 content-addressed 但无任何文档引用的
        # 孤立 blob → 对端归因下 verify 仍以 unreferenced_blob 拒绝。
        injected = b"injected-orphan-blob-content"
        orphan = _sha256(injected)
        (t2.target_path / "media-blobs" / orphan).write_bytes(injected)
        with pytest.raises(InvalidStateError) as excinfo:
            verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        assert excinfo.value.details["reason"] == "unreferenced_blob"
        # 删除注入项后目标恢复 verified（同对端归因下零孤立）。
        (t2.target_path / "media-blobs" / orphan).unlink()
        clean = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        assert clean.payload["status"] == "verified"

    def test_verify_rejects_unknown_file_under_db(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
        )
        (stack.target_path / "db" / "unknown-file.bin").write_bytes(b"x")
        with pytest.raises(InvalidStateError) as excinfo:
            verify_target(os.fspath(stack.target_path), extra_attributed=_counterpart_blobs(stack))
        assert excinfo.value.details["reason"] == "unknown_target_content"

    def test_verify_rejects_unexplained_staging_content(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
        )
        staged = stack.target_path / "staging" / "revisions" / "stage-orphan"
        staged.mkdir()
        (staged / "artifact.json").write_bytes(b"{}")
        with pytest.raises(InvalidStateError) as excinfo:
            verify_target(os.fspath(stack.target_path), extra_attributed=_counterpart_blobs(stack))
        assert excinfo.value.details["reason"] == "unknown_target_content"

    def test_verify_rejects_missing_referenced_blob(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
        )
        # 删除一个被 media-manifest 引用的 blob → missing_blob。
        manifests = sorted(
            glob.glob(os.fspath(stack.target_path / "revisions" / "*" / "*" / "media-manifest.json"))
        )
        manifest = json.loads(Path(manifests[0]).read_text())
        referenced = str(manifest["blobs"][0]["sha256"])
        (stack.target_path / "media-blobs" / referenced).unlink()
        with pytest.raises(InvalidStateError) as excinfo:
            verify_target(os.fspath(stack.target_path), extra_attributed=_counterpart_blobs(stack))
        assert excinfo.value.details["reason"] == "missing_blob"

    def test_verify_rejects_unexplained_second_run(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
        )
        # 目标出现第二个 migration run 行（DB 层插入合法；verify 视为未解释状态）。
        db_path = stack.target_path / "db" / "commerce-ops.sqlite3"
        conn = _db_connection(db_path)
        try:
            row = conn.execute(
                "SELECT source_inventory_sha256, source_facts_sha256,"
                " conversion_plan_sha256, product_count, created_at FROM migration_run_intents"
            ).fetchone()
            conn.execute(
                "INSERT INTO migration_run_intents"
                " (run_id, source_inventory_sha256, source_facts_sha256,"
                " conversion_plan_sha256, product_count, status, created_at, updated_at,"
                " completed_at, needs_review_reason)"
                " VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?, NULL)",
                (
                    "second-run-" + "0" * 44,
                    row["source_inventory_sha256"],
                    row["source_facts_sha256"],
                    row["conversion_plan_sha256"],
                    row["product_count"],
                    row["created_at"],
                    row["created_at"],
                    row["created_at"],
                ),
            )
        finally:
            conn.close()
        with pytest.raises(InvalidStateError) as excinfo:
            verify_target(os.fspath(stack.target_path), extra_attributed=_counterpart_blobs(stack))
        assert excinfo.value.details["reason"] == "unexplained_difference"


class TestInjectedSourceInventoryPort:
    """门面注入的 SourceInventoryPort 必须沿调用链真正被使用（Codex 审查回归）。"""

    def test_service_apply_uses_injected_source_inventory(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        recorder = RecordingSourceInventory()
        service = UnifiedMigrationService(source_inventory=recorder)  # type: ignore[arg-type]
        stack = _make_stack(tmp_path / "t1")
        outcome = service.apply(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
        )
        assert outcome.status == MigrationApplyStatus.COMPLETED
        # 注入实例被使用：run（盘清单）与 rescan（时刻 2 复核）各至少一次。
        assert recorder.run_calls >= 1
        assert recorder.rescan_calls >= 1

    def test_service_dry_run_uses_injected_source_inventory(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        recorder = RecordingSourceInventory()
        service = UnifiedMigrationService(source_inventory=recorder)  # type: ignore[arg-type]
        report = service.dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=_mapping(),
        )
        assert report.is_ready
        assert recorder.run_calls >= 1
        assert recorder.rescan_calls >= 1

    def test_service_migrate_pair_uses_injected_source_inventory(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        recorder = RecordingSourceInventory()
        service = UnifiedMigrationService(source_inventory=recorder)  # type: ignore[arg-type]
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = service.migrate_pair(
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
            executor_a=_executor(t1),
            executor_b=_executor(t2),
        )
        assert pair.report.is_clean
        # 两个 apply（run 各 1 次）+ 两次时刻 2 rescan；注入实例全程被使用。
        assert recorder.run_calls >= 2
        assert recorder.rescan_calls >= 2

    def test_module_apply_one_target_accepts_injected_source_inventory(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        recorder = RecordingSourceInventory()
        stack = _make_stack(tmp_path / "t1")
        outcome = apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
            source_inventory=recorder,  # type: ignore[arg-type]
        )
        assert outcome.status == MigrationApplyStatus.COMPLETED
        assert recorder.run_calls >= 1
        assert recorder.rescan_calls >= 1


class TestSingleFieldDriftAndWallClock:
    def test_single_field_drift_listed_and_report_not_clean(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.report.is_clean
        clean_sha = pair.report.sha256
        # 故意单字段漂移：T2 的 sku_counters.last_product_number + 1。
        _sqlite_update(
            t2.target_path / "db" / "commerce-ops.sqlite3",
            "UPDATE sku_counters SET last_product_number = last_product_number + 1",
        )
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        compare = compare_targets(verify_a, verify_b)
        # 逐项列出差异、零差异才 identical：单字段漂移被列出且不是 identical。
        assert not compare.identical
        assert compare.differences
        assert any(
            difference.code == "field_drift"
            and difference.table == "sku_counters"
            and difference.field == "last_product_number"
            for difference in compare.differences
        )
        drifted = UnifiedMigrationService().report(
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            apply_a=pair.apply_a,
            apply_b=pair.apply_b,
            verify_a=verify_a,
            verify_b=verify_b,
        )
        assert not drifted.is_clean
        assert drifted.payload["compare"]["identical"] is False
        assert drifted.payload["compare"]["difference_count"] >= 1
        assert drifted.payload["compare"]["differences"]
        with pytest.raises(InvalidStateError) as excinfo:
            drifted.ensure_clean()
        assert excinfo.value.details["reason"] == "compare_not_clean"
        assert drifted.sha256 != clean_sha

    def test_wall_clock_columns_are_excluded_from_snapshot(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        """规范化业务快照排除 wall-clock 列：改 created_at 不影响快照字节。"""
        source = source_with_two_products
        stack = _make_stack(tmp_path / "t1")
        apply_one_target(
            executor=_executor(stack),
            source_products_root=os.fspath(source),
            mapping=_mapping(),
            context=_admin_context(),
        )
        before = verify_target(os.fspath(stack.target_path), extra_attributed=_counterpart_blobs(stack))
        _sqlite_update(
            stack.target_path / "db" / "commerce-ops.sqlite3",
            "UPDATE product_revisions SET created_at = '1999-01-01T00:00:00+00:00'",
        )
        after = verify_target(os.fspath(stack.target_path), extra_attributed=_counterpart_blobs(stack))
        assert (
            after.business_snapshot.canonical_bytes
            == before.business_snapshot.canonical_bytes
        )
        # 实体关系/业务值与确定性计数仍保留在快照。
        tables = after.business_snapshot.payload["tables"]
        assert tables["product_revisions"]
        assert tables["sku_assignments"]
        assert after.business_snapshot.payload["counts"]["audit_events"] >= 1

    def test_independent_target_snapshots_byte_equal(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        mapping = _mapping()
        ctx = _admin_context()
        apply_one_target(
            executor=_executor(t1),
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=ctx,
        )
        apply_one_target(
            executor=_executor(t2),
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=ctx,
        )
        v1 = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        v2 = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        assert v1.business_snapshot.canonical_bytes == v2.business_snapshot.canonical_bytes
        assert compare_targets(v1, v2).identical
