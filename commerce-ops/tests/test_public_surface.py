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
    # 当前已批准的直接 Python 包依赖：product-core / product-ingest 与四个本地
    # path source 的 S6-03D 渠道包（mercado-ops / paris-ops），加 S3-04A 的 Web
    # 基础依赖 fastapi/jinja2/uvicorn/python-multipart 与 S4-02D1 的 image_probe
    # 直接依赖 pillow。这里精确冻结为等值列表且顺序与 pyproject 一致，不放宽为
    # 包含关系或任意依赖。
    assert data["project"]["dependencies"] == [
        "product-core",
        "product-ingest",
        "mercado-ops",
        "paris-ops",
        "fastapi",
        "jinja2",
        "uvicorn",
        "python-multipart>=0.0.9",
        "pillow>=10.0",
    ]
    # 四个本地 path source 精确锁定；不得改走 HTTP/git 或混入额外 source。
    # Mercado/Paris 路径分别锁定到各自的 tool-src 渠道包源树。
    sources = data["tool"]["uv"]["sources"]
    assert set(sources) == {
        "product-core",
        "product-ingest",
        "mercado-ops",
        "paris-ops",
    }
    assert sources["product-core"] == {"path": "../product-core/tool-src"}
    assert sources["product-ingest"] == {"path": "../product-ingest"}
    assert sources["mercado-ops"] == {"path": "../mercado-ops/tool-src"}
    assert sources["paris-ops"] == {"path": "../paris-ops/tool-src"}
    dev = data["dependency-groups"]["dev"]
    assert any(str(item).startswith("pytest") for item in dev)


def test_config_module_does_not_expose_runtime_mode_env() -> None:
    assert "COMMERCE_OPS_RUNTIME_MODE" not in dir(config_module)
    # 公共常量只暴露两个数据根变量
    assert config_module.ENV_DATA_ROOT == "COMMERCE_OPS_DATA_ROOT"
    assert config_module.ENV_SECRETS_ROOT == "COMMERCE_OPS_SECRETS_ROOT"
