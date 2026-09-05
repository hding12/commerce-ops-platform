"""S2-04C3B 离线迁移 apply 合同层测试（DTO/确定性派生/公开面；零 IO 为主）。

只用合成内存值；不读取正式运行态；不写任何数据根。覆盖：

- ``OfflineMigrationRequest`` 构造校验与默认解释表；非法类型/重复显式键/空或
  乱序 product_keys/不安全 key/非绝对根 → 稳定拒绝且不回显输入值；
- 确定性身份派生：同输入稳定、不同输入/不同 kind 不同、64 位小写 hex、可作为
  单路径组件（token/path 合同）；
- ``conversion_plan_sha256`` 对输入顺序不敏感、重复 product_key 拒绝；
- ``MigrationApplyResult`` / ``BlockedProductSummary`` / ``TargetExpectation`` /
  ``ExpectedProductApply`` / ``TargetInspection`` 不变量与脱敏 repr；
- 状态 token 稳定（blocked/completed/already_migrated/pending_recovery_required/
  needs_review 与 target 判定 new_empty/matching_run）。
"""

from __future__ import annotations

import datetime as dt
import re

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    Source,
)
from commerce_ops.application.migration.product_v1.apply_service import (
    BlockedProductSummary,
    ExpectedProductApply,
    MigrationApplyResult,
    MigrationApplyStatus,
    OfflineMigrationRequest,
    TargetExpectation,
    TargetInspection,
    TargetVerdict,
    conversion_plan_sha256,
    derive_apply_idempotency_key,
    derive_apply_mutation_id,
    derive_apply_revision_id,
    derive_migration_run_id,
)
from commerce_ops.application.migration.product_v1.run_evidence import (
    MigrationProductEvidence,
    MigrationRunIntent,
)

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)

_HEX_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_OPAQUE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


def _sha(token: str) -> str:
    return token * 64  # type: ignore[return-value]  # 由调用方保证合法 hex 字符


def _admin() -> ExecutionContext:
    return ExecutionContext(
        actor="operator",
        source=Source.CLI,
        capabilities=list(Capability),
        request_id="req-c",
    )


def _request(**overrides: object) -> OfflineMigrationRequest:
    values: dict[str, object] = {
        "context": _admin(),
        "source_products_root": "/tmp/src-root",
        "target_data_root": "/tmp/tgt-root",
        "product_keys": ("chal-azul-001",),
    }
    values.update(overrides)
    return OfflineMigrationRequest(**values)  # type: ignore[arg-type]


class TestOfflineMigrationRequest:
    def test_defaults_and_cleaning(self) -> None:
        request = _request()
        assert request.mode.value == "apply"
        assert request.name_localized_key == "title"
        assert request.product_type_mappings == ()
        assert request.conversion_config()["name_localized_key"] == "title"
        assert repr(request) == "OfflineMigrationRequest(<redacted>)"

    def test_rejects_invalid_product_keys(self) -> None:
        with pytest.raises(InvalidArgumentError) as exc:
            _request(product_keys=())  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "empty"
        with pytest.raises(InvalidArgumentError):
            _request(product_keys=("b", "a"))  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            _request(product_keys=("a", "a"))  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError) as exc:
            _request(product_keys=("café",))  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "unsafe_legacy_key"

    def test_rejects_duplicate_explicit_mappings(self) -> None:
        from commerce_ops.application.migration.product_v1 import LegacyStatusMapping
        from core.v2 import ProductStatus

        with pytest.raises(InvalidArgumentError) as exc:
            _request(
                status_mappings=(  # type: ignore[arg-type]
                    LegacyStatusMapping(legacy_status="active", product_status=ProductStatus.ACTIVE),
                    LegacyStatusMapping(legacy_status="active", product_status=ProductStatus.ARCHIVED),
                )
            )
        assert exc.value.details["reason"] == "duplicate_key"

    def test_request_repr_never_echoes_paths_or_identities(self) -> None:
        payload = repr(_request(source_products_root="/secret/source-path"))
        assert "secret" not in payload and "source-path" not in payload


class TestIdentityDerivation:
    A = "a" * 64
    B = "b" * 64

    def test_deterministic_and_input_sensitive(self) -> None:
        base = dict(product_key="chal-azul-001", source_sha256=self.A, conversion_sha256=self.B)
        assert derive_apply_mutation_id(**base) == derive_apply_mutation_id(**base)
        changed = dict(base, conversion_sha256="c" * 64)
        assert derive_apply_mutation_id(**base) != derive_apply_mutation_id(**changed)

    def test_kinds_differ_and_tokens_safe(self) -> None:
        base = dict(product_key="chal-azul-001", source_sha256=self.A, conversion_sha256=self.B)
        values = {
            derive_apply_mutation_id(**base),
            derive_apply_revision_id(**base),
            derive_apply_idempotency_key(**base),
            derive_migration_run_id(
                source_inventory_sha256=self.A,
                source_facts_sha256=self.A,
                conversion_plan_sha256=self.B,
            ),
        }
        assert len(values) == 4
        for value in values:
            assert _HEX_TOKEN.fullmatch(value)
            assert _OPAQUE_TOKEN.fullmatch(value)

    def test_bad_sha_inputs_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError):
            derive_apply_mutation_id(product_key="k", source_sha256="x", conversion_sha256="y")


