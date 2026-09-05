"""S3-03D1a 共享 Hero 主图版本纯合同测试（application/product/hero.py）。

覆盖（全部为内存对象，零 IO；不读取正式 data root / workspace / state /
secrets / 日志 / 媒体）：

- 公共导出：``HeroVersionBinding`` / ``InitialHeroVersionIntent`` /
  ``ReadyHeroVersion`` 与严格 canonical 编解码从 ``application.product`` 公共面
  导出；只经标准库 + ``application.contracts``。
- 导入纪律（AST）：hero.py 不导入 infrastructure / adapters / cli / web /
  intake / sqlite / os；不读环境变量。
- DTO 构造：版本名 V2 10.3 规则（1–60、Unicode 字母/十进制数字/'-'/'_'、无任何
  Unicode 空白；不 strip/不 normalize）；``name_key`` 为 ``casefold()`` 派生且与
  名称强制一致；身份 token 非空无控制字符；sha256 严格 64 位小写 hex；bindings
  只收 ``HeroVersionBinding``。
- ``ReadyHeroVersion``：READY 记录含版本名/name_key/有序 bindings/created_by/
  created_at（aware，规范化为 UTC）；name_key 漂移、naive/缺失时间稳定拒绝。
- 严格 canonical 编解码 roundtrip 与失败矩阵：非字符串/空串/首尾空白/非法 JSON/
  顶层非 object/重复键（含嵌套）/非有限常量/未知键（根与 binding）/bindings 形状
  损坏/name_key 不一致/非法时间/乱序非 canonical 文本全部 fail-closed，公开错误
  不回显名称或正文。
- ``repr`` 恒为 ``<redacted>``；公开错误 message 为静态文本。

本文件只用内存对象与模块源码 AST 静态检查，不做任何 IO。
"""

from __future__ import annotations

import ast
import datetime as dt
import json
from pathlib import Path

import pytest

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.product import (
    HeroVersionBinding,
    InitialHeroVersionIntent,
    ReadyHeroVersion,
    decode_initial_hero_version_intent,
    decode_ready_hero_version,
    derive_hero_version_name_key,
    encode_initial_hero_version_intent,
    encode_ready_hero_version,
    require_hero_version_name,
)
from commerce_ops.application.product.hero import (
    _REASON_CREATED_AT_INVALID,
    _REASON_HERO_INTENT_INVALID,
    _REASON_HERO_VERSION_NAME_INVALID,
    _REASON_NAME_KEY_MISMATCH,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_HERO_PATH = _SRC / "commerce_ops" / "application" / "product" / "hero.py"

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
PLUS8 = dt.timezone(dt.timedelta(hours=8))


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def _not_echoed(value: object, error: InvalidArgumentError) -> bool:
    """公开错误不回显给定输入值（非字符串/空串天然不可能被 echo）。"""
    if not isinstance(value, str) or not value:
        return True
    return value not in json.dumps(error.to_public(), ensure_ascii=False)


def binding(variant_id: str = "v-9001", tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=sha(tag))


def intent(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = "calzas-rojas",
    version_name: str = "首版主图",
    bindings: tuple[HeroVersionBinding, ...] = (),
) -> InitialHeroVersionIntent:
    return InitialHeroVersionIntent(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        bindings=bindings,
    )


def record(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = "calzas-rojas",
    version_name: str = "首版主图",
    bindings: tuple[HeroVersionBinding, ...] = (binding(),),
    created_by: str = "alice",
    created_at: dt.datetime = T0,
) -> ReadyHeroVersion:
    return ReadyHeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        name_key=derive_hero_version_name_key(version_name),
        bindings=bindings,
        created_by=created_by,
        created_at=created_at,
    )


# ================================================================ 公共导出与纪律


def test_hero_symbols_exported_from_product_public_surface() -> None:
    import commerce_ops.application.product as product_pkg

    expected = {
        "HeroVersionBinding",
        "InitialHeroVersionIntent",
        "ReadyHeroVersion",
        "require_hero_version_name",
        "derive_hero_version_name_key",
        "encode_initial_hero_version_intent",
        "decode_initial_hero_version_intent",
        "encode_ready_hero_version",
        "decode_ready_hero_version",
    }
    assert expected <= set(product_pkg.__all__)
    for name in expected:
        assert getattr(product_pkg, name) is getattr(
            __import__("commerce_ops.application.product.hero", fromlist=[name]),
            name,
        )


