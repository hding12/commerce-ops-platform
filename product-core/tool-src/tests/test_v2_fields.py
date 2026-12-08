"""S2-01A/01B1 core.v2 字段/错误/枚举定向测试（先写后实现）。

覆盖：稳定错误模型、四态 FieldValue 正反例（无 raw_input）、es-CL 正式文本、
EffectiveFieldValue/确定性继承链（UNSET≠INHERIT，目标缺失/UNSET 不透传）、
S2-01B1 VALUE 值域（只接受 FormalText/严格 int/严格 bool/结构化值对象，
移除 float 与裸 list/tuple/dict）、以及 core.v2 纯领域导入边界。
测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
"""

from __future__ import annotations

import ast
import inspect
from decimal import Decimal

import pytest

import core.v2
from core.v2.enums import (
    Confidence,
    DimensionKey,
    EffectiveState,
    FieldScope,
    FieldState,
    ItemStatus,
    Locale,
    ProductStatus,
)
from core.v2.errors import (
    ERROR_CODES,
    ConflictError,
    DomainError,
    ErrorCode,
    FieldIssue,
    InvalidArgumentError,
    InvalidStateError,
    ValidationFailedError,
)
from core.v2.fields import (
    SCOPE_CHAIN,
    EffectiveFieldValue,
    FieldValue,
    FormalText,
    resolve_field_chain,
)
from core.v2.values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
)


# --------------------------------------------------------------------------
# 稳定错误模型
# --------------------------------------------------------------------------


def test_error_codes_are_stable_closed_set() -> None:
    assert ERROR_CODES == frozenset(
        {"invalid_argument", "invalid_state", "conflict", "validation_failed"}
    )
    assert {c.value for c in ErrorCode} == ERROR_CODES


def test_domain_error_exposes_only_safe_surface() -> None:
    err = ConflictError(
        "duplicate active variant identity",
        field="styles[0].variants[1]",
        details={"reason": "duplicate_active_identity"},
    )
    assert err.code is ErrorCode.CONFLICT
    assert err.field == "styles[0].variants[1]"
    public = err.to_public()
    assert set(public) == {"code", "field", "message", "details"}
    assert public["code"] == "conflict"
    assert public["message"] == "duplicate active variant identity"
    assert public["details"] == {"reason": "duplicate_active_identity"}
    # str/repr 只含安全 message，绝不拼接内部对象 repr。
    assert str(err) == "duplicate active variant identity"
    assert repr(err) == "ConflictError(message='duplicate active variant identity')"


def test_domain_error_details_are_deep_copied() -> None:
    original = {"reason": "x", "nested": {"a": 1}}
    err = InvalidArgumentError("bad", details=original)
    original["reason"] = "mutated"
    original["nested"]["a"] = 999
    assert err.details == {"reason": "x", "nested": {"a": 1}}
    err.details["nested"]["a"] = 5  # 修改返回副本不影响内部
    assert err.to_public()["details"] == {"reason": "x", "nested": {"a": 1}}


def test_domain_error_rejects_unsafe_inputs() -> None:
    with pytest.raises(ValueError):
        DomainError("", code=ErrorCode.CONFLICT)
    with pytest.raises(ValueError):
        DomainError("x", details={"bad": object()})  # 非 JSON 安全对象
    with pytest.raises(TypeError):
        DomainError("x", code="conflict")  # 必须是 ErrorCode 成员


def test_validation_failed_carries_field_issues() -> None:
    err = ValidationFailedError(
        issues=[
            FieldIssue(field="styles[0].variants[1]", code="duplicate_active_identity",
                       message="duplicate active variant identity"),
            FieldIssue(field="fields.marca", code="product_scope_inherit",
                       message="product scope cannot inherit"),
        ]
    )
    assert err.code is ErrorCode.VALIDATION_FAILED
    issues = err.issues
    assert len(issues) == 2
    assert issues[0].field == "styles[0].variants[1]"
    assert issues[0].code == "duplicate_active_identity"
    assert err.to_public()["details"]["fields"] == [
        {"field": "styles[0].variants[1]", "code": "duplicate_active_identity",
         "message": "duplicate active variant identity"},
        {"field": "fields.marca", "code": "product_scope_inherit",
         "message": "product scope cannot inherit"},
    ]
    # FieldIssue 不能携带任意大文本/路径泄漏物。
    with pytest.raises(ValueError):
        FieldIssue(field="", code="", message="")


