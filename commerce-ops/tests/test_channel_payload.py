"""S7-01w 逐 Listing payload 集合纯合同测试（``payload.py``，V2 13.1）。

覆盖（代表性正反例，不做 fuzz）：

- ``ListingPayload`` canonical 深拷贝：与调用方输入零共享可变引用（构造后修改
  原输入不影响条目）；再次冻结的字节与输入确定性一致；SKU 归属清洗。
- 拒绝：坏/空白 SKU、非 JSON object 文档、任意层级非 JSON 值（float/bytes/
  时间对象/bool 键）。
- ``ComposedPlanPayloads``：非空、重复 SKU（含清洗后归一重复）与多项无归属拒绝；
  ``single``/``per_sku`` 构造与顺序保留。
- ``compose_plan_freeze_document``：单 Listing 语义返回文档本身（与旧单 payload
  冻结 hash 逐字节兼容）；多 Listing 返回确定性 envelope（顺序即输入顺序，SKU
  归属参与 hash）；空集/多 Listing 无归属 fail-closed。
- 模块纯净性：``payload.py`` 不导入其它渠道领域模块、Web、存储或 AI。

本文件只用临时对象，无 IO、无网络、无凭证、无正式数据访问。
"""

from __future__ import annotations

import ast
import datetime as dt
import pathlib

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.contracts.errors import InvalidArgumentError

_SCHEMA = "mercado.publish.v1"


# ---------------------------------------------------------------------------
# 模块纯净性（不导入渠道/Web/存储/AI）
# ---------------------------------------------------------------------------


def test_payload_module_stays_domain_free() -> None:
    """payload.py 只依赖 stdlib + application.contracts + channel._common。"""
    from commerce_ops.application.channel import payload as payload_module

    source = pathlib.Path(payload_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1:
                imported.add(f"commerce_ops.application.channel.{module}" if module
                             else "commerce_ops.application.channel")
            elif node.level == 0 and module:
                imported.add(module)
    forbidden_prefixes = (
        "commerce_ops.application.channel.plans",
        "commerce_ops.application.channel.accounts",
        "commerce_ops.application.channel.listings",
        "commerce_ops.application.channel.submissions",
        "commerce_ops.application.channel.operations",
        "commerce_ops.application.channel.jobs",
        "commerce_ops.application.channel.attempts",
        "commerce_ops.application.channel.prices",
        "commerce_ops.application.channel.media_preparation",
        "commerce_ops.application.channel.adapter",
        "commerce_ops.web",
        "commerce_ops.infrastructure",
        "commerce_ops.worker",
        "commerce_ops.adapters",
        "commerce_ops.application.ai",
    )
    offenders = [name for name in imported if name.startswith(forbidden_prefixes)]
    assert offenders == []


# ---------------------------------------------------------------------------
# ListingPayload：canonical 深拷贝 / 归属清洗 / 拒绝
# ---------------------------------------------------------------------------


def test_listing_payload_canonical_deep_copy_deterministic_and_drift_isolated() -> None:
    original = {
        "title": "Polerón Azul",
        "price_clp": 10990,
        "pictures": ["img-1", "img-2"],
        "nested": {"tags": ["a", "b"], "ok": True},
    }
    before = ch.freeze_payload(original, payload_schema_version=_SCHEMA).payload_bytes
    item = ch.ListingPayload(internal_sku="sku-1", document=original)
    assert item.internal_sku == "sku-1"
    # canonical：条目文档再冻结与原始输入逐字节一致（键序无关确定性）。
    assert ch.freeze_payload(item.document, payload_schema_version=_SCHEMA).payload_bytes == before
    # 可变引用漂移：构造后修改原输入不影响条目。
    original["pictures"].append("img-x")
    original["nested"]["tags"].append("c")
    original["title"] = "Hackeado"
    assert ch.freeze_payload(item.document, payload_schema_version=_SCHEMA).payload_bytes == before


def test_listing_payload_cleans_sku_attribution() -> None:
    item = ch.ListingPayload(internal_sku="  sku-1  ", document={"x": 1})
    assert item.internal_sku == "sku-1"
    assert ch.ListingPayload(internal_sku=None, document={"x": 1}).internal_sku is None


def test_listing_payload_rejects_bad_sku() -> None:
    for bad in ("", "  ", "bad sku", "sku\t1", "sku\n1", "sku\x001", 123):
        with pytest.raises(InvalidArgumentError):
            ch.ListingPayload(internal_sku=bad, document={"x": 1})  # type: ignore[arg-type]


def test_listing_payload_rejects_non_json_values() -> None:
    cases: list[object] = [
        [1, 2],                      # 顶层不是 object
        {"price": 1.5},              # float
        {"price": float("inf")},     # 非有限
        {"raw": b"\x00"},            # bytes
        {"when": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)},  # 时间对象
        {True: 1},                   # bool 键
        {"ok": None},                # 合法（空值允许）
    ]
    for document in cases[:-1]:
        with pytest.raises(InvalidArgumentError):
            ch.ListingPayload(internal_sku=None, document=document)
    # None 值本身合法：
    item = ch.ListingPayload(internal_sku=None, document={"ok": None})
    assert ch.canonical_json_bytes(item.document) == b'{"ok":null}'


def test_listing_payload_rejects_unsupported_objects_and_deep_nesting() -> None:
    with pytest.raises(InvalidArgumentError):
        ch.ListingPayload(internal_sku=None, document={"obj": object()})
    deep: dict[str, object] = {"v": 1}
    for _ in range(70):  # 超过 canonical 深度上限
        deep = {"next": deep}
    with pytest.raises(InvalidArgumentError):
        ch.ListingPayload(internal_sku=None, document=deep)


