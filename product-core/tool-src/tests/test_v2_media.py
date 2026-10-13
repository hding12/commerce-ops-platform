"""S4-01A core.v2 Variant 详情图纯领域操作定向测试（先写后实现）。

覆盖（任务合同 2026-09-06-v2-s4-01a）：

- 纯内存无 IO 操作面：``set_variant_detail_media``（按 variant_id 整体有序
  设置）、``replace_detail_media_at``（按索引替换）、
  ``move_variant_detail_media``（from_index/to_index 重排）、
  ``apply_detail_media_to_active_variants``（把同一有序列表显式应用到全部
  活动 Variant）；每次返回新 Product，输入对象保持深度等价。
- 媒体语义（V2 10.1/10.2）：同一 MediaRef 可被多个 Variant 复用；调用方给
  定顺序与重复项逐字保留；不隐式去重/排序/改名/生成媒体事实；归档 Style/
  Variant 不被批量应用修改。
- fail-closed：未知/归档 Variant、非法索引、空批量目标、错误类型一律抛稳定
  DomainError/InvalidArgumentError/InvalidStateError，固定 field/reason，
  公开错误不回显 product_key、variant_id、文件名或 SHA 正文。
- 回归证明：除目标详情图列表外嵌套对象逐项保持；重排结果可序列化往返保持；
  不改变 Product/Style/Variant/MediaRef 既有构造、canonical serialization 或
  Product Type Validator（本文件不触碰上述冻结文件，仅回归其行为）。
- 不采用旧 media_control 的 listing/color/size bucket 或 active hero 语义。

测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import replace

import pytest

from core.v2 import (
    DEFAULT_KEY,
    DomainError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    ItemStatus,
    MediaRef,
    Product,
    ProductStatus,
    SizeMeasurementRecord,
    SizeMeasurementValue,
    Style,
    Variant,
    VariantDims,
    apply_detail_media_to_active_variants,
    move_variant_detail_media,
    product_from_json,
    product_to_dict,
    product_to_json,
    replace_detail_media_at,
    set_variant_detail_media,
)
from core.v2.media import (
    REASON_DUPLICATE_VARIANT,
    REASON_EMPTY_TARGET,
    REASON_INVALID_INDEX,
    REASON_INVALID_TYPE,
    REASON_STYLE_ARCHIVED,
    REASON_UNKNOWN_VARIANT,
    REASON_VARIANT_ARCHIVED,
)

# --------------------------------------------------------------------------
# 构建助手（纯内存测试夹具）
# --------------------------------------------------------------------------


def ref(tag: int, filename: str | None = None) -> MediaRef:
    return MediaRef(sha256=f"{tag:064x}",
                    filename=filename or f"detalle-{tag}.jpg")


def dims(color: str | None = None, size: str | None = None) -> VariantDims:
    return VariantDims(color=color, size=size)


def variant(variant_id: str, variant_key: str,
            status: ItemStatus = ItemStatus.ACTIVE,
            dimensions: VariantDims | None = None,
            media: tuple[MediaRef, ...] = ()) -> Variant:
    return Variant(variant_id=variant_id, variant_key=variant_key,
                   status=status, dimensions=dimensions,
                   detail_media_refs=media)


def test_media_mutation_preserves_variant_name() -> None:
    value = product((style("s-1", DEFAULT_KEY, "Base", variants=(
        Variant("v-1", DEFAULT_KEY, name="Rojo principal"),
    )),))
    updated = set_variant_detail_media(value, "v-1", (ref(1),))
    assert updated.styles[0].variants[0].name is not None
    assert updated.styles[0].variants[0].name.value == "Rojo principal"


def test_media_mutation_preserves_size_measurements() -> None:
    measurements = (SizeMeasurementRecord(
        "size-s", ("CAL-0001-AZO-UNI",), "S", "garment",
        (SizeMeasurementValue("bust", "Pecho", "cm", "84", "88"),),
    ),)
    value = replace(simple_product(), size_measurements=measurements)
    updated = set_variant_detail_media(value, "v-1", (ref(3),))
    assert updated.size_measurements == measurements


def style(style_id: str, style_key: str, name: str,
          status: ItemStatus = ItemStatus.ACTIVE,
          variants: tuple[Variant, ...] = ()) -> Style:
    return Style(style_id=style_id, style_key=style_key, name=name,
                 status=status, variants=variants)


def product(styles: tuple[Style, ...],
            product_id: str = "p-1", product_key: str = "pk-1",
            status: ProductStatus = ProductStatus.ACTIVE) -> Product:
    return Product(product_id=product_id, product_key=product_key,
                   name="Leggings deportivos", product_type_key="leggings",
                   adapter_version="1", status=status, styles=styles)


def simple_product() -> Product:
    """单款式（DEFAULT style + DEFAULT 无维度基础 Variant，2 张详情图）。"""
    return product((
        style("s-1", DEFAULT_KEY, "Base", variants=(
            variant("v-1", DEFAULT_KEY, media=(ref(1), ref(2))),
        )),
    ))


def rich_product() -> Product:
    """多款式混合活动/归档结构：

    - s-1 DEFAULT（ACTIVE）：v-1（DEFAULT 无维度，ACTIVE）、v-2（negro，
      ACTIVE）、v-3（rojo，ARCHIVED）；
    - s-2 largo（ARCHIVED）：v-9（blanco，状态位 ACTIVE，被父级遮蔽）；
    - s-3 extra（ACTIVE）：v-7（verde，ARCHIVED）、v-8（azul，ACTIVE）。

    有效活动 Variant（批量目标）＝ {v-1, v-2, v-8}；v-3/v-7 为归档 Variant，
    v-9 为归档 Style 的遮蔽子项。
    """
    return product((
        style("s-1", DEFAULT_KEY, "Base", variants=(
            variant("v-1", DEFAULT_KEY, media=(ref(1), ref(2))),
            variant("v-2", "v2-negro", dimensions=dims(color="negro"),
                    media=(ref(3),)),
            variant("v-3", "v3-rojo", status=ItemStatus.ARCHIVED,
                    dimensions=dims(color="rojo"), media=(ref(4),)),
        )),
        style("s-2", "largo", "Largo", status=ItemStatus.ARCHIVED,
              variants=(
                  variant("v-9", "v9-largo", dimensions=dims(color="blanco"),
                          media=(ref(9),)),
              )),
        style("s-3", "extra", "Extra", variants=(
            variant("v-7", "v7-verde", status=ItemStatus.ARCHIVED,
                    dimensions=dims(color="verde"), media=(ref(7),)),
            variant("v-8", "v8-azul", dimensions=dims(color="azul"),
                    media=(ref(8),)),
        )),
    ))


def variant_dicts(value: Product) -> dict[str, dict[str, object]]:
    root = product_to_dict(value)
    return {
        variant["variant_id"]: variant  # type: ignore[index, arg-type]
        for style_item in root["styles"]
        for variant in style_item["variants"]
    }


def active_ids(value: Product) -> tuple[str, ...]:
    return tuple(
        variant.variant_id
        for style_item in value.styles
        if style_item.status is ItemStatus.ACTIVE
        for variant in style_item.variants
        if variant.status is ItemStatus.ACTIVE)


def assert_untouched_except(product_before: Product, product_after: Product,
                            target_ids: set[str]) -> None:
    before = variant_dicts(product_before)
    after = variant_dicts(product_after)
    assert set(before) == set(after)
    for variant_id, before_doc in before.items():
        if variant_id in target_ids:
            continue
        assert after[variant_id] == before_doc, variant_id


def _not_echoed(value: object, error: DomainError) -> bool:
    text = error.message + repr(error.details)
    return str(value) not in text


# --------------------------------------------------------------------------
# 公开面与导入纯度
# --------------------------------------------------------------------------


def test_media_operations_exported_from_core_v2() -> None:
    from core.v2 import media as media_module

    for name in (
        "set_variant_detail_media",
        "replace_detail_media_at",
        "move_variant_detail_media",
        "apply_detail_media_to_active_variants",
    ):
        assert callable(getattr(media_module, name))
        assert getattr(importlib.import_module("core.v2"), name) is getattr(
            media_module, name)


def test_media_module_imports_only_stdlib_and_frozen_siblings() -> None:
    """AST 导入审计：media.py 不得导入 media_control/product_types/runtime/
    commerce_ops/存储/网络/os 等模块。"""
    import ast
    from pathlib import Path

    media_path = (Path(__file__).resolve().parents[1]
                  / "src" / "core" / "v2" / "media.py")
    tree = ast.parse(media_path.read_text(encoding="utf-8"),
                     filename=str(media_path))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
    forbidden_prefixes = (
        "core.media_control",
        "core.product_types",
        "core.runtime",
        "commerce_ops",
        "sqlite",
        "os",
        "pathlib",
        "http",
    )
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden_prefixes), f"forbidden: {name}"
    stdlib_roots = {part.split(".")[0] for part in sys.stdlib_module_names}
    for name in resolved:
        if "." in name:
            root = name.split(".")[0]
            if root not in stdlib_roots and not name.startswith("core.v2"):
                raise AssertionError(f"unexpected absolute import: {name}")


def test_media_module_pulls_no_heavy_packages() -> None:
    sys.modules.pop("core.v2.media", None)
    before = set(sys.modules)
    importlib.import_module("core.v2.media")
    newly_loaded = sorted(set(sys.modules) - before)
    for name in newly_loaded:
        assert not name.startswith("core.media_control"), name
        assert not name.startswith("core.product_types"), name
        assert not name.startswith("core.runtime"), name
        assert not name.startswith("commerce_ops"), name


# --------------------------------------------------------------------------
# 有序整体设置（set_variant_detail_media）
# --------------------------------------------------------------------------


def test_set_returns_new_product_and_keeps_inputs_deep_equal() -> None:
    p = simple_product()
    before_product = product_to_json(p)
    given = (ref(7), ref(7), ref(8))
    before_given = [r.sha256 for r in given]
    result = set_variant_detail_media(p, "v-1", given)
    assert result is not p
    assert result.styles[0].variants[0].detail_media_refs == given
    # 输入对象（Product 与给定媒体序列）保持深度等价。
    assert product_to_json(p) == before_product
    assert [r.sha256 for r in given] == before_given


def test_set_preserves_caller_order_and_duplicates_without_dedup() -> None:
    p = simple_product()
    result = set_variant_detail_media(
        p, "v-1", (ref(5), ref(5), ref(1), ref(5), ref(2)))
    got = result.styles[0].variants[0].detail_media_refs
    assert [r.sha256 for r in got] == [f"{t:064x}" for t in (5, 5, 1, 5, 2)]


def test_set_may_clear_to_empty_list() -> None:
    p = simple_product()
    result = set_variant_detail_media(p, "v-1", ())
    assert result.styles[0].variants[0].detail_media_refs == ()
    # 空列表是合法编辑态：清空后索引操作按非法索引 fail-closed。
    with pytest.raises(InvalidArgumentError) as exc:
        replace_detail_media_at(result, "v-1", 0, ref(9))
    assert exc.value.details["reason"] == REASON_INVALID_INDEX
    assert exc.value.field == "index"


def test_set_preserves_everything_else_item_by_item() -> None:
    p = rich_product()
    target = (ref(21), ref(22), ref(21))
    result = set_variant_detail_media(p, "v-8", target)
    # 除目标详情图外，所有样式/变体/字段逐项保持。
    assert_untouched_except(p, result, {"v-8"})
    assert result.styles[2].variants[1].detail_media_refs == target
    # 目标变体其它属性逐字保持（media 外字段来自重建不变）。
    assert result.styles[2].variants[1].variant_id == "v-8"
    assert result.styles[2].variants[1].status is ItemStatus.ACTIVE
    assert product_to_dict(result)["product_key"] == "pk-1"
    assert len(result.styles) == 3


def test_set_with_legacy_product_and_variant_keys() -> None:
    p = product((Style("s-1", DEFAULT_KEY, name="Base", variants=(
        Variant("v-1", "v key con espacios", legacy_key=True,
                dimensions=dims(color="negro"),
                detail_media_refs=(ref(1),)),
    )),))
    result = set_variant_detail_media(p, "v-1", (ref(2), ref(3)))
    assert result.styles[0].variants[0].detail_media_refs == (ref(2), ref(3))
    assert result.styles[0].variants[0].variant_key == "v key con espacios"
    assert result.styles[0].variants[0].dimensions == dims(color="negro")


# --------------------------------------------------------------------------
# 按索引替换（replace_detail_media_at）
# --------------------------------------------------------------------------


def test_replace_detail_media_at_single_position() -> None:
    p = simple_product()
    result = replace_detail_media_at(p, "v-1", 1, ref(9))
    got = result.styles[0].variants[0].detail_media_refs
    assert [r.sha256 for r in got] == [f"{t:064x}" for t in (1, 9)]
    assert_untouched_except(p, result, {"v-1"})
    assert p.styles[0].variants[0].detail_media_refs == (ref(1), ref(2))


def test_replace_first_and_allow_reused_value() -> None:
    p = simple_product()
    # 替换成列表中已存在的同一 MediaRef（显式重复保留）。
    result = replace_detail_media_at(p, "v-1", 0, ref(1))
    got = result.styles[0].variants[0].detail_media_refs
    assert [r.sha256 for r in got] == [f"{t:064x}" for t in (1, 2)]
    assert result.styles[0].variants[0].detail_media_refs == (ref(1), ref(2))


def test_replace_rejects_invalid_index() -> None:
    p = simple_product()
    for bad in (-1, 2, 3, 100):
        with pytest.raises(InvalidArgumentError) as exc:
            replace_detail_media_at(p, "v-1", bad, ref(9))  # type: ignore[arg-type]
        assert exc.value.field == "index"
        assert exc.value.details["reason"] == REASON_INVALID_INDEX
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for bad in (1.5, "1", True, None):
        with pytest.raises(InvalidArgumentError) as exc:
            replace_detail_media_at(p, "v-1", bad, ref(9))  # type: ignore[arg-type]
        assert exc.value.field == "index"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE


# --------------------------------------------------------------------------
# from_index/to_index 重排（move_variant_detail_media）
# --------------------------------------------------------------------------


def test_move_between_positions() -> None:
    p = set_variant_detail_media(simple_product(), "v-1",
                                 (ref(1), ref(2), ref(3), ref(4)))
    # from < to：末尾方向。
    moved = move_variant_detail_media(p, "v-1", 1, 3)
    got = [r.sha256 for r in moved.styles[0].variants[0].detail_media_refs]
    assert got == [f"{t:064x}" for t in (1, 3, 4, 2)]
    # from > to：开头方向。
    moved = move_variant_detail_media(p, "v-1", 3, 0)
    got = [r.sha256 for r in moved.styles[0].variants[0].detail_media_refs]
    assert got == [f"{t:064x}" for t in (4, 1, 2, 3)]
    # 移到末尾（to == n-1）。
    moved = move_variant_detail_media(p, "v-1", 0, 3)
    got = [r.sha256 for r in moved.styles[0].variants[0].detail_media_refs]
    assert got == [f"{t:064x}" for t in (2, 3, 4, 1)]


def test_move_noop_from_equals_to() -> None:
    p = set_variant_detail_media(simple_product(), "v-1",
                                 (ref(1), ref(2), ref(3)))
    moved = move_variant_detail_media(p, "v-1", 1, 1)
    assert moved.styles[0].variants[0].detail_media_refs == p.styles[
        0].variants[0].detail_media_refs
    assert moved == p  # 深度等价（frozen dataclass 递归相等）。
    assert product_to_dict(moved) == product_to_dict(p)


def test_move_single_item_list() -> None:
    p = set_variant_detail_media(simple_product(), "v-1", (ref(1),))
    moved = move_variant_detail_media(p, "v-1", 0, 0)
    assert moved.styles[0].variants[0].detail_media_refs == (ref(1),)


def test_move_rejects_invalid_indices() -> None:
    p = set_variant_detail_media(simple_product(), "v-1",
                                 (ref(1), ref(2), ref(3)))
    for from_value, to_value, field_name in (
        (-1, 1, "from_index"), (3, 1, "from_index"), (1, -1, "to_index"),
        (1, 3, "to_index"), (1, 99, "to_index"),
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            move_variant_detail_media(p, "v-1", from_value, to_value)
        assert exc.value.field == field_name
        assert exc.value.details["reason"] == REASON_INVALID_INDEX
    for from_value in (1.5, "1", True, None):
        with pytest.raises(InvalidArgumentError) as exc:
            move_variant_detail_media(p, "v-1", from_value, 0)  # type: ignore[arg-type]
        assert exc.value.field == "from_index"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE
    for to_value in (1.5, "1", True, None):
        with pytest.raises(InvalidArgumentError) as exc:
            move_variant_detail_media(p, "v-1", 0, to_value)  # type: ignore[arg-type]
        assert exc.value.field == "to_index"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE


def test_move_on_empty_list_fails_closed() -> None:
    p = set_variant_detail_media(simple_product(), "v-1", ())
    with pytest.raises(InvalidArgumentError) as exc:
        move_variant_detail_media(p, "v-1", 0, 0)
    assert exc.value.field == "from_index"
    assert exc.value.details["reason"] == REASON_INVALID_INDEX


def test_reordered_list_survives_canonical_roundtrip() -> None:
    p = set_variant_detail_media(simple_product(), "v-1",
                                 (ref(1), ref(2), ref(3), ref(4)))
    moved = move_variant_detail_media(p, "v-1", 1, 3)
    moved = move_variant_detail_media(moved, "v-1", 3, 0)
    moved = replace_detail_media_at(moved, "v-1", 2, ref(9))
    text = product_to_json(moved)
    # 字节级稳定：同一对象两次序列化一致，且往返后 canonical 完全相等。
    assert product_to_json(moved) == text
    restored = product_from_json(text)
    assert product_to_dict(restored) == product_to_dict(moved)
    got = [r.sha256 for r in restored.styles[0].variants[
        0].detail_media_refs]
    assert got == [f"{t:064x}" for t in (2, 1, 9, 4)]


# --------------------------------------------------------------------------
# 批量应用（apply_detail_media_to_active_variants）
# --------------------------------------------------------------------------


def test_batch_applies_to_all_effective_active_only() -> None:
    p = rich_product()
    given = (ref(31), ref(32), ref(31))
    result = apply_detail_media_to_active_variants(p, given)
    assert active_ids(result) == ("v-1", "v-2", "v-8")
    for variant_id in ("v-1", "v-2", "v-8"):
        doc = variant_dicts(result)[variant_id]
        assert [m["sha256"] for m in doc["detail_media_refs"]] == [
            r.sha256 for r in given]
    # 归档 Variant（v-3、v-7）与归档 Style 遮蔽子项（v-9）不被批量应用修改。
    assert variant_dicts(result)["v-3"] == variant_dicts(p)["v-3"]
    assert variant_dicts(result)["v-7"] == variant_dicts(p)["v-7"]
    assert variant_dicts(result)["v-9"] == variant_dicts(p)["v-9"]
    # 同一 MediaRef 在多个 Variant 复用；顺序/重复项逐字保留。
    assert result.styles[0].variants[0].detail_media_refs == given
    assert result.styles[0].variants[1].detail_media_refs == given
    # 状态与其余嵌套逐项保持。
    assert_untouched_except(p, result, {"v-1", "v-2", "v-8"})
    assert [s.status for s in result.styles] == [s.status for s in p.styles]


def test_batch_explicit_active_ids_equals_default_all() -> None:
    p = rich_product()
    given = (ref(41), ref(42))
    default_result = apply_detail_media_to_active_variants(p, given)
    explicit = apply_detail_media_to_active_variants(
        p, given, variant_ids=active_ids(p))
    assert product_to_dict(explicit) == product_to_dict(default_result)


def test_batch_explicit_subset_writes_only_those_targets() -> None:
    p = rich_product()
    result = apply_detail_media_to_active_variants(
        p, (ref(55),), variant_ids=("v-8",))
    assert variant_dicts(result)["v-8"]["detail_media_refs"] == [
        {"sha256": ref(55).sha256, "filename": ref(55).filename}]
    assert_untouched_except(p, result, {"v-8"})
    # 原 Product 不变。
    assert product_to_json(p) == product_to_json(
        rich_product())


def test_batch_empty_explicit_target_fails_closed() -> None:
    p = rich_product()
    before = product_to_json(p)
    with pytest.raises(InvalidArgumentError) as exc:
        apply_detail_media_to_active_variants(p, (ref(1),), variant_ids=())
    assert exc.value.field == "variant_ids"
    assert exc.value.details["reason"] == REASON_EMPTY_TARGET
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert product_to_json(p) == before  # 失败不产生任何写入。


def test_batch_rejects_duplicate_variant_ids_fail_closed() -> None:
    p = rich_product()
    before = product_to_json(p)
    # 合法活动 id 重复：拒绝且不静默去重（fixed field/reason/message）。
    for duplicated in (("v-1", "v-1"), ("v-8", "v-1", "v-8"),
                       ("v-2", "v-1", "v-2", "v-8")):
        with pytest.raises(InvalidArgumentError) as exc:
            apply_detail_media_to_active_variants(
                p, (ref(1),), variant_ids=duplicated)
        assert exc.value.field == "variant_ids"
        assert exc.value.details["reason"] == REASON_DUPLICATE_VARIANT
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert product_to_json(p) == before
    # 重复属集合形状错误：先于逐目标未知/归档检查（确定性顺序）。
    for duplicated in (("ghost", "ghost"), ("v-3", "v-3"),
                       ("v-9", "v-9", "v-1")):
        with pytest.raises(InvalidArgumentError) as exc:
            apply_detail_media_to_active_variants(
                p, (ref(1),), variant_ids=duplicated)
        assert exc.value.field == "variant_ids"
        assert exc.value.details["reason"] == REASON_DUPLICATE_VARIANT
        assert product_to_json(p) == before


def test_batch_unknown_or_archived_target_fails_closed() -> None:
    p = rich_product()
    cases = (
        ("ghost-variant", InvalidArgumentError, REASON_UNKNOWN_VARIANT,
         "variant_id"),
        ("v-3", InvalidStateError, REASON_VARIANT_ARCHIVED, "variant_id"),
        ("v-7", InvalidStateError, REASON_VARIANT_ARCHIVED, "variant_id"),
        # 归档 Style 内状态位 ACTIVE 的子项（v-9）同样不是批量目标。
        ("v-9", InvalidStateError, REASON_STYLE_ARCHIVED, "variant_id"),
    )
    for variant_id, error_type, reason, field_name in cases:
        with pytest.raises(error_type) as exc:
            apply_detail_media_to_active_variants(
                p, (ref(1),), variant_ids=(variant_id,))
        assert exc.value.field == field_name
        assert exc.value.details["reason"] == reason
        assert product_to_json(p) == product_to_json(rich_product())


def test_batch_rejects_bad_variant_ids_argument() -> None:
    p = rich_product()
    with pytest.raises(InvalidArgumentError) as exc:
        apply_detail_media_to_active_variants(
            p, (ref(1),), variant_ids="v-1")  # type: ignore[arg-type]
    assert exc.value.field == "variant_ids"
    assert exc.value.details["reason"] == REASON_INVALID_TYPE
    with pytest.raises(InvalidArgumentError) as exc:
        apply_detail_media_to_active_variants(
            p, (ref(1),), variant_ids=(1, "v-1"))  # type: ignore[list-item]
    assert exc.value.field == "variant_id"
    assert exc.value.details["reason"] == REASON_INVALID_TYPE
    with pytest.raises(InvalidArgumentError) as exc:
        apply_detail_media_to_active_variants(
            p, (ref(1),), variant_ids=42)  # type: ignore[arg-type]
    assert exc.value.field == "variant_ids"
    assert exc.value.details["reason"] == REASON_INVALID_TYPE


def test_batch_keeps_inputs_deep_equal_and_returns_new_product() -> None:
    p = rich_product()
    before_product = product_to_json(p)
    given = (ref(1), ref(2))
    result = apply_detail_media_to_active_variants(p, given)
    assert result is not p
    assert product_to_json(p) == before_product
    assert product_to_json(result) != before_product


def test_batch_allows_same_ref_shared_across_variants() -> None:
    p = rich_product()
    single = ref(77)
    result = apply_detail_media_to_active_variants(p, (single,))
    for variant_id in active_ids(result):
        assert variant_dicts(result)[variant_id]["detail_media_refs"] == [
            {"sha256": single.sha256, "filename": single.filename}]


# --------------------------------------------------------------------------
# fail-closed：未知 / 归档 Variant 与错误类型
# --------------------------------------------------------------------------


@pytest.mark.parametrize("operation", [
    lambda p: set_variant_detail_media(p, "ghost", (ref(1),)),
    lambda p: replace_detail_media_at(p, "ghost", 0, ref(1)),
    lambda p: move_variant_detail_media(p, "ghost", 0, 0),
])
def test_unknown_variant_fails_closed(operation) -> None:
    p = simple_product()
    before = product_to_json(p)
    with pytest.raises(InvalidArgumentError) as exc:
        operation(p)
    assert exc.value.field == "variant_id"
    assert exc.value.details["reason"] == REASON_UNKNOWN_VARIANT
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert product_to_json(p) == before


@pytest.mark.parametrize("operation", [
    lambda p: set_variant_detail_media(p, "v-3", (ref(1),)),
    lambda p: replace_detail_media_at(p, "v-3", 0, ref(1)),
    lambda p: move_variant_detail_media(p, "v-3", 0, 0),
    lambda p: apply_detail_media_to_active_variants(
        p, (ref(1),), variant_ids=("v-3",)),
])
def test_archived_variant_fails_closed(operation) -> None:
    p = rich_product()
    with pytest.raises(InvalidStateError) as exc:
        operation(p)
    assert exc.value.field == "variant_id"
    assert exc.value.details["reason"] == REASON_VARIANT_ARCHIVED
    assert exc.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("operation", [
    lambda p: set_variant_detail_media(p, "v-9", (ref(1),)),
    lambda p: replace_detail_media_at(p, "v-9", 0, ref(1)),
    lambda p: move_variant_detail_media(p, "v-9", 0, 0),
    lambda p: apply_detail_media_to_active_variants(
        p, (ref(1),), variant_ids=("v-9",)),
])
def test_variant_masked_by_archived_style_fails_closed(operation) -> None:
    p = rich_product()
    with pytest.raises(InvalidStateError) as exc:
        operation(p)
    assert exc.value.field == "variant_id"
    assert exc.value.details["reason"] == REASON_STYLE_ARCHIVED
    assert exc.value.code is ErrorCode.INVALID_STATE


def test_wrong_argument_types_fail_closed() -> None:
    p = simple_product()
    # product 参数类型。
    for bad_product in (None, "pk-1", 42, ()):
        with pytest.raises(InvalidArgumentError) as exc:
            set_variant_detail_media(bad_product, "v-1", (ref(1),))  # type: ignore[arg-type]
        assert exc.value.field == "product"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE
    # variant_id 参数类型。
    for bad_id in (None, 42, b"v-1"):
        with pytest.raises(InvalidArgumentError) as exc:
            set_variant_detail_media(p, bad_id, (ref(1),))  # type: ignore[arg-type]
        assert exc.value.field == "variant_id"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE
    # media_refs 参数类型。
    for bad_refs in (None, 42, "sha256", b"\x00"):
        with pytest.raises(InvalidArgumentError) as exc:
            set_variant_detail_media(p, "v-1", bad_refs)  # type: ignore[arg-type]
        assert exc.value.field == "detail_media_refs"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE
    # media_refs 内非 MediaRef 元素。
    with pytest.raises(InvalidArgumentError) as exc:
        set_variant_detail_media(p, "v-1", (ref(1), "nope"))  # type: ignore[list-item]
    assert exc.value.field == "detail_media_refs"
    assert exc.value.details["reason"] == REASON_INVALID_TYPE
    # 替换项的 media_ref 类型。
    for bad_ref in (None, "sha", ref(1).sha256, 42):
        with pytest.raises(InvalidArgumentError) as exc:
            replace_detail_media_at(p, "v-1", 0, bad_ref)  # type: ignore[arg-type]
        assert exc.value.field == "media_ref"
        assert exc.value.details["reason"] == REASON_INVALID_TYPE
    # 批量 refs 同样拒绝错误类型。
    with pytest.raises(InvalidArgumentError) as exc:
        apply_detail_media_to_active_variants(p, None)  # type: ignore[arg-type]
    assert exc.value.field == "detail_media_refs"
    assert exc.value.details["reason"] == REASON_INVALID_TYPE


def test_all_operations_are_domain_errors_with_stable_public_shape() -> None:
    p = simple_product()
    failures = (
        lambda: set_variant_detail_media(None, "v-1", ()),  # type: ignore[arg-type]
        lambda: set_variant_detail_media(p, "nope", ()),
        lambda: replace_detail_media_at(p, "v-1", 0, "x"),  # type: ignore[arg-type]
        lambda: replace_detail_media_at(p, "v-1", 9, ref(1)),
        lambda: move_variant_detail_media(p, "v-1", 0, 9),
        lambda: apply_detail_media_to_active_variants(
            p, (ref(1),), variant_ids=()),
    )
    for failing_call in failures:
        with pytest.raises(DomainError) as exc:
            failing_call()
        public = exc.value.to_public()
        assert set(public) == {"code", "field", "message", "details"}
        assert isinstance(public["code"], str)
        assert isinstance(public["field"], str)
        assert isinstance(public["message"], str)
        assert isinstance(public["details"], dict)


def test_public_errors_never_echo_sensitive_content() -> None:
    secret_product = product(
        (style("s-1", DEFAULT_KEY, "Base", variants=(
            variant("v-1", DEFAULT_KEY, media=(ref(1),)),
        )),),
        product_key="SECRET-pk-alfa-9f8c",
    )
    secret_variant_id = "V-SECRET-77-XYZZY"
    secret_filename = "privada-内部.jpg"
    secret_sha = "deadbeef" * 8
    secret_media = MediaRef(sha256=secret_sha, filename=secret_filename)
    cases = [
        lambda: set_variant_detail_media(
            secret_product, secret_variant_id, (secret_media,)),
        lambda: replace_detail_media_at(
            secret_product, "v-1", 5, secret_media),
        lambda: move_variant_detail_media(secret_product, "v-1", 5, 0),
        lambda: apply_detail_media_to_active_variants(
            secret_product, (secret_media,), variant_ids=()),
        lambda: apply_detail_media_to_active_variants(
            secret_product, (secret_media,),
            variant_ids=(secret_variant_id,)),
        # 重复目标同样不回显任何 id 正文。
        lambda: apply_detail_media_to_active_variants(
            secret_product, (secret_media,),
            variant_ids=("v-1", "v-1")),
        lambda: apply_detail_media_to_active_variants(
            secret_product, (secret_media,),
            variant_ids=(secret_variant_id, secret_variant_id)),
    ]
    for failing_call in cases:
        with pytest.raises(DomainError) as exc:
            failing_call()
        error = exc.value
        assert _not_echoed(secret_product.product_key, error)
        assert _not_echoed(secret_variant_id, error)
        assert _not_echoed(secret_filename, error)
        assert _not_echoed(secret_sha, error)
        assert _not_echoed(secret_media, error)
        assert "SECRET" not in error.message
        assert "SECRET" not in repr(error)
        assert "SECRET" not in error.to_public()["message"]


def test_no_op_rebuild_preserves_canonical_identity() -> None:
    p = rich_product()
    # 相同内容的 no-op（replace 成原值 / from==to）返回深度等价新对象。
    replaced = replace_detail_media_at(p, "v-1", 1, ref(2))
    assert replaced == p
    assert product_to_json(replaced) == product_to_json(p)
