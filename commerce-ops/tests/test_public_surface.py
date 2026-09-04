"""合同公共面与只读回归测试（S1-01）。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import commerce_ops
import commerce_ops.application.contracts as contracts
import commerce_ops.config as config_module

EXPECTED_PUBLIC_SYMBOLS = {
    "Capability",
    "Role",
    "ROLE_ORDER",
    "ROLE_RANK",
    "ROLE_CAPABILITIES",
    "capabilities_for_role",
    "parse_role",
    "parse_capability",
    "parse_capabilities",
    "role_rank",
    "is_at_least",
    "Source",
    "ExecutionContext",
    "utc_now",
    "ensure_aware_datetime",
    "to_iso8601",
    "as_public",
    "ErrorCode",
    "CommerceOpsError",
    "InvalidArgumentError",
    "UnauthenticatedError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "InvalidStateError",
    "ValidationFailedError",
    "FieldIssue",
    "IdempotencyConflictError",
    "ConfigurationError",
    "MutationStatus",
    "MutationJournalRecord",
    "RevisionSnapshot",
    "StagedRevisionArtifact",
    "RevisionSnapshotRepository",
    "MediaBlobRepository",
    "MutationJournalRepository",
    "RevisionMetadataRepository",
    "RevisionMetadata",
}


def test_public_surface_is_complete_and_explicit() -> None:
    assert set(contracts.__all__) == EXPECTED_PUBLIC_SYMBOLS
    for symbol in EXPECTED_PUBLIC_SYMBOLS:
        assert hasattr(contracts, symbol)


def test_contract_modules_import_without_third_party_dependencies() -> None:
    before = set(sys.modules)
    modules = [
        "commerce_ops",
        "commerce_ops.config",
        "commerce_ops.application",
        "commerce_ops.application.contracts",
        "commerce_ops.application.contracts.capabilities",
        "commerce_ops.application.contracts.context",
        "commerce_ops.application.contracts.dto",
        "commerce_ops.application.contracts.errors",
        "commerce_ops.application.contracts.files",
        "commerce_ops.application.contracts.mutations",
        "commerce_ops.application.contracts.repositories",
        "commerce_ops.application.contracts.revisions",
    ]
    for name in modules:
        importlib.import_module(name)
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


def test_pyproject_frozen_runtime_contract(tmp_path: Path) -> None:
    # 复制读取（只读），验证 requires-python 冻结为 3.12
    import tomllib

    project_root = Path(commerce_ops.__file__).resolve().parents[2]
    pyproject_path = project_root / "pyproject.toml"
    assert pyproject_path.is_file()
    with pyproject_path.open("rb") as handle:
        data = tomllib.load(handle)
    assert data["project"]["requires-python"] == ">=3.12,<3.13"
    # S2-03B 已验收的直接 Python 包依赖：仅 product-core（指向 monorepo
    # product-core/tool-src）。这里精确冻结为等值列表，不放宽为包含关系。
    assert data["project"]["dependencies"] == ["product-core"]
    dev = data["dependency-groups"]["dev"]
    assert any(str(item).startswith("pytest") for item in dev)


def test_config_module_does_not_expose_runtime_mode_env() -> None:
    assert "COMMERCE_OPS_RUNTIME_MODE" not in dir(config_module)
    # 公共常量只暴露两个数据根变量
    assert config_module.ENV_DATA_ROOT == "COMMERCE_OPS_DATA_ROOT"
    assert config_module.ENV_SECRETS_ROOT == "COMMERCE_OPS_SECRETS_ROOT"
