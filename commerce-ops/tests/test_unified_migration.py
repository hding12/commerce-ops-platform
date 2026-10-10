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

说明：既有 target guard 的 schema 14 ``users`` 表登记由并行修复提交
``fix(product_v1): add schema14 users table to target guard exact schema set``
（含空表接受与非空行 ``unknown_target_content`` 拒绝）落地。当前软件 schema 已
到 v16（migration 16 新增账号级渠道媒体上传记录 ``channel_media_uploads``，
S7-01g3）：guard 把它登记进精确 schema 集并按渠道运行态零行 fail-closed，统一
快照把它纳入全业务表投影。本测试**不再做任何测试内修补**，直接依赖真实 guard
与快照实现通过。

schema 17（S7-05A）追加的 ``write_authorization`` 属**系统授权元数据**：只在迁移
完成后 Admin 显式 ``enable-writes`` 时才产生活动授权行，不属于旧业务数据迁移/
快照复制面，故不纳入业务快照投影（迁移目标的该授权表仍由目标守卫保证为空，且
升级/重建后本表无行）。
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from commerce_ops.application.contracts import (
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.migration.product_v1 import (
    MigrationRunMode,
    ProductMigrationStatus,
)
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
from commerce_ops.application.migration.unified.contracts import (
    REASON_ATTRIBUTE_RULE_OUT_OF_TREE,
    REASON_MEDIA_METADATA_OUT_OF_TREE,
    mapping_sha256,
)

# 复用既有服务测试的真实栈构建器与合成 fixture（同一 tests 目录）。
from test_product_v1_migration_apply_service import (
    Stack,
    _admin_context,
    _make_stack,
    _rule,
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


def _heterogeneous_media_source(tmp_path: Path) -> Path:
    """两个商品互不相同媒体 SHA 的源树（整树 media_metadata 覆盖两个商品）。

    与既有 ``write_two_products`` 相同布局，但 ``chal-azul-002`` 的三张原始媒体
    字节全部不同（SHA 与 ``chal-azul-001`` 互不相交）。
    """
    source = tmp_path / "source-products"
    source.mkdir(parents=True, exist_ok=True)
    write_two_products(source)
    pdir = source / "chal-azul-002"
    for rel in ("media/raw/a1.png", "media/raw/a2.png", "media/raw/a3.png"):
        (pdir / rel).write_bytes(b"z" + (pdir / rel).read_bytes())
    return source


def _media_facts_for_product(source: Path, product_key: str) -> tuple[object, ...]:
    from commerce_ops.application.migration.product_v1.conversion import MediaMetadataFact

    facts: list[object] = []
    pdir = source / product_key
    for rel in ("media/raw/a1.png", "media/raw/a2.png", "media/raw/a3.png"):
        data = (pdir / rel).read_bytes()
        facts.append(
            MediaMetadataFact(
                sha256=_sha256(data), image_format="png", width=1200, height=1600
            )
        )
    return tuple(facts)


def _heterogeneous_attribute_source(tmp_path: Path) -> Path:
    """两个商品、属性键集合互不相交的源树（两商品媒体字节相同；全 READY）。

    ``chal-azul-001`` attributes：``main_material`` / ``color_name``（默认文档）；
    ``chal-azul-002`` attributes：``tejido``（field）与 ``cuello``（supplementary），
    与 001 无交集——同一整树 MappingDocument 下另一商品的规则绝不能把当前商品
    打成 ``attribute_value_missing``。
    """
    source = tmp_path / "source-products"
    source.mkdir(parents=True, exist_ok=True)
    write_two_products(source)
    pdir = source / "chal-azul-002"
    doc = json.loads((pdir / "product.json").read_bytes())
    doc["attributes"] = {
        "tejido": {"value": "lana de alpaca", "raw_value": "alpaca"},
        "cuello": {"value": "redondo", "raw_value": "redondo"},
    }
    (pdir / "product.json").write_bytes(
        json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    return source


def _snapshot_attribute_key_set(snapshot: object) -> frozenset[str]:
    """SourceProductSnapshot.product.json attributes 的旧键集合（严格合同复用）。"""
    from commerce_ops.application.migration.product_v1.contracts import (
        parse_product_json_document,
    )

    parsed, _code = parse_product_json_document(snapshot.product_json)
    raw = parsed.get("attributes") if parsed is not None else None
    if isinstance(raw, dict):
        return frozenset(raw)
    return frozenset()


def _whole_tree_attribute_mapping() -> MappingDocument:
    """同一整树 MappingDocument：field/supplementary 规则覆盖两商品不相交键并集。

    - field：``main_material`` / ``color_name``（chal-azul-001）+ ``tejido`` →
      ``main_material``（chal-azul-002）；
    - supplementary：``cuello``（chal-azul-002）；
    - media_metadata 为两商品共享媒体（既存 ``conversion_config`` 缺省事实）。
    """
    from commerce_ops.application.migration.product_v1.conversion import (
        LegacySupplementaryRule,
    )

    base = conversion_config()
    return MappingDocument(
        product_type_mappings=base["product_type_mappings"],
        status_mappings=base["status_mappings"],
        dimension_mappings=base["dimension_mappings"],
        style_code_mappings=base["style_code_mappings"],
        field_rules=base["field_rules"] + (_rule("tejido", "main_material"),),
        supplementary_rules=(
            LegacySupplementaryRule(
                legacy_key="cuello",
                key="cuello",
                name_es="Cuello",
                value_unwrap=True,
            ),
        ),
        media_metadata=base["media_metadata"],
    )


def _whole_tree_mapping(source: Path) -> MappingDocument:
    """同一整树 MappingDocument：media_metadata 覆盖两个商品全部媒体。"""
    facts = _media_facts_for_product(source, "chal-azul-001") + _media_facts_for_product(
        source, "chal-azul-002"
    )
    return MappingDocument(**conversion_config(media_metadata=facts))


def _ready_snapshots(source: Path) -> dict[str, object]:
    """对源树做一次只读盘清单，返回 READY 商品的 snapshot（按 product_key）。"""
    report = ProductV1SourceInventory().run(
        source_products_root=os.fspath(source),
        target_data_root=os.fspath(source.parent / "hint"),
        mode=MigrationRunMode.APPLY,
    )
    return {
        record.product_key: record.snapshot
        for record in report.products
        if record.status is ProductMigrationStatus.READY and record.snapshot is not None
    }


def _snapshot_media_sha_set(snapshot: object) -> frozenset[str]:
    return frozenset(entry.sha256 for entry in snapshot.media_entries)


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


class TestMediaMetadataScopeDeterministic:
    """S7-04 媒体元数据作用域修复回归：MappingDocument 持有整树 media_metadata，
    但每个 ConversionRequest 只接收当前商品 snapshot 内的 SHA；真正未知项在统一
    编排入口整体 fail-closed（不静默吞掉）；product_v1 单商品转换语义不变。

    只使用 tmp_path 合成源；不读取正式运行态/secrets/媒体/日志。
    """

    def test_dry_run_heterogeneous_media_ready_no_cross_product_unknown_file(
        self, tmp_path: Path
    ) -> None:
        """两个商品互不相同媒体 SHA、同一整树 MappingDocument：dry-run 必须全
        部 ready，另一商品的 metadata 绝不能造成 media_evidence_unknown_file。"""
        source = _heterogeneous_media_source(tmp_path)
        mapping = _whole_tree_mapping(source)
        # 断言 fixture 前提：两个商品的媒体 SHA 集合互不相同。
        snapshots = _ready_snapshots(source)
        shas = {key: _snapshot_media_sha_set(snap) for key, snap in snapshots.items()}
        assert shas["chal-azul-001"] != shas["chal-azul-002"]
        assert not (shas["chal-azul-001"] & shas["chal-azul-002"])
        assert len(mapping.media_metadata) == 6

        dry = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert dry.is_ready
        assert dry.payload["status"] == "ready"
        assert dry.payload["ready_count"] == 2
        assert dry.payload["product_count"] == 2
        assert dry.payload["conversion_plan_sha256"]
        for row in dry.payload["products"]:
            assert row["status"] == "ready"
            assert row["issues"] == []
        assert "media_evidence_unknown_file" not in json.dumps(dry.payload)
        # 重复执行字节一致（确定性；与映射输入顺序无关见下方用例）。
        again = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert again.canonical_bytes == dry.canonical_bytes

    def test_dry_run_heterogeneous_media_repeat_bytes_deterministic(
        self, tmp_path: Path
    ) -> None:
        source = _heterogeneous_media_source(tmp_path)
        # 同一事实表，但构造顺序与 canonical 输出必须无关（顺序确定性）。
        facts = _media_facts_for_product(source, "chal-azul-001") + _media_facts_for_product(
            source, "chal-azul-002"
        )
        scrambled = facts[3:] + facts[:3]
        assert [f.sha256 for f in scrambled] != [f.sha256 for f in facts]
        mapping_a = MappingDocument(**conversion_config(media_metadata=facts))
        mapping_b = MappingDocument(**conversion_config(media_metadata=scrambled))
        assert mapping_a == mapping_b
        assert mapping_sha256(mapping_a) == mapping_sha256(mapping_b)
        first = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping_a,
        )
        second = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping_b,
        )
        assert first.is_ready
        assert first.canonical_bytes == second.canonical_bytes

    def test_each_conversion_request_receives_only_own_snapshot_media(
        self, tmp_path: Path
    ) -> None:
        """每个 ConversionRequest 只收到其 SourceProductSnapshot.media_entries
        SHA 集合对应的元数据，顺序确定（按 sha256 升序）；映射输入顺序无关。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )

        source = _heterogeneous_media_source(tmp_path)
        facts = _media_facts_for_product(source, "chal-azul-001") + _media_facts_for_product(
            source, "chal-azul-002"
        )
        mapping = MappingDocument(
            **conversion_config(media_metadata=facts[3:] + facts[:3])
        )
        snapshots = _ready_snapshots(source)
        assert set(snapshots) == {"chal-azul-001", "chal-azul-002"}
        for key, snapshot in sorted(snapshots.items()):
            own = _snapshot_media_sha_set(snapshot)
            subset = mapping.media_metadata_for_snapshot(snapshot)
            assert {fact.sha256 for fact in subset} == own
            # 顺序确定：按 sha256 升序（与构造输入顺序无关）。
            assert [fact.sha256 for fact in subset] == sorted(own)
            # 直接构造 ConversionRequest：只含本 snapshot SHA 集合的元数据。
            conversion = convert_product(
                ConversionRequest(
                    snapshot=snapshot,
                    **mapping.conversion_config_for_snapshot(snapshot),
                )
            )
            assert conversion.status is ConversionStatus.READY, (
                key,
                [(i.code, i.field) for i in conversion.issues],
            )
            assert conversion.media_plan is not None
            assert conversion.sku_request is not None

    def test_out_of_tree_media_metadata_fails_closed_at_orchestration_entry(
        self, tmp_path: Path
    ) -> None:
        """映射中不存在于整棵源树的 metadata 必须在统一编排入口整体 fail-closed
        （dry-run 与 apply 同语义），不得静默吞掉真正未知项。"""
        from commerce_ops.application.migration.product_v1.conversion import MediaMetadataFact

        source = _heterogeneous_media_source(tmp_path)
        stray = MediaMetadataFact(
            sha256=_sha256(b"stray-media-file-not-in-tree"),
            image_format="png",
            width=1,
            height=1,
        )
        mapping = MappingDocument(
            **conversion_config(
                media_metadata=(
                    _media_facts_for_product(source, "chal-azul-001")
                    + _media_facts_for_product(source, "chal-azul-002")
                    + (stray,)
                )
            )
        )
        for _round in range(2):  # 确定性：重复执行同错误、同 details。
            with pytest.raises(InvalidArgumentError) as excinfo:
                run_dry_run(
                    source_products_root=os.fspath(source),
                    target_data_root=os.fspath(tmp_path / "hint"),
                    mapping=mapping,
                )
            assert excinfo.value.details["field"] == "media_metadata"
            assert excinfo.value.details["reason"] == REASON_MEDIA_METADATA_OUT_OF_TREE
            assert excinfo.value.details["count"] == 1
            # 公开错误不回显 stray sha/源正文。
            assert stray.sha256 not in str(excinfo.value)

    def test_apply_entry_fails_closed_before_executor_for_out_of_tree_metadata(
        self, tmp_path: Path
    ) -> None:
        """apply 入口对真正未知 metadata 整体 fail-closed：在执行器被调用前拒绝
        （零目标写、零 executor 副作用）。"""
        from commerce_ops.application.migration.product_v1.conversion import MediaMetadataFact

        source = _heterogeneous_media_source(tmp_path)
        stray = MediaMetadataFact(
            sha256=_sha256(b"stray-media-file-not-in-tree"),
            image_format="png",
            width=1,
            height=1,
        )
        mapping = MappingDocument(
            **conversion_config(
                media_metadata=(
                    _media_facts_for_product(source, "chal-azul-001")
                    + _media_facts_for_product(source, "chal-azul-002")
                    + (stray,)
                )
            )
        )
        stack = _make_stack(tmp_path / "t1")
        calls: list[object] = []

        class RecordingExecutor:
            @property
            def data_root(self) -> str:
                return stack.paths.real_data_root

            def execute(self, request: object) -> object:
                calls.append(request)
                raise AssertionError("executor must not be reached")

        with pytest.raises(InvalidArgumentError) as excinfo:
            apply_one_target(
                executor=RecordingExecutor(),  # type: ignore[arg-type]
                source_products_root=os.fspath(source),
                mapping=mapping,
                context=_admin_context(),
            )
        assert excinfo.value.details["reason"] == REASON_MEDIA_METADATA_OUT_OF_TREE
        assert excinfo.value.details["count"] == 1
        assert calls == []

    def test_apply_request_scope_deterministic_no_swallowed_metadata(
        self, tmp_path: Path
    ) -> None:
        """apply/report 路径：同一整树 MappingDocument（全部 metadata 均在源树内）
        时，apply 请求携带确定性的整树媒体作用域（每个声明 sha 都被验证在树内，
        绝不静默吞掉）；product_keys 覆盖全部 READY 商品。"""
        source = _heterogeneous_media_source(tmp_path)
        mapping = _whole_tree_mapping(source)
        stack = _make_stack(tmp_path / "t1")
        captured: list[OfflineMigrationRequest] = []

        class RecordingExecutor:
            @property
            def data_root(self) -> str:
                return stack.paths.real_data_root

            def execute(self, request: OfflineMigrationRequest) -> MigrationApplyResult:
                captured.append(request)
                return MigrationApplyResult(
                    status=MigrationApplyStatus.COMPLETED,
                    run_id="run-recorded-1",
                    product_count=2,
                    completed_products=2,
                )

        outcome = apply_one_target(
            executor=RecordingExecutor(),  # type: ignore[arg-type]
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=_admin_context(),
        )
        assert outcome.status == MigrationApplyStatus.COMPLETED
        assert len(captured) == 1
        request = captured[0]
        assert request.product_keys == ("chal-azul-001", "chal-azul-002")
        # 整树媒体作用域逐字节确定性：与映射事实表一致（进入执行器前全部
        # 已验证在源树内；没有真正未知项被静默吞掉）。
        assert set(request.media_metadata) == set(mapping.media_metadata)
        assert {fact.sha256 for fact in request.media_metadata} == {
            fact.sha256 for fact in mapping.media_metadata
        }

    def test_direct_product_v1_conversion_unknown_media_semantics_unchanged(
        self, tmp_path: Path
    ) -> None:
        """直接调用 product_v1.convert_product 的既有未知媒体元数据拒绝语义不变
        （真正未知 metadata 仍按单商品 fail-closed 拒绝）。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )

        source = _heterogeneous_media_source(tmp_path)
        snap = _ready_snapshots(source)["chal-azul-001"]
        from commerce_ops.application.migration.product_v1.conversion import MediaMetadataFact

        stray_fact = MediaMetadataFact(
            sha256=_sha256(b"media-not-in-this-snapshot"),
            image_format="png",
            width=1,
            height=1,
        )
        mapping_with_stray = MappingDocument(
            **conversion_config(
                media_metadata=(
                    _media_facts_for_product(source, "chal-azul-001") + (stray_fact,)
                )
            )
        )
        # 直接单商品转换 + 请求内带一个不属于该 snapshot 的 metadata → 既有语义：
        # 稳定 blocked（media_evidence_unknown_file），不会静默忽略。
        blocked = convert_product(
            ConversionRequest(snapshot=snap, **mapping_with_stray.conversion_config())
        )
        assert blocked.status is ConversionStatus.BLOCKED
        assert "media_evidence_unknown_file" in [issue.code for issue in blocked.issues]
        # 同一 snapshot 只带自己子集 → READY（修复只发生在统一编排的请求构造面）。
        ready = convert_product(
            ConversionRequest(
                snapshot=snap,
                **mapping_with_stray.conversion_config_for_snapshot(snap),
            )
        )
        assert ready.status is ConversionStatus.READY


