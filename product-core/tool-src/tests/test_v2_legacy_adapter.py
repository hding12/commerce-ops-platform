"""S2-01C1 core.v2 旧内核兼容 Adapter 测试（先写后实现）。

覆盖：runtime-checkable LegacyCorePort 形状；LegacyCoreAdapter 只接受
显式注入的四个内存 callable（无默认实例/自动发现/路径配置，import 不读
字典/文件/环境）；成功路径；输入在调用前深拷贝（旧 callable 原地修改不
污染调用者）；返回结果深拷贝并与旧实现内部对象脱钩；JSON 安全输入的
有限深度/节点规模边界（确定性小样本，不做海量输入）；坏形状输出拒绝；
旧异常统一包装为安全 DomainError（固定 capability/reason，不回显异常
repr/输入正文/路径/任意用户 key，cause 链不保留）；返回 Mapping 的
渠道/运营/SKU 字段递归 fail-closed 隔离；并发调用无共享可变状态；
不导入或调用真实旧模块（core.normalize/title_engine/detail_plan/
catalog_model/catalog_structure/runtime）。

本测试不使用条件 skip/sleep/网络/真实旧模块，不使用 except Exception/pass。
模块级 fixture 只为数据根纪律显式声明临时数据根（纯内存，不读取）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import core.v2
from core.v2 import LegacyCoreAdapter, LegacyCorePort
from core.v2.errors import (
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from core.v2.legacy_adapter import (
    CAP_BUILD_DETAIL_PLAN,
    CAP_BUILD_FULL_TITLE,
    CAP_NORMALIZE_FACTS,
    CAP_VALIDATE_CATALOG,
    MAX_JSON_DEPTH,
    MAX_JSON_NODES,
    REASON_CALLABLE_FAILED,
    REASON_CHANNEL_FIELD_LEAK,
    REASON_INPUT_NOT_MAPPING,
    REASON_INPUT_UNSAFE,
    REASON_RESULT_MALFORMED,
    REASON_RESULT_UNSAFE,
)


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    root = tmp_path_factory.mktemp("v2-c1-legacy-adapter-data-roots")
    previous = {
        key: os.environ.get(key)
        for key in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT")
    }
    os.environ["COMMERCE_OPS_DATA_ROOT"] = str(root / "data")
    os.environ["COMMERCE_OPS_SECRETS_ROOT"] = str(root / "secrets")
    yield
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# ---------------------------------------------------------------------------
# 构造助手（全部为纯内存 fake callable）
# ---------------------------------------------------------------------------


def _default_normalize(facts: object) -> dict[str, object]:
    return {"title": "Calzas deportivas de mujer", "ok": True}


def _default_title(facts: object) -> str:
    return "Calzas deportivas de mujer — pack x2"


def _default_detail(facts: object) -> dict[str, object]:
    return {
        "sections": [
            {"heading": "Descripción", "body": "Leggings de tiro alto."},
            {"heading": "Cuidado", "body": "Lavar en frío."},
        ],
        "ok": True,
    }


def _default_catalog(catalog: object) -> dict[str, object]:
    return {"ok": True, "issues": []}


def build_adapter(
    *,
    normalize: object = None,
    title: object = None,
    detail: object = None,
    catalog: object = None,
) -> LegacyCoreAdapter:
    """以给定 fake callable 构造 Adapter；缺省项使用上面的纯内存默认 fake。"""
    return LegacyCoreAdapter(
        normalize_facts=(
            _default_normalize if normalize is None else normalize
        ),
        build_full_title=(_default_title if title is None else title),
        build_detail_plan=(_default_detail if detail is None else detail),
        validate_catalog=(_default_catalog if catalog is None else catalog),
    )


def _chain_of_dicts(depth: int) -> dict[str, object]:
    """构造恰好 depth 层嵌套 dict（每层一个 'next' 键，最内层 'leaf' 标量）。"""
    root: dict[str, object] = {}
    if depth <= 0:
        root["leaf"] = 1
        return root
    node = root
    for _ in range(depth - 1):
        child: dict[str, object] = {}
        node["next"] = child
        node = child
    node["leaf"] = 1
    return root


class _ExplodingItemsMapping(Mapping):
    """小型爆炸 Mapping：遍历 items() 时抛任意异常（非海量输入）。"""

    def __getitem__(self, key: str) -> object:
        raise KeyError(key)

    def __iter__(self):
        return iter(())

    def __len__(self) -> int:
        return 0

    def items(self):
        raise RuntimeError("TOKEN-MAP-ITER-BOOM")


class _SelfRecursingItemsMapping(Mapping):
    """小型爆炸 Mapping：items() 自递归触发 RecursionError。"""

    def __getitem__(self, key: str) -> object:
        raise KeyError(key)

    def __iter__(self):
        return iter(())

    def __len__(self) -> int:
        return 0

    def items(self):
        return self.items()


class _ExplodingIterSequence(list):
    """小型爆炸 Sequence：__iter__ 抛任意异常（非海量输入）。"""

    def __iter__(self):
        raise RuntimeError("TOKEN-SEQ-ITER-BOOM")


# ---------------------------------------------------------------------------
# Protocol 形状与注入纪律
# ---------------------------------------------------------------------------


class _FullProvider:
    def normalize_facts(self, facts: object) -> dict[str, object]:
        return {"ok": True}

    def build_full_title(self, facts: object) -> str:
        return "Título"

    def build_detail_plan(self, facts: object) -> dict[str, object]:
        return {"ok": True}

    def validate_catalog(self, catalog: object) -> dict[str, object]:
        return {"ok": True}


class _PartialProvider:
    def normalize_facts(self, facts: object) -> dict[str, object]:
        return {"ok": True}

    def build_full_title(self, facts: object) -> str:
        return "Título"

    def validate_catalog(self, catalog: object) -> dict[str, object]:
        return {"ok": True}


def test_legacy_core_port_is_runtime_checkable_protocol() -> None:
    assert isinstance(_FullProvider(), LegacyCorePort)
    # 缺少 build_detail_plan 能力的对象不满足端口。
    assert not isinstance(_PartialProvider(), LegacyCorePort)
    assert not isinstance(object(), LegacyCorePort)


def test_adapter_satisfies_legacy_core_port() -> None:
    adapter = build_adapter()
    assert isinstance(adapter, LegacyCorePort)
    # 端口成员即四个纯内存能力方法。
    for name in (
        "normalize_facts",
        "build_full_title",
        "build_detail_plan",
        "validate_catalog",
    ):
        assert callable(getattr(adapter, name))


def test_adapter_requires_explicit_injection_without_defaults() -> None:
    # 无默认实例：不传参即构造失败。
    with pytest.raises(TypeError):
        LegacyCoreAdapter()  # type: ignore[call-arg]
    # 显式 None / 不可调用对象拒绝（固定 reason，不写路径）。
    for param_name in (
        "normalize_facts",
        "build_full_title",
        "build_detail_plan",
        "validate_catalog",
    ):
        kwargs = {
            "normalize_facts": _default_normalize,
            "build_full_title": _default_title,
            "build_detail_plan": _default_detail,
            "validate_catalog": _default_catalog,
        }
        kwargs[param_name] = None
        with pytest.raises(InvalidArgumentError) as exc:
            LegacyCoreAdapter(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert exc.value.details.get("parameter") == param_name
        with pytest.raises(InvalidArgumentError):
            LegacyCoreAdapter(**{**kwargs, param_name: "not callable"})  # type: ignore[arg-type]


def test_importing_core_v2_does_not_load_legacy_modules() -> None:
    """导入 core.v2（含 legacy_adapter）不得带入真实旧模块。

    全量回归中其它测试可能先导入旧 core 模块，污染当前 pytest 进程的
    sys.modules；本测试因此不得依赖当前进程的模块初始状态或测试执行顺序，
    也不得删除当前进程的 sys.modules 项。改为用 sys.executable 启动一个
    全新 Python 子进程：仅在其中 import core.v2（含 legacy_adapter），随后
    检查旧模块未进入该子进程的 sys.modules 与包/模块命名空间。结果以固定
    的 JSON 正文 + 退出码回传，失败信息不读取或回显环境变量/路径/secrets。
    """
    # core 包所在源码根（含 core 的父目录）作为子进程 cwd：`python -c` 会从
    # cwd 解析 `import core`，使探测程序文本保持完全固定、不含任何动态内容。
    src_root = str(Path(core.__file__).resolve().parent.parent)
    proc = subprocess.run(
        [sys.executable, "-c", _IMPORT_ISOLATION_PROBE],
        cwd=src_root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # 断言信息只回传固定 JSON 中的模块名；不回显 stderr/路径/环境变量。
    assert proc.returncode == 0, (
        "导入隔离探测子进程非零退出；导入 core.v2 疑似带回旧模块或子进程异常。"
    )
    payload = json.loads(proc.stdout)
    assert payload.get("ok") is True, (
        "导入 core.v2 不应加载旧模块，实际报告："
        + json.dumps(payload, sort_keys=True)
    )


# 固定探测程序文本：在全新子进程中仅 import core.v2（含 legacy_adapter），
# 检查旧模块名未进入 sys.modules 与包/模块命名空间；结果以 JSON + 退出码回传。
# 文本不含任何环境变量/路径/secrets/业务数据引用。
_IMPORT_ISOLATION_PROBE = """\
import json
import sys