def test_error_subclasses_stable_codes() -> None:
    assert InvalidArgumentError("x").code is ErrorCode.INVALID_ARGUMENT
    assert InvalidStateError("x").code is ErrorCode.INVALID_STATE
    assert ConflictError("x").code is ErrorCode.CONFLICT
    assert issubclass(InvalidArgumentError, DomainError)


# --------------------------------------------------------------------------
# 稳定枚举
# --------------------------------------------------------------------------


def test_four_state_enum_values_are_stable() -> None:
    assert [s.value for s in FieldState] == ["unset", "inherit", "value", "not_applicable"]
    assert FieldState.VALUE.value == "value"
    assert FieldState.NOT_APPLICABLE.value == "not_applicable"


def test_scopes_and_statuses_are_stable() -> None:
    assert [s.value for s in FieldScope] == ["product", "style", "variant"]
    assert [s.value for s in ProductStatus] == ["active", "stopping", "stopped", "archived"]
    assert [s.value for s in ItemStatus] == ["active", "archived"]
    assert [d.value for d in DimensionKey] == ["color", "size"]
    assert Locale.ES_CL.value == "es-CL"
    assert Locale.ZH.value == "zh-CN"
    assert [c.value for c in Confidence] == ["high", "medium", "low"]
    assert EffectiveState.VALUE.value == "value"


# --------------------------------------------------------------------------
# es-CL 正式文本 FormalText
# --------------------------------------------------------------------------


def test_formal_text_normalization_and_preservation() -> None:
    # trim 整体首尾；保留内部空格与 LF；不做 300 字单行压缩。
    ft = FormalText("  Leggings   Deportivos  ")
    assert ft.value == "Leggings   Deportivos"
    assert ft.locale is Locale.ES_CL
    assert FormalText("Algodón transpirable") == FormalText("Algodón transpirable")
    assert ft != FormalText("Otra cosa")
    assert FormalText("  Línea 1\n  Línea 2\n").value == "Línea 1\n  Línea 2"


def test_formal_text_accepts_spanish_characters() -> None:
    assert FormalText("Camiseta niño ñandú áéíóú").value == "Camiseta niño ñandú áéíóú"


def test_formal_text_rejects_non_es_cl_locale() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        FormalText("Leggings", locale=Locale.ZH)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.field == "locale"


def test_formal_text_normalizes_nfc_and_newlines() -> None:
    # NFC 合成（e + 组合重音 → é）；CRLF/CR 统一为 LF。
    assert FormalText("polie\u0301ster").value == "poliéster"
    assert FormalText("a\r\nb\rc\n").value == "a\nb\nc"


def test_formal_text_accepts_long_multiline_descriptions() -> None:
    # 通用 TEXT 正式值：详情描述可远超 300 字并保留换行（段落）。
    paragraph = "Tejido de algodón suave y transpirable.\n\n" * 30
    assert len(paragraph) > 300
    ft = FormalText(paragraph)
    assert ft.value == paragraph.rstrip("\n")
    assert "\n" in ft.value


def test_formal_text_rejects_abuse_over_cap() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        FormalText("a" * 20001)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.details["reason"] == "too_long"


def test_formal_text_rejects_chinese_and_bad_control_and_empty() -> None:
    with pytest.raises(InvalidArgumentError):
        FormalText("Poliéster 聚酯纤维")
    with pytest.raises(InvalidArgumentError):
        FormalText("Linea1\tLinea2")  # TAB 属其他控制字符
    with pytest.raises(InvalidArgumentError):
        FormalText("contiene\x00nul")
    with pytest.raises(InvalidArgumentError):
        FormalText("con\x7fdel")
    with pytest.raises(InvalidArgumentError):
        FormalText("   ")
    with pytest.raises(InvalidArgumentError):
        FormalText("\n\n")
    with pytest.raises(InvalidArgumentError):
        FormalText("")
    with pytest.raises(InvalidArgumentError):
        FormalText(123)  # 类型漂移


# --------------------------------------------------------------------------
# FieldValue 四态
# --------------------------------------------------------------------------