class TestCanonicalFingerprints:
    def test_conversion_plan_sha256_is_order_independent(self) -> None:
        a = ("chal-a", "a" * 64)
        b = ("chal-b", "b" * 64)
        assert conversion_plan_sha256([a, b]) == conversion_plan_sha256([b, a])

    def test_conversion_plan_sha256_rejects_duplicates(self) -> None:
        with pytest.raises(InvalidArgumentError) as exc:
            conversion_plan_sha256([("chal-a", "a" * 64), ("chal-a", "a" * 64)])
        assert exc.value.details["reason"] == "duplicate_product_key"


def _pending_item(run_id: str = "run-0001", product_key: str = "chal-azul-001") -> MigrationProductEvidence:
    return MigrationProductEvidence(
        run_id=run_id,
        product_key=product_key,
        source_sha256="a" * 64,
        conversion_sha256="b" * 64,
        mutation_id="m" * 64,
        revision_id="r" * 64,
        created_at=_T0,
    )


class TestResultAndExpectationDTOs:
    def test_blocked_result_requires_summaries(self) -> None:
        summary = BlockedProductSummary(product_key="chal-azul-001", issues=())
        result = MigrationApplyResult(
            status=MigrationApplyStatus.BLOCKED,
            product_count=1,
            blocked_products=(summary,),
        )
        assert result.status == MigrationApplyStatus.BLOCKED
        assert result.run_id is None
        assert repr(result) == "MigrationApplyResult(<redacted>)"
        assert repr(summary) == "BlockedProductSummary(<redacted>)"
        with pytest.raises(InvalidArgumentError):
            MigrationApplyResult(status=MigrationApplyStatus.BLOCKED, product_count=1)

    def test_completed_and_replay_result_shapes(self) -> None:
        completed = MigrationApplyResult(
            status=MigrationApplyStatus.COMPLETED, run_id="run-x", product_count=2, completed_products=2
        )
        assert completed.completed_products == 2
        replayed = MigrationApplyResult(
            status=MigrationApplyStatus.ALREADY_MIGRATED, run_id="run-x", product_count=2, completed_products=2
        )
        assert replayed.status == MigrationApplyStatus.ALREADY_MIGRATED
        with pytest.raises(InvalidArgumentError):
            MigrationApplyResult(status=MigrationApplyStatus.COMPLETED, run_id=None, product_count=2)
        with pytest.raises(InvalidArgumentError):
            MigrationApplyResult(
                status=MigrationApplyStatus.COMPLETED, run_id="run-x", product_count=1, completed_products=2
            )

    def test_expectation_and_inspection_invariants(self) -> None:
        run = MigrationRunIntent(
            run_id="run-x",
            source_inventory_sha256="a" * 64,
            source_facts_sha256="b" * 64,
            conversion_plan_sha256="c" * 64,
            product_count=1,
            created_at=_T0,
        )
        item = _pending_item(run_id="run-x")
        product = ExpectedProductApply(
            product_key=item.product_key,
            product_id="pid-0001",
            product_type_key="chal",
            mutation_id=item.mutation_id,
            revision_id=item.revision_id,
            source_sha256=item.source_sha256,
            conversion_sha256=item.conversion_sha256,
            payload_ref="stage-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
            product_sha256="d" * 64,
            media_manifest_sha256="e" * 64,
            sku_category_code="CHA",
            media_blob_sha256=("f" * 64,),
        )
        expectation = TargetExpectation(
            run=run, target_data_root="/tmp/migration-target", items=(item,), products=(product,)
        )
        assert expectation.run.product_count == 1
        inspection = TargetInspection(
            verdict=TargetVerdict.NEW_EMPTY, run=expectation.run, items=expectation.items
        )
        assert inspection.verdict == TargetVerdict.NEW_EMPTY
        with pytest.raises(InvalidArgumentError):
            TargetExpectation(
                run=run, target_data_root="/tmp/migration-target", items=(), products=(product,)
            )  # count mismatch
        with pytest.raises(InvalidArgumentError):
            TargetInspection(verdict="bogus", run=run, items=())


class TestStatusTokens:
    def test_migration_apply_status_tokens(self) -> None:
        assert MigrationApplyStatus.BLOCKED == "blocked"
        assert MigrationApplyStatus.COMPLETED == "completed"
        assert MigrationApplyStatus.ALREADY_MIGRATED == "already_migrated"
        assert MigrationApplyStatus.PENDING_RECOVERY_REQUIRED == "pending_recovery_required"
        assert MigrationApplyStatus.NEEDS_REVIEW == "needs_review"

    def test_target_verdict_tokens(self) -> None:
        assert TargetVerdict.NEW_EMPTY == "new_empty"
        assert TargetVerdict.MATCHING_RUN == "matching_run"
