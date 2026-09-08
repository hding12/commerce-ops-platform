"""Paris/Cencosud 发布 payload composer 测试（S7-01g8）。

覆盖（纯内存、无网络；代表性正反例，不做 fuzz）：

- 导出面/模块纯度：只用标准库 + ``commerce_ops`` 纯合同，不引入独立渠道包/
  Web/Infrastructure/网络。
- 支持路径：已确认（``status=confirmed``）Paris 计划（两种 ListingMode）→
  canonical ``FrozenPayload``（schema ``paris.publish.v1``），字段只来自冻结快照，
  只输出既有 v2 Adapter fixture 支持的键；属性按 id 排序；变体/价格与计划 member
  顺序一致；``medias: []``；重复调用逐字节/哈希幂等。
- 纪律阻断：DRAFT/CANCELED/…状态、非 paris 渠道、非 ``paris.publish.v1`` schema、
  未知组合模式；member 价格必须为正整数 CLP、库存必须为显式正整数
  ``publish_quantity``、seller SKU / internal SKU 不含空白；内容/属性缺失或类型
  非法一律 fail-closed，不返回部分载荷。
- 图片映射：READY ``ExternalPictureMapping`` 与计划身份/覆盖不一致 → 精确漂移
  阻断；即使完全一致也因 Paris 建品载荷无法消费外部 picture id 而稳定阻断
  （``ConfigurationError``，``paris_publish_media_url_required``）——绝不把外部
  id、本地路径、内部 media_id、测试 URL 或未上传公共 URL 写成 ``medias``，绝不
  静默丢弃已就绪图片。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys

import pytest

from commerce_ops.adapters.channel.paris_payload import (
    SCHEMA_PARIS_PUBLISH,
    compose_paris_publish_document,
    compose_paris_publish_payload,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.media_preparation import ExternalPictureMapping
from commerce_ops.application.channel.payload import (
    FrozenPayload,
    canonical_json_bytes,
    freeze_payload,
)
from commerce_ops.application.channel.plans import (
    ListingContent,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    PlanMember,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)

FAMILY_ID = "fam-00000000-0000-0000-0000-000000000001"
ACCOUNT = "paris-store-1"
SOURCE_REVISION = "revision-1"
PRODUCT_KEY = "product-1"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# 构造 helper
# ---------------------------------------------------------------------------


def make_member(
    sku: str = "sku-a",
    *,
    price_clp: int = 10990,
    publish_quantity: int = 3,
    seller_sku: str | None = None,
) -> PlanMember:
    return PlanMember(
        internal_sku=sku,
        variant_key=f"var-{sku}",
        price_clp=price_clp,
        publish_quantity=publish_quantity,
        units_per_sale=1,
        seller_sku=seller_sku,
    )


def make_content(
    *,
    category_id: str = FAMILY_ID,
    title: str = "Chal de Prueba Sintetico",
    description: str = "Producto de prueba sintetico para fixtures del composer.",
    attributes: dict[str, str] | None = None,
) -> ListingContent:
    if attributes is None:
        attributes = {"attr-b": "Algodon", "attr-a": "Marca de Prueba"}
    return ListingContent(
        category_id=category_id,
        title=title,
        description=description,
        attributes=attributes,
    )


def _frozen(seconds: int = 1) -> FrozenPayload:
    return freeze_payload(
        {"frozen": True}, payload_schema_version=SCHEMA_PARIS_PUBLISH, frozen_at=t(seconds)
    )


def make_confirmed_plan(
    *skus: str,
    plan_id: str = "plan-1",
    account: str = ACCOUNT,
    source_revision_id: str = SOURCE_REVISION,
    mode: ListingMode = ListingMode.ONE_LISTING_WITH_VARIATIONS,
    status: ListingPlanStatus = ListingPlanStatus.CONFIRMED,
    content: ListingContent | None = None,
    sellers: dict[str, str] | None = None,
    prices: dict[str, int] | None = None,
    quantities: dict[str, int] | None = None,
) -> ListingPlan:
    """构造一个（默认已确认）Paris 平台 ListingPlan 冻结快照。"""
    member_skus = skus or ("sku-a", "sku-b")
    sellers = sellers or {}
    prices = prices or {}
    quantities = quantities or {}
    members = tuple(
        make_member(
            sku,
            price_clp=prices.get(sku, 10990),
            publish_quantity=quantities.get(sku, 3),
            seller_sku=sellers.get(sku),
        )
        for sku in member_skus
    )
    common: dict[str, object] = {
        "plan_id": plan_id,
        "channel": "paris",  # Channel 枚举值；构造器解析为 Channel.PARIS
        "channel_account_key": account,
        "product_key": PRODUCT_KEY,
        "source_revision_id": source_revision_id,
        "listing_mode": mode,
        "members": members,
        "content": content if content is not None else make_content(),
        "account_config_snapshot": None,
        "adapter_version": "paris.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": SCHEMA_PARIS_PUBLISH,
        "created_by": "alice",
        "created_at": t(1),
    }
    if status is ListingPlanStatus.DRAFT:
        return ListingPlan(**common)  # type: ignore[arg-type]
    common.update(
        {
            "status": status,
            "confirmed_by": "alice",
            "confirmed_at": t(2),
            "updated_at": t(2),
            "frozen_payload": _frozen(),
        }
    )
    if status in (ListingPlanStatus.CANCELED, ListingPlanStatus.PARTIALLY_CANCELED):
        common.update(
            {
                "canceled_reason": "no longer needed",
                "canceled_by": "alice",
                "canceled_at": t(3),
            }
        )
    return ListingPlan(**common)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 轻量 duck 快照（模拟仓库重建/漂移/越界成员，供纪律负例）
# ---------------------------------------------------------------------------


class DuckMember:
    def __init__(
        self,
        internal_sku: object = "sku-a",
        *,
        seller_sku: object = None,
        price_clp: object = 10990,
        publish_quantity: object = 3,
    ) -> None:
        self.internal_sku = internal_sku
        self.seller_sku = seller_sku
        self.price_clp = price_clp
        self.publish_quantity = publish_quantity


class DuckContent:
    def __init__(
        self,
        category_id: object = FAMILY_ID,
        *,
        title: object = "Chal Duck",
        description: object = "",
        attributes: object | None = None,
    ) -> None:
        self.category_id = category_id
        self.title = title
        self.description = description
        self.attributes = attributes if attributes is not None else {}


class DuckPlan:
    def __init__(
        self,
        *,
        plan_id: object = "plan-1",
        channel: object = "paris",
        channel_account_key: object = ACCOUNT,
        source_revision_id: object = SOURCE_REVISION,
        listing_mode: object = "one_listing_with_variations",
        schema_version: object = SCHEMA_PARIS_PUBLISH,
        status: object = "confirmed",
        stale: bool = False,
        content: object | None = None,
        members: object | None = None,
    ) -> None:
        self.plan_id = plan_id
        self.channel = channel
        self.channel_account_key = channel_account_key
        self.source_revision_id = source_revision_id
        self.listing_mode = listing_mode
        self.schema_version = schema_version
        self.status = status
        self.stale = stale
        self.content = content if content is not None else DuckContent()
        self.members = members if members is not None else (DuckMember(),)


def duck_plan(**overrides: object) -> DuckPlan:
    return DuckPlan(**overrides)


def duck_member(**overrides: object) -> DuckMember:
    return DuckMember(**overrides)


def mapping_for(plan: ListingPlan) -> ExternalPictureMapping:
    """按计划身份构造一张一致的 READY 图片映射（外部 picture id 不透明）。"""
    return ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            member.internal_sku: (f"PIC-{member.internal_sku}-hero",)
            for member in plan.members
        },
    )


def parse_payload(payload: FrozenPayload) -> dict:
    doc = json.loads(payload.payload_bytes.decode("utf-8"))
    assert isinstance(doc, dict)
    return doc


# ---------------------------------------------------------------------------
# 1. 导出面与模块纯度
# ---------------------------------------------------------------------------


def test_schema_token_is_stable_and_exported() -> None:
    assert SCHEMA_PARIS_PUBLISH == "paris.publish.v1"


def test_exports_are_public() -> None:
    import commerce_ops.adapters.channel.paris_payload as module

    for name in (
        "SCHEMA_PARIS_PUBLISH",
        "compose_paris_publish_document",
        "compose_paris_publish_payload",
    ):
        assert name in module.__all__
        assert hasattr(module, name)


def test_module_imports_only_stdlib_and_commerce_ops_contracts() -> None:
    """在全新解释器中导入 composer：不得引入第三方/独立渠道/Web/Infra 模块。"""
    from commerce_ops import __file__ as package_file

    commerce_ops_src = os.path.dirname(os.path.dirname(package_file))
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        commerce_ops_src
        if not existing
        else existing + os.pathsep + commerce_ops_src
    )
    script = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import commerce_ops.adapters.channel.paris_payload\n"
        "after = set(sys.modules)\n"
        "third_party = sorted(\n"
        "    name for name in (after - before)\n"
        "    if not name.startswith('commerce_ops')\n"
        "    and (name.split('.')[0] not in sys.stdlib_module_names)\n"
        "    and not name.startswith('_')\n"
        ")\n"
        "assert third_party == [], third_party\n"
        "assert not any(name.startswith(('paris_ops', 'mercado_ops')) for name in after)\n"
        "print('PURE')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=os.getcwd(),
    )
    assert result.returncode == 0, result.stderr
    assert "PURE" in result.stdout


def test_adapter_publish_schema_token_matches_paris_v2_adapter() -> None:
    # Composer 输出 schema 必须与 Paris v2 Adapter 冻结的 publish schema 一致。
    adapter_module = pytest.importorskip("paris_ops.adapters.v2.adapter")
    assert SCHEMA_PARIS_PUBLISH == adapter_module.SCHEMA_PUBLISH


# ---------------------------------------------------------------------------
# 2. 支持路径：one_listing_with_variations
# ---------------------------------------------------------------------------


def test_compose_variations_payload_matches_supported_document() -> None:
    plan = make_confirmed_plan(
        "sku-a",
        "sku-b",
        sellers={"sku-a": "SKU-A-001", "sku-b": "SKU-B-001"},
        prices={"sku-a": 7990, "sku-b": 15990},
    )
    payload = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    assert isinstance(payload, FrozenPayload)
    assert payload.payload_schema_version == SCHEMA_PARIS_PUBLISH
    doc = parse_payload(payload)
    # 产品字段只来自冻结 content（不输出不可派生键）。
    assert doc["product"]["name"] == plan.content.title
    assert doc["product"]["familyId"] == plan.content.category_id
    assert doc["product"]["description"] == plan.content.description
    # 属性按 id 排序输出 {id, value} 对象数组。
    assert doc["product"]["attributes"] == [
        {"id": "attr-a", "value": "Marca de Prueba"},
        {"id": "attr-b", "value": "Algodon"},
    ]
    # 变体 = 每 member 一项，保持计划 member 顺序；publish 载荷 media-free。
    assert [v["sellerSku"] for v in doc["variants"]] == ["SKU-A-001", "SKU-B-001"]
    assert all(v["medias"] == [] for v in doc["variants"])
    assert all(set(v) == {"sellerSku", "medias"} for v in doc["variants"])
    # 价格与变体同序：显式 CLP 正整数。
    assert doc["prices"] == [
        {"value": 7990, "type": "base", "storePrice": ""},
        {"value": 15990, "type": "base", "storePrice": ""},
    ]
    # 输出与 canonical 序列化一致；Adapter 形状守卫（product + 非空 variants）成立。
    assert payload.payload_bytes == canonical_json_bytes(doc)
    assert isinstance(doc["product"], dict)
    assert len(doc["variants"]) == len(plan.members) > 0


def test_compose_uses_internal_sku_when_seller_sku_not_overridden() -> None:
    plan = make_confirmed_plan("sku-a", sellers={})  # seller_sku=None → 默认 internal_sku
    payload = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    doc = parse_payload(payload)
    assert [v["sellerSku"] for v in doc["variants"]] == ["sku-a"]
    assert doc["prices"] == [{"value": 10990, "type": "base", "storePrice": ""}]


def test_omits_non_derivable_fields() -> None:
    """只输出 Adapter 支持且冻结快照可确定派生的字段；绝不发明商品级字段。"""
    plan = make_confirmed_plan("sku-a")
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    product_keys = set(doc["product"])
    assert "sellerSku" not in product_keys  # 商品级 seller SKU 无冻结来源
    assert "category" not in product_keys  # 叶子 category 无冻结来源
    assert "shortDescription" not in product_keys
    variant_keys = set(doc["variants"][0])
    for forbidden in ("name", "ean", "attributes", "quantity", "id", "price"):
        assert forbidden not in variant_keys
    price_keys = set(doc["prices"][0])
    for forbidden in ("sellerSku", "currency", "id"):
        assert forbidden not in price_keys


def test_supported_payload_is_media_free_and_order_preserving() -> None:
    """冻结组合模式与成员顺序保持；图片不属于 publish schema（后续 BFF patch 链）。"""
    plan = make_confirmed_plan("sku-a", "sku-b")
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    assert [v["sellerSku"] for v in doc["variants"]] == ["sku-a", "sku-b"]
    for variant in doc["variants"]:
        assert variant["medias"] == []


# ---------------------------------------------------------------------------
# 3. one_listing_per_sku + 幂等
# ---------------------------------------------------------------------------


def test_compose_per_sku_mode_is_deterministic() -> None:
    plan = make_confirmed_plan(
        "sku-a",
        "sku-b",
        mode=ListingMode.ONE_LISTING_PER_SKU,
        sellers={"sku-a": "SKU-A-001", "sku-b": "SKU-B-001"},
    )
    first = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    second = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    assert first.payload_bytes == second.payload_bytes
    assert first.payload_sha256 == second.payload_sha256
    doc = parse_payload(first)
    assert [v["sellerSku"] for v in doc["variants"]] == ["SKU-A-001", "SKU-B-001"]
    public = first.to_public()
    assert public["payload_schema_version"] == SCHEMA_PARIS_PUBLISH
    assert public["payload_byte_length"] == len(first.payload_bytes)
    assert public["payload_sha256"] == first.payload_sha256
    assert public["frozen_at"] == t(9).isoformat()


def test_repeated_compose_is_idempotent() -> None:
    plan = make_confirmed_plan("sku-a", "sku-b")
    doc_a = compose_paris_publish_document(plan=plan)
    doc_b = compose_paris_publish_document(plan=plan)
    assert doc_a == doc_b
    payload = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    # 文档可被严格 canonical 冻结，且与函数输出逐字节一致。
    refrozen = freeze_payload(
        doc_a, payload_schema_version=SCHEMA_PARIS_PUBLISH, frozen_at=t(9)
    )
    assert refrozen.payload_bytes == payload.payload_bytes
    assert refrozen.payload_sha256 == payload.payload_sha256


def test_attributes_sorted_regardless_of_insertion_order() -> None:
    attrs_1 = {"z-attr": "Z", "a-attr": "A", "m-attr": "M"}
    attrs_2 = {"m-attr": "M", "z-attr": "Z", "a-attr": "A"}
    plan_1 = make_confirmed_plan("sku-a", content=make_content(attributes=attrs_1))
    plan_2 = make_confirmed_plan("sku-a", content=make_content(attributes=attrs_2))
    payload_1 = compose_paris_publish_payload(plan=plan_1, frozen_at=t(9))
    payload_2 = compose_paris_publish_payload(plan=plan_2, frozen_at=t(9))
    assert payload_1.payload_bytes == payload_2.payload_bytes
    doc = parse_payload(payload_1)
    assert [attr["id"] for attr in doc["product"]["attributes"]] == [
        "a-attr",
        "m-attr",
        "z-attr",
    ]


def test_empty_description_and_attributes_keys_are_omitted() -> None:
    plan = make_confirmed_plan("sku-a", content=make_content(description="", attributes={}))
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    assert "description" not in doc["product"]
    assert "attributes" not in doc["product"]
    assert doc["product"]["name"] == plan.content.title


# ---------------------------------------------------------------------------
# 4. 计划状态/身份/组合/schema 门禁
# ---------------------------------------------------------------------------


def test_rejects_non_confirmed_plan_states() -> None:
    draft = make_confirmed_plan("sku-a", status=ListingPlanStatus.DRAFT)
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=draft)
    assert exc.value.details["reason"] == "plan_not_confirmed"
    canceled = make_confirmed_plan("sku-a", status=ListingPlanStatus.CANCELED)
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=canceled)
    assert exc.value.details["reason"] == "plan_not_confirmed"
    blocked = make_confirmed_plan("sku-a").mark_blocked_price_changed(at=t(4))
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=blocked)
    assert exc.value.details["reason"] == "plan_not_confirmed"
    partial = make_confirmed_plan("sku-a", status=ListingPlanStatus.PARTIALLY_CANCELED)
    with pytest.raises(InvalidStateError):
        compose_paris_publish_payload(plan=partial)


def test_rejects_stale_plan() -> None:
    stale = make_confirmed_plan("sku-a", status=ListingPlanStatus.DRAFT).mark_stale(
        reason="source_media_changed", at=t(2)
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=stale)
    assert exc.value.details["reason"] == "plan_stale"
    # duck 快照同样拦截 stale。
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=duck_plan(stale=True))
    assert exc.value.details["reason"] == "plan_stale"


def test_rejects_non_paris_channel() -> None:
    for channel_value in ("mercado_libre", Channel.MERCADO_LIBRE, "paris2", None):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(channel=channel_value))
        assert exc.value.details["reason"] == "plan_channel_mismatch"


def test_rejects_unsupported_schema() -> None:
    for schema in ("mercado.publish.v1", "paris.update.v1", "paris.publish.v2"):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(schema_version=schema))
        assert exc.value.details["reason"] == "unsupported_schema"


def test_rejects_unsupported_listing_mode() -> None:
    for mode in ("bundle", "", None):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(listing_mode=mode))
        assert exc.value.details["reason"] == "unsupported_mode"


def test_rejects_non_plan_input() -> None:
    for bad in (None, "plan", 42, ["plan"]):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(plan=bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_plan"


def test_rejects_other_status_tokens_via_duck_view() -> None:
    for status in ("draft", "canceled", "blocked_price_changed", None):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(status=status))
        assert exc.value.details["reason"] == "plan_not_confirmed"


# ---------------------------------------------------------------------------
# 5. member 数据纪律：CLP 价格 / publish_quantity / seller SKU
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("price", [0, -1, 1.5, True, "10990", None])
def test_member_price_must_be_positive_integer_clp(price: object) -> None:
    plan = duck_plan(members=(duck_member(price_clp=price),))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_price_clp"
    assert exc.value.public_code == "invalid_argument"


@pytest.mark.parametrize("quantity", [0, -3, 2.5, True, "3", None])
def test_member_requires_explicit_positive_publish_quantity(quantity: object) -> None:
    plan = duck_plan(members=(duck_member(publish_quantity=quantity),))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_publish_quantity"


@pytest.mark.parametrize("sku", ["SKU 1", "SKU\t1", "SKU\n1", "SKU  1"])
def test_seller_sku_must_not_contain_whitespace(sku: str) -> None:
    plan = duck_plan(members=(duck_member(seller_sku=sku),))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_seller_sku"


@pytest.mark.parametrize("sku", ["sku a", "sku\t1", "", " ", None])
def test_internal_sku_must_be_a_token(sku: object) -> None:
    plan = duck_plan(members=(duck_member(internal_sku=sku),))
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_payload(plan=plan)


def test_members_must_be_non_empty_unique_and_typed() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=duck_plan(members=()))
    assert exc.value.details["reason"] == "empty"
    # 重复 internal SKU fail-closed。
    plan = duck_plan(
        members=(
            duck_member(internal_sku="sku-a"),
            duck_member(internal_sku="sku-a", seller_sku="SKU-A-2"),
        )
    )
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "duplicate_sku"
    # 非法 member 条目。
    for member in (None, "sku-a", object()):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(
                plan=duck_plan(members=(member,))  # type: ignore[arg-type]
            )
        assert exc.value.details["reason"] == "invalid_member"


def test_missing_member_field_fails_closed() -> None:
    member = duck_member()
    del member.internal_sku  # type: ignore[attr-defined]
    plan = duck_plan(members=(member,))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_member"


# ---------------------------------------------------------------------------
# 6. content 纪律
# ---------------------------------------------------------------------------


def test_content_requires_category_and_title() -> None:
    plan = duck_plan(content=DuckContent(category_id="  "))  # 空白 category
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_payload(plan=plan)
    plan = duck_plan(content=DuckContent(category_id=FAMILY_ID, title=""))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_content"
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(
            plan=duck_plan(content=object())  # type: ignore[arg-type]
        )
    assert exc.value.details["reason"] == "invalid_content"
    # attributes 非映射 → invalid_content。
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(
            plan=duck_plan(content=DuckContent(attributes="x"))  # type: ignore[arg-type]
        )
    assert exc.value.details["reason"] == "invalid_content"


def test_attribute_values_must_be_non_empty_text() -> None:
    for attributes in (
        {"attr-1": 123},
        {"attr-1": ""},
        {"attr-1": None},
        {"attr 1": "x"},
    ):
        plan = duck_plan(content=DuckContent(attributes=attributes))  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            compose_paris_publish_payload(plan=plan)


def test_description_must_be_text() -> None:
    plan = duck_plan(content=DuckContent(description=123))  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_payload(plan=plan)


# ---------------------------------------------------------------------------
# 7. 图片映射：身份/覆盖漂移 + Paris 图片阻断
# ---------------------------------------------------------------------------


def test_invalid_mapping_input_fails_closed() -> None:
    plan = make_confirmed_plan("sku-a")
    for bad in (object(), "mapping", 7):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(plan=plan, picture_mapping=bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_mapping"


def test_consistent_mapping_is_a_stable_blocker_never_embedded() -> None:
    """Paris 建品载荷无法消费外部 picture id → 稳定 configuration blocker。"""
    plan = make_confirmed_plan("sku-a", "sku-b")
    mapping = mapping_for(plan)
    with pytest.raises(ConfigurationError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=mapping)
    assert exc.value.details["field"] == "medias"
    assert exc.value.details["reason"] == "paris_publish_media_url_required"
    assert exc.value.public_code == "configuration_error"
    # 公开输出不回显映射内容（图片 id 不进入错误文本/结构）。
    public = exc.value.to_public()
    assert "PIC-" not in json.dumps(public)
    # 带图映射绝不静默丢弃也绝不伪造 URL：compose 只抛错，不返回部分载荷。
    with pytest.raises(CommerceOpsError):
        compose_paris_publish_document(plan=plan, picture_mapping=mapping)


def test_mapping_with_url_or_path_values_is_still_blocked() -> None:
    """即使映射值长得像 URL/路径，也不得写入 medias src（无上传能力可证明）。"""
    plan = make_confirmed_plan("sku-a")
    url_mapping = ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            "sku-a": ("https://cdn.example.test/product-medias/sku-a/1.jpg",)
        },
    )
    with pytest.raises(ConfigurationError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=url_mapping)
    assert exc.value.details["reason"] == "paris_publish_media_url_required"
    path_mapping = ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={"sku-a": ("/var/lib/media/sku-a/1.jpg",)},
    )
    with pytest.raises(ConfigurationError):
        compose_paris_publish_payload(plan=plan, picture_mapping=path_mapping)


def test_mapping_identity_drift_fails_closed() -> None:
    plan = make_confirmed_plan("sku-a", "sku-b")
    mapping = mapping_for(plan)
    cases = [
        ({"plan_id": "plan-other"}, "mapping_plan_mismatch"),
        ({"source_revision_id": "revision-other"}, "mapping_source_mismatch"),
        ({"channel_account_key": "paris-store-2"}, "mapping_account_mismatch"),
    ]
    for overrides, reason in cases:
        drifted = ExternalPictureMapping(
            plan_id=overrides.get("plan_id", mapping.plan_id),
            channel_account_key=overrides.get(
                "channel_account_key", mapping.channel_account_key
            ),
            source_revision_id=overrides.get(
                "source_revision_id", mapping.source_revision_id
            ),
            pictures_by_sku=mapping.pictures_by_sku,
        )
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=plan, picture_mapping=drifted)
        assert exc.value.details["reason"] == reason


def test_mapping_coverage_drift_fails_closed() -> None:
    plan = make_confirmed_plan("sku-a", "sku-b")
    # 映射覆盖计划外 SKU。
    extra = ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            "sku-a": ("PIC-a",),
            "sku-b": ("PIC-b",),
            "sku-zz": ("PIC-z",),
        },
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=extra)
    assert exc.value.details["reason"] == "mapping_unknown_sku"
    # 映射漏掉 member（sku-b）。
    partial = ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={"sku-a": ("PIC-a",)},
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=partial)
    assert exc.value.details["reason"] == "mapping_missing_sku"


# ---------------------------------------------------------------------------
# 8. 错误输出稳定且不回显业务值
# ---------------------------------------------------------------------------


def test_error_public_output_is_stable_and_content_free() -> None:
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=duck_plan(status="draft"))
    assert exc.value.details == {"field": "status", "reason": "plan_not_confirmed"}
    public = exc.value.to_public()
    assert public["code"] == "invalid_state"
    assert "plan-1" not in json.dumps(public)
    assert "paris-store-1" not in json.dumps(public)
    # 成员纪律错误同样只含固定 details。
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(
            plan=duck_plan(members=(duck_member(price_clp=-5),))
        )
    assert exc.value.details == {"field": "price_clp", "reason": "invalid_price_clp"}
    assert str(exc.value) == exc.value.message