def test_hero_module_imports_only_stdlib_and_application_contracts() -> None:
    """AST 导入审计：hero.py 不得导入 infrastructure / adapters / cli / web /
    intake / sqlite / os；公共模块只允许标准库与 contracts 层。"""
    tree = ast.parse(_HERO_PATH.read_text(encoding="utf-8"), filename=str(_HERO_PATH))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
    forbidden_prefixes = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.cli",
        "commerce_ops.web",
        "commerce_ops.application.intake",
        "commerce_ops.application.product.apply",
        "commerce_ops.application.product.sku",
        "sqlite",
        "os",
        "pathlib",
    )
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden_prefixes), f"forbidden import: {name}"
    # 允许的绝对导入只有 contracts 公共面（标准库名字不以点开头不在此集合）。
    allowed_external = {
        "commerce_ops.application.contracts",
    }
    for name in resolved:
        if "." in name and not name.startswith("commerce_ops"):
            raise AssertionError(f"unexpected third-party import: {name}")
    assert resolved, "expected at least the contracts import"


def test_hero_module_does_not_pull_heavy_packages() -> None:
    import sys

    before = set(sys.modules)
    import importlib

    importlib.import_module("commerce_ops.application.product.hero")
    newly_loaded = sorted(set(sys.modules) - before)
    for name in newly_loaded:
        assert not name.startswith("commerce_ops.infrastructure"), name
        assert not name.startswith("commerce_ops.adapters"), name
        assert not name.startswith("commerce_ops.application.intake"), name


# ================================================================ 构造：binding / intent


def test_binding_construct_and_repr_redacted() -> None:
    item = binding()
    assert item.variant_id == "v-9001"
    assert item.sha256 == sha(1)
    text = repr(item)
    assert "v-9001" not in text
    assert sha(1) not in text
    assert "<redacted>" in text