def test_value_state_positive() -> None:
    fv = FieldValue(FieldState.VALUE, value=FormalText("Nike"))
    assert fv.state is FieldState.VALUE
    assert fv.value == FormalText("Nike")
    # 标量：严格 int（排除 bool）与严格 bool。
    int_fv = FieldValue(FieldState.VALUE, value=6)
    assert int_fv.value == 6
    assert type(int_fv.value) is int
    assert FieldValue(FieldState.VALUE, value=True).value is True
    # S2-01B1：结构化值必须以类型化值对象出现。
    dec_fv = FieldValue(FieldState.VALUE,
                        value=DecimalValue(Decimal("12.50")))
    assert dec_fv.value == DecimalValue(Decimal("12.5"))
    assert dec_fv.value.text == "12.5"  # type: ignore[union-attr]
    enum_fv = FieldValue(FieldState.VALUE,
                         value=EnumValue("negro", FormalText("Negro")))
    assert enum_fv.value.code == "negro"  # type: ignore[union-attr]
    multi = MultiEnumValue([
        EnumValue("negro", FormalText("Negro")),
        EnumValue("gris_oscuro", FormalText("Gris oscuro")),
    ])
    multi_fv = FieldValue(FieldState.VALUE, value=multi)
    assert [item.code for item in multi_fv.value.items] == \
        ["gris_oscuro", "negro"]  # type: ignore[union-attr]
    meas_fv = FieldValue(
        FieldState.VALUE,
        value=MeasurementValue(DecimalValue(Decimal("180")), "g"))
    assert meas_fv.value.amount == DecimalValue(Decimal("180.00"))  # type: ignore[union-attr]
    range_fv = FieldValue(
        FieldState.VALUE,
        value=RangeValue(DecimalValue(Decimal("60")),
                         DecimalValue(Decimal("90")), unit_code="cm"))
    assert range_fv.value.minimum.text == "60"  # type: ignore[union-attr]
    dur_fv = FieldValue(
        FieldState.VALUE,
        value=DurationValue(DecimalValue(Decimal("30")), "min"))
    assert dur_fv.value.unit_code == "min"  # type: ignore[union-attr]
    id_fv = FieldValue(FieldState.VALUE, value=IdentifierValue("007"))
    assert id_fv.value.value == "007"  # type: ignore[union-attr]


def test_empty_states_positive() -> None:
    for state in (FieldState.UNSET, FieldState.INHERIT, FieldState.NOT_APPLICABLE):
        fv = FieldValue(state)
        assert fv.state is state
        assert fv.value is None


def test_value_state_rejects_business_value_on_other_states() -> None:
    for state in (FieldState.UNSET, FieldState.INHERIT, FieldState.NOT_APPLICABLE):
        with pytest.raises(InvalidArgumentError):
            FieldValue(state, value=FormalText("Nike"))
        with pytest.raises(InvalidArgumentError):
            FieldValue(state, value=1)


def test_value_requires_value_and_forbids_none_empty_text() -> None:
    # 禁止用 None、空字符串或魔法文本替代状态。
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE)
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=None)
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value="")  # 顶层字符串必须经 FormalText
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value="unset")  # 魔法文本不得冒充状态
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value="N/A")
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[1, [2]])  # 不允许嵌套集合


def test_value_domain_rejects_untyped_and_unsafe_values() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value={"a": 1})  # dict 值不允许
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=object())
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=float("nan"))
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=float("inf"))
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=float("2.5"))  # binary float 移除
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=FormalText("Poliéster 聚酯"))
    # Decimal/int/str 不得隐式包装成结构化对象。
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=Decimal("2.5"))
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[DecimalValue(Decimal("1"))])


def test_value_domain_rejects_bare_collections_and_nested_shapes() -> None:
    # S2-01B1：移除裸 list/tuple；多选必须用 MultiEnumValue。
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=["negro", "gris oscuro"])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=("negro",))
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[1, [2]])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[FormalText("Negro")])


def test_value_domain_rejects_non_state_instances() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldValue("value", value=FormalText("x"))  # 裸字符串状态
    with pytest.raises(TypeError):
        FieldValue(FieldState.VALUE, value=FormalText("x"), raw_input=3)  # type: ignore[call-arg]