import core.v2
import core.v2.legacy_adapter as mod

_LEGACY_MODULES = (
    "core.normalize",
    "core.title_engine",
    "core.detail_plan",
    "core.catalog_model",
    "core.catalog_structure",
    "core.runtime",
)
_LEGACY_SHORT = (
    "normalize",
    "title_engine",
    "detail_plan",
    "catalog_model",
    "catalog_structure",
    "runtime",
)

loaded_modules = [name for name in _LEGACY_MODULES if name in sys.modules]
leaked_core_v2 = [name for name in _LEGACY_SHORT if hasattr(core.v2, name)]
leaked_adapter = [name for name in _LEGACY_SHORT if hasattr(mod, name)]
surface = [name for name in ("default", "discover", "load") if hasattr(mod, name)]

ok = not (loaded_modules or leaked_core_v2 or leaked_adapter or surface)
print(
    json.dumps(
        {
            "ok": ok,
            "loaded_modules": loaded_modules,
            "leaked_core_v2": leaked_core_v2,
            "leaked_adapter": leaked_adapter,
            "surface": surface,
        },
        sort_keys=True,
    )
)
sys.exit(0 if ok else 1)
"""


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


def test_normalize_facts_success() -> None:
    adapter = build_adapter()
    result = adapter.normalize_facts({"genero": "mujer", "tipo": "calzas"})
    assert isinstance(result, dict)
    assert result == {"title": "Calzas deportivas de mujer", "ok": True}


def test_build_full_title_success_returns_full_title_untouched() -> None:
    # title 只表示未按渠道裁剪的完整标题；返回原值（不裁剪、不 strip 改写）。
    adapter = build_adapter(
        title=lambda facts: "  Título completo de prueba con espacios  "
    )
    result = adapter.build_full_title({"marca": "Marca X"})
    assert isinstance(result, str)
    assert result == "  Título completo de prueba con espacios  "


def test_build_detail_plan_success() -> None:
    adapter = build_adapter()
    result = adapter.build_detail_plan({"genero": "mujer"})
    assert isinstance(result, dict)
    assert result["ok"] is True
    assert len(result["sections"]) == 2


def test_validate_catalog_success() -> None:
    adapter = build_adapter()
    result = adapter.validate_catalog({"product_key": "p-1"})
    assert isinstance(result, dict)
    assert result == {"ok": True, "issues": []}


# ---------------------------------------------------------------------------
# 输入：JSON 安全 + 有界复制
# ---------------------------------------------------------------------------


def test_input_root_must_be_a_mapping() -> None:
    adapter = build_adapter()
    for bad in ([], ("a",), "texto", 42, None, 1.5, b"bytes"):
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.normalize_facts(bad)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert exc.value.details.get("capability") == CAP_NORMALIZE_FACTS
        assert exc.value.details.get("reason") == REASON_INPUT_NOT_MAPPING
        with pytest.raises(InvalidArgumentError):
            adapter.build_full_title(bad)  # type: ignore[arg-type]


def test_input_rejects_non_string_keys() -> None:
    adapter = build_adapter()
    with pytest.raises(InvalidArgumentError) as exc:
        adapter.normalize_facts({1: "valor"})  # type: ignore[dict-item]
    assert exc.value.details.get("reason") == REASON_INPUT_UNSAFE
    with pytest.raises(InvalidArgumentError):
        adapter.normalize_facts({"anidado": {None: "x"}})  # type: ignore[dict-item]


def test_input_rejects_non_json_scalars_and_non_finite_floats() -> None:
    adapter = build_adapter()
    for payload in (
        {"anidado": float("nan")},
        {"anidado": float("inf")},
        {"anidado": b"bytes"},
        {"anidado": {1, 2}},
        {"anidado": object()},
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.normalize_facts(payload)
        assert exc.value.details.get("reason") == REASON_INPUT_UNSAFE


def test_input_depth_and_node_bounds_are_finite() -> None:
    adapter = build_adapter()
    # 合法嵌套（含标量/列表/浮点/布尔/None/中文键）通过。
    ok_input = {
        "titulo": "Calzas",
        "precio_texto": "no aplica",
        "detalle": {"material": ["algodón", "poliéster"], "ratio": 0.8},
        "activo": True,
        "nota": None,
    }
    assert adapter.normalize_facts(ok_input)["ok"] is True

    # 深度边界：MAX_JSON_DEPTH 层通过，MAX_JSON_DEPTH+1 层拒绝。
    adapter.normalize_facts(_chain_of_dicts(MAX_JSON_DEPTH))
    with pytest.raises(InvalidArgumentError) as exc:
        adapter.normalize_facts(_chain_of_dicts(MAX_JSON_DEPTH + 1))
    assert exc.value.details.get("reason") == REASON_INPUT_UNSAFE

    # 节点规模边界：MAX_JSON_NODES+1 个节点拒绝（确定性小样本）。
    oversized = {f"k{i}": i for i in range(MAX_JSON_NODES + 1)}
    with pytest.raises(InvalidArgumentError) as exc:
        adapter.normalize_facts(oversized)
    assert exc.value.details.get("reason") == REASON_INPUT_UNSAFE
    # 输入错误不回显输入正文。
    public = repr(exc.value.to_public())
    assert "k0" not in public


def test_input_deep_copied_before_legacy_call() -> None:
    """旧 callable 原地修改输入不得污染调用者数据。"""
    calls: list[dict[str, object]] = []

    def mutating_normalize(facts: dict[str, object]) -> dict[str, object]:
        calls.append(facts)
        facts["root_added"] = True
        facts.pop("root_original", None)
        nested = facts["nested"]
        assert isinstance(nested, dict)
        nested["key"] = "changed"
        items = facts["items"]
        assert isinstance(items, list)
        items.append("extra")
        return {"ok": True, "seen": sorted(facts)}

    adapter = build_adapter(normalize=mutating_normalize)
    original = {
        "root_original": 1,
        "nested": {"key": "v", "otro": 2},
        "items": ["a", "b"],
    }
    expected = {
        "root_original": 1,
        "nested": {"key": "v", "otro": 2},
        "items": ["a", "b"],
    }
    result = adapter.normalize_facts(original)
    # 调用者原对象完全未被污染（根增删、嵌套 dict、嵌套 list 均安全）。
    assert original == expected
    # 旧 callable 收到的是一份独立副本。
    assert calls[0] is not original
    assert calls[0]["root_added"] is True
    assert "root_original" not in calls[0]


# ---------------------------------------------------------------------------
# 输出：有界 JSON 安全 + 深拷贝脱钩 + 固定形状
# ---------------------------------------------------------------------------


def test_result_is_deep_copied_and_detached_from_legacy_state() -> None:
    """返回结果与旧实现内部对象脱钩：调用方改写不得污染旧实现状态。"""
    holder: dict[str, object] = {
        "internal": {
            "title": "T1",
            "nested": {"tags": ["a", "b"]},
        }
    }

    def retained_normalize(facts: object) -> dict[str, object]:
        value = holder["internal"]
        assert isinstance(value, dict)
        return value

    adapter = build_adapter(normalize=retained_normalize)
    pristine = {
        "title": "T1",
        "nested": {"tags": ["a", "b"]},
    }

    first = adapter.normalize_facts({})
    assert first == pristine
    assert first is not holder["internal"]
    # 调用方深度改写返回对象。
    first["title"] = "HACKED"
    nested = first["nested"]
    assert isinstance(nested, dict)
    nested["tags"].append("HACKED")  # type: ignore[union-attr]
    first["added"] = True
    # 旧实现内部对象保持原样；后续调用仍返回干净的独立副本。
    assert holder["internal"] == pristine
    second = adapter.normalize_facts({})
    assert second == pristine
    assert second is not holder["internal"]
    second["title"] = "HACKED-2"
    assert holder["internal"] == pristine


def test_result_rejects_malformed_root_shapes() -> None:
    adapter = build_adapter(
        normalize=lambda facts: ["no soy un mapping"],  # type: ignore[return-value]
        title=lambda facts: 42,  # type: ignore[return-value]
        detail=lambda facts: ("sections", "nope"),  # type: ignore[return-value]
        catalog=lambda catalog: None,  # type: ignore[return-value]
    )
    for capability, call in (
        (CAP_NORMALIZE_FACTS, lambda: adapter.normalize_facts({})),
        (CAP_BUILD_FULL_TITLE, lambda: adapter.build_full_title({})),
        (CAP_BUILD_DETAIL_PLAN, lambda: adapter.build_detail_plan({})),
        (CAP_VALIDATE_CATALOG, lambda: adapter.validate_catalog({})),
    ):
        with pytest.raises(InvalidStateError) as exc:
            call()
        assert exc.value.code is ErrorCode.INVALID_STATE
        assert exc.value.details.get("capability") == capability
        assert exc.value.details.get("reason") == REASON_RESULT_MALFORMED


def test_title_rejects_empty_or_blank_full_title() -> None:
    for bad_title in ("", "   "):
        adapter = build_adapter(title=lambda facts: bad_title)
        with pytest.raises(InvalidStateError) as exc:
            adapter.build_full_title({})
        assert exc.value.details.get("reason") == REASON_RESULT_MALFORMED


def test_result_rejects_non_json_safe_or_unbounded_output() -> None:
    adapter = build_adapter(
        normalize=lambda facts: {"x": float("nan")},  # type: ignore[dict-item]
        detail=lambda facts: {"anidado": b"bytes"},  # type: ignore[dict-item]
        catalog=lambda catalog: _chain_of_dicts(MAX_JSON_DEPTH + 1),
    )
    with pytest.raises(InvalidStateError) as exc:
        adapter.normalize_facts({})
    assert exc.value.details.get("reason") == REASON_RESULT_UNSAFE
    with pytest.raises(InvalidStateError) as exc:
        adapter.build_detail_plan({})
    assert exc.value.details.get("reason") == REASON_RESULT_UNSAFE
    with pytest.raises(InvalidStateError) as exc:
        adapter.validate_catalog({})
    assert exc.value.details.get("reason") == REASON_RESULT_UNSAFE


def test_malformed_and_unsafe_result_errors_do_not_echo_content() -> None:
    adapter = build_adapter(
        normalize=lambda facts: ["TOKEN-SHAPE-SECRET"],  # type: ignore[return-value]
        title=lambda facts: None,  # type: ignore[return-value]
    )
    with pytest.raises(InvalidStateError) as exc:
        adapter.normalize_facts({})
    public = repr(exc.value.to_public())
    assert "TOKEN-SHAPE-SECRET" not in public
    assert exc.value.details.get("reason") == REASON_RESULT_MALFORMED
    with pytest.raises(InvalidStateError) as exc2:
        adapter.build_full_title({})
    public2 = repr(exc2.value.to_public())
    # 返回正文（None 值）不得以任何形式出现在公开结构。
    assert "None" not in public2
    assert exc2.value.details.get("reason") == REASON_RESULT_MALFORMED


# ---------------------------------------------------------------------------
# 异常包装：安全 DomainError，不回显 cause/正文/用户 key
# ---------------------------------------------------------------------------


def test_legacy_exception_wrapped_without_leaking_cause_or_text() -> None:
    def exploding_title(facts: object) -> str:
        raise ValueError("TOKEN-LEGACY-SECRET-ABC")

    adapter = build_adapter(title=exploding_title)
    with pytest.raises(InvalidStateError) as exc:
        adapter.build_full_title({"marca": "Marca"})
    err = exc.value
    assert err.code is ErrorCode.INVALID_STATE
    assert err.details.get("capability") == CAP_BUILD_FULL_TITLE
    assert err.details.get("reason") == REASON_CALLABLE_FAILED
    # 不回显异常 repr/正文/输入正文/路径/用户 key。
    public = repr(err.to_public())
    assert "TOKEN-LEGACY-SECRET-ABC" not in public
    assert "ValueError" not in public
    assert "Marca" not in public
    assert "exploding_title" not in public
    # cause 链不保留。
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert str(err) == err.message


def test_wrapped_error_does_not_echo_user_keys_or_input() -> None:
    def exploding_normalize(facts: object) -> dict[str, object]:
        raise KeyError("zzz_usuario_key_7281")

    adapter = build_adapter(normalize=exploding_normalize)
    with pytest.raises(InvalidStateError) as exc:
        adapter.normalize_facts({"zzz_input_secret_3382": "valor"})
    public = repr(exc.value.to_public())
    assert "zzz_usuario_key_7281" not in public
    assert "zzz_input_secret_3382" not in public
    assert exc.value.details.get("reason") == REASON_CALLABLE_FAILED


def test_domain_error_raised_inside_legacy_is_rewrapped_safely() -> None:
    def legacy_raises_domain(facts: object) -> dict[str, object]:
        raise InvalidStateError(
            "INNER-DOMAIN-SECRET",
            details={"llave_usuario": "valor secreto"},
        )

    adapter = build_adapter(detail=legacy_raises_domain)
    with pytest.raises(InvalidStateError) as exc:
        adapter.build_detail_plan({})
    err = exc.value
    assert err is not None
    assert err.details.get("capability") == CAP_BUILD_DETAIL_PLAN
    assert err.details.get("reason") == REASON_CALLABLE_FAILED
    public = repr(err.to_public())
    assert "INNER-DOMAIN-SECRET" not in public
    assert "llave_usuario" not in public
    assert "valor secreto" not in public
    assert err.__cause__ is None


# ---------------------------------------------------------------------------
# 渠道/运营/SKU 字段隔离（递归 fail-closed，不静默丢弃）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_key",
    [
        # 精确受控词。
        "price", "cost", "stock", "inventory", "publish", "account",
        "platform", "channel", "listing", "sku", "category_id",
        # SKU 复合精确词。
        "internal_sku", "seller_sku",
        # 受控前缀形式。
        "price_clp", "seller_account_id", "publish_state",
        "listing_plan_id", "platform_id", "channel_code", "stock_qty",
        "inventory_count", "sku_basis", "sku_category_code",
        "category_id_ml", "price_history",
        # 复合词末段规范复数（category_id → category_ids）同样 fail-closed。
        "category_ids", "category_ids_ml",
        # 复数/大小写变体。
        "prices", "stocks", "accounts", "Price", "CHANNEL_CODE",
    ],
)
def test_normalize_result_rejects_channel_operations_and_sku_keys(
    bad_key: str,
) -> None:
    marker = "TOKEN-LEAK-VALUE"
    payload: dict[str, object] = {"title": "ok", bad_key: marker}

    adapter = build_adapter(normalize=lambda facts: payload)
    with pytest.raises(InvalidStateError) as exc:
        adapter.normalize_facts({})
    err = exc.value
    assert err.code is ErrorCode.INVALID_STATE
    assert err.details.get("capability") == CAP_NORMALIZE_FACTS
    assert err.details.get("reason") == REASON_CHANNEL_FIELD_LEAK
    # 固定 details 形状：不出现任意用户 key/value。
    assert set(err.details) == {"capability", "reason"}
    public = repr(err.to_public())
    assert marker not in public
    assert "title" not in public


def test_leak_error_never_echoes_the_offending_key_literal() -> None:
    # 受控词可能出现在固定 message/reason 文案中，因此用唯一字面量验证：
    # 具体命中 key（而非受控词族）绝不回显。
    for bad_key in ("price_9281_zzz", "stock_4427_zzz"):
        payload: dict[str, object] = {bad_key: "valor"}
        adapter = build_adapter(normalize=lambda facts: payload)
        with pytest.raises(InvalidStateError) as exc:
            adapter.normalize_facts({})
        public = repr(exc.value.to_public())
        assert bad_key not in public
        assert "valor" not in public


def test_leak_detection_is_recursive_through_nested_structures() -> None:
    cases: list[dict[str, object]] = [
        {"facts": {"child": {"seller_stock": 5}}},
        {"items": [{"id": 1, "attrs": {"channel_price_clp": "9990"}}]},
        {"detalle": {"lista": [[{"listing_id": "L1"}]]}},
        {"ok": True, "meta": {"sub": {"account_code": "AC"}}},
    ]
    for payload in cases:
        adapter = build_adapter(normalize=lambda facts: payload)
        with pytest.raises(InvalidStateError) as exc:
            adapter.normalize_facts({})
        assert exc.value.details.get("reason") == REASON_CHANNEL_FIELD_LEAK
        assert exc.value.code is ErrorCode.INVALID_STATE


def test_detail_plan_and_catalog_results_are_isolated_too() -> None:
    leaky_detail = {"sections": [{"heading": "Descripción"}],
                    "footer": {"platform_id": "ML"}}
    adapter = build_adapter(detail=lambda facts: leaky_detail)
    with pytest.raises(InvalidStateError) as exc:
        adapter.build_detail_plan({})
    assert exc.value.details.get("capability") == CAP_BUILD_DETAIL_PLAN
    assert exc.value.details.get("reason") == REASON_CHANNEL_FIELD_LEAK

    leaky_catalog = {"ok": False, "issues": [],
                     "meta": {"publish": {"state": "x"}}}
    adapter2 = build_adapter(catalog=lambda catalog: leaky_catalog)
    with pytest.raises(InvalidStateError) as exc2:
        adapter2.validate_catalog({})
    assert exc2.value.details.get("capability") == CAP_VALIDATE_CATALOG
    assert exc2.value.details.get("reason") == REASON_CHANNEL_FIELD_LEAK


def test_benign_fields_and_text_values_pass_unchanged() -> None:
    """只隔离字段 key；正文/文案中的词语（如 'precio'）不是字段，不拦截。"""
    benign = {
        "titulo": "Calzas con excelente precio",
        "genero": "mujer",
        "category": "deportes",
        "tallas": ["S", "M", "L"],
        "descripcion": "Ver descripción de precios y stock en la tienda.",
        "especificaciones": {"material": "algodón", "cuidado": "lavar frío"},
    }
    adapter = build_adapter(normalize=lambda facts: benign)
    result = adapter.normalize_facts({})
    assert result == benign


def test_category_like_plain_fields_are_not_rejected() -> None:
    """相近普通字段反例：不扩展词族，category 单段/无 id 段的字段不误报。

    categories 是 category 的复数但非 category+id 复合；category_slug /
    category_name_es 的末段均非 id 的规范单复数，均须通过。
    """
    benign = {
        "category": "deportes",
        "categories": ["deportes", "hogar"],
        "category_slug": "deportes",
        "category_name_es": "Deportes",
    }
    adapter = build_adapter(normalize=lambda facts: benign)
    result = adapter.normalize_facts({})
    assert result == benign


def test_adapter_exposes_no_sku_generation_or_channel_title_surface() -> None:
    adapter = build_adapter()
    # 不生成/修改 internal_sku：无相关公开方法。
    for name in ("generate_sku", "parse_sku", "derive_sku", "assign_sku"):
        assert not hasattr(adapter, name)
    # title 只表示完整标题：不暴露按渠道裁剪入口。
    assert not hasattr(adapter, "trim_title_for_channel")
    # 返回结果中不存在任何 sku 系 key（成功路径由 fake 提供，无 sku）。
    result = adapter.normalize_facts({})
    assert "internal_sku" not in result
    assert "sku" not in result


# ---------------------------------------------------------------------------
# 并发：无共享可变状态
# ---------------------------------------------------------------------------


def test_concurrent_calls_share_no_mutable_state() -> None:
    def echo_normalize(facts: object) -> dict[str, object]:
        assert isinstance(facts, dict)
        index = facts["index"]
        assert isinstance(index, int)
        return {"index": index, "square": index * index}

    adapter = build_adapter(normalize=echo_normalize)
    task_count = 60

    def run(index: int) -> tuple[int, int]:
        result = adapter.normalize_facts({"index": index})
        return (int(result["index"]), int(result["square"]))

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(run, range(task_count)))
    assert outcomes == [(i, i * i) for i in range(task_count)]


# ---------------------------------------------------------------------------
# 验收补充：每公开方法恰好一次调用 / 失败不重试
# ---------------------------------------------------------------------------


def test_each_public_method_calls_its_callable_exactly_once() -> None:
    counts: dict[str, int] = {"n": 0, "t": 0, "d": 0, "c": 0}

    def norm(facts: object) -> dict[str, object]:
        counts["n"] += 1
        return {"ok": True}

    def titl(facts: object) -> str:
        counts["t"] += 1
        return "Título"

    def det(facts: object) -> dict[str, object]:
        counts["d"] += 1
        return {"ok": True}

    def cat(catalog: object) -> dict[str, object]:
        counts["c"] += 1
        return {"ok": True}

    adapter = LegacyCoreAdapter(
        normalize_facts=norm,
        build_full_title=titl,
        build_detail_plan=det,
        validate_catalog=cat,
    )
    assert counts == {"n": 0, "t": 0, "d": 0, "c": 0}
    adapter.normalize_facts({})
    assert counts == {"n": 1, "t": 0, "d": 0, "c": 0}
    adapter.build_full_title({})
    adapter.build_detail_plan({})
    adapter.validate_catalog({})
    # 每个公开方法只调用一次对应 callable：无重复调用、无额外派发。
    assert counts == {"n": 1, "t": 1, "d": 1, "c": 1}


def test_callable_failure_is_never_retried() -> None:
    attempts: dict[str, int] = {"n": 0, "t": 0, "d": 0, "c": 0}

    def fail_normalize(facts: object) -> dict[str, object]:
        attempts["n"] += 1
        raise RuntimeError("TOKEN-NO-RETRY-N")

    def fail_title(facts: object) -> str:
        attempts["t"] += 1
        raise RuntimeError("TOKEN-NO-RETRY-T")

    def fail_detail(facts: object) -> dict[str, object]:
        attempts["d"] += 1
        raise RuntimeError("TOKEN-NO-RETRY-D")

    def fail_catalog(catalog: object) -> dict[str, object]:
        attempts["c"] += 1
        raise RuntimeError("TOKEN-NO-RETRY-C")

    adapter = LegacyCoreAdapter(
        normalize_facts=fail_normalize,
        build_full_title=fail_title,
        build_detail_plan=fail_detail,
        validate_catalog=fail_catalog,
    )
    calls = (
        (CAP_NORMALIZE_FACTS, adapter.normalize_facts),
        (CAP_BUILD_FULL_TITLE, adapter.build_full_title),
        (CAP_BUILD_DETAIL_PLAN, adapter.build_detail_plan),
        (CAP_VALIDATE_CATALOG, adapter.validate_catalog),
    )
    for _ in range(2):
        for capability, call in calls:
            with pytest.raises(InvalidStateError) as exc:
                call({})
            assert exc.value.details.get("capability") == capability
            assert exc.value.details.get("reason") == REASON_CALLABLE_FAILED
    # 每次调用恰有一次尝试；失败包装后绝不自动重试。
    assert attempts == {"n": 2, "t": 2, "d": 2, "c": 2}


# ---------------------------------------------------------------------------
# 验收补充：自定义容器遍历异常 / RecursionError 统一安全包装
# ---------------------------------------------------------------------------


def test_custom_container_iteration_errors_are_wrapped_safely() -> None:
    adapter = build_adapter()
    # 输入侧：任意异常（Mapping.items / Sequence.__iter__）→ 固定包装。
    for payload in (
        {"boom": _ExplodingItemsMapping()},
        {"boom": _ExplodingIterSequence([1, 2])},
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.normalize_facts(payload)
        err = exc.value
        assert err.code is ErrorCode.INVALID_ARGUMENT
        assert err.details.get("capability") == CAP_NORMALIZE_FACTS
        assert err.details.get("reason") == REASON_INPUT_UNSAFE
        public = repr(err.to_public())
        assert "BOOM" not in public
        assert "boom" not in public

    # 输入侧：RecursionError 同样包装（小型自递归 items()，非海量输入）。
    with pytest.raises(InvalidArgumentError) as exc2:
        adapter.normalize_facts({"boom": _SelfRecursingItemsMapping()})
    assert exc2.value.details.get("reason") == REASON_INPUT_UNSAFE
    assert "boom" not in repr(exc2.value.to_public())

    # 输出侧：旧 callable 返回含爆炸容器的 Mapping → 固定安全包装。
    out_adapter = build_adapter(
        normalize=lambda facts: {"boom": _ExplodingItemsMapping()}
    )
    with pytest.raises(InvalidStateError) as exc3:
        out_adapter.normalize_facts({})
    assert exc3.value.code is ErrorCode.INVALID_STATE
    assert exc3.value.details.get("reason") == REASON_RESULT_UNSAFE
    assert "BOOM" not in repr(exc3.value.to_public())


# ---------------------------------------------------------------------------
# 验收补充：构造后不可变
# ---------------------------------------------------------------------------


def test_adapter_is_immutable_after_construction() -> None:
    adapter = build_adapter()
    for attr in (
        "_normalize_impl",
        "_title_impl",
        "_detail_impl",
        "_catalog_impl",
        "_frozen",
        "_brand_new_attr",
    ):
        with pytest.raises(AttributeError):
            setattr(adapter, attr, lambda facts: {"hacked": True})  # type: ignore[arg-type]
    # 原注入 callable 未被替换：行为与错误包装均不变。
    assert adapter.normalize_facts({}) == {
        "title": "Calzas deportivas de mujer",
        "ok": True,
    }
    assert adapter.build_full_title({}) == "Calzas deportivas de mujer — pack x2"
    assert adapter.build_detail_plan({})["ok"] is True
    assert adapter.validate_catalog({}) == {"ok": True, "issues": []}
    with pytest.raises(InvalidStateError) as exc:
        bad = build_adapter(title=lambda facts: None)  # type: ignore[return-value]
        bad.build_full_title({})
    assert exc.value.details.get("reason") == REASON_RESULT_MALFORMED
