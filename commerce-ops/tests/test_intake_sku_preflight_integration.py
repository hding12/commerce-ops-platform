"""真实 SQLite/Files 栈上的 Intake 重复 SKU 提前阻断验收。

本文件复用 ``test_intake_apply_integration`` 的真实 ``_Stack``、Session
fixture 与 IntakeApplyService，确认 compile 在 ``begin_apply`` 之前阻断：
Session 不推进，Mutation/Product/SKU/Hero/Revision/文件侧没有副作用。随后用
修正后的正式特征在同一 Session 完成一次正常 Apply，证明阻断没有留下半状态。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from commerce_ops.application.contracts.errors import ValidationFailedError
from commerce_ops.application.intake import (
    IntakeApplyCommand,
    IntakeApplyResultStatus,
    IntakeIdentityPlan,
    VariantIdentity,
)
from commerce_ops.application.intake.compile import StyleIdentity

from test_intake_apply_integration import (  # noqa: F401
    _Stack,
    _assert_single_durable_apply,
    _command,
    _count,
    _editor_context,
    _session,
    media_contents,
    seed_review,
    standard_facts,
)


def _duplicate_sku_command(session: object) -> IntakeApplyCommand:
    """两项正式维度事实不同，但显式 SKU 特征短码相同。"""
    return IntakeApplyCommand(
        session_id=session.session_id,
        expected_version=session.version,
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=IntakeIdentityPlan(
            product_id="p-9001",
            revision_id="rev-9001",
            hero_version_id="hero-9001",
            styles=(
                # DEFAULT Style 仍走实际 default SKU basis；重复发生在 color/size
                # 的显式 feature code，而不是由 allocator 猜测或追加 suffix。
                StyleIdentity("st_1", "s-9001", "DEFAULT"),
            ),
            variants=(
                VariantIdentity(
                    "va_1", "v-9001", "rojo-m", color_code="ROJ", size_code="M"
                ),
                VariantIdentity(
                    "va_2", "v-9002", "rojo-l", color_code="ROJ", size_code="M"
                ),
            ),
        ),
        media_facts=standard_facts(media_contents()),
        warnings_confirmed=False,
        change_reason="重复 SKU 预检集成测试",
    )


def _assert_no_apply_side_effects(stack: _Stack) -> None:
    """检查 begin_apply 前所有真实持久化/文件写入面均为空。"""
    db = stack.database
    for table in (
        "mutation_journal",
        "mutation_intents",
        "product_apply_intents",
        "product_initial_hero_intents",
        "product_revisions",
        "sku_product_allocations",
        "sku_assignments",
        "hero_versions",
        "hero_version_bindings",
    ):
        assert _count(db, table) == 0, table
    assert _count(db, "audit_events") == 1  # 仅 enable_writes 审计
    assert stack.temp.reads == []
    assert stack.temp.cleanup_calls == []
    assert not list(Path(stack.paths.revisions_root).rglob("*"))
    assert not list(Path(stack.paths.staging_revisions_root).rglob("*"))
    assert not list(Path(stack.paths.media_blobs_root).rglob("*"))


def test_real_apply_duplicate_sku_blocks_before_begin_apply_and_recovers(
    tmp_path: Path,
) -> None:
    """真实 apply 入口阻断后，同一 Session 可用正确特征正常完成。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    version_before = session.version

    with pytest.raises(ValidationFailedError) as exc:
        stack.service().execute(_duplicate_sku_command(session))

    assert exc.value.details["reason"] == "sku_preflight_duplicate"
    assert [item["field"] for item in exc.value.details["fields"]] == [
        "variants[v-9001]",
        "variants[v-9002]",
    ]
    assert [item["code"] for item in exc.value.details["fields"]] == [
        "sku_preflight_duplicate",
        "sku_preflight_duplicate",
    ]
    stored = _session(stack.database)
    assert stored is not None
    assert stored.status.value == "review"
    assert stored.version == version_before
    assert stored.mutation_id is None
    assert stored.apply_plan_sha256 is None
    _assert_no_apply_side_effects(stack)

    # 编译阻断没有推进版本或冻结恢复身份；修正同一批正式特征后可正常 Apply。
    result = stack.service().execute(_command(stored))
    assert result.status is IntakeApplyResultStatus.APPLIED
    applied = _session(stack.database)
    assert applied is not None
    assert applied.status.value == "applied"
    _assert_single_durable_apply(stack.database)