class TestAttributeRuleScopeDeterministic:
    """S7-04 属性规则作用域修复回归：MappingDocument 持有整树 field_rules 与
    supplementary_rules，但每个 ConversionRequest 只接收当前商品 product.json
    attributes 中实际存在 legacy_key 的规则；真正未知规则（整棵源树任一商品都
    没有该属性）在统一编排入口整体 fail-closed，不静默吞掉；直接调用
    product_v1.convert_product 的既有缺失属性规则拒绝语义不变。

    只使用 tmp_path 合成源；不读取正式运行态/secrets/媒体/日志。
    """

    def test_dry_run_heterogeneous_attributes_ready_no_cross_product_rule(
        self, tmp_path: Path
    ) -> None:
        """两个商品属性键集合互不相同、同一整树 MappingDocument：dry-run 必须
        全部 ready，另一商品的规则绝不能造成 attribute_value_missing。"""
        source = _heterogeneous_attribute_source(tmp_path)
        mapping = _whole_tree_attribute_mapping()
        # 断言 fixture 前提：两商品属性键集合互不相交，规则并集覆盖两者。
        snapshots = _ready_snapshots(source)
        assert set(snapshots) == {"chal-azul-001", "chal-azul-002"}
        keys = {key: _snapshot_attribute_key_set(snap) for key, snap in snapshots.items()}
        assert keys["chal-azul-001"] == {"main_material", "color_name"}
        assert keys["chal-azul-002"] == {"tejido", "cuello"}
        assert not (keys["chal-azul-001"] & keys["chal-azul-002"])
        assert {r.legacy_key for r in mapping.field_rules} == {
            "main_material", "color_name", "tejido"}
        assert {r.legacy_key for r in mapping.supplementary_rules} == {"cuello"}

        dry = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert dry.is_ready
        assert dry.payload["status"] == "ready"
        assert dry.payload["ready_count"] == 2
        assert dry.payload["product_count"] == 2
        assert dry.payload["conversion_plan_sha256"]
        for row in dry.payload["products"]:
            assert row["status"] == "ready"
            assert row["issues"] == []
        assert "attribute_value_missing" not in json.dumps(dry.payload)
        # 重复执行字节一致（确定性）。
        again = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping,
        )
        assert again.canonical_bytes == dry.canonical_bytes

    def test_dry_run_heterogeneous_attributes_repeat_bytes_deterministic(
        self, tmp_path: Path
    ) -> None:
        """同一整树映射事实，但规则输入顺序打乱 → 映射身份与 dry-run 输出字节
        都不变（作用域筛选与排序确定，与构造输入顺序无关）。"""
        source = _heterogeneous_attribute_source(tmp_path)
        base = _whole_tree_attribute_mapping()
        scrambled_rules = base.field_rules[1:] + base.field_rules[:1]
        assert [r.legacy_key for r in scrambled_rules] != [
            r.legacy_key for r in base.field_rules
        ]
        mapping_b = MappingDocument(
            product_type_mappings=base.product_type_mappings,
            status_mappings=base.status_mappings,
            dimension_mappings=base.dimension_mappings,
            style_code_mappings=base.style_code_mappings,
            field_rules=scrambled_rules,
            supplementary_rules=base.supplementary_rules,
            media_metadata=base.media_metadata,
            name_localized_key=base.name_localized_key,
        )
        assert base == mapping_b
        assert mapping_sha256(base) == mapping_sha256(mapping_b)
        first = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=base,
        )
        second = run_dry_run(
            source_products_root=os.fspath(source),
            target_data_root=os.fspath(tmp_path / "hint"),
            mapping=mapping_b,
        )
        assert first.is_ready
        assert first.canonical_bytes == second.canonical_bytes

    def test_each_conversion_request_receives_only_own_attribute_rules(
        self, tmp_path: Path
    ) -> None:
        """每个 ConversionRequest 只收到当前商品 product.json attributes 已存在
        legacy_key 的 field_rules/supplementary_rules，顺序确定（== 整树 canonical
        顺序在该子集上的投影，与构造输入顺序无关）。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )

        source = _heterogeneous_attribute_source(tmp_path)
        base = _whole_tree_attribute_mapping()
        mapping = MappingDocument(
            product_type_mappings=base.product_type_mappings,
            status_mappings=base.status_mappings,
            dimension_mappings=base.dimension_mappings,
            style_code_mappings=base.style_code_mappings,
            field_rules=base.field_rules[1:] + base.field_rules[:1],
            supplementary_rules=base.supplementary_rules,
            media_metadata=base.media_metadata,
            name_localized_key=base.name_localized_key,
        )
        snapshots = _ready_snapshots(source)
        assert set(snapshots) == {"chal-azul-001", "chal-azul-002"}
        for key, snapshot in sorted(snapshots.items()):
            own_keys = _snapshot_attribute_key_set(snapshot)
            field = mapping.field_rules_for_snapshot(snapshot)
            supp = mapping.supplementary_rules_for_snapshot(snapshot)
            # 只含本商品 attributes 内存在的 legacy_key；其余商品规则绝不进入。
            assert {r.legacy_key for r in field} == (
                {"main_material", "color_name"} if key == "chal-azul-001" else {"tejido"}
            )
            assert {r.legacy_key for r in supp} == (
                set() if key == "chal-azul-001" else {"cuello"}
            )
            assert all(r.legacy_key in own_keys for r in (*field, *supp))
            # 顺序确定：canonical 字节升序（legacy_key 不相同时即按 legacy_key）。
            assert [r.legacy_key for r in field] == sorted(
                r.legacy_key for r in field
            )
            assert [r.legacy_key for r in supp] == sorted(
                r.legacy_key for r in supp
            )
            # 直接构造 ConversionRequest：只含本商品规则子集 → READY。
            conversion = convert_product(
                ConversionRequest(
                    snapshot=snapshot,
                    **mapping.conversion_config_for_snapshot(snapshot),
                )
            )
            assert conversion.status is ConversionStatus.READY, (
                key,
                [(i.code, i.field) for i in conversion.issues],
            )
            assert conversion.product is not None
            assert conversion.media_plan is not None
            assert conversion.sku_request is not None

    def test_out_of_tree_field_rule_fails_closed_at_orchestration_entry(
        self, tmp_path: Path
    ) -> None:
        """映射中不存在于整棵源树的 field 规则必须在统一编排入口整体 fail-closed
        （dry-run），不得静默吞掉真正未知规则。"""
        source = _heterogeneous_attribute_source(tmp_path)
        base = _whole_tree_attribute_mapping()
        stray = _rule("estampado", "main_material")  # 任一商品都没有该属性
        mapping = MappingDocument(
            product_type_mappings=base.product_type_mappings,
            status_mappings=base.status_mappings,
            dimension_mappings=base.dimension_mappings,
            style_code_mappings=base.style_code_mappings,
            field_rules=base.field_rules + (stray,),
            supplementary_rules=base.supplementary_rules,
            media_metadata=base.media_metadata,
            name_localized_key=base.name_localized_key,
        )
        for _round in range(2):  # 确定性：重复执行同错误、同 details。
            with pytest.raises(InvalidArgumentError) as excinfo:
                run_dry_run(
                    source_products_root=os.fspath(source),
                    target_data_root=os.fspath(tmp_path / "hint"),
                    mapping=mapping,
                )
            assert excinfo.value.details["field"] == "field_rules"
            assert (
                excinfo.value.details["reason"] == REASON_ATTRIBUTE_RULE_OUT_OF_TREE
            )
            assert excinfo.value.details["count"] == 1
            # 公开错误不回显 stray legacy_key/源正文。
            assert "estampado" not in str(excinfo.value)

    def test_out_of_tree_supplementary_rule_fails_closed_at_orchestration_entry(
        self, tmp_path: Path
    ) -> None:
        """supplementary 规则的同一整体 fail-closed 语义（field 先校验；只有
        field 规则都在树内时才轮到 supplementary）。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            LegacySupplementaryRule,
        )

        source = _heterogeneous_attribute_source(tmp_path)
        base = _whole_tree_attribute_mapping()
        stray = LegacySupplementaryRule(
            legacy_key="marca", key="marca", name_es="Marca", value_unwrap=True
        )
        mapping = MappingDocument(
            product_type_mappings=base.product_type_mappings,
            status_mappings=base.status_mappings,
            dimension_mappings=base.dimension_mappings,
            style_code_mappings=base.style_code_mappings,
            field_rules=base.field_rules,
            supplementary_rules=base.supplementary_rules + (stray,),
            media_metadata=base.media_metadata,
            name_localized_key=base.name_localized_key,
        )
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_dry_run(
                source_products_root=os.fspath(source),
                target_data_root=os.fspath(tmp_path / "hint"),
                mapping=mapping,
            )
        assert excinfo.value.details["field"] == "supplementary_rules"
        assert excinfo.value.details["reason"] == REASON_ATTRIBUTE_RULE_OUT_OF_TREE
        assert excinfo.value.details["count"] == 1
        assert "marca" not in str(excinfo.value)
        # 两表同时含 stray → field 先校验（顺序确定）。
        both = MappingDocument(
            product_type_mappings=base.product_type_mappings,
            status_mappings=base.status_mappings,
            dimension_mappings=base.dimension_mappings,
            style_code_mappings=base.style_code_mappings,
            field_rules=base.field_rules + (_rule("estampado", "main_material"),),
            supplementary_rules=base.supplementary_rules + (stray,),
            media_metadata=base.media_metadata,
            name_localized_key=base.name_localized_key,
        )
        with pytest.raises(InvalidArgumentError) as excinfo:
            run_dry_run(
                source_products_root=os.fspath(source),
                target_data_root=os.fspath(tmp_path / "hint"),
                mapping=both,
            )
        assert excinfo.value.details["field"] == "field_rules"

    def test_apply_entry_fails_closed_before_executor_for_out_of_tree_rule(
        self, tmp_path: Path
    ) -> None:
        """apply 入口对真正未知属性规则整体 fail-closed：在执行器被调用前拒绝
        （零目标写、零 executor 副作用）。"""
        source = _heterogeneous_attribute_source(tmp_path)
        base = _whole_tree_attribute_mapping()
        mapping = MappingDocument(
            product_type_mappings=base.product_type_mappings,
            status_mappings=base.status_mappings,
            dimension_mappings=base.dimension_mappings,
            style_code_mappings=base.style_code_mappings,
            field_rules=base.field_rules + (_rule("estampado", "main_material"),),
            supplementary_rules=base.supplementary_rules,
            media_metadata=base.media_metadata,
            name_localized_key=base.name_localized_key,
        )
        stack = _make_stack(tmp_path / "t1")
        calls: list[object] = []

        class RecordingExecutor:
            @property
            def data_root(self) -> str:
                return stack.paths.real_data_root

            def execute(self, request: object) -> object:
                calls.append(request)
                raise AssertionError("executor must not be reached")

        with pytest.raises(InvalidArgumentError) as excinfo:
            apply_one_target(
                executor=RecordingExecutor(),  # type: ignore[arg-type]
                source_products_root=os.fspath(source),
                mapping=mapping,
                context=_admin_context(),
            )
        assert excinfo.value.details["field"] == "field_rules"
        assert excinfo.value.details["reason"] == REASON_ATTRIBUTE_RULE_OUT_OF_TREE
        assert excinfo.value.details["count"] == 1
        assert calls == []

    def test_apply_request_scope_deterministic_no_swallowed_rules(
        self, tmp_path: Path
    ) -> None:
        """apply/report 路径：同一整树 MappingDocument（全部规则 legacy_key 都在源
        树内）时，apply 请求携带确定性的整树规则作用域（每个声明规则都在进入执行器
        前被验证在树内，绝不静默吞掉）；product_keys 覆盖全部 READY 商品。"""
        source = _heterogeneous_attribute_source(tmp_path)
        mapping = _whole_tree_attribute_mapping()
        stack = _make_stack(tmp_path / "t1")
        captured: list[OfflineMigrationRequest] = []

        class RecordingExecutor:
            @property
            def data_root(self) -> str:
                return stack.paths.real_data_root

            def execute(self, request: OfflineMigrationRequest) -> MigrationApplyResult:
                captured.append(request)
                return MigrationApplyResult(
                    status=MigrationApplyStatus.COMPLETED,
                    run_id="run-recorded-1",
                    product_count=2,
                    completed_products=2,
                )

        outcome = apply_one_target(
            executor=RecordingExecutor(),  # type: ignore[arg-type]
            source_products_root=os.fspath(source),
            mapping=mapping,
            context=_admin_context(),
        )
        assert outcome.status == MigrationApplyStatus.COMPLETED
        assert len(captured) == 1
        request = captured[0]
        assert request.product_keys == ("chal-azul-001", "chal-azul-002")
        # 整树规则作用域进入执行器前全部已验证在源树内；没有真正未知规则被静默
        # 吞掉（与映射声明集逐字节一致）。
        assert {r.legacy_key for r in request.field_rules} == {
            r.legacy_key for r in mapping.field_rules
        }
        assert {r.legacy_key for r in request.supplementary_rules} == {
            r.legacy_key for r in mapping.supplementary_rules
        }
        assert {r.legacy_key for r in request.field_rules} == {
            "main_material", "color_name", "tejido"}
        assert {r.legacy_key for r in request.supplementary_rules} == {"cuello"}

    def test_direct_product_v1_conversion_missing_rule_semantics_unchanged(
        self, tmp_path: Path
    ) -> None:
        """直接调用 product_v1.convert_product 的既有缺失属性规则拒绝语义不变
        （请求内带一个不属于该商品 attributes 的规则仍按单商品 fail-closed 拒绝）。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )

        source = _heterogeneous_attribute_source(tmp_path)
        snap = _ready_snapshots(source)["chal-azul-001"]
        mapping = _whole_tree_attribute_mapping()
        # 直接单商品转换 + 请求内带整树规则（含仅属于 chal-azul-002 的规则）→
        # 既有语义：稳定 blocked（attribute_value_missing），不会静默忽略。
        blocked = convert_product(
            ConversionRequest(snapshot=snap, **mapping.conversion_config())
        )
        assert blocked.status is ConversionStatus.BLOCKED
        assert "attribute_value_missing" in [issue.code for issue in blocked.issues]
        # 同一 snapshot 只带自己子集 → READY（修复只发生在统一编排的请求构造面）。
        ready = convert_product(
            ConversionRequest(
                snapshot=snap,
                **mapping.conversion_config_for_snapshot(snap),
            )
        )
        assert ready.status is ConversionStatus.READY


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


_TS = "2026-01-01T00:00:00.000000+00:00"
_TS2 = "2026-02-02T00:00:00.000000+00:00"
_SHA64 = "a" * 64

#: 迁移夹具源中的既有 SKU（apply 后确定性存在，供 FK 指向 sku_assignments）。
_MIGRATED_SKU = "CHA-0001-EST-AZU-M"


def _insert_rows(target: Path, rows: list[tuple[str, tuple[str, ...], tuple[object, ...]]]) -> None:
    """按顺序插入一组合法业务行（测试夹具；行内满足 NOT NULL/CHECK/trigger，
    FK 指向迁移既有行或同一闭包内先插入的锚点行）。"""
    conn = sqlite3.connect(os.fspath(target / "db" / "commerce-ops.sqlite3"))
    try:
        for table, columns, values in rows:
            conn.execute(
                f'INSERT INTO "{table}" ({", ".join(columns)}) VALUES ({", ".join("?" for _ in columns)})',
                values,
            )
        conn.commit()
    finally:
        conn.close()


def _update(target: Path, sql: str) -> None:
    _sqlite_update(target / "db" / "commerce-ops.sqlite3", sql)


# 空表族（干净迁移目标零行）的代表性合法业务行闭包。每个参数 =
# (family, 期望 row_extra 的 family 代表表, 插入闭包)。
FAMILY_INSERT_CASES = [
    pytest.param(
        "intake",
        "intake_sessions",
        [
            (
                "intake_sessions",
                ("session_id", "version", "mutation_id", "canonical_document"),
                ("sess-1", 1, None, '{"schema_version":1}'),
            )
        ],
        id="intake",
    ),
    pytest.param(
        "gallery-hero-media",
        "media_asset_facts",
        [
            (
                "media_asset_facts",
                ("sha256", "image_format", "width", "height", "byte_size", "created_at"),
                (_SHA64, "png", 100, 100, 10, _TS),
            )
        ],
        id="gallery-hero-media",
    ),
    pytest.param(
        "inventory-cost",
        "purchase_cost_records",
        [
            (
                "purchase_cost_records",
                (
                    "cost_record_id",
                    "internal_sku",
                    "amount",
                    "currency",
                    "effective_at",
                    "recorded_by",
                    "reason",
                    "created_at",
                    "receipt_reference",
                    "set_as_current",
                ),
                ("cost-1", _MIGRATED_SKU, 100, "CLP", _TS, "operator", "initial", _TS, None, 0),
            )
        ],
        id="inventory-cost",
    ),
    pytest.param(
        "allocation-reconciliation",
        "channel_allocations",
        [
            (
                "channel_accounts",
                (
                    "channel_account_key",
                    "channel",
                    "display_name",
                    "status",
                    "credential_ref",
                    "config_profile",
                    "created_at",
                ),
                ("fx-acc-allocation", "mercado_libre", "fx", "enabled", "cred-1", "{}", _TS),
            ),
            (
                "channel_allocations",
                (
                    "internal_sku",
                    "channel_account_key",
                    "confirmed_quantity",
                    "unknown_exposure_quantity",
                    "writer_type",
                    "writer_id",
                    "writer_state",
                ),
                (_MIGRATED_SKU, "fx-acc-allocation", 0, 0, "plan", "plan-1", "active"),
            ),
        ],
        id="allocation-reconciliation",
    ),
    pytest.param(
        "channel",
        "channel_accounts",
        [
            (
                "channel_accounts",
                (
                    "channel_account_key",
                    "channel",
                    "display_name",
                    "status",
                    "credential_ref",
                    "config_profile",
                    "created_at",
                ),
                ("acc-1", "mercado_libre", "acc-1", "enabled", "cred-1", "{}", _TS),
            )
        ],
        id="channel",
    ),
    pytest.param(
        "channel",
        "channel_price_records",
        [
            (
                "channel_accounts",
                (
                    "channel_account_key",
                    "channel",
                    "display_name",
                    "status",
                    "credential_ref",
                    "config_profile",
                    "created_at",
                ),
                ("fx-acc-price", "mercado_libre", "fx", "enabled", "cred-1", "{}", _TS),
            ),
            (
                "channel_price_records",
                (
                    "channel_account_key",
                    "channel",
                    "internal_sku",
                    "price_record_seq",
                    "amount",
                    "currency",
                    "set_by",
                    "occurred_at",
                    "note",
                ),
                ("fx-acc-price", "mercado_libre", _MIGRATED_SKU, 1, 1, "CLP", "operator", _TS, None),
            ),
        ],
        id="channel-price",
    ),
    pytest.param(
        "users",
        "users",
        [
            (
                "users",
                (
                    "username",
                    "role",
                    "enabled",
                    "created_at",
                    "created_by",
                    "updated_at",
                    "updated_by",
                ),
                ("operator-x", "viewer", 1, _TS, "system:seed", _TS, "system:seed"),
            )
        ],
        id="users",
    ),
    pytest.param(
        "channel-media-uploads",
        "channel_media_uploads",
        [
            (
                "channel_media_uploads",
                (
                    "upload_id",
                    "channel_account_key",
                    "media_id",
                    "sha256",
                    "status",
                    "created_at",
                    "updated_at",
                    "external_picture_id",
                    "failure_kind",
                ),
                ("up-0001", "acc-1", "media-1", _SHA64, "pending", _TS, _TS, None, None),
            )
        ],
        id="channel-media-uploads",
    ),
]

# 迁移已产出的业务行（product/SKU/ledger/mutation 家族）：修改一个合法业务字段。
FAMILY_UPDATE_CASES = [
    pytest.param(
        "product_revisions", "change_reason",
        "UPDATE product_revisions SET change_reason = 'review-drift'",
        id="product",
    ),
    pytest.param(
        "mutation_journal", "operation",
        "UPDATE mutation_journal SET operation = 'product.apply.reviewed' "
        "WHERE mutation_id = (SELECT mutation_id FROM mutation_journal ORDER BY mutation_id LIMIT 1)",
        id="mutation",
    ),
    pytest.param(
        "sku_counters", "last_product_number",
        "UPDATE sku_counters SET last_product_number = last_product_number + 1",
        id="sku",
    ),
    pytest.param(
        "inventory_balances", "on_hand",
        "UPDATE inventory_balances SET on_hand = on_hand + 1",
        id="inventory-ledger",
    ),
]

# 纯时间列变化（同内容、不同 wall-clock）必须零差异。
TIME_ONLY_CASES = [
    pytest.param("product_revisions", "created_at", id="product-time"),
    pytest.param("mutation_journal", "updated_at", id="mutation-time"),
    pytest.param("sku_counters", "updated_at", id="sku-time"),
    pytest.param("inventory_balances", "updated_at", id="ledger-time"),
]


def _family_closure(table: str) -> list[tuple[str, tuple[str, ...], tuple[object, ...]]]:
    """取 FAMILY_INSERT_CASES 中包含指定表的闭包行（测试夹具）。"""
    for _family, _table, rows in _insert_case_values():
        for row in rows:
            if row[0] == table:
                return [row]
    raise AssertionError(f"no fixture row for {table}")


def _insert_case_values() -> list[tuple[str, str, list[tuple[str, tuple[str, ...], tuple[object, ...]]]]]:
    cases: list[tuple[str, str, list[tuple[str, tuple[str, ...], tuple[object, ...]]]]] = []
    for param in FAMILY_INSERT_CASES:
        family, expected_table, rows = param.values
        cases.append((family, expected_table, rows))
    return cases


class TestSnapshotSchemaCompleteness:
    """快照投影词表与历史 schema 16 的完整**业务**表集一致（§6.3）。

    排除非业务行面：schema_migrations/audit_events（台账/审计）与
    write_authorization（schema 17 追加的系统授权元数据，属 enable-writes
    产物而非旧业务数据）。此项刻意构建 schema 16；较新的业务表不属于 v16
    迁移快照合同，不能据此推断它们已纳入快照复制。"""

    def test_snapshot_tables_cover_all_v16_business_tables(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from commerce_ops.application.migration.unified.snapshot import _SNAPSHOT_TABLES
        from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
        from commerce_ops.infrastructure.sqlite import migrations as migrations_module

        registry = migrations_module.get_migrations()
        monkeypatch.setattr(migrations_module, "get_migrations", lambda: registry[:16])
        db_path = tmp_path / "schema.sqlite3"
        SQLiteDatabase(os.fspath(db_path)).migrate()
        assert SQLiteDatabase(os.fspath(db_path)).schema_version() == 16
        conn = _db_connection(db_path)
        try:
            all_tables = {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                    " AND name NOT LIKE 'sqlite_%'"
                )
            }
        finally:
            conn.close()
        # 排除非业务行面：台账表（schema 校验承担）、审计事件（计数面）与
        # write_authorization（schema 17 追加，仅在迁移完成后 Admin enable-writes
        # 时才写入活动授权；属系统授权元数据而非旧业务数据，不在迁移/快照复制面，
        # 迁移目标授权表仍由目标守卫保证为空）。
        expected = all_tables - {
            "schema_migrations",
            "audit_events",
            "write_authorization",
        }
        projected = {spec["table"] for spec in _SNAPSHOT_TABLES}
        # Product structure intents were added after v16 and are explicitly included by
        # the current snapshot contract. No other post-v16 table is treated as copied.
        assert projected - {"product_structure_intents"} == expected
        assert "product_structure_intents" in projected
        # 词法护栏：投影列不得含 wall-clock/时间锚列；JSON 文本列已在词表中登记。
        wall_clock = ("created_at", "updated_at", "completed_at", "occurred_at")
        for spec in _SNAPSHOT_TABLES:
            for column in spec["columns"]:
                assert not column.endswith("_at"), (spec["table"], column)
                assert column not in wall_clock, (spec["table"], column)
                if column.endswith("_json") or column == "canonical_document":
                    assert column in spec["json_columns"]
            assert spec["order"]
            assert set(spec["order"]).issubset(set(spec["columns"]))


class TestBusinessTableFamilyCoverage:
    """§6.3 全 v16 业务表族进入规范化快照：意外行/字段漂移必须被发现，
    纯 wall-clock 变化必须零差异（40 张业务表投影全覆盖的代表性反例）。
    对 FK 归属复杂、无法单行构造合法内容的表族（listing/observed/job 等），
    verify 的 SQLite 三查以 foreign_key_violation fail-closed；凡能构造合法行
    的表族在 compare 层给出 row_extra/field_drift。"""

    @pytest.mark.parametrize(
        "family,expected_table,rows", [c.values for c in FAMILY_INSERT_CASES],
        ids=[c.id for c in FAMILY_INSERT_CASES],
    )
    def test_unexpected_row_in_family_is_listed(
        self,
        tmp_path: Path,
        source_with_two_products: Path,
        family: str,
        expected_table: str,
        rows: list[tuple[str, tuple[str, ...], tuple[object, ...]]],
    ) -> None:
        del family
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        # 目标 T2 出现本应空表族的合法业务行（未解释业务事实 → 必须被比对）。
        _insert_rows(t2.target_path, rows)
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        assert verify_b.payload["status"] == "verified"
        compare = compare_targets(verify_a, verify_b)
        assert not compare.identical
        assert any(
            difference.code == "row_extra" and difference.table == expected_table
            for difference in compare.differences
        )

    @pytest.mark.parametrize("table,field,sql", FAMILY_UPDATE_CASES)
    def test_business_field_drift_on_migrated_rows_is_listed(
        self,
        tmp_path: Path,
        source_with_two_products: Path,
        table: str,
        field: str,
        sql: str,
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        _update(t2.target_path, sql)
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        compare = compare_targets(verify_a, verify_b)
        assert not compare.identical
        assert any(
            difference.code == "field_drift"
            and difference.table == table
            and difference.field == field
            for difference in compare.differences
        )

    @pytest.mark.parametrize("table,column", TIME_ONLY_CASES)
    def test_wall_clock_change_only_never_drifts(
        self,
        tmp_path: Path,
        source_with_two_products: Path,
        table: str,
        column: str,
    ) -> None:
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        _update(
            t2.target_path,
            f"UPDATE {table} SET {column} = '2099-01-01T00:00:00.000000+00:00'",
        )
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        assert (
            verify_a.business_snapshot.canonical_bytes
            == verify_b.business_snapshot.canonical_bytes
        )
        assert compare_targets(verify_a, verify_b).identical

    @pytest.mark.parametrize(
        "table,time_column",
        [
            pytest.param("media_asset_facts", "created_at", id="media-facts"),
            pytest.param("channel_accounts", "created_at", id="channel-account"),
            pytest.param("channel_media_uploads", "updated_at", id="channel-media-upload"),
        ],
    )
    def test_symmetric_row_wall_clock_diff_never_drifts(
        self,
        tmp_path: Path,
        source_with_two_products: Path,
        table: str,
        time_column: str,
    ) -> None:
        """同一合法行对称写入两个目标（业务面一致、仅 wall-clock 不同）→
        快照字节一致、compare 零差异（时间列不参与字节比较）。

        注：media/gallery/channel 记录表族带 no-update/immutable trigger，业务
        字段的 field_drift 代表性反例由 ``FAMILY_UPDATE_CASES`` 与 users 用例
        （UPDATE 允许的行）覆盖；此处证明 wall-clock 不制造假阳性。"""
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        rows = _family_closure(table)
        row_table, row_columns, row_values = rows[0]
        assert row_table == table
        values_t2 = list(row_values)
        time_index = list(row_columns).index(time_column)
        values_t2[time_index] = _TS2
        _insert_rows(t1.target_path, [(row_table, row_columns, row_values)])
        _insert_rows(t2.target_path, [(row_table, row_columns, tuple(values_t2))])
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        assert verify_a.payload["status"] == "verified"
        assert verify_b.payload["status"] == "verified"
        assert (
            verify_a.business_snapshot.canonical_bytes
            == verify_b.business_snapshot.canonical_bytes
        )
        assert compare_targets(verify_a, verify_b).identical

    def test_non_empty_users_compared_not_ignored(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        """users（S7-01b，migration 14 表族）行参与快照比对：非空 users 的意外行/字段
        漂移在两目标间被发现（row_extra / field_drift），绝不被静默忽略。"""
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        assert pair.verify_a.business_snapshot.payload["tables"]["users"] == []
        user_row = (
            "users",
            ("username", "role", "enabled", "created_at", "created_by", "updated_at", "updated_by"),
            ("ghost-user", "viewer", 1, _TS, "system:unknown", _TS, "system:unknown"),
        )
        # T2 出现未知用户行 → row_extra。
        _insert_rows(t2.target_path, [user_row])
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        compare = compare_targets(verify_a, verify_b)
        assert not compare.identical
        assert any(
            difference.code == "row_extra" and difference.table == "users"
            for difference in compare.differences
        )
        # 同一用户行对称写入 T1 → 一致（业务值可比）；随后 T2 role 漂移 →
        # field_drift。
        _insert_rows(t1.target_path, [user_row])
        verify_a_sym = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        assert compare_targets(verify_a_sym, verify_b).identical
        _update(t2.target_path, "UPDATE users SET role = 'editor' WHERE username = 'ghost-user'")
        verify_b2 = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        compare = compare_targets(verify_a_sym, verify_b2)
        assert not compare.identical
        assert any(
            difference.code == "field_drift"
            and difference.table == "users"
            and difference.field == "role"
            for difference in compare.differences
        )

    def test_channel_media_uploads_compared_not_ignored(
        self, tmp_path: Path, source_with_two_products: Path
    ) -> None:
        """channel_media_uploads（S7-01g3 migration 16 表族）行参与快照比对：
        非空上传记录的额外行/单字段漂移在两目标间被发现（row_extra /
        field_drift），绝不被静默忽略；两目标空表本身保持一致。"""
        source = source_with_two_products
        t1 = _make_stack(tmp_path / "t1")
        t2 = _make_stack(tmp_path / "t2")
        pair = _clean_pair(source, t1, t2)
        assert pair.compare.identical
        assert (
            pair.verify_a.business_snapshot.payload["tables"]["channel_media_uploads"]
            == []
        )
        upload_row = (
            "channel_media_uploads",
            (
                "upload_id",
                "channel_account_key",
                "media_id",
                "sha256",
                "status",
                "created_at",
                "updated_at",
                "external_picture_id",
                "failure_kind",
            ),
            ("up-0001", "acc-1", "media-1", _SHA64, "pending", _TS, _TS, None, None),
        )
        # T2 出现未知上传记录（合法 claim pending 行）→ row_extra。
        _insert_rows(t2.target_path, [upload_row])
        verify_a = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        compare = compare_targets(verify_a, verify_b)
        assert not compare.identical
        assert any(
            difference.code == "row_extra"
            and difference.table == "channel_media_uploads"
            for difference in compare.differences
        )
        # 同一 pending 行对称写入 T1 → 业务值可比（快照一致）。
        _insert_rows(t1.target_path, [upload_row])
        verify_a_sym = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        assert compare_targets(verify_a_sym, verify_b).identical
        # 单字段漂移：两目标各自 settle 到 ready，仅 external_picture_id 不同
        # （wall-clock updated_at 不进入投影）→ field_drift，不被忽略。
        _update(
            t1.target_path,
            "UPDATE channel_media_uploads SET status = 'ready',"
            " external_picture_id = 'pic-t1' WHERE upload_id = 'up-0001'",
        )
        _update(
            t2.target_path,
            "UPDATE channel_media_uploads SET status = 'ready',"
            " external_picture_id = 'pic-t2' WHERE upload_id = 'up-0001'",
        )
        verify_a_ready = verify_target(os.fspath(t1.target_path), extra_attributed=_disk_blobs(t2))
        verify_b_ready = verify_target(os.fspath(t2.target_path), extra_attributed=_disk_blobs(t1))
        compare = compare_targets(verify_a_ready, verify_b_ready)
        assert not compare.identical
        assert any(
            difference.code == "field_drift"
            and difference.table == "channel_media_uploads"
            and difference.field == "external_picture_id"
            for difference in compare.differences
        )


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