def test_effective_field_value_supports_structured_values() -> None:
    eff = EffectiveFieldValue(EffectiveState.VALUE,
                              value=DecimalValue(Decimal("12.5")),
                              origin_scope=FieldScope.PRODUCT)
    assert eff.value == DecimalValue(Decimal("12.50"))  # type: ignore[union-attr]
    eff_enum = EffectiveFieldValue(
        EffectiveState.VALUE,
        value=EnumValue("negro", FormalText("Negro")),
        origin_scope=FieldScope.STYLE)
    assert eff_enum.value.code == "negro"  # type: ignore[union-attr]
    # 有效值同样拒绝 float/裸集合。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.VALUE, value=2.5,
                            origin_scope=FieldScope.PRODUCT)
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.VALUE, value=["a"],
                            origin_scope=FieldScope.PRODUCT)


def test_bare_list_values_are_rejected_regardless_of_content() -> None:
    # S2-01B1：裸 list 不是合法 VALUE（必须用 MultiEnumValue/结构化对象），
    # 与内容是否 es-CL 无关。
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=["黑色", "negro"])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[""])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=["ok\ncontrol"])


def test_formal_product_never_holds_raw_user_input() -> None:
    # 正式 Product 只保存最终 es-CL 规范值与声明状态；无 raw_input 槽位，
    # 传入自然语言原文直接拒绝（不能“换个字段”偷偷保留）。
    fv = FieldValue(FieldState.VALUE, value=FormalText("Nike"))
    assert not hasattr(fv, "raw_input")
    assert not hasattr(fv, "raw")
    assert not hasattr(fv, "user_input")
    with pytest.raises(TypeError):
        FieldValue(FieldState.VALUE, value=FormalText("Nike"),
                   raw_input="耐克 尼龙材质")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        FieldValue(FieldState.UNSET, raw_input="nike")  # type: ignore[call-arg]
    # repr/公开视图不含任何原始输入字段。
    assert "raw_input" not in repr(fv)


def test_field_value_frozen() -> None:
    from dataclasses import FrozenInstanceError

    fv = FieldValue(FieldState.VALUE, value=FormalText("Nike"))
    with pytest.raises(FrozenInstanceError):
        fv.value = FormalText("Adidas")  # type: ignore[misc]


# --------------------------------------------------------------------------
# EffectiveFieldValue 与确定性继承链
# --------------------------------------------------------------------------


def test_effective_field_value_invariants() -> None:
    eff = EffectiveFieldValue(EffectiveState.VALUE, value=FormalText("Nike"),
                              origin_scope=FieldScope.PRODUCT)
    assert eff.state is EffectiveState.VALUE
    assert eff.origin_scope is FieldScope.PRODUCT
    assert EffectiveFieldValue(EffectiveState.UNSET).state is EffectiveState.UNSET
    assert EffectiveFieldValue(EffectiveState.NOT_APPLICABLE,
                               origin_scope=FieldScope.VARIANT).state is EffectiveState.NOT_APPLICABLE
    # VALUE 必须有值且必须有来源作用域。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.VALUE, origin_scope=FieldScope.STYLE)
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.VALUE, value=FormalText("x"))
    # 非 VALUE 状态拒绝值。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.NOT_APPLICABLE, value=FormalText("x"),
                            origin_scope=FieldScope.STYLE)
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.UNSET, origin_scope=FieldScope.PRODUCT)
    # 不允许任何形式的 INHERIT 渗入有效值（解析结果与声明分离）。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(FieldState.INHERIT)  # type: ignore[arg-type]


def _fv(state: FieldState, value: object = None) -> FieldValue:
    return FieldValue(state, value=value)


def test_scope_chain_constant_orders_root_to_leaf() -> None:
    assert SCOPE_CHAIN == (FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT)


def test_resolve_target_value_returns_directly() -> None:
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Puma")),
        FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.VARIANT: _fv(FieldState.VALUE, FormalText("Adidas")),
    })
    assert eff.state is EffectiveState.VALUE
    assert eff.value == FormalText("Adidas")
    assert eff.origin_scope is FieldScope.VARIANT


