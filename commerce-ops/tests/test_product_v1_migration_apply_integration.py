"""S2-04C3B 离线迁移端到端集成测试（真实 SQLite + Files + 全局写锁）。

只使用 ``tmp_path`` 与合成旧商品数据；显式临时 COMMERCE_OPS_DATA_ROOT /
COMMERCE_OPS_SECRETS_ROOT；不读取正式运行态/secrets/媒体/日志。补充
``test_product_v1_migration_apply_service`` 的验收矩阵：

- 两商品整树迁移：迁移前后源树 canonical facts/hash 完全一致（零源写入）；
  目标仍为默认 MAINTENANCE_READ_ONLY（system state 无行、运行模式不变；
  不扩展 allowlist、不改变运行模式、不调用普通 Product Apply 门禁）；
- completed run 零写重放：``already_migrated``，DB 计数/时间戳与目标文件树
  完全不变；
- guard 证明写许可：非空未知目标与 blocked 转换在目标零写前拒绝（端到端）。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from commerce_ops.application.contracts import ConflictError
from commerce_ops.application.migration.product_v1 import MigrationRunStatus
from commerce_ops.application.migration.product_v1.apply_service import MigrationApplyStatus
from commerce_ops.application.system import SystemRuntimeMode

# 复用服务测试的合成 fixture 与真实栈构建器（同一 tests 目录）。
from test_product_v1_migration_apply_service import (
    Stack,
    _count,
    _db_counts,
    _make_stack,
    _rows,
    migration_request,
    write_legacy_product,
    write_two_products,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree_digest(root: Path) -> tuple[tuple[str, int, str], ...]:
    rows: list[tuple[str, int, str]] = []
    for base, _dirs, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = os.path.join(base, name)
            rows.append((os.path.relpath(path, root), os.path.getsize(path), _sha256(Path(path).read_bytes())))
    return tuple(sorted(rows))


def _source_facts_sha(source: Path) -> str:
    """源侧 canonical facts（与 SourceTreeFacts/rescan 同一结构）的 SHA-256。"""
    from commerce_ops.application.migration.product_v1.source_inventory import rescan_source_tree

    return _sha256(rescan_source_tree(os.fspath(source)).to_canonical_bytes())


@pytest.fixture
def stack(tmp_path, monkeypatch) -> Stack:
    stack = _make_stack(tmp_path)
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(stack.target_path))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(stack.tmp_path / "secrets-root"))
    return stack


class TestEndToEnd:
    def test_full_run_keeps_source_unchanged_and_target_maintenance_read_only(
        self, stack: Stack
    ) -> None:
        write_two_products(stack.source)
        request = migration_request(
            stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002")
        )
        facts_before = _source_facts_sha(stack.source)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        # 源树 canonical facts 完全不变（零源写入/读取无副作用）。
        assert _source_facts_sha(stack.source) == facts_before
        # 目标运行模式保持默认 MAINTENANCE_READ_ONLY（未写 system_state、未切模式）。
        state = stack.system.get()
        assert state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
        conn = sqlite3.connect(stack.database.path, autocommit=True)
        try:
            count = conn.execute("SELECT count(*) FROM system_state").fetchone()[0]
        finally:
            conn.close()
        assert count == 0
        # 完成证据：run completed + 全部 items completed。
        run = stack.evidence.get_run(result.run_id)
        assert run is not None and run.status is MigrationRunStatus.COMPLETED
        items = stack.evidence.list_items(result.run_id)
        assert len(items) == 2 and all(
            item.status is MigrationRunStatus.COMPLETED for item in items
        )

    def test_completed_run_zero_write_replay_keeps_timestamps(self, stack: Stack) -> None:
        """S7-04f Gallery seed 目标幂等复跑：已完成迁移目标（media_asset_facts /
        product_gallery_assets 由 run 自身 seed 写入——正式组合始终注入 Gallery）
        第二次 execute 必须被 guard 判 MATCHING_RUN 并走零写 already_migrated。
        回归：guard 此前对任何 gallery 行误判 unknown_rows，导致 seed 后的
        completed 目标无法复跑。"""
        from test_product_v1_migration_apply_service import _seeded_service

        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        service, _gallery = _seeded_service(stack)
        first = service.execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        # Gallery seed 已写：每个迁移媒体一个全局事实 + 一条 Product 关联；
        # media_mutations 永不写。
        assert _count(stack.database, "media_asset_facts") == 3
        assert _count(stack.database, "product_gallery_assets") == 3
        assert _count(stack.database, "media_mutations") == 0
        run_before = stack.evidence.get_run(first.run_id)
        items_before = stack.evidence.list_items(first.run_id)
        journal_before = _rows(
            stack.database,
            "SELECT status, created_at, updated_at, completed_at FROM mutation_journal",
        )
        db_before = _db_counts(stack)
        files_before = _tree_digest(Path(stack.paths.real_data_root))
        replay = service.execute(request)
        assert replay.status == MigrationApplyStatus.ALREADY_MIGRATED
        # evidence/journal 时间戳、DB 计数、文件树与 Gallery 行全部零变化。
        run_after = stack.evidence.get_run(first.run_id)
        items_after = stack.evidence.list_items(first.run_id)
        assert run_after == run_before
        assert items_after == items_before
        assert _rows(
            stack.database,
            "SELECT status, created_at, updated_at, completed_at FROM mutation_journal",
        ) == journal_before
        assert _db_counts(stack) == db_before
        assert _count(stack.database, "media_asset_facts") == 3
        assert _count(stack.database, "product_gallery_assets") == 3
        assert _tree_digest(Path(stack.paths.real_data_root)) == files_before

    def test_non_empty_unknown_target_rejected_zero_write_end_to_end(self, stack: Stack) -> None:
        write_two_products(stack.source)
        # 预置一个“别人迁移过的”目标：先完整跑一次不同 run（同 root），再以同一
        # 请求重放 → 应命中已迁移（证明 guard 区分同一 run 续跑）。
        first = stack.service().execute(
            migration_request(stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002"))
        )
        assert first.status == MigrationApplyStatus.COMPLETED
        # 现在把一个“未知” DB 行插进证据之外的 business 表：续跑必须在写前拒绝。
        conn = stack.database.connect()
        try:
            with stack.database.transaction(conn):
                conn.execute(
                    "INSERT INTO mutation_journal (mutation_id, operation, status,"
                    " created_at, updated_at) VALUES ('stray-0001', 'product.apply',"
                    " 'pending', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
                )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            stack.service().execute(
                migration_request(stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002"))
            )
        assert exc.value.details["reason"] == "unknown_rows"
        # 零新增：计数与之前完全一致。
        assert _db_counts(stack)[0] == 3  # 2 正常 + 1 stray，未被触碰

    def test_blocked_conversion_end_to_end_zero_target_write(self, stack: Stack) -> None:
        """blocked 转换端到端零目标写（S7-04c 整树 metadata 门禁后的 fixture 语义）：
        四个媒体路径都写同一字节内容 → 单一内容 SHA；mapping 显式声明与该实际 SHA
        一致的一条事实（png,1200×1600），使声明的 metadata 落在源树内、到达转换层
        blocked 分支（不触发 media_metadata_out_of_tree），目标 Files/SQLite 零写。"""
        from commerce_ops.application.migration.product_v1 import MediaMetadataFact

        pdir = stack.source / "chal-azul-001"
        from test_product_v1_migration_apply_service import _legacy_doc
        import json as _json

        pdir.mkdir(exist_ok=True)
        doc = _legacy_doc("chal-azul-001")
        doc["media_assets"] = doc["media_assets"] + [
            {"asset_key": "zz", "source_path": "media/raw/zz.png", "sub_role": "detail", "variant_key": "azul-m"}
        ]
        (pdir / "product.json").write_bytes(_json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        for rel in ("raw/a1.png", "raw/a2.png", "raw/a3.png", "raw/zz.png"):
            path = pdir / "media" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"media-bytes")
        media_bytes = b"media-bytes"
        content_sha = _sha256(media_bytes)
        mapping = {
            "media_metadata": (
                MediaMetadataFact(
                    sha256=content_sha, image_format="png", width=1200, height=1600
                ),
            )
        }
        result = stack.service().execute(
            migration_request(
                stack.source, stack.target_path, ("chal-azul-001",), **mapping
            )
        )
        assert result.status == MigrationApplyStatus.BLOCKED
        assert not os.path.exists(stack.paths.real_data_root)
