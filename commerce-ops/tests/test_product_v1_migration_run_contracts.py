"""S2-04C3A 离线迁移运行证据：Application 层纯合同测试（run_evidence）。

覆盖（本文件零 SQLite / Files / IO，只用标准库与合同层）：

- ``MigrationRunStatus`` 只含 ``pending`` / ``completed`` / ``needs_review``；
- ``MigrationRunIntent`` / ``MigrationProductEvidence`` 为 frozen + slots 不可变
  DTO，构造即校验字段格式与跨字段不变量（初建 pending、终态形状、时间线、sha256、
  标识无空白/控制字符、product_number 正整数）；
- ``mark_completed`` / ``mark_needs_review`` 只允许 pending → 终态并返回新实例，
  反向/非 pending 一律稳定拒绝；
- ``MigrationEvidenceRepository`` 为 runtime_checkable Protocol，至少暴露
  create_run / get_run / list_items / mark_item_completed / mark_item_needs_review
  / mark_run_completed / mark_run_needs_review；
- 公开 repr/错误不回显路径、商品内容、SKU basis、正文或哈希对应内容；
- 模块与子包公共面不导入 infrastructure / cli / web / worker / 渠道。

本文件只使用 tmp_path/monkeypatch 与合成脱敏值；不读取正式运行态、媒体或凭证。
"""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.migration.product_v1 import (
    MigrationEvidenceRepository,
    MigrationProductEvidence,
    MigrationRunIntent,
    MigrationRunStatus,
)
from commerce_ops.application.migration.product_v1 import run_evidence as run_evidence_module

# ---------------------------------------------------------------- 常量

_T0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(seconds=1)
_T2 = _T0 + timedelta(seconds=2)

_H_A = "a" * 64
_H_B = "b" * 64
_H_C = "c" * 64
_H_D = "d" * 64
_H_E = "e" * 64
_H_F = "f" * 64


# ---------------------------------------------------------------- 辅助构造


def _run(**overrides: Any) -> MigrationRunIntent:
    values: dict[str, Any] = {
        "run_id": "run-0001",
        "source_inventory_sha256": _H_A,
        "source_facts_sha256": _H_B,
        "conversion_plan_sha256": _H_C,
        "product_count": 1,
        "created_at": _T0,
    }
    values.update(overrides)
    return MigrationRunIntent(**values)


def _item(**overrides: Any) -> MigrationProductEvidence:
    values: dict[str, Any] = {
        "run_id": "run-0001",
        "product_key": "cal-0001",
        "source_sha256": _H_A,
        "conversion_sha256": _H_B,
        "mutation_id": "mut-0001",
        "revision_id": "rev-0001",
        "created_at": _T0,
    }
    values.update(overrides)
    return MigrationProductEvidence(**values)


# ---------------------------------------------------------------- MigrationRunStatus


def test_run_status_enum_is_frozen_three_values() -> None:
    assert [status.value for status in MigrationRunStatus] == [
        "pending",
        "completed",
        "needs_review",
    ]
    assert MigrationRunStatus.PENDING.value == "pending"
    assert MigrationRunStatus.COMPLETED.value == "completed"
    assert MigrationRunStatus.NEEDS_REVIEW.value == "needs_review"


# ---------------------------------------------------------------- run DTO 形状


def test_run_intent_defaults_to_pending_with_aware_times() -> None:
    run = _run()
    assert run.status is MigrationRunStatus.PENDING
    assert run.run_id == "run-0001"
    assert run.source_inventory_sha256 == _H_A
    assert run.source_facts_sha256 == _H_B
    assert run.conversion_plan_sha256 == _H_C
    assert run.product_count == 1
    assert run.created_at == _T0
    assert run.updated_at == _T0  # 初建 updated_at 默认等于 created_at
    assert run.completed_at is None
    assert run.needs_review_reason is None
    assert run.created_at.tzinfo is not None
    assert run.updated_at.tzinfo is not None


def test_run_intent_accepts_controlled_terminal_states() -> None:
    completed = _run(
        status=MigrationRunStatus.COMPLETED,
        updated_at=_T1,
        completed_at=_T1,
    )
    assert completed.status is MigrationRunStatus.COMPLETED
    assert completed.completed_at == _T1
    review = _run(
        status=MigrationRunStatus.NEEDS_REVIEW,
        updated_at=_T1,
        needs_review_reason="blocked product",
    )
    assert review.status is MigrationRunStatus.NEEDS_REVIEW
    assert review.needs_review_reason == "blocked product"