def test_resolve_inherit_looks_up_to_parent() -> None:
    # VARIANT INHERIT → STYLE VALUE。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Adidas")),
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.state is EffectiveState.VALUE
    assert eff.value == FormalText("Adidas")
    assert eff.origin_scope is FieldScope.STYLE

    # 双层 INHERIT：父级再次 INHERIT 才继续到 PRODUCT。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.INHERIT),
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.value == FormalText("Nike")
    assert eff.origin_scope is FieldScope.PRODUCT


def test_resolve_target_unset_never_falls_through_to_parent() -> None:
    # UNSET = 未填写：目标层 UNSET 必须得到 Effective UNSET，不得穿透父 VALUE。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Adidas")),
        FieldScope.VARIANT: _fv(FieldState.UNSET),
    })
    assert eff.state is EffectiveState.UNSET
    assert eff.value is None
    assert eff.origin_scope is None
    # 父层同样规则：INHERIT 之后父层 UNSET 也会中断，不再向上。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.UNSET),
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.state is EffectiveState.UNSET


def test_resolve_missing_target_never_falls_through_to_parent() -> None:
    # 目标声明缺失 = 未填写：同样不得穿透父 VALUE。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Adidas")),
    })
    assert eff.state is EffectiveState.UNSET
    assert resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
    }).state is EffectiveState.UNSET
    assert resolve_field_chain({}).state is EffectiveState.UNSET


def test_resolve_target_not_applicable_is_terminal() -> None:
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Adidas")),
        FieldScope.VARIANT: _fv(FieldState.NOT_APPLICABLE),
    })
    assert eff.state is EffectiveState.NOT_APPLICABLE
    assert eff.origin_scope is FieldScope.VARIANT

    # INHERIT 命中父层 NOT_APPLICABLE 同样终止。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.NOT_APPLICABLE),
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.state is EffectiveState.NOT_APPLICABLE
    assert eff.origin_scope is FieldScope.STYLE


def test_resolve_inherit_at_root_is_forbidden() -> None:
    # 链根（默认 PRODUCT）INHERIT 非法——没有可继承的父级。
    with pytest.raises(InvalidArgumentError) as exc:
        resolve_field_chain({
            FieldScope.PRODUCT: _fv(FieldState.INHERIT),
            FieldScope.STYLE: _fv(FieldState.INHERIT),
            FieldScope.VARIANT: _fv(FieldState.INHERIT),
        })
    assert exc.value.details["reason"] == "inherit_at_root"
    with pytest.raises(InvalidArgumentError):
        resolve_field_chain({FieldScope.PRODUCT: _fv(FieldState.INHERIT)},
                            scopes=(FieldScope.PRODUCT,))
    # PRODUCT INHERIT 未被子层 INHERIT 触达时是死声明；模型层禁止落库，
    # 解析层对孤立声明返回目标 UNSET 而不回显。
    assert resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.INHERIT),
    }).state is EffectiveState.UNSET