@pytest.mark.parametrize(
    ("variant_id", "expected_reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        (None, "invalid_type"),
        (42, "invalid_type"),
        (object(), "invalid_type"),
        ("v\n1", "control_characters"),
        ("v\x00id", "control_characters"),
    ],
)
def test_binding_rejects_invalid_variant_id(variant_id: object,
                                            expected_reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        HeroVersionBinding(variant_id=variant_id, sha256=sha(1))  # type: ignore[arg-type]
    assert exc.value.details["field"] == "variant_id"
    assert exc.value.details["reason"] == expected_reason
    assert _not_echoed(variant_id, exc.value)


@pytest.mark.parametrize(
    "value", ["", "ABCDEF", "abcd", "AB" + "0" * 62, "0" * 63, "0" * 65,
              "g" + "0" * 63, "0" * 62 + " ", None, 7],
)
def test_binding_rejects_invalid_sha256(value: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        HeroVersionBinding(variant_id="v-1", sha256=value)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "sha256"
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
    assert _not_echoed(value, exc.value)


def test_intent_construct_keeps_raw_values() -> None:
    item = intent(
        version_name="Primera-versión-hero",
        bindings=(binding("v-9001", 1), binding("v-9002", 3)),
    )
    assert item.hero_version_id == "hero-9001"
    assert item.product_key == "calzas-rojas"
    assert item.version_name == "Primera-versión-hero"
    assert [(b.variant_id, b.sha256) for b in item.bindings] == [
        ("v-9001", sha(1)), ("v-9002", sha(3))]
    text = repr(item)
    assert "Primera-versión-hero" not in text
    assert "hero-9001" not in text
    assert "<redacted>" in text


def test_intent_accepts_empty_bindings_and_rejects_non_binding_items() -> None:
    assert intent().bindings == ()
    for bad in (("x",), (42,), (None,), ({"variant_id": "v"},)):
        with pytest.raises(InvalidArgumentError) as exc:
            intent(bindings=bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID


@pytest.mark.parametrize(
    ("bad", "expected_reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        (None, "invalid_type"),
        (42, "invalid_type"),
        ("hero\nid", "control_characters"),
        ("hero\x00id", "control_characters"),
    ],
)
def test_intent_rejects_invalid_identity(bad: object,
                                         expected_reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        intent(hero_version_id=bad)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "hero_version_id"
    assert exc.value.details["reason"] == expected_reason
    assert _not_echoed(bad, exc.value)
    with pytest.raises(InvalidArgumentError) as exc:
        intent(product_key=bad)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "product_key"
    assert exc.value.details["reason"] == expected_reason


# ================================================================ 版本名规则 / name_key


def test_hero_version_name_name_key_casefold_derivation() -> None:
    # 正例：中文、西语重音、Unicode 字母/十进制数字/'-'/'_'（原样保留）。
    positives = (
        "首版主图",
        "主图-v2_2026",
        "Primera-versión-hero",
        "Calzas-Ñublé-2026_01",
        "Álbum-α-версия-١٢٣",
        "a" * 60,
    )
    for name in positives:
        require_hero_version_name(name)
        item = intent(version_name=name)
        assert item.version_name == name  # 不 strip、不归一化
        expected_key = name.casefold()
        assert derive_hero_version_name_key(name) == expected_key
        # casefold 与数据库唯一键语义一致（大小写折叠后相同名称同一 name_key）。
        assert derive_hero_version_name_key("Primera-Versión") == "primera-versión"
    # Unicode casefold 语义（不区分大小写唯一的基础）。
    assert "straße".casefold() == "strasse"
    assert "ÁLBUM-Ü".casefold() == "álbum-ü"


@pytest.mark.parametrize(
    "name",
    [
        "Primera versión hero",  # 半角空格
        "首版主图　v2",             # 全角空格 U+3000
        "首版主图\xa0v2",           # NBSP U+00A0
        "首版主图\u2003v2",         # EM SPACE
        "首版主图\tv2",             # Tab
        "首版主图\nv2",             # 换行
        "首版主图\rv2",             # CR
        "首版主图\u2028v2",         # 行分隔符
        "首版主图\u2029v2",         # 段分隔符
        "首版主图.v1",              # ASCII 标点
        "主图，v1",                 # CJK 标点
        "首版主图！",                # 全角感叹号
        "封面✨",                   # emoji
        "e\u0301-hero",            # 组合重音 → 拒绝
        "",                        # 空
        "   ",                     # 纯空白
        " 首版主图",                # 前导空白（不 strip）
        "首版主图 ",                # 尾随空白（不 strip）
        "a" * 61,                  # 超长
        123,                       # 非字符串
        None,
    ],
)
def test_hero_version_name_rejects_invalid_values_without_echo(name: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        require_hero_version_name(name)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "version_name"
    assert exc.value.details["reason"] == _REASON_HERO_VERSION_NAME_INVALID
    assert _not_echoed(name, exc.value)
    # intent 构造同规则（同一失败路径）。
    with pytest.raises(InvalidArgumentError) as exc:
        intent(version_name=name)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == _REASON_HERO_VERSION_NAME_INVALID


# ================================================================ ReadyHeroVersion


def test_ready_record_construct_normalizes_created_at_to_utc() -> None:
    original = dt.datetime(2026, 9, 5, 16, 0, 0, tzinfo=PLUS8)
    item = record(version_name="Primera-Versión", created_at=original)
    assert item.created_at == original.astimezone(UTC)
    assert item.created_at.utcoffset() == dt.timedelta(0)
    assert item.name_key == "primera-versión"
    assert repr(item) == "ReadyHeroVersion(<redacted>)"


def test_ready_record_rejects_name_key_drift() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ReadyHeroVersion(
            hero_version_id="hero-1",
            product_key="calzas-rojas",
            version_name="Primera-Versión",
            name_key="primera-version",  # casefold 漂移（缺重音）
            bindings=(binding(),),
            created_by="alice",
            created_at=T0,
        )
    assert exc.value.details["field"] == "name_key"
    assert exc.value.details["reason"] == _REASON_NAME_KEY_MISMATCH
    assert "Primera-Versión" not in json.dumps(exc.value.to_public(),
                                               ensure_ascii=False)


def test_ready_record_rejects_invalid_created_at() -> None:
    naive = dt.datetime(2026, 9, 5, 8, 0, 0)
    for value in (naive, "2026-09-05T08:00:00", None, 0):
        with pytest.raises(InvalidArgumentError) as exc:
            record(created_at=value)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "created_at"
        assert exc.value.details["reason"] == _REASON_CREATED_AT_INVALID


def test_ready_record_rejects_invalid_created_by_and_bindings() -> None:
    for bad in ("", "   ", "a\nl", "a\x00l", None, 42):
        with pytest.raises(InvalidArgumentError) as exc:
            record(created_by=bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "created_by"
        assert _not_echoed(bad, exc.value)
    with pytest.raises(InvalidArgumentError) as exc:
        record(bindings=("x",))  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "ready_hero_invalid"


def test_ready_record_repr_redacted() -> None:
    text = repr(record())
    assert "alice" not in text
    assert "hero-9001" not in text
    assert "首版主图" not in text
    assert "<redacted>" in text


# ================================================================ intent canonical codec


def test_intent_codec_roundtrip_unicode_and_stability() -> None:
    item = intent(
        version_name="Calzas-Ñublé-2026_01",
        bindings=(binding("v-9001", 1), binding("v-9002", 3)),
    )
    text = encode_initial_hero_version_intent(item)
    assert isinstance(text, str) and text
    assert text == text.strip()
    assert "Ñublé" not in text  # ASCII canonical（非 ASCII 一律转义）
    decoded = decode_initial_hero_version_intent(text)
    assert decoded == item
    assert encode_initial_hero_version_intent(decoded) == text  # 逐字节稳定


def test_intent_codec_encodes_empty_bindings() -> None:
    text = encode_initial_hero_version_intent(intent())
    assert decode_initial_hero_version_intent(text) == intent()


def test_intent_encode_rejects_wrong_type() -> None:
    for bad in (None, "x", {"product_key": "x"}, object()):
        with pytest.raises(InvalidArgumentError) as exc:
            encode_initial_hero_version_intent(bad)  # type: ignore[arg-type]
        assert exc.value.details == {
            "field": "hero_intent", "reason": "invalid_type"}


@pytest.mark.parametrize(
    ("text", "expected_reason"),
    [
        (None, "invalid_type"),
        (42, "invalid_type"),
        ("", "empty"),
        ("   ", "empty"),
        ("{", "invalid_json"),
        ("not json", "invalid_json"),
        ('"str"', "not_object"),
        ("[]", "not_object"),
        ("null", "not_object"),
        ("42", "not_object"),
        (" {\"a\":1}", "not_canonical"),
        ('{"hero_version_id": "hero-1", "product_key": "pk", "version_name":'
         ' "v1", "bindings": []}\n', "not_canonical"),
    ],
)
def test_intent_decode_rejects_invalid_shapes(text: object,
                                              expected_reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        decode_initial_hero_version_intent(text)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "hero_intent_json"
    assert exc.value.details["reason"] == expected_reason


def _intent_json(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "hero_version_id": "hero-9001",
        "product_key": "calzas-rojas",
        "version_name": "首版主图",
        "bindings": [{"variant_id": "v-9001", "sha256": sha(1)}],
    }
    payload.update(overrides)
    return payload


def test_intent_decode_rejects_duplicate_keys_any_level() -> None:
    root_dup = ('{"hero_version_id":"h-1","hero_version_id":"h-2",'
                '"product_key":"pk","version_name":"v1","bindings":[]}')
    nested_dup = (
        '{"hero_version_id":"h-1","product_key":"pk","version_name":"v1",'
        '"bindings":[{"variant_id":"v-1","variant_id":"v-2","sha256":"'
        + sha(1) + '"}]}'
    )
    for raw in (root_dup, nested_dup):
        with pytest.raises(InvalidArgumentError) as exc:
            decode_initial_hero_version_intent(raw)
        assert exc.value.details["reason"] == "duplicate_key"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_intent_decode_rejects_non_finite(constant: str) -> None:
    # 非有限常量是非法 JSON 字面量：手工注入未加引号的常量 token。
    raw = ('{"hero_version_id":"h-1","product_key":"pk",'
           '"version_name":' + constant + ',"bindings":[]}')
    with pytest.raises(InvalidArgumentError) as exc:
        decode_initial_hero_version_intent(raw)
    assert exc.value.details["field"] == "hero_intent_json"
    assert exc.value.details["reason"] == "non_finite"


def test_intent_decode_rejects_non_finite_overflow_form() -> None:
    # 1e999 字面量溢出为 inf：即使非字面量 NaN/Infinity 也要拒绝。
    raw = ('{"hero_version_id":"h-1","product_key":"pk",'
           '"version_name":"v1","bindings":[{"variant_id":"v-1",'
           '"sha256":1e999}]}')
    with pytest.raises(InvalidArgumentError) as exc:
        decode_initial_hero_version_intent(raw)
    assert exc.value.details["reason"] == "non_finite"


def test_intent_decode_rejects_unknown_keys() -> None:
    for payload in (
        _intent_json(extra="x"),
        _intent_json(bindings=[{"variant_id": "v-1", "sha256": sha(1),
                                "extra": 1}]),
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            decode_initial_hero_version_intent(json.dumps(payload))
        assert exc.value.details["field"] == "hero_intent_json"
        assert exc.value.details["reason"] == "unknown_key"


def test_intent_decode_rejects_broken_bindings_shape() -> None:
    for payload in (
        _intent_json(bindings=None),
        _intent_json(bindings={}),
        _intent_json(bindings="x"),
        _intent_json(bindings=[42]),
        _intent_json(bindings=[None]),
        _intent_json(bindings=[["v-1"]]),
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            decode_initial_hero_version_intent(json.dumps(payload))
        assert exc.value.details["reason"] in (
            "invalid_bindings", "invalid_binding", "invalid_type")


def test_intent_decode_rejects_non_canonical_key_order() -> None:
    """非排序键文本即使语义等价也拒绝（roundtrip 逐字节复核）。"""
    text = ('{"product_key":"calzas-rojas","hero_version_id":"hero-9001",'
            '"version_name":"首版主图","bindings":[]}')
    with pytest.raises(InvalidArgumentError) as exc:
        decode_initial_hero_version_intent(text)
    assert exc.value.details == {"field": "hero_intent_json",
                                 "reason": "not_canonical"}


def test_intent_decode_propagates_stable_dto_errors() -> None:
    # 版本名非法 → 构造器稳定 details（不回显名称）。
    payload = _intent_json(version_name="首版主图 v2")
    with pytest.raises(InvalidArgumentError) as exc:
        decode_initial_hero_version_intent(json.dumps(payload))
    assert exc.value.details["field"] == "version_name"
    assert exc.value.details["reason"] == _REASON_HERO_VERSION_NAME_INVALID
    # 身份缺失 → 构造器稳定 details。
    payload = _intent_json(hero_version_id=None)
    with pytest.raises(InvalidArgumentError) as exc:
        decode_initial_hero_version_intent(json.dumps(payload))
    assert exc.value.details["field"] == "hero_version_id"


# ================================================================ ready canonical codec


def test_ready_codec_roundtrip_and_utc_normalization() -> None:
    item = record(
        version_name="Calzas-Ñublé-2026_01",
        created_at=dt.datetime(2026, 9, 5, 16, 0, 0, tzinfo=PLUS8),
        bindings=(binding("v-9001", 1),),
    )
    text = encode_ready_hero_version(item)
    decoded = decode_ready_hero_version(text)
    assert decoded == item  # created_at 已规范化为 UTC，两边一致
    assert encode_ready_hero_version(decoded) == text
    assert "2026-09-05T08:00:00+00:00" in text


def test_ready_encode_rejects_wrong_type() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        encode_ready_hero_version({"created_by": "x"})  # type: ignore[arg-type]
    assert exc.value.details == {"field": "hero_record", "reason": "invalid_type"}


@pytest.mark.parametrize(
    ("text", "expected_reason"),
    [
        (None, "invalid_type"),
        ("", "empty"),
        ("[1]", "not_object"),
        # 完整 canonical 负载但身份为数字 → 构造器稳定拒绝（invalid_type）。
        ((
            '{"hero_version_id":1,"product_key":"calzas-rojas",'
            '"version_name":"首版主图","name_key":"首版主图",'
            '"bindings":[{"variant_id":"v-9001","sha256":"' + sha(1)
            + '"}],"created_by":"alice",'
            '"created_at":"2026-09-05T08:00:00+00:00"}'
        ), "invalid_type"),
    ],
)
def test_ready_decode_rejects_invalid_shapes(text: object,
                                             expected_reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        decode_ready_hero_version(text)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == expected_reason


def _record_json(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "hero_version_id": "hero-9001",
        "product_key": "calzas-rojas",
        "version_name": "首版主图",
        "name_key": "首版主图",
        "bindings": [{"variant_id": "v-9001", "sha256": sha(1)}],
        "created_by": "alice",
        "created_at": "2026-09-05T08:00:00+00:00",
    }
    payload.update(overrides)
    return payload


def test_ready_decode_rejects_invalid_datetime() -> None:
    for value in (None, 0, "2026-09-05T08:00:00", "not-a-date",
                  "2026-09-05 08:00:00"):
        with pytest.raises(InvalidArgumentError) as exc:
            decode_ready_hero_version(
                json.dumps(_record_json(created_at=value)))
        assert exc.value.details["field"] == "hero_record_json"
        assert exc.value.details["reason"] == "invalid_datetime"


def test_ready_decode_rejects_non_utc_offset_as_not_canonical() -> None:
    """只接受 UTC canonical 形态：非 UTC 偏移在 roundtrip 复核时拒绝。"""
    payload = _record_json(created_at="2026-09-05T16:00:00+08:00")
    with pytest.raises(InvalidArgumentError) as exc:
        decode_ready_hero_version(json.dumps(payload))
    assert exc.value.details["reason"] == "not_canonical"


def test_ready_decode_rejects_name_key_drift() -> None:
    payload = _record_json(version_name="Primera-Versión",
                           name_key="primera-version")
    with pytest.raises(InvalidArgumentError) as exc:
        decode_ready_hero_version(json.dumps(payload))
    assert exc.value.details["reason"] == _REASON_NAME_KEY_MISMATCH
    assert "Primera-Versión" not in json.dumps(exc.value.to_public(),
                                               ensure_ascii=False)


def test_ready_decode_rejects_unknown_and_duplicate_keys() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        decode_ready_hero_version(json.dumps(_record_json(extra=1)))
    assert exc.value.details["reason"] == "unknown_key"
    dup = (
        '{"hero_version_id":"hero-9001","hero_version_id":"hero-9001",'
        '"product_key":"calzas-rojas","version_name":"首版主图",'
        '"name_key":"首版主图","bindings":[{"variant_id":"v-9001",'
        '"sha256":"' + sha(1) + '"}],"created_by":"alice",'
        '"created_at":"2026-09-05T08:00:00+00:00"}')
    with pytest.raises(InvalidArgumentError) as exc:
        decode_ready_hero_version(dup)
    assert exc.value.details["reason"] == "duplicate_key"


def test_ready_decode_rejects_non_canonical_padding() -> None:
    raw = ' ' + encode_ready_hero_version(record()) + ' '
    with pytest.raises(InvalidArgumentError) as exc:
        decode_ready_hero_version(raw)
    assert exc.value.details["reason"] == "not_canonical"


def test_codec_error_never_echoes_values() -> None:
    """错误 message/details 不含任何业务值（名称/身份/时间文本）。"""
    cases = (
        lambda: intent(version_name="秘密 名称"),
        lambda: decode_initial_hero_version_intent(
            '{"version_name":"私密正文","product_key":"k","hero_version_id":"h",'
            '"bindings":[]}'),
        lambda: decode_ready_hero_version(
            json.dumps(_record_json(created_by="秘密actor"))),
        lambda: ReadyHeroVersion(
            hero_version_id="hero-1",
            product_key="calzas-rojas",
            version_name="首版主图",
            name_key="错误",
            bindings=(binding(),),
            created_by="alice",
            created_at=T0,
        ),
    )
    for trigger in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            trigger()
        public = json.dumps(exc.value.to_public(), ensure_ascii=False)
        assert "秘密" not in public
        assert "私密正文" not in public
        assert "错误" not in public
        assert str(exc.value)  # message 非空静态文本