@pytest.mark.parametrize(
    "case_id, kwargs, error",
    [
        # run_id 标识：空白/控制字符/空 → 拒绝
        ("run_id_space", {"run_id": "run 1"}, InvalidArgumentError),
        ("run_id_tab", {"run_id": "run\t1"}, InvalidArgumentError),
        ("run_id_newline", {"run_id": "run\n1"}, InvalidArgumentError),
        ("run_id_empty", {"run_id": "  "}, InvalidArgumentError),
        ("run_id_none", {"run_id": None}, InvalidArgumentError),
        # sha256：小写 64 hex（长短/非 hex → 拒绝；大写输入归一为小写）
        ("inventory_sha_short", {"source_inventory_sha256": "a" * 63}, InvalidArgumentError),
        ("inventory_sha_long", {"source_inventory_sha256": "a" * 65}, InvalidArgumentError),
        ("inventory_sha_nonhex", {"source_inventory_sha256": "g" * 64}, InvalidArgumentError),
        ("facts_sha_bad", {"source_facts_sha256": "z" * 64}, InvalidArgumentError),
        ("plan_sha_bad", {"conversion_plan_sha256": "x" * 64}, InvalidArgumentError),
        # product_count：正整数
        ("count_zero", {"product_count": 0}, InvalidArgumentError),
        ("count_negative", {"product_count": -1}, InvalidArgumentError),
        ("count_bool", {"product_count": True}, InvalidArgumentError),
        ("count_float", {"product_count": 2.5}, InvalidArgumentError),
        ("count_str", {"product_count": "2"}, InvalidArgumentError),
        # status：非法值
        ("status_str", {"status": "done"}, InvalidArgumentError),
        # 时间：naive / 类型错误
        ("created_naive", {"created_at": datetime(2026, 1, 1)}, InvalidArgumentError),
        ("updated_naive", {"updated_at": datetime(2026, 1, 1)}, InvalidArgumentError),
        ("created_str", {"created_at": "2026-01-01T00:00:00Z"}, InvalidArgumentError),
    ],
)
def test_run_intent_rejects_invalid_fields(
    case_id: str, kwargs: dict[str, Any], error: type[Exception]
) -> None:
    del case_id
    with pytest.raises(error):
        _run(**kwargs)


@pytest.mark.parametrize(
    "case_id, kwargs, error",
    [
        # completed 必须带 completed_at（且 >= created_at）；时间线合法
        ("completed_missing_at", {"status": MigrationRunStatus.COMPLETED}, InvalidStateError),
        (
            "completed_early_at",
            {
                "status": MigrationRunStatus.COMPLETED,
                "completed_at": _T0 - timedelta(seconds=1),
            },
            InvalidStateError,
        ),
        # 非 completed 不允许携带 completed_at
        (
            "pending_with_completed_at",
            {"completed_at": _T1},
            InvalidStateError,
        ),
        # needs_review 必须带受控 reason
        (
            "needs_review_missing_reason",
            {"status": MigrationRunStatus.NEEDS_REVIEW},
            InvalidArgumentError,
        ),
        # 非 needs_review 不允许 reason
        (
            "pending_with_reason",
            {"needs_review_reason": "nope"},
            InvalidStateError,
        ),
        (
            "completed_with_reason",
            {
                "status": MigrationRunStatus.COMPLETED,
                "completed_at": _T1,
                "needs_review_reason": "nope",
            },
            InvalidStateError,
        ),
        # updated_at 早于 created_at
        (
            "updated_early",
            {"updated_at": _T0 - timedelta(seconds=1)},
            InvalidStateError,
        ),
    ],
)
def test_run_intent_rejects_illegal_shapes(
    case_id: str, kwargs: dict[str, Any], error: type[Exception]
) -> None:
    del case_id
    with pytest.raises(error):
        _run(**kwargs)


# ---------------------------------------------------------------- item DTO 形状


def test_item_defaults_to_pending_without_completion_fields() -> None:
    item = _item()
    assert item.status is MigrationRunStatus.PENDING
    assert item.run_id == "run-0001"
    assert item.product_key == "cal-0001"
    assert item.source_sha256 == _H_A
    assert item.conversion_sha256 == _H_B
    assert item.mutation_id == "mut-0001"
    assert item.revision_id == "rev-0001"
    assert item.created_at == _T0
    assert item.updated_at == _T0
    assert item.completed_at is None
    assert item.needs_review_reason is None
    assert item.product_number is None
    assert item.product_sha256 is None
    assert item.media_manifest_sha256 is None
    assert item.sku_allocation_sha256 is None