def test_resolve_chain_honours_explicit_scope_subset() -> None:
    # 合法的非空前缀链：(PRODUCT,) 与 (PRODUCT, STYLE)。
    eff = resolve_field_chain(
        {FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Leggings"))},
        scopes=(FieldScope.PRODUCT,),
    )
    assert eff.value == FormalText("Leggings")
    assert eff.origin_scope is FieldScope.PRODUCT

    eff = resolve_field_chain(
        {FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Adidas"))},
        scopes=(FieldScope.PRODUCT, FieldScope.STYLE),
    )
    assert eff.value == FormalText("Adidas")
    assert eff.origin_scope is FieldScope.STYLE


def test_resolve_chain_scopes_must_be_nonempty_prefix_of_scope_chain() -> None:
    product_scope = FieldScope.PRODUCT
    style_scope = FieldScope.STYLE
    variant_scope = FieldScope.VARIANT
    # 非法链一律 fail-closed（DomainError，非 IndexError/歧义）。
    for bad in (
        (),  # 空链
        (style_scope,),  # 起点非 PRODUCT
        (variant_scope,),  # 起点非 PRODUCT
        (style_scope, variant_scope),  # 起点非 PRODUCT
        (product_scope, variant_scope),  # 跳级（缺 STYLE）
        (product_scope, product_scope),  # 重复
        (product_scope, style_scope, style_scope),  # 重复
        (product_scope, style_scope, variant_scope, product_scope),  # 超长+乱序
        (variant_scope, style_scope, product_scope),  # 逆序
        (product_scope, variant_scope, style_scope),  # 乱序
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            resolve_field_chain({}, scopes=bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_chain"


def test_resolve_chain_valid_prefixes_work() -> None:
    empty = {}
    assert resolve_field_chain(empty, scopes=(FieldScope.PRODUCT,)).state \
        is EffectiveState.UNSET
    assert resolve_field_chain(empty, scopes=(FieldScope.PRODUCT,
                                              FieldScope.STYLE)).state \
        is EffectiveState.UNSET
    assert resolve_field_chain(empty, scopes=SCOPE_CHAIN).state \
        is EffectiveState.UNSET


def test_resolve_chain_rejects_out_of_chain_scopes() -> None:
    with pytest.raises(InvalidArgumentError):
        resolve_field_chain(
            {FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("x"))},
            scopes=(FieldScope.PRODUCT,),
        )


# --------------------------------------------------------------------------
# core.v2 纯领域导入边界
# --------------------------------------------------------------------------

_ALLOWED_IMPORT_ROOTS = frozenset({
    "__future__", "abc", "collections", "copy", "dataclasses", "decimal",
    "enum", "json", "math", "re", "typing", "types", "unicodedata",
})
_FORBIDDEN_IMPORT_ROOTS = frozenset({
    "os", "sys", "io", "pathlib", "sqlite3", "sqlite", "http", "socket",
    "urllib", "requests", "subprocess", "fastapi", "uvicorn", "flask",
    "pytest", "runtime", "cli", "commerce_ops", "commerce-ops", "core",
    "app", "adapters",
})


def test_core_v2_modules_only_import_pure_stdlib() -> None:
    modules = [
        core.v2,
        core.v2.errors,
        core.v2.enums,
        core.v2.fields,
        core.v2.models,
        core.v2.serialization,
        core.v2.values,
    ]
    assert modules[1:]  # 全部子模块均可导入
    for module in modules:
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue  # 包内相对导入
                roots = [(node.module or "").split(".")[0]]
            else:
                continue
            for root in roots:
                assert root not in _FORBIDDEN_IMPORT_ROOTS, (
                    f"{module.__name__} 引入了被禁止的模块 {root!r}"
                )
                assert root in _ALLOWED_IMPORT_ROOTS, (
                    f"{module.__name__} 引入了未登记的模块 {root!r}"
                )


def test_core_v2_public_surface_does_not_expose_helpers() -> None:
    # 只暴露纯领域符号；不暴露任何持久化/生成/IO 助手。
    for name in ("generate_sku", "allocate", "persist", "load", "save", "delete"):
        assert not hasattr(core.v2, name)


@pytest.mark.parametrize("lo,hi", [
    (0x2E80, 0x2EFF), (0x3000, 0x303F), (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0xFF00, 0xFFEF),
    (0x20000, 0x2FA1F),
])
def test_cjk_detection_preserves_range_boundaries(lo, hi):
    from core.v2.fields import contains_cjk
    for codepoint in (lo, (lo + hi) // 2, hi):
        assert contains_cjk("Descripción española " + chr(codepoint) + " final")
    for codepoint in (lo - 1, hi + 1):
        assert not contains_cjk(chr(codepoint))


@pytest.mark.parametrize("codepoint", [*range(32), 127])
def test_formal_text_control_character_contract(codepoint):
    value = "inicio" + chr(codepoint) + "final"
    if codepoint in (10, 13):
        assert FormalText(value).value == "inicio\nfinal"
    else:
        with pytest.raises(InvalidArgumentError) as exc:
            FormalText(value)
        assert exc.value.details["reason"] == "control_chars"


def test_formal_text_long_spanish_and_supplementary_characters():
    from core.v2.fields import contains_cjk
    value = ("Descripción áéíóú ñ — suave.\n" * 500) + "😀"
    assert FormalText(value).value == value
    assert not contains_cjk("")
    with pytest.raises(InvalidArgumentError) as exc:
        FormalText(value + "中")
    assert exc.value.details["reason"] == "non_es_cl_text"
