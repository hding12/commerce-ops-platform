"""S2-01A core.v2 字段/错误/枚举定向测试（先写后实现，红→绿）。

覆盖：稳定错误模型、四态 FieldValue 正反例、es-CL 正式文本、
EffectiveFieldValue/确定性继承链、以及 core.v2 纯领域导入边界。
测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
"""

from __future__ import annotations

import ast
import inspect

import pytest

import core.v2
from core.v2 import errors as err_mod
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


def test_formal_text_es_cl_normalization() -> None:
    ft = FormalText("  Leggings   Deportivos  ")
    assert ft.value == "Leggings Deportivos"
    assert ft.locale is Locale.ES_CL
    assert FormalText("Algodón transpirable") == FormalText("Algodón transpirable")
    assert ft != FormalText("Otra cosa")


def test_formal_text_accepts_spanish_characters() -> None:
    assert FormalText("Camiseta niño ñandú áéíóú").value == "Camiseta niño ñandú áéíóú"


def test_formal_text_rejects_non_es_cl_locale() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        FormalText("Leggings", locale=Locale.ZH)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.field == "locale"


def test_formal_text_rejects_chinese_and_control_and_empty() -> None:
    with pytest.raises(InvalidArgumentError):
        FormalText("Poliéster 聚酯纤维")
    with pytest.raises(InvalidArgumentError):
        FormalText("Linea1\nLinea2")
    with pytest.raises(InvalidArgumentError):
        FormalText("   ")
    with pytest.raises(InvalidArgumentError):
        FormalText("")
    with pytest.raises(InvalidArgumentError):
        FormalText("contiene\x00nul")
    with pytest.raises(InvalidArgumentError):
        FormalText(123)  # 类型漂移


# --------------------------------------------------------------------------
# FieldValue 四态
# --------------------------------------------------------------------------


def test_value_state_positive() -> None:
    fv = FieldValue(FieldState.VALUE, value=FormalText("Nike"), raw_input="nike")
    assert fv.state is FieldState.VALUE
    assert fv.value == FormalText("Nike")
    assert fv.raw_input == "nike"
    # 标量值与列表值（稳定代码/候选项）也允许。
    assert FieldValue(FieldState.VALUE, value=6).value == 6
    assert FieldValue(FieldState.VALUE, value=True).value is True
    assert FieldValue(FieldState.VALUE, value=2.5).value == 2.5
    fv_list = FieldValue(FieldState.VALUE, value=["negro", "gris oscuro"])
    assert fv_list.value == ("negro", "gris oscuro")  # 列表归一为不可变元组


def test_empty_states_positive() -> None:
    for state in (FieldState.UNSET, FieldState.INHERIT, FieldState.NOT_APPLICABLE):
        fv = FieldValue(state)
        assert fv.state is state
        assert fv.value is None
        assert fv.raw_input is None


def test_value_state_rejects_business_value_on_other_states() -> None:
    for state in (FieldState.UNSET, FieldState.INHERIT, FieldState.NOT_APPLICABLE):
        with pytest.raises(InvalidArgumentError):
            FieldValue(state, value=FormalText("Nike"))
        with pytest.raises(InvalidArgumentError):
            FieldValue(state, value=1)
        with pytest.raises(InvalidArgumentError):
            FieldValue(state, raw_input="nike")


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
        FieldValue(FieldState.VALUE, value=FormalText("Poliéster 聚酯"))


def test_value_domain_rejects_non_state_instances() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldValue("value", value=FormalText("x"))  # 裸字符串状态
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=FormalText("x"), raw_input=3)


def test_list_tokens_are_formal_es_values() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=["黑色", "negro"])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=[""])
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=["ok\ncontrol"])


def test_raw_input_free_text_allows_zh_but_no_control() -> None:
    # raw_input 是审核用原始输入，可含中文/西语混合自然语言。
    fv = FieldValue(FieldState.VALUE, value=FormalText("Nike"), raw_input="耐克 nike")
    assert fv.raw_input == "耐克 nike"
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=FormalText("Nike"), raw_input="  ")
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE, value=FormalText("Nike"), raw_input="a\x00b")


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
    # 非 VALUE 状态拒绝值/raw_input。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.NOT_APPLICABLE, value=FormalText("x"),
                            origin_scope=FieldScope.STYLE)
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.UNSET, origin_scope=FieldScope.PRODUCT)
    # raw_input 只允许出现在 VALUE。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(EffectiveState.NOT_APPLICABLE, origin_scope=FieldScope.STYLE,
                            raw_input="x")
    # 不允许任何形式的 INHERIT 渗入有效值（解析结果与声明分离）。
    with pytest.raises(InvalidArgumentError):
        EffectiveFieldValue(FieldState.INHERIT)  # type: ignore[arg-type]


def _fv(state: FieldState, value: object = None, raw: str | None = None) -> FieldValue:
    return FieldValue(state, value=value, raw_input=raw)


def test_scope_chain_constant_orders_root_to_leaf() -> None:
    assert SCOPE_CHAIN == (FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT)


def test_resolve_chain_leaf_first_explicit_wins() -> None:
    # 最近显式层（叶子优先）生效：style 覆盖 product。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.INHERIT),
        FieldScope.VARIANT: _fv(FieldState.UNSET),
    })
    assert eff.state is EffectiveState.VALUE
    assert eff.value == FormalText("Nike")
    assert eff.origin_scope is FieldScope.PRODUCT
    assert eff.raw_input is None

    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.VALUE, FormalText("Adidas")),
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.value == FormalText("Adidas")
    assert eff.origin_scope is FieldScope.STYLE


def test_resolve_chain_not_applicable_is_terminal() -> None:
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("Nike")),
        FieldScope.STYLE: _fv(FieldState.NOT_APPLICABLE),
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.state is EffectiveState.NOT_APPLICABLE
    assert eff.origin_scope is FieldScope.STYLE


def test_resolve_chain_unset_when_no_terminal() -> None:
    eff = resolve_field_chain({
        FieldScope.VARIANT: _fv(FieldState.INHERIT),
    })
    assert eff.state is EffectiveState.UNSET
    assert eff.value is None
    assert eff.origin_scope is None
    assert resolve_field_chain({}).state is EffectiveState.UNSET
    # 全 UNSET 视同无显式值。
    eff = resolve_field_chain({
        FieldScope.PRODUCT: _fv(FieldState.UNSET),
        FieldScope.VARIANT: _fv(FieldState.UNSET),
    })
    assert eff.state is EffectiveState.UNSET


def test_resolve_chain_honours_explicit_scope_subset() -> None:
    eff = resolve_field_chain(
        {FieldScope.VARIANT: _fv(FieldState.VALUE, FormalText("Leggings"))},
        scopes=(FieldScope.VARIANT,),
    )
    assert eff.value == FormalText("Leggings")
    assert eff.origin_scope is FieldScope.VARIANT


def test_resolve_chain_rejects_out_of_chain_scopes() -> None:
    with pytest.raises(InvalidArgumentError):
        resolve_field_chain(
            {FieldScope.PRODUCT: _fv(FieldState.VALUE, FormalText("x"))},
            scopes=(FieldScope.VARIANT,),
        )


# --------------------------------------------------------------------------
# core.v2 纯领域导入边界
# --------------------------------------------------------------------------

_ALLOWED_IMPORT_ROOTS = frozenset({
    "__future__", "abc", "collections", "copy", "dataclasses", "enum",
    "json", "math", "re", "typing", "types", "unicodedata",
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