def test_item_accepts_completed_shape_with_full_results() -> None:
    item = _item(
        status=MigrationRunStatus.COMPLETED,
        updated_at=_T1,
        completed_at=_T1,
        product_number=1,
        product_sha256=_H_C,
        media_manifest_sha256=_H_D,
        sku_allocation_sha256=_H_E,
    )
    assert item.status is MigrationRunStatus.COMPLETED
    assert item.product_number == 1
    assert item.product_sha256 == _H_C
    assert item.media_manifest_sha256 == _H_D
    assert item.sku_allocation_sha256 == _H_E


@pytest.mark.parametrize(
    "case_id, kwargs, error",
    [
        ("key_space", {"product_key": "cal 0001"}, InvalidArgumentError),
        ("key_control", {"product_key": "cal\x01"}, InvalidArgumentError),
        ("key_empty", {"product_key": ""}, InvalidArgumentError),
        ("key_none", {"product_key": None}, InvalidArgumentError),
        ("mutation_space", {"mutation_id": "mut id"}, InvalidArgumentError),
        ("mutation_control", {"mutation_id": "mut\x7f"}, InvalidArgumentError),
        ("revision_empty", {"revision_id": ""}, InvalidArgumentError),
        ("source_sha_bad", {"source_sha256": "y" * 64}, InvalidArgumentError),
        ("conversion_sha_bad", {"conversion_sha256": "w" * 64}, InvalidArgumentError),
    ],
)
def test_item_rejects_invalid_identity_fields(
    case_id: str, kwargs: dict[str, Any], error: type[Exception]
) -> None:
    del case_id
    with pytest.raises(error):
        _item(**kwargs)


def test_identity_rejects_leading_and_trailing_whitespace_not_trimmed() -> None:
    """DTO identity 必须拒绝首尾空白，不得 strip 后接受（含 Unicode 空白）。"""
    run_bad: list[tuple[str, Any]] = [
        ("run_id_leading", {"run_id": " run-0001"}),
        ("run_id_trailing", {"run_id": "run-0001 "}),
        ("run_id_unicode_leading", {"run_id": "\u2003run-0001"}),
        ("run_id_unicode_trailing", {"run_id": "run-0001\u00a0"}),
    ]
    for case_id, kwargs in run_bad:
        with pytest.raises(InvalidArgumentError) as exc_info:
            _run(**kwargs)
        assert exc_info.value.details["reason"] == "whitespace_or_control", case_id
    item_bad: list[tuple[str, Any]] = [
        ("key_leading", {"product_key": " cal-0001"}),
        ("key_trailing", {"product_key": "cal-0001 "}),
        ("mutation_leading", {"mutation_id": " mut-0001"}),
        ("mutation_trailing", {"mutation_id": "mut-0001\t"}),
        ("revision_leading", {"revision_id": " rev-0001"}),
        ("revision_trailing", {"revision_id": "rev-0001 "}),
    ]
    for case_id, kwargs in item_bad:
        with pytest.raises(InvalidArgumentError) as exc_info:
            _item(**kwargs)
        assert exc_info.value.details["reason"] == "whitespace_or_control", case_id