# ---------------------------------------------------------------------------
# ComposedPlanPayloads：构造校验
# ---------------------------------------------------------------------------


def test_composed_plan_payloads_rejects_empty_and_bad_items() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ch.ComposedPlanPayloads([])
    assert exc.value.details == {"field": "items", "reason": "empty"}
    with pytest.raises(InvalidArgumentError):
        ch.ComposedPlanPayloads([("sku-1", {"x": 1})])  # type: ignore[list-item]
    with pytest.raises(InvalidArgumentError):
        ch.ComposedPlanPayloads("nope")  # type: ignore[arg-type]


def test_composed_plan_payloads_rejects_duplicate_skus() -> None:
    # 逐字重复：
    with pytest.raises(InvalidArgumentError) as exc:
        ch.ComposedPlanPayloads.per_sku([("sku-1", {"x": 1}), ("sku-1", {"y": 2})])
    assert exc.value.details["reason"] == "duplicate_sku"
    # 清洗后归一重复（首尾空白差异）：
    with pytest.raises(InvalidArgumentError):
        ch.ComposedPlanPayloads.per_sku([("sku-1", {"x": 1}), (" sku-1 ", {"y": 2})])
    # 多于一项无归属（无法判定对应 Listing）：
    with pytest.raises(InvalidArgumentError):
        ch.ComposedPlanPayloads([
            ch.ListingPayload(internal_sku=None, document={"x": 1}),
            ch.ListingPayload(internal_sku=None, document={"y": 2}),
        ])


def test_composed_plan_payloads_builders_preserve_order() -> None:
    single = ch.ComposedPlanPayloads.single({"title": "A", "publish": True})
    assert len(single) == 1
    assert single.sku_attributions == (None,)
    per_sku = ch.ComposedPlanPayloads.per_sku(
        [("sku-b", {"n": 2}), ("sku-a", {"n": 1})]
    )
    assert per_sku.sku_attributions == ("sku-b", "sku-a")  # 顺序保留
    assert ch.canonical_json_bytes(per_sku.items[0].document) == b'{"n":2}'


# ---------------------------------------------------------------------------
# compose_plan_freeze_document：计划冻结清单（幂等/hash 锚点）
# ---------------------------------------------------------------------------


def test_compose_single_listing_returns_the_document_itself() -> None:
    # 无归属单文档（variations）→ 冻结 hash 与旧单 payload 语义逐字节一致：
    doc = {"title": "Polerón", "publish": True}
    payload_set = ch.ComposedPlanPayloads.single(doc)
    manifest = ch.compose_plan_freeze_document(payload_set.items)
    assert manifest == doc
    assert ch.freeze_payload(manifest, payload_schema_version=_SCHEMA).payload_bytes == \
        ch.freeze_payload(doc, payload_schema_version=_SCHEMA).payload_bytes
    # 带归属的单成员 per-sku 同样返回文档本身（单 Listing 语义冻结兼容）：
    attributed = ch.ComposedPlanPayloads.per_sku([("sku-1", doc)])
    assert ch.compose_plan_freeze_document(attributed.items) == doc


def test_compose_multi_listing_envelope_is_deterministic_and_order_sensitive() -> None:
    doc_a = {"title": "A", "pictures": ["pa"]}
    doc_b = {"title": "B", "pictures": ["pb1", "pb2"]}
    payload_set = ch.ComposedPlanPayloads.per_sku([("sku-a", doc_a), ("sku-b", doc_b)])
    manifest = ch.compose_plan_freeze_document(payload_set.items)
    # envelope：顺序即输入顺序；与普通 dict/list 等价文档 canonical 字节一致
    # （深不可变拷贝不改变序列化确定性）。
    expected = {
        "listing_payloads": [
            {"internal_sku": "sku-a", "payload": doc_a},
            {"internal_sku": "sku-b", "payload": doc_b},
        ]
    }
    assert ch.canonical_json_bytes(manifest) == ch.canonical_json_bytes(expected)
    # 顺序漂移 → 清单字节不同（重放据此判等）。
    swapped = ch.ComposedPlanPayloads.per_sku([("sku-b", doc_b), ("sku-a", doc_a)])
    assert ch.canonical_json_bytes(ch.compose_plan_freeze_document(swapped.items)) != \
        ch.canonical_json_bytes(manifest)
    # 子文档漂移 → 清单字节不同。
    drifted = ch.ComposedPlanPayloads.per_sku([("sku-a", {"title": "A2"}), ("sku-b", doc_b)])
    assert ch.canonical_json_bytes(ch.compose_plan_freeze_document(drifted.items)) != \
        ch.canonical_json_bytes(manifest)
    # 冻结可直接作用于清单（顶层 object）。
    frozen = ch.freeze_payload(manifest, payload_schema_version=_SCHEMA)
    assert frozen.payload_bytes == ch.canonical_json_bytes(expected)


def test_compose_plan_freeze_document_rejects_empty_or_unattributed_multi() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ch.compose_plan_freeze_document([])
    assert exc.value.details == {"field": "items", "reason": "empty"}
    multi_with_none = ch.ComposedPlanPayloads([
        ch.ListingPayload(internal_sku=None, document={"x": 1}),
        ch.ListingPayload(internal_sku="sku-1", document={"y": 2}),
    ])
    with pytest.raises(InvalidArgumentError) as exc:
        ch.compose_plan_freeze_document(multi_with_none.items)
    assert exc.value.details["reason"] == "missing_sku"
    with pytest.raises(InvalidArgumentError):
        ch.compose_plan_freeze_document("nope")  # type: ignore[arg-type]
