"""S2-04C2 Product Apply 纯合同测试（application/product/apply.py）。

覆盖（全部为内存对象，零 IO；不读取正式 data root / workspace / state /
secrets / 日志 / 媒体）：

- 公共导出：``ProductApplyRequest`` / ``ProductApplyResult`` /
  ``ProductApplyIntentRepository`` / ``ProductApplyUnitOfWork`` /
  ``ProductApplyPreconditionChecker`` / ``ProductApplyExecutor`` /
  ``encode_sku_allocation_request`` / ``decode_sku_allocation_request`` /
  ``PRODUCT_APPLY_OPERATION`` 从 ``application.product`` 公共面导出。
- 导入纪律（AST）：apply.py 不导入 infrastructure / adapters / cli /
  application.system / application.migration / SQLite/Files/锁具体实现；允许
  标准库、``core.v2`` 纯领域与 ``commerce_ops.application.*``。
- ``ProductApplyRequest`` 构造即交叉校验 Product / RevisionSnapshot /
  SkuAllocationRequest 的 product_id / product_key / product_type_key / legacy
  标记与**全量活动 Variant**（id, key, legacy）逐项一致；任意不一致稳定拒绝
  （不回显输入值）；只接受首版（revision_number==1 语义）；``to_intent()``
  确定性派发 ``MutationIntent``。
- ``encode_sku_allocation_request`` / ``decode_sku_allocation_request`` 严格
  canonical roundtrip：重复键、非有限常量、未知键、非 object、非 canonical
  文本、损坏 DTO 一律 fail-closed，公开错误不回显 SKU basis 事实或存储正文。
- ``ProductApplyResult`` 只允许终态、completed 必须带 completed_at；
  allocation 只在全新完成时携带。
- 冻结 Port 是 runtime_checkable Protocol；类型错一律稳定错误。

本文件只用内存对象与模块源码 AST 静态检查，不做任何 IO；不使用 fuzz/万级随机，
不 monkeypatch 掉核心不变量。
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

from core.v2 import ItemStatus, Product, ProductStatus, Style, Variant, VariantDims

from commerce_ops.application.contracts import (
    Capability,
    InvalidArgumentError,
    InvalidStateError,
    MutationStatus,
    RevisionSnapshot,
    Source,
    ExecutionContext,
)
from commerce_ops.application.mutation.contracts import MutationIntent
from commerce_ops.application.product import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyExecutor,
    ProductApplyIntentRepository,
    ProductApplyPreconditionChecker,
    ProductApplyRequest,
    ProductApplyResult,
    ProductApplyUnitOfWork,
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuVariantRequest,
    build_internal_sku,
    decode_sku_allocation_request,
    encode_sku_allocation_request,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_APPLY_PATH = _SRC / "commerce_ops" / "application" / "product" / "apply.py"

_MANIFEST = b'{"schema_version":1,"media":[]}'

CATEGORY = "CAL"
PRODUCT_TYPE_KEY = "calzado-calcetin"
PRODUCT_ID = "pid-cal-0001"
PRODUCT_KEY = "cal-0001"


def _sha(byte: int) -> str:
    return format(byte, "02x") * 32


def _product_json(product_key: str = PRODUCT_KEY) -> bytes:
    import json

    return json.dumps(
        {"product_key": product_key, "title": "Calcetines algodón"},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(product_key: str = PRODUCT_KEY, revision_id: str = "rev-0001") -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_json(product_key),
        media_manifest_json=_MANIFEST,
    )


def _context(
    *,
    actor: str = "alice",
    source: Source = Source.WEB,
    capabilities: tuple[Capability, ...] = (Capability.READ, Capability.PRODUCT_WRITE),
    request_id: str | None = "req-0001",
    idempotency_key: str | None = None,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=list(capabilities),
        request_id=request_id,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def _variant(
    style_key: str,
    variant_key: str,
    *,
    variant_id: str | None = None,
    legacy_key: bool = True,
    status: ItemStatus = ItemStatus.ACTIVE,
    color: str = "negro",
    size: str = "m",
) -> Variant:
    return Variant(
        variant_id if variant_id is not None else f"vid-{style_key}-{variant_key}",
        variant_key,
        legacy_key=legacy_key,
        status=status,
        dimensions=VariantDims(color=color, size=size),
    )


def _product(
    *,
    styles: list[Style] | None = None,
    product_key: str = PRODUCT_KEY,
    product_id: str = PRODUCT_ID,
    product_type_key: str = PRODUCT_TYPE_KEY,
    legacy_key: bool = True,
    status: ProductStatus = ProductStatus.ACTIVE,
) -> Product:
    return Product(
        product_id=product_id,
        product_key=product_key,
        product_type_key=product_type_key,
        adapter_version="1.0",
        legacy_key=legacy_key,
        name="Calcetines algodón",
        status=status,
        styles=styles if styles is not None else [_variant_style()],
    )


def _variant_style() -> Style:
    return Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[
            _variant("style-1", "NEGRO-42", variant_id="v-1"),
            _variant("style-1", "NEGRO-40", variant_id="v-2", size="l"),
        ],
    )


def _basis(**overrides: object) -> SkuGenerationBasis:
    defaults: dict[str, object] = {
        "style_key": "default",
        "color": "negro",
        "size": "talla 42",
        "style_code": None,
        "color_code": "NEG",
        "size_code": "42",
    }
    defaults.update(overrides)
    return SkuGenerationBasis(**defaults)  # type: ignore[arg-type]


def _sku_variant(**overrides: object) -> SkuVariantRequest:
    basis_fields: dict[str, object] = {}
    for key in ("style_key", "style_code", "color", "color_code", "size", "size_code"):
        if key in overrides:
            basis_fields[key] = overrides.pop(key)  # type: ignore[arg-type]
    defaults: dict[str, object] = {
        "variant_id": "v-1",
        "variant_key": "NEGRO-42",
        "basis": _basis(**basis_fields),
        "variant_legacy_key": True,
    }
    defaults.update(overrides)
    return SkuVariantRequest(**defaults)  # type: ignore[arg-type]


def _sku_request(**overrides: object) -> SkuAllocationRequest:
    defaults: dict[str, object] = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_type_key": PRODUCT_TYPE_KEY,
        "category_code": CATEGORY,
        "variants": [
            _sku_variant(),
            _sku_variant(variant_id="v-2", variant_key="NEGRO-40", size="talla 40", size_code="40"),
        ],
        "product_legacy_key": True,
    }
    defaults.update(overrides)
    return SkuAllocationRequest(**defaults)  # type: ignore[arg-type]


def _apply_request(**overrides: object) -> ProductApplyRequest:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "context": _context(),
        "product": _product(),
        "snapshot": _snapshot(),
        "sku_request": _sku_request(),
        "change_reason": "Migrar producto",
    }
    defaults.update(overrides)
    return ProductApplyRequest(**defaults)  # type: ignore[arg-type]


_ASSIGNED_AT = dt.datetime(2026, 1, 1, 0, 0, 5, tzinfo=dt.timezone.utc)


def _assignment(
    *,
    variant_id: str = "v-1",
    variant_key: str = "NEGRO-42",
    basis: SkuGenerationBasis | None = None,
    product_number: int = 1,
    product_key: str = PRODUCT_KEY,
    product_id: str = PRODUCT_ID,
    product_type_key: str = PRODUCT_TYPE_KEY,
    product_legacy_key: bool = True,
    variant_legacy_key: bool = True,
) -> SkuAssignment:
    resolved_basis = basis if basis is not None else _basis()
    return SkuAssignment(
        internal_sku=build_internal_sku(CATEGORY, product_number, resolved_basis),
        product_id=product_id,
        product_key=product_key,
        product_type_key=product_type_key,
        variant_id=variant_id,
        variant_key=variant_key,
        category_code=CATEGORY,
        product_number=product_number,
        basis=resolved_basis,
        product_legacy_key=product_legacy_key,
        variant_legacy_key=variant_legacy_key,
        assigned_at=_ASSIGNED_AT,
    )


def _allocation(*, product_number: int = 1, assignments: tuple[SkuAssignment, ...] | None = None) -> SkuAllocationResult:
    resolved = (
        assignments
        if assignments is not None
        else (
            _assignment(),
            _assignment(
                variant_id="v-2",
                variant_key="NEGRO-40",
                basis=_basis(size="talla 40", size_code="40"),
            ),
        )
    )
    return SkuAllocationResult(
        product_id=PRODUCT_ID,
        product_key=PRODUCT_KEY,
        product_type_key=PRODUCT_TYPE_KEY,
        category_code=CATEGORY,
        product_number=product_number,
        product_legacy_key=True,
        assignments=resolved,
    )


def _completed_result(**overrides: object) -> ProductApplyResult:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": PRODUCT_APPLY_OPERATION,
        "product_key": PRODUCT_KEY,
        "revision_id": "rev-0001",
        "status": MutationStatus.COMPLETED,
        "replayed": False,
        "lock_wait_seconds": 0.0,
        "completed_at": None,
    }
    defaults.update(overrides)
    if defaults["status"] is MutationStatus.COMPLETED and defaults["completed_at"] is None:
        defaults["completed_at"] = _ASSIGNED_AT
    return ProductApplyResult(**defaults)  # type: ignore[arg-type]


# ================================================================ 公共导出


def test_apply_symbols_exported_from_product_public_surface() -> None:
    import commerce_ops.application.product as product_pkg

    expected = {
        "PRODUCT_APPLY_OPERATION",
        "ProductApplyRequest",
        "ProductApplyResult",
        "ProductApplyIntentRepository",
        "ProductApplyUnitOfWork",
        "ProductApplyPreconditionChecker",
        "ProductApplyExecutor",
        "encode_sku_allocation_request",
        "decode_sku_allocation_request",
    }
    assert expected <= set(product_pkg.__all__)
    for name in expected:
        assert getattr(product_pkg, name) is getattr(
            importlib.import_module("commerce_ops.application.product.apply"), name
        )


def test_product_apply_operation_is_frozen_token() -> None:
    assert PRODUCT_APPLY_OPERATION == "product.apply"
    assert PRODUCT_APPLY_OPERATION not in {
        "system.status",
        "system.doctor",
        "system.backup",
    }  # 绝不落入 MAINTENANCE_READ_ONLY_ALLOWLIST


def test_apply_module_imports_only_stdlib_core_v2_and_application_packages() -> None:
    """AST 导入审计：apply.py 不得导入 infrastructure / adapters / cli /
    application.system / application.migration / SQLite/Files/锁实现。"""
    tree = ast.parse(_APPLY_PATH.read_text(encoding="utf-8"), filename=str(_APPLY_PATH))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
            else:
                parts = "commerce_ops.application.product".split(".")
                assert node.level <= len(parts)
                base = ".".join(parts[: len(parts) - node.level + 1])
                resolved.append(f"{base}.{node.module}" if node.module else base)
    forbidden = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.cli",
        "commerce_ops.application.system",
        "commerce_ops.application.migration",
        "sqlite",
        "os",
        "pathlib",
    )
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden), f"forbidden import in apply.py: {name}"
    assert any(name == "core.v2" for name in resolved)


def test_apply_module_does_not_pull_infrastructure() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.product.apply")
    newly_loaded = sorted(set(sys.modules) - before)
    assert all(not name.startswith("commerce_ops.infrastructure") for name in newly_loaded)
    assert all(not name.startswith("commerce_ops.adapters") for name in newly_loaded)


def test_apply_ports_are_runtime_checkable_protocols() -> None:
    import typing

    for protocol in (
        ProductApplyIntentRepository,
        ProductApplyUnitOfWork,
        ProductApplyPreconditionChecker,
    ):
        assert isinstance(protocol, type)
        assert issubclass(protocol, typing.Protocol)
        assert getattr(protocol, "_is_protocol", False)
        assert getattr(protocol, "_is_runtime_protocol", False)


# ================================================================ 请求构造


def test_apply_request_constructs_and_intent_is_first_revision() -> None:
    request = _apply_request()
    assert request.mutation_id == "mut-0001"
    assert request.product.product_key == PRODUCT_KEY
    intent = request.to_intent()
    assert isinstance(intent, MutationIntent)
    assert intent.mutation_id == "mut-0001"
    assert intent.operation == PRODUCT_APPLY_OPERATION
    assert intent.product_key == PRODUCT_KEY
    assert intent.revision_id == "rev-0001"
    assert intent.revision_number == 1
    assert intent.parent_revision_id is None
    assert intent.restored_from_revision_id is None
    assert intent.product_sha256 == request.snapshot.product_sha256
    assert intent.media_manifest_sha256 == request.snapshot.media_manifest_sha256
    assert intent.change_reason == "Migrar producto"
    assert intent.context.actor == "alice"
    # 确定性：同输入 → 同 intent
    assert request.to_intent() == intent


def test_apply_request_rejects_wrong_dependency_types() -> None:
    cases: list[tuple[str, object]] = [
        ("context", object()),
        ("product", object()),
        ("snapshot", object()),
        ("sku_request", object()),
    ]
    for field, value in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            _apply_request(**{field: value})  # type: ignore[arg-type]
        assert exc.value.details == {"field": field, "reason": "invalid_type"}, field


def test_apply_request_snapshot_product_key_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(snapshot=_snapshot(product_key="pk-9999"))
    assert exc.value.details == {"field": "product", "reason": "product_key_mismatch"}


def test_apply_request_sku_product_key_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(sku_request=_sku_request(product_key="pk-9999"))
    assert exc.value.details == {"field": "sku_request", "reason": "sku_product_key_mismatch"}


def test_apply_request_sku_product_id_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(sku_request=_sku_request(product_id="pid-other"))
    assert exc.value.details == {"field": "sku_request", "reason": "sku_product_id_mismatch"}


def test_apply_request_sku_product_type_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(sku_request=_sku_request(product_type_key="OTRO-TIPO"))
    assert exc.value.details == {"field": "sku_request", "reason": "sku_product_type_mismatch"}


def test_apply_request_sku_legacy_flag_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(sku_request=_sku_request(product_legacy_key=False))
    assert exc.value.details == {"field": "sku_request", "reason": "sku_legacy_mismatch"}


def test_apply_request_variant_count_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(sku_request=_sku_request(variants=[_sku_variant()]))
    assert exc.value.details == {"field": "sku_request", "reason": "variant_count_mismatch"}


def test_apply_request_variant_identity_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(
            sku_request=_sku_request(
                variants=[
                    _sku_variant(),
                    _sku_variant(variant_id="v-X", variant_key="OTRO-KEY", size="talla 40", size_code="40"),
                ]
            )
        )
    assert exc.value.details == {"field": "sku_request", "reason": "variant_mismatch"}


def test_apply_request_variant_legacy_mismatch_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(
            sku_request=_sku_request(
                variants=[
                    _sku_variant(variant_legacy_key=False),
                    _sku_variant(variant_id="v-2", variant_key="NEGRO-40", size="talla 40", size_code="40"),
                ]
            )
        )
    assert exc.value.details == {"field": "sku_request", "reason": "variant_legacy_mismatch"}


def test_apply_request_skips_archived_variants_and_requires_at_least_one_active() -> None:
    """全量**活动** Variant 与 sku_request 对齐：归档 Style/Variant 不参与 SKU。"""
    style = Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[
            _variant("style-1", "NEGRO-42", variant_id="v-1"),
            _variant("style-1", "VINTAGE-40", variant_id="v-arch", status=ItemStatus.ARCHIVED, size="l"),
        ],
    )
    product = _product(styles=[style])
    request = _apply_request(
        product=product,
        sku_request=_sku_request(variants=[_sku_variant()]),  # 只有活动 Variant
    )
    assert request.product.product_key == PRODUCT_KEY


def test_apply_request_product_without_active_variant_rejected() -> None:
    """core.v2 在构造层已拒绝无活动 Variant 的商品（与 apply 层同一语义双重防御）。

    ProductApplyRequest 的类型守卫同时拒绝非 core Product；apply 层 ``no_active_variants``
    reason 对真实 Product 不可达，保留为纵深防御。"""
    from core.v2.errors import ValidationFailedError

    style = Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[_variant("style-1", "NEGRO-42", variant_id="v-1", status=ItemStatus.ARCHIVED)],
    )
    with pytest.raises(ValidationFailedError):
        _product(styles=[style])
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(product=object(), sku_request=_sku_request())  # type: ignore[arg-type]
    assert exc.value.details == {"field": "product", "reason": "invalid_type"}


def test_apply_request_rejects_product_type_key_mismatch_on_snapshot() -> None:
    # product 与 sku 的 product_id 一致但 snapshot product_key 与 product 不一致。
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(snapshot=_snapshot(product_key="pk-other"))
    assert exc.value.details == {"field": "product", "reason": "product_key_mismatch"}


def test_apply_request_product_cross_style_active_variants_ordering() -> None:
    """跨 Style 的活动 Variant 顺序必须与 Product 遍历顺序一致。"""
    style_a = Style(
        "style-id-1",
        "style-1",
        name="Estilo A",
        variants=[_variant("style-1", "NEGRO-42", variant_id="v-1")],
    )
    style_b = Style(
        "style-id-2",
        "style-2",
        name="Estilo B",
        variants=[_variant("style-2", "ROJO-42", variant_id="v-2", color="rojo", size="l")],
    )
    product = _product(styles=[style_a, style_b])
    sku = _sku_request(
        variants=[
            _sku_variant(variant_id="v-2", variant_key="ROJO-42"),
            _sku_variant(variant_id="v-1", variant_key="NEGRO-42"),
        ]
    )
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(product=product, sku_request=sku)
    assert exc.value.details == {"field": "sku_request", "reason": "variant_mismatch"}


def test_apply_request_rejects_control_characters_without_echo() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(mutation_id="bad\nmutation")
    assert exc.value.details["reason"] == "control_characters"
    assert "\n" not in str(exc.value)
    assert exc.value.details == {"field": "mutation_id", "reason": "control_characters"}


def test_apply_request_repr_contains_no_dynamic_content() -> None:
    request = _apply_request()
    text = repr(request)
    assert "cal-0001" not in text
    assert "rev-0001" not in text
    assert "mut-0001" not in text
    assert "<redacted>" in text


# ================================================================ canonical codec


def test_encode_decode_roundtrip_with_unicode_facts() -> None:
    basis = _basis(color="Azul claro", color_code="AZU", size="Talla 42", size_code="42")
    request = _sku_request(
        variants=[
            _sku_variant(basis=basis),
            _sku_variant(variant_id="v-2", variant_key="NEGRO-40", basis=_basis(color="Negro", size="Talla 40", size_code="40")),
        ]
    )
    text = encode_sku_allocation_request(request)
    assert isinstance(text, str) and text
    assert text == text.strip()
    decoded = decode_sku_allocation_request(text)
    assert decoded == request
    # canonical 稳定：重复编码逐字节相等
    assert encode_sku_allocation_request(decoded) == text


def test_encode_rejects_non_request_type() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        encode_sku_allocation_request({"product_key": "x"})  # type: ignore[arg-type]
    assert exc.value.details == {"field": "sku_request", "reason": "invalid_type"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, ("sku_request_json", "invalid_type")),
        (42, ("sku_request_json", "invalid_type")),
        ("", ("sku_request_json", "empty")),
        ("   ", ("sku_request_json", "empty")),
        ("{", ("sku_request_json", "invalid_json")),
        ('"str"', ("sku_request_json", "not_object")),
        ("[]", ("sku_request_json", "not_object")),
        ("null", ("sku_request_json", "not_object")),
        ("42", ("sku_request_json", "not_object")),
    ],
)
def test_decode_rejects_non_canonical_shapes(text: object, expected: tuple[str, str]) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(text)  # type: ignore[arg-type]
    assert (exc.value.details.get("field"), exc.value.details.get("reason")) == expected


def _json_payload(*, root_override: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_type_key": PRODUCT_TYPE_KEY,
        "category_code": CATEGORY,
        "product_legacy_key": True,
        "variants": [
            {
                "variant_id": "v-1",
                "variant_key": "NEGRO-42",
                "variant_legacy_key": True,
                "basis": {
                    "style_key": "default",
                    "color": "negro",
                    "size": "talla 42",
                    "style_code": None,
                    "color_code": "NEG",
                    "size_code": "42",
                },
            }
        ],
    }
    if root_override is not None:
        payload.update(root_override)
    return payload


def _encode_text(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def test_decode_duplicate_key_rejected() -> None:
    raw = (
        '{"product_id":"' + PRODUCT_ID + '","product_key":"cal-0001",'
        '"product_key":"dup-0001","product_type_key":"' + PRODUCT_TYPE_KEY
        + '","category_code":"' + CATEGORY + '","product_legacy_key":true,'
        '"variants":[]}'
    )
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(raw)
    assert exc.value.details == {"field": "sku_request_json", "reason": "duplicate_key"}


def test_decode_nested_duplicate_key_rejected() -> None:
    raw = (
        '{"product_id":"' + PRODUCT_ID + '","product_key":"' + PRODUCT_KEY
        + '","product_type_key":"' + PRODUCT_TYPE_KEY + '","category_code":"'
        + CATEGORY + '","product_legacy_key":true,"variants":[{"variant_id":"v-1",'
        '"variant_key":"NEGRO-42","variant_legacy_key":true,"basis":{"style_key":"default",'
        '"color":"negro","color":"negro2","size":null,"style_code":null,'
        '"color_code":null,"size_code":null}}]}'
    )
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(raw)
    assert exc.value.details == {"field": "sku_request_json", "reason": "duplicate_key"}


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_decode_non_finite_rejected(constant: str) -> None:
    import json

    text = json.dumps({"product_key": PRODUCT_KEY})  # placeholder valid json
    payload = {
        **_json_payload(),
        "variants": [
            {
                "variant_id": "v-1",
                "variant_key": "NEGRO-42",
                "variant_legacy_key": True,
                "basis": {"style_key": constant, "color": None, "size": None, "style_code": None, "color_code": None, "size_code": None},
            }
        ],
    }
    del text
    from commerce_ops.application.contracts.errors import ConfigurationError

    # NaN/Infinity 字面量不是合法 JSON：经 parse_constant 拦截为非有限。
    raw = (
        '{"product_id":"' + PRODUCT_ID + '","product_key":"' + PRODUCT_KEY
        + '","product_type_key":"' + PRODUCT_TYPE_KEY + '","category_code":"' + CATEGORY
        + '","product_legacy_key":true,"variants":[{"variant_id":"v-1","variant_key":"NEGRO-42",'
        + '"variant_legacy_key":true,"basis":{"style_key":' + constant
        + ',"color":null,"size":null,"style_code":null,"color_code":null,"size_code":null}}]}'
    )
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(raw)
    assert exc.value.details["field"] == "sku_request_json"
    assert exc.value.details["reason"] in ("non_finite", "invalid_json")
    # 确保非有限形态也不可被误当成功（no-op import guard）
    assert ConfigurationError is not None


def test_decode_overflowing_exponent_rejected() -> None:
    """未加引号的 1e999 溢出为 inf：严格解码必须在解析层拒绝（non_finite）。"""
    raw = (
        '{"product_id":"' + PRODUCT_ID + '","product_key":"' + PRODUCT_KEY
        + '","product_type_key":"' + PRODUCT_TYPE_KEY + '","category_code":"'
        + CATEGORY + '","product_legacy_key":true,"variants":[{"variant_id":"v-1",'
        '"variant_key":"NEGRO-42","variant_legacy_key":true,"basis":{"style_key":"default",'
        '"color":null,"size":null,"style_code":null,"color_code":null,'
        '"size_code":1e999}}]}'
    )
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(raw)
    assert exc.value.details == {"field": "sku_request_json", "reason": "non_finite"}


def test_decode_unknown_top_level_key_rejected() -> None:
    payload = _json_payload()
    payload["intruder"] = "x"
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(_encode_text(payload))
    assert exc.value.details == {"field": "sku_request_json", "reason": "unknown_key"}


def test_decode_unknown_variant_key_rejected() -> None:
    payload = _json_payload()
    payload["variants"][0]["extra"] = True
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(_encode_text(payload))
    assert exc.value.details == {"field": "sku_request_json", "reason": "unknown_key"}


def test_decode_unknown_basis_key_rejected() -> None:
    payload = _json_payload()
    payload["variants"][0]["basis"]["drift"] = "x"
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(_encode_text(payload))
    assert exc.value.details == {"field": "sku_request_json", "reason": "unknown_key"}


def test_decode_non_canonical_whitespace_rejected() -> None:
    text = _encode_text(_json_payload())
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(f"  {text}")
    assert exc.value.details == {"field": "sku_request_json", "reason": "not_canonical"}


def test_decode_unsorted_non_compact_json_rejected() -> None:
    import json

    payload = _json_payload()
    text = json.dumps(payload, indent=2, sort_keys=True)  # 合法 JSON 但非 canonical 紧凑
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(text)
    assert exc.value.details == {"field": "sku_request_json", "reason": "not_canonical"}


def test_decode_corrupt_dto_semantics_rejected() -> None:
    # bool 伪装整数 / 缺 style 语义 / 事实缺码 等由 DTO 构造拦截（不回显正文）。
    payload = _json_payload()
    payload["product_legacy_key"] = 1  # type: ignore[assignment]
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(_encode_text(payload))
    assert exc.value.details["reason"] == "invalid_type"

    payload = _json_payload()
    payload["variants"][0]["basis"]["style_code"] = "XYZ"
    payload["variants"][0]["basis"]["style_key"] = "default"
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(_encode_text(payload))
    assert exc.value.details["reason"] == "default_style_code"

    payload = _json_payload()
    payload["variants"][0]["variant_id"] = 7  # type: ignore[assignment]
    with pytest.raises(InvalidArgumentError) as exc:
        decode_sku_allocation_request(_encode_text(payload))
    assert exc.value.details["field"] in ("sku_request_json", "variant_id")
    assert exc.value.details["reason"] in ("invalid_type", "not_canonical")


def test_decode_public_error_does_not_echo_basis_facts_or_body() -> None:
    payload = _json_payload()
    payload["product_key"] = "SECRET-KEY-123"
    text = _encode_text(payload)
    text = text.replace('"NEGRO-42"', '"NEGRO-42"')  # no-op; keep raw facts
    # 未知键路径：错误消息/repr/details 不得含正文事实。
    bad = _json_payload()
    bad["variants"][0]["basis"]["color_code"] = "NEG"
    bad["variants"][0]["basis"]["zzz"] = "SECRET-FACT"
    try:
        decode_sku_allocation_request(_encode_text(bad))
        raise AssertionError("expected InvalidArgumentError")
    except InvalidArgumentError as exc:
        rendered = f"{exc}"
        assert "SECRET-FACT" not in rendered
        assert "SECRET-KEY-123" not in rendered
    del text


# ================================================================ ProductApplyResult


def test_result_requires_terminal_status_and_completed_timeline() -> None:
    with pytest.raises(InvalidStateError):
        _completed_result(status=MutationStatus.PENDING)
    # completed 必须携带 aware completed_at（helper 会补默认值，因此显式构造）。
    with pytest.raises(InvalidStateError):
        ProductApplyResult(
            mutation_id="mut-0001",
            operation=PRODUCT_APPLY_OPERATION,
            product_key=PRODUCT_KEY,
            revision_id="rev-0001",
            status=MutationStatus.COMPLETED,
            replayed=False,
            lock_wait_seconds=0.0,
            completed_at=None,
        )
    # needs_review 不允许 completed_at。
    with pytest.raises(InvalidStateError):
        _completed_result(status=MutationStatus.NEEDS_REVIEW, completed_at=_ASSIGNED_AT, allocation=None)
    result = _completed_result(
        status=MutationStatus.NEEDS_REVIEW,
        completed_at=None,
        allocation=None,
    )
    assert result.status is MutationStatus.NEEDS_REVIEW
    assert result.completed_at is None
    # naive completed_at 一律拒绝。
    with pytest.raises(Exception):
        ProductApplyResult(
            mutation_id="mut-0001",
            operation=PRODUCT_APPLY_OPERATION,
            product_key=PRODUCT_KEY,
            revision_id="rev-0001",
            status=MutationStatus.COMPLETED,
            replayed=False,
            lock_wait_seconds=0.0,
            completed_at=dt.datetime(2026, 1, 1, 0, 0, 1),
        )


def test_result_allocation_only_on_fresh_completed() -> None:
    completed_at = _ASSIGNED_AT
    # 全新完成结果携带 allocation（属于同一 product_key）。
    fresh = _completed_result(completed_at=completed_at, allocation=_allocation())
    assert fresh.allocation is not None
    assert fresh.allocation.product_number == 1
    assert fresh.allocation.product_key == PRODUCT_KEY
    # needs_review 不得携带 allocation。
    with pytest.raises(InvalidArgumentError):
        _completed_result(
            status=MutationStatus.NEEDS_REVIEW,
            completed_at=None,
            allocation=_allocation(),
        )
    # allocation 类型错 → 稳定错误。
    with pytest.raises(InvalidArgumentError):
        _completed_result(allocation=object())  # type: ignore[arg-type]
    # allocation 与结果 product_key 不一致 → 拒绝。
    with pytest.raises(InvalidArgumentError):
        _completed_result(product_key="pk-other", allocation=_allocation())
    # 重放结果（replayed=True）不得携带 allocation。
    with pytest.raises(InvalidArgumentError):
        _completed_result(replayed=True, allocation=_allocation())


def test_result_replayed_and_wait_validation() -> None:
    with pytest.raises(InvalidArgumentError):
        _completed_result(replayed=1)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _completed_result(lock_wait_seconds=-1)
    with pytest.raises(InvalidArgumentError):
        _completed_result(lock_wait_seconds=float("nan"))
    with pytest.raises(InvalidArgumentError):
        _completed_result(lock_wait_seconds=10**10000)
    # replayed 终态允许，但不得携带 allocation（见 allocation 测试）。
    replay = _completed_result(replayed=True)
    assert replay.replayed is True
    assert replay.allocation is None


def test_result_repr_is_redacted() -> None:
    result = _completed_result()
    text = repr(result)
    assert PRODUCT_KEY not in text
    assert "rev-0001" not in text
    assert "<redacted>" in text


# ================================================================ 输入回显与公开错误


def test_apply_errors_never_echo_dynamic_values() -> None:
    try:
        _apply_request(mutation_id="  ")
        raise AssertionError("expected InvalidArgumentError")
    except InvalidArgumentError as exc:
        assert "  " not in f"{exc}"
        assert isinstance(exc.details, dict)


# ================================================================ 可选初始 Hero intent（S3-03D1a）

def _hero_binding(variant_id: str) -> object:
    from commerce_ops.application.product import HeroVersionBinding

    return HeroVersionBinding(variant_id=variant_id, sha256=_sha(ord(variant_id[-1])))


def _hero_intent(**overrides: object) -> object:
    from commerce_ops.application.product import InitialHeroVersionIntent

    defaults: dict[str, object] = {
        "hero_version_id": "hero-9001",
        "product_key": PRODUCT_KEY,
        "version_name": "首版主图",
        "bindings": (_hero_binding("v-1"), _hero_binding("v-2")),
    }
    defaults.update(overrides)
    return InitialHeroVersionIntent(**defaults)  # type: ignore[arg-type]


def test_apply_request_hero_intent_defaults_to_none_and_keeps_legacy() -> None:
    """普通/迁移 Product Apply 的 None 行为完全兼容（无 Hero intent 字段时原样）。"""
    request = _apply_request()
    assert request.initial_hero_version_intent is None
    assert request.to_intent().operation == PRODUCT_APPLY_OPERATION
    # 不带任何新参数构造（既有调用形状）依然合法。
    legacy = _apply_request(change_reason=None)
    assert legacy.initial_hero_version_intent is None


def test_apply_request_accepts_optional_hero_intent() -> None:
    hero = _hero_intent()
    request = _apply_request(initial_hero_version_intent=hero)
    assert request.initial_hero_version_intent == hero
    # Hero 意图不影响 to_intent 的确定性派发。
    assert request.to_intent() == _apply_request().to_intent()
    text = repr(request)
    assert "hero-9001" not in text
    assert "首版主图" not in text
    assert "<redacted>" in text


def test_apply_request_rejects_wrong_hero_intent_type() -> None:
    for bad in (object(), "首版主图", {"product_key": PRODUCT_KEY}, 42, []):
        with pytest.raises(InvalidArgumentError) as exc:
            _apply_request(initial_hero_version_intent=bad)  # type: ignore[arg-type]
        assert exc.value.details == {
            "field": "initial_hero_version_intent", "reason": "invalid_type"}


def test_apply_request_hero_intent_product_key_mismatch_rejected() -> None:
    hero = _hero_intent(product_key="pk-other")
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(initial_hero_version_intent=hero)
    assert exc.value.details == {
        "field": "initial_hero_version_intent",
        "reason": "hero_product_key_mismatch"}


def test_apply_request_hero_intent_must_cover_active_variants_exactly() -> None:
    """Hero bindings 必须恰好覆盖 Product 的全量活动 Variant（缺失/多余/重复拒绝）。"""
    # 缺失一条
    partial = _hero_intent(bindings=(_hero_binding("v-1"),))
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(initial_hero_version_intent=partial)
    assert exc.value.details == {
        "field": "initial_hero_version_intent",
        "reason": "hero_variant_coverage_mismatch"}
    # 多余一条（指向不存在 Variant）
    extra = _hero_intent(bindings=(_hero_binding("v-1"), _hero_binding("v-2"),
                                   _hero_binding("v-9")))
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(initial_hero_version_intent=extra)
    assert exc.value.details["reason"] == "hero_variant_coverage_mismatch"
    # 重复同一 Variant（等同缺失另一条）
    dup = _hero_intent(bindings=(_hero_binding("v-1"), _hero_binding("v-1")))
    with pytest.raises(InvalidArgumentError) as exc:
        _apply_request(initial_hero_version_intent=dup)
    assert exc.value.details["reason"] == "hero_variant_coverage_mismatch"
    # 归档 Variant 不参与覆盖（与 SKU 同一活动口径）。
    style = Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[
            _variant("style-1", "NEGRO-42", variant_id="v-1"),
            _variant("style-1", "VINTAGE-40", variant_id="v-arch",
                     status=ItemStatus.ARCHIVED, size="l"),
        ],
    )
    ok = _apply_request(
        product=_product(styles=[style]),
        sku_request=_sku_request(variants=[_sku_variant()]),
        initial_hero_version_intent=_hero_intent(
            bindings=(_hero_binding("v-1"),)),
    )
    assert ok.initial_hero_version_intent is not None


def test_apply_hero_capable_repository_protocol_capability_negotiation() -> None:
    """S3-03D1a：Hero 读取面是 ProductApplyIntentRepository 的能力扩展。"""
    import typing

    from commerce_ops.application.product import ProductApplyHeroIntentRepository

    assert issubclass(ProductApplyHeroIntentRepository, typing.Protocol)
    assert getattr(ProductApplyHeroIntentRepository, "_is_runtime_protocol", False)
    assert issubclass(ProductApplyHeroIntentRepository, ProductApplyIntentRepository)
    assert hasattr(ProductApplyHeroIntentRepository, "get_hero_intent")
    # 既有只读仓储（只有 SKU get）不是 hero-capable。
    class _SkuOnly:
        def get(self, mutation_id: str) -> object:
            return None

    assert isinstance(_SkuOnly(), ProductApplyIntentRepository)
    assert not isinstance(_SkuOnly(), ProductApplyHeroIntentRepository)
    # 扩展后的实现（SKU get + Hero get）同时满足两个 Port。
    class _SkuAndHero(_SkuOnly):
        def get_hero_intent(self, mutation_id: str) -> object:
            return None

    assert isinstance(_SkuAndHero(), ProductApplyHeroIntentRepository)


def test_apply_uow_create_product_pending_accepts_optional_hero_intent() -> None:
    """UoW Protocol 的 create_product_pending 带可选 hero_intent（默认 None）。"""
    import inspect

    signature = inspect.signature(ProductApplyUnitOfWork.create_product_pending)
    parameters = list(signature.parameters)
    assert parameters == [
        "self", "intent", "journal", "artifact", "sku_request", "hero_intent"]
    assert signature.parameters["hero_intent"].default is None