@pytest.mark.parametrize(
    "case_id, kwargs, error",
    [
        # completed 必须有完整完成结果
        ("completed_missing_number", {"status": MigrationRunStatus.COMPLETED, "completed_at": _T1, "updated_at": _T1}, InvalidStateError),
        ("completed_missing_sha", {"status": MigrationRunStatus.COMPLETED, "completed_at": _T1, "updated_at": _T1, "product_number": 1}, InvalidStateError),
        ("completed_missing_at", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "product_number": 1, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E}, InvalidStateError),
        ("completed_early_at", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T0 - timedelta(seconds=1), "product_number": 1, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E}, InvalidStateError),
        # 非 completed 不允许任何完成字段
        ("pending_with_number", {"product_number": 1}, InvalidStateError),
        ("pending_with_product_sha", {"product_sha256": _H_C}, InvalidStateError),
        ("pending_with_manifest_sha", {"media_manifest_sha256": _H_C}, InvalidStateError),
        ("pending_with_sku_sha", {"sku_allocation_sha256": _H_C}, InvalidStateError),
        ("pending_with_completed_at", {"completed_at": _T1}, InvalidStateError),
        # product_number 必须为正整数
        ("number_zero", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": 0, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E}, InvalidArgumentError),
        ("number_negative", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": -2, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E}, InvalidArgumentError),
        ("number_float", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": 1.5, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E}, InvalidArgumentError),
        # 完成哈希必须为合法小写 hex
        ("product_sha_bad", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": 1, "product_sha256": "X" * 64, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E}, InvalidArgumentError),
        ("manifest_sha_bad", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": 1, "product_sha256": _H_C, "media_manifest_sha256": "Y" * 64, "sku_allocation_sha256": _H_E}, InvalidArgumentError),
        ("sku_sha_bad", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": 1, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": "Z" * 64}, InvalidArgumentError),
        # needs_review 必须带受控 reason 且不得伪造完成字段
        ("needs_review_missing_reason", {"status": MigrationRunStatus.NEEDS_REVIEW}, InvalidArgumentError),
        ("needs_review_with_number", {"status": MigrationRunStatus.NEEDS_REVIEW, "needs_review_reason": "blocked", "product_number": 1}, InvalidStateError),
        # reason 只允许 needs_review 携带
        ("pending_with_reason", {"needs_review_reason": "nope"}, InvalidStateError),
        ("completed_with_reason", {"status": MigrationRunStatus.COMPLETED, "updated_at": _T1, "completed_at": _T1, "product_number": 1, "product_sha256": _H_C, "media_manifest_sha256": _H_D, "sku_allocation_sha256": _H_E, "needs_review_reason": "nope"}, InvalidStateError),
    ],
)
def test_item_rejects_illegal_shapes(
    case_id: str, kwargs: dict[str, Any], error: type[Exception]
) -> None:
    del case_id
    with pytest.raises(error):
        _item(**kwargs)


# ---------------------------------------------------------------- mark_* 状态迁移


def test_item_mark_completed_returns_new_terminal_instance() -> None:
    item = _item()
    completed = item.mark_completed(
        product_number=3,
        product_sha256=_H_C,
        media_manifest_sha256=_H_D,
        sku_allocation_sha256=_H_E,
        completed_at=_T1,
    )
    assert completed is not item  # 不可变：原实例不变
    assert item.status is MigrationRunStatus.PENDING
    assert completed.status is MigrationRunStatus.COMPLETED
    assert completed.updated_at == _T1
    assert completed.completed_at == _T1
    assert completed.product_number == 3
    assert completed.product_sha256 == _H_C
    assert completed.media_manifest_sha256 == _H_D
    assert completed.sku_allocation_sha256 == _H_E
    assert completed.needs_review_reason is None


def test_item_mark_needs_review_returns_new_terminal_instance() -> None:
    item = _item()
    review = item.mark_needs_review(reason="source product drifted", at=_T1)
    assert review is not item
    assert review.status is MigrationRunStatus.NEEDS_REVIEW
    assert review.updated_at == _T1
    assert review.needs_review_reason == "source product drifted"
    assert review.completed_at is None
    assert review.product_number is None


def test_item_mark_rejects_reverse_or_terminal_transitions() -> None:
    completed = _item().mark_completed(
        product_number=1,
        product_sha256=_H_C,
        media_manifest_sha256=_H_D,
        sku_allocation_sha256=_H_E,
        completed_at=_T1,
    )
    review = _item().mark_needs_review(reason="blocked", at=_T1)
    with pytest.raises(InvalidStateError):
        completed.mark_completed(
            product_number=1,
            product_sha256=_H_C,
            media_manifest_sha256=_H_D,
            sku_allocation_sha256=_H_E,
            completed_at=_T1,
        )
    with pytest.raises(InvalidStateError):
        completed.mark_needs_review(reason="late", at=_T1)
    with pytest.raises(InvalidStateError):
        review.mark_completed(
            product_number=1,
            product_sha256=_H_C,
            media_manifest_sha256=_H_D,
            sku_allocation_sha256=_H_E,
            completed_at=_T1,
        )
    with pytest.raises(InvalidStateError):
        review.mark_needs_review(reason="again", at=_T1)
    run = _run()
    completed_run = run.mark_completed(completed_at=_T1)
    with pytest.raises(InvalidStateError):
        completed_run.mark_needs_review(reason="late", at=_T1)
    with pytest.raises(InvalidStateError):
        completed_run.mark_completed(completed_at=_T1 + timedelta(seconds=2))


def test_run_mark_completed_requires_pending_and_timeline() -> None:
    run = _run()
    completed = run.mark_completed(completed_at=_T1)
    assert completed.status is MigrationRunStatus.COMPLETED
    assert completed.updated_at == _T1
    assert completed.completed_at == _T1
    with pytest.raises(InvalidStateError):
        run.mark_completed(completed_at=_T0 - timedelta(seconds=1))


def test_run_mark_needs_review_requires_reason_and_pending() -> None:
    run = _run()
    review = run.mark_needs_review(reason="source root drifted", at=_T1)
    assert review.status is MigrationRunStatus.NEEDS_REVIEW
    assert review.updated_at == _T1
    assert review.needs_review_reason == "source root drifted"
    with pytest.raises(InvalidArgumentError):
        run.mark_needs_review(reason="   ", at=_T1)
    with pytest.raises(InvalidStateError):
        review.mark_needs_review(reason="again", at=_T2)


# ---------------------------------------------------------------- sha256 归一


def test_sha256_accepts_uppercase_and_normalizes_to_lowercase() -> None:
    run = _run(source_inventory_sha256=("F" + "e" * 63).upper())
    assert run.source_inventory_sha256 == "f" + "e" * 63
    item = _item(product_sha256=None)  # 占位构造后再用 completed 形态验证
    del item
    completed = _item().mark_completed(
        product_number=1,
        product_sha256=("F" + "e" * 63).upper(),
        media_manifest_sha256=_H_D,
        sku_allocation_sha256=_H_E,
        completed_at=_T1,
    )
    assert completed.product_sha256 == "f" + "e" * 63


# ---------------------------------------------------------------- repr / 错误不回显


def test_dto_repr_is_static_and_redacted() -> None:
    run = _run()
    item = _item()
    assert repr(run) == "MigrationRunIntent(<redacted>)"
    assert repr(item) == "MigrationProductEvidence(<redacted>)"
    for secret in ("run-0001", "cal-0001", _H_A, "mut-0001", "rev-0001"):
        assert secret not in repr(run)
        assert secret not in repr(item)


def test_construction_errors_do_not_echo_input_values() -> None:
    bad_values = [
        ("run_id", "super secret run path"),
        ("product_key", "PRIVATE PRODUCT CONTENT"),
        ("mutation_id", "secret mutation basis"),
        ("product_sha256", "z" * 64),
    ]
    for field, value in bad_values:
        try:
            if field == "run_id":
                _run(run_id=value)  # type: ignore[arg-type]
            elif field == "product_key":
                _item(product_key=value)  # type: ignore[arg-type]
            elif field == "mutation_id":
                _item(mutation_id=value)  # type: ignore[arg-type]
            else:
                _item(product_sha256=value)  # type: ignore[arg-type]
        except (InvalidArgumentError, InvalidStateError) as exc:
            message = str(exc)
            details_repr = repr(exc.details)
            assert value not in message
            assert value not in details_repr
        else:
            pytest.fail(f"{field}={value!r} was unexpectedly accepted")


# ---------------------------------------------------------------- Repository Port


def test_evidence_repository_protocol_is_runtime_checkable_and_complete() -> None:
    assert MigrationEvidenceRepository._is_protocol is True
    for name in (
        "create_run",
        "get_run",
        "list_items",
        "mark_item_completed",
        "mark_item_needs_review",
        "mark_run_completed",
        "mark_run_needs_review",
    ):
        assert hasattr(MigrationEvidenceRepository, name), name

    # runtime_checkable：提供全部方法的最小类通过 isinstance。
    class _Fake:
        def create_run(self, run, items):  # noqa: ANN001
            return run, items

        def get_run(self, run_id):  # noqa: ANN001
            return None

        def list_items(self, run_id):  # noqa: ANN001
            return ()

        def mark_item_completed(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return _item()

        def mark_item_needs_review(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return _item()

        def mark_run_completed(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return _run()

        def mark_run_needs_review(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return _run()

    assert isinstance(_Fake(), MigrationEvidenceRepository)


def test_run_evidence_module_does_not_import_infrastructure_or_entrypoints() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.migration.product_v1.run_evidence")
    newly_loaded = set(sys.modules) - before
    forbidden_prefixes = (
        "commerce_ops.infrastructure",
        "commerce_ops.cli",
        "commerce_ops.web",
        "commerce_ops.worker",
        "commerce_ops.adapters",
    )
    for name in sorted(newly_loaded):
        assert not name.startswith(forbidden_prefixes), name
    # 子包公共面导出本次冻结符号（未导出 = 编译检查时即失败）
    from commerce_ops.application.migration.product_v1 import __all__ as exports

    for symbol in (
        "MigrationRunStatus",
        "MigrationRunIntent",
        "MigrationProductEvidence",
        "MigrationEvidenceRepository",
    ):
        assert symbol in exports
